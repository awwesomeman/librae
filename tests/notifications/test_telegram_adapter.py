"""Tests for the Telegram notification transport."""

from __future__ import annotations

import logging
import os
from unittest.mock import MagicMock, patch

import pytest
from librae.notifications.config import TelegramConfig
from librae.notifications.telegram import TelegramAdapter, TelegramCredentials


def _adapter(
    *, enabled: bool = True, chat_id: str = "", env_chat: str = "env", ops: str = ""
) -> TelegramAdapter:
    adapter = TelegramAdapter(
        config=TelegramConfig(enabled=enabled, chat_id=chat_id),
        credentials=TelegramCredentials(bot_token="tok", chat_id=env_chat, ops_chat_id=ops),
    )
    adapter._client = MagicMock()
    adapter._client.post.return_value = MagicMock(status_code=200)
    return adapter


def _payload(adapter: TelegramAdapter) -> dict:
    return adapter._client.post.call_args.kwargs["json"]


class TestTelegramCredentials:
    def test_from_env(self):
        env = {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TELEGRAM_OPS_CHAT_ID": "456",
        }
        with patch.dict(os.environ, env, clear=True):
            creds = TelegramCredentials.from_env("TELEGRAM")
        assert creds.bot_token == "tok"
        assert creds.chat_id == "123"
        assert creds.ops_chat_id == "456"

    def test_from_env_empty(self):
        with patch.dict(os.environ, {}, clear=True):
            creds = TelegramCredentials.from_env("TELEGRAM")
        assert creds.bot_token == ""
        assert creds.chat_id == ""
        assert creds.ops_chat_id == ""


class TestTelegramAdapter:
    def test_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert TelegramAdapter().enabled is False

    def test_enabled_requires_credentials(self):
        adapter = TelegramAdapter(
            config=TelegramConfig(enabled=True),
            credentials=TelegramCredentials(bot_token="", chat_id=""),
        )
        assert adapter.enabled is False

    def test_disabled_adapter_sends_nothing(self):
        adapter = _adapter(enabled=False)
        assert adapter.send_message("hi", audience="ops", silent=True) is False
        adapter._client.post.assert_not_called()

    def test_config_chat_id_overrides_env_for_the_strategy_audience(self):
        adapter = _adapter(chat_id="strategy-chat")
        assert adapter.send_message("hi", audience="strategy", silent=True)
        assert _payload(adapter)["chat_id"] == "strategy-chat"

    @pytest.mark.parametrize(("ops", "expected"), [("ops-chat", "ops-chat"), ("", "strategy-chat")])
    def test_ops_audience_goes_to_the_ops_chat_else_the_strategy_chat(self, ops, expected):
        adapter = _adapter(chat_id="strategy-chat", ops=ops)
        adapter.send_message("hi", audience="ops", silent=False)
        assert _payload(adapter)["chat_id"] == expected

    @pytest.mark.parametrize("silent", [True, False])
    def test_silent_maps_to_disable_notification(self, silent):
        adapter = _adapter()
        adapter.send_message("hi", audience="ops", silent=silent)
        payload = _payload(adapter)
        assert payload["disable_notification"] is silent
        assert payload["text"] == "hi"
        assert "parse_mode" not in payload

    def test_an_overlong_message_is_cut_to_what_telegram_accepts(self):
        adapter = _adapter()
        adapter.send_message("x" * 5000, audience="ops", silent=True)
        assert len(_payload(adapter)["text"]) == 4096


class TestTokenNeverReachesLogs:
    """The bot token rides in the URL path; neither httpx's per-request INFO
    line nor our own failure logging may write it into container logs."""

    def test_init_silences_httpx_request_logging(self):
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        TelegramAdapter(
            config=TelegramConfig(enabled=True),
            credentials=TelegramCredentials(bot_token="SECRET-TOKEN", chat_id="123"),
        )
        assert logging.getLogger("httpx").level == logging.WARNING

    def test_send_failure_log_redacts_token(self, caplog):
        adapter = TelegramAdapter(
            config=TelegramConfig(enabled=True),
            credentials=TelegramCredentials(bot_token="SECRET-TOKEN", chat_id="123"),
        )
        adapter._client = MagicMock()
        adapter._client.post.side_effect = RuntimeError(
            "POST https://api.telegram.org/botSECRET-TOKEN/sendMessage failed"
        )

        with patch("librae.notifications.telegram.time.sleep"), caplog.at_level("WARNING"):
            assert adapter.send_message("hi", audience="ops", silent=True) is False

        assert caplog.records
        for record in caplog.records:
            assert "SECRET-TOKEN" not in record.getMessage()
        assert any("<bot-token>" in r.getMessage() for r in caplog.records)
