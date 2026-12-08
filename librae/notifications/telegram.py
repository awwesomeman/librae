"""Telegram transport for the engine's notifications — secrets from env, chat from YAML.

Secrets and the ops chat: ``TelegramCredentials.from_env("TELEGRAM")`` reads
``TELEGRAM_BOT_TOKEN``, ``TELEGRAM_CHAT_ID`` and ``TELEGRAM_OPS_CHAT_ID``.
The strategy audience goes to ``TelegramConfig.chat_id``, else
``TELEGRAM_CHAT_ID``; the ops audience goes to ``TELEGRAM_OPS_CHAT_ID``, else
the strategy chat.

Usage:
    from librae.notifications.config import TelegramConfig
    config = TelegramConfig.from_dict({"enabled": True})
    creds = TelegramCredentials.from_env("TELEGRAM")
    adapter = TelegramAdapter(config=config, credentials=creds)
    adapter.send_message("text", audience="ops", silent=False)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from librae.config.env import CredentialConfig, Secret
from librae.integrations import Audience
from librae.notifications.config import TelegramConfig

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
# sendMessage takes "1-4096 characters after entities parsing"
# (https://core.telegram.org/bots/api#sendmessage, read 2026-12-08). The
# engine keeps messages far shorter; this cut only guards one that is not.
MAX_MESSAGE_CHARS = 4096
BACKOFF_BASE = 1.0  # seconds


@dataclass
class TelegramCredentials(CredentialConfig):
    """Env vars: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_OPS_CHAT_ID."""

    bot_token: Secret = field(default_factory=Secret)
    chat_id: str = ""
    ops_chat_id: str = ""


class TelegramAdapter:
    """Sends messages to Telegram. No-op when disabled or credentials missing."""

    def __init__(
        self,
        config: TelegramConfig | None = None,
        credentials: TelegramCredentials | None = None,
    ) -> None:
        config = config or TelegramConfig()
        creds = credentials or TelegramCredentials.from_env("TELEGRAM")

        # config.chat_id (from YAML) overrides the env-var chat_id, so each
        # strategy can have its own chat; the ops chat is the platform's.
        self._token = creds.bot_token
        self._chat_id = config.chat_id or creds.chat_id
        self._ops_chat_id = creds.ops_chat_id or self._chat_id
        self._enabled = config.enabled

        if self._enabled and (not self._token or not self._chat_id):
            logger.warning(
                "Telegram enabled but bot_token or chat_id missing. Disabling notifications."
            )
            self._enabled = False

        self._client: Any = None
        if self._enabled:
            try:
                import httpx

                self._client = httpx.Client(timeout=10)
                # Telegram puts the bot token in the URL path, and httpx's
                # per-request INFO line prints the full URL — straight into
                # container logs. Errors still surface at WARNING and above.
                logging.getLogger("httpx").setLevel(logging.WARNING)
            except ImportError:
                logger.error(
                    "Telegram notifications require the 'telegram' extra; "
                    "install with pip install 'librae[telegram]'"
                )
                self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send_message(self, text: str, *, audience: Audience, silent: bool) -> bool:
        """Send ``text`` as plain text to ``audience``'s chat. Returns True if sent."""
        if not self._enabled:
            logger.debug("Telegram disabled, skipping message")
            return False

        url = f"https://api.telegram.org/bot{self._token.reveal()}/sendMessage"
        # Plain text, so nothing in an error message needs escaping; a link
        # preview of the console would bury the alert under a page card.
        # disable_notification "Sends the message silently" and
        # link_preview_options.is_disabled turns the preview off (same page).
        payload = {
            "chat_id": self._ops_chat_id if audience == "ops" else self._chat_id,
            "text": text[:MAX_MESSAGE_CHARS],
            "disable_notification": silent,
            "link_preview_options": {"is_disabled": True},
        }

        for attempt in range(MAX_RETRIES):
            try:
                resp = self._client.post(url, json=payload)
                if resp.status_code == 200:
                    return True
                if resp.status_code == 429:
                    retry_after = resp.json().get("parameters", {}).get("retry_after", BACKOFF_BASE)
                    logger.warning("Telegram rate-limited, retry after %ss", retry_after)
                    time.sleep(retry_after)
                    continue
                logger.warning("Telegram API error %d: %s", resp.status_code, resp.text)
            except Exception as exc:
                # No logger.exception: httpx exception messages embed the
                # request URL, which carries the bot token in its path.
                detail = str(exc).replace(self._token.reveal(), "<bot-token>")
                logger.warning(
                    "Failed to send Telegram message (attempt %d/%d): %s: %s",
                    attempt + 1,
                    MAX_RETRIES,
                    type(exc).__name__,
                    detail,
                )

            if attempt < MAX_RETRIES - 1:
                time.sleep(BACKOFF_BASE * (2**attempt))

        return False
