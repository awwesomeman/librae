"""Telegram transport for the engine's notifications — secrets from env, chat from YAML.

Secrets and the ops chat: ``TelegramCredentials.from_env("TELEGRAM")`` reads
``TELEGRAM_BOT_TOKEN``, ``TELEGRAM_CHAT_ID`` and ``TELEGRAM_OPS_CHAT_ID``.
The strategy audience goes to ``TelegramConfig.chat_id``, else
``TELEGRAM_CHAT_ID``, unless ``TelegramConfig.enabled`` is false; the ops
audience goes to ``TELEGRAM_OPS_CHAT_ID``, else the strategy chat.

Usage:
    from librae.notifications.config import TelegramConfig
    config = TelegramConfig.from_dict({"chat_id": "-100123"})
    creds = TelegramCredentials.from_env("TELEGRAM")
    adapter = TelegramAdapter(config=config, credentials=creds)
    adapter.send_message("text", audience="ops", silent=False)
"""

from __future__ import annotations

import html
import logging
import re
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
_TAG = re.compile(r"<[^>]*>")
_QUOTE = re.compile(r"(<blockquote[^>]*>.*?</blockquote>)", re.DOTALL)
BACKOFF_BASE = 1.0  # seconds


@dataclass
class TelegramCredentials(CredentialConfig):
    """Env vars: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_OPS_CHAT_ID."""

    bot_token: Secret = field(default_factory=Secret)
    chat_id: str = ""
    ops_chat_id: str = ""


def fit(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """``text`` of Telegram HTML cut to ``limit`` characters between lines, never inside a tag or entity.

    Each line of a message closes its own tags. A quote, which spans lines,
    keeps its first two lines and as many more as fit, then says how many it
    dropped. A first line or quote that cannot fit loses its markup and is cut
    as plain text.
    """
    if len(text) <= limit:
        return text
    units = [
        unit
        for part in _QUOTE.split(text)
        for unit in ([part] if part.startswith("<blockquote") else part.split("\n"))
        if unit
    ]
    kept: list[str] = []
    used = 0  # characters of the kept units and their newlines
    for unit in units:
        if used + len(unit) + 2 > limit:  # the ellipsis line needs a newline and one character
            shrunk = _shrink_quote(unit, limit - used) if unit.startswith("<blockquote") else None
            if shrunk is not None:
                return "\n".join([*kept, shrunk])
            break
        kept.append(unit)
        used += len(unit) + 1
    if not kept:
        plain = html.unescape(_TAG.sub("", text))
        # Escaping lengthens a character to at most five.
        return html.escape(plain[: max(limit // 5 - 1, 0)], quote=False) + "…"
    return "\n".join([*kept, "…"])


def _shrink_quote(quote: str, room: int) -> str | None:
    """``quote`` with lines dropped from its end and ``+N more`` in their place, to fit ``room``.

    The first two lines stay. None when even those do not fit.
    """
    found = re.fullmatch(r"(<blockquote[^>]*>)(.*)(</blockquote>)", quote, re.DOTALL)
    if found is None:
        return None
    opening, inner, closing = found.groups()
    lines = inner.split("\n")
    for keep in range(len(lines) - 1, 1, -1):
        shrunk = opening + "\n".join([*lines[:keep], f"+{len(lines) - keep} more"]) + closing
        if len(shrunk) <= room:
            return shrunk
    return None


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
        # strategy can have its own chat. The ops chat is the platform's: a
        # strategy that turns its own chat off still has its ops alerts sent.
        self._token = creds.bot_token
        strategy_chat = (config.chat_id or creds.chat_id) if config.enabled else ""
        self._chats: dict[str, str] = {
            "strategy": strategy_chat,
            "ops": creds.ops_chat_id or strategy_chat,
        }
        self._enabled = bool(self._token) and any(self._chats.values())

        if not self._token and any(self._chats.values()):
            logger.warning("Telegram chat_id set but bot_token missing. Disabling notifications.")
        elif self._token and config.enabled and not strategy_chat:
            logger.warning("Telegram chat_id missing; strategy notifications are not sent.")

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
        """Send ``text``, Telegram HTML, to ``audience``'s chat. Returns True if sent."""
        chat_id = self._chats[audience]
        if not self._enabled or not chat_id:
            logger.debug("Telegram %s chat disabled, skipping message", audience)
            return False

        url = f"https://api.telegram.org/bot{self._token.reveal()}/sendMessage"
        # parse_mode HTML takes <b> and <blockquote expandable> and needs &, < and > escaped in
        # values, which the sender does; a link preview would bury the alert
        # under a page card. disable_notification "Sends the
        # message silently" and link_preview_options.is_disabled turns the
        # preview off (same page).
        payload = {
            "chat_id": chat_id,
            "text": fit(text),
            "parse_mode": "HTML",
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
