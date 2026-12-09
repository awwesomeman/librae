"""Tests for the Telegram notification transport."""

from __future__ import annotations

import logging
import os
import re
from unittest.mock import MagicMock, patch

import pytest
from librae.notifications.config import TelegramConfig
from librae.notifications.telegram import TelegramAdapter, TelegramCredentials, fit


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
    def test_off_without_a_token(self):
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "123"}, clear=True):
            assert TelegramAdapter().enabled is False

    def test_on_by_default_with_a_token_and_a_chat(self):
        env = {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}
        with patch.dict(os.environ, env, clear=True):
            assert TelegramAdapter().enabled is True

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

    def test_turning_the_strategy_chat_off_keeps_the_ops_chat(self):
        adapter = _adapter(enabled=False, chat_id="strategy-chat", ops="ops-chat")
        assert adapter.enabled is True
        assert adapter.send_message("hi", audience="strategy", silent=True) is False
        adapter._client.post.assert_not_called()
        assert adapter.send_message("hi", audience="ops", silent=True)
        assert _payload(adapter)["chat_id"] == "ops-chat"

    def test_ops_alerts_need_no_strategy_chat(self):
        adapter = _adapter(env_chat="", ops="ops-chat")
        assert adapter.send_message("hi", audience="strategy", silent=True) is False
        assert adapter.send_message("hi", audience="ops", silent=True)
        assert _payload(adapter)["chat_id"] == "ops-chat"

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
        assert payload["parse_mode"] == "HTML"
        assert payload["link_preview_options"] == {"is_disabled": True}

    def test_an_overlong_message_is_cut_to_whole_lines_within_what_telegram_accepts(self):
        adapter = _adapter()
        lines = [f"<b>{index}</b>: &amp; {'x' * 90}" for index in range(100)]
        adapter.send_message("\n".join(lines), audience="ops", silent=True)
        sent = _payload(adapter)["text"]
        assert len(sent) <= 4096
        assert sent.endswith("\n…")
        assert sent.split("\n")[:-1] == lines[: len(sent.split("\n")) - 1]

    def test_one_overlong_line_is_cut_as_plain_text_never_inside_markup(self):
        adapter = _adapter()
        adapter.send_message("<b>" + "&amp;<x>" * 2000 + "</b>", audience="ops", silent=True)
        sent = _payload(adapter)["text"]
        assert len(sent) <= 4096
        assert "<b>" not in sent
        assert re.fullmatch(r"(?:&amp;|&lt;|&gt;|…|[^&<>])*", sent)


class TestFit:
    def test_a_limit_too_small_for_any_text_still_returns_a_valid_message(self):
        assert fit("<b>" + "x" * 50 + "</b>", limit=4) == "…"

    def test_a_too_big_quote_keeps_its_first_two_lines_and_says_how_many_it_dropped(self):
        items = [f"🔴 item {i} &amp; more" for i in range(100)]
        quote = (
            "<blockquote expandable>"
            + "\n".join(["Strategy: s", "Mode: LIVE", *items])
            + "</blockquote>"
        )
        head = "<b>100 alerts</b>"
        sent = fit(f"{head}\n{quote}", limit=500)

        lines = sent.split("\n")
        assert len(sent) <= 500
        assert lines[:3] == [head, "<blockquote expandable>Strategy: s", "Mode: LIVE"]
        assert lines[-1].startswith("+") and lines[-1].endswith(" more</blockquote>")
        kept = len(lines) - 4  # head, Strategy, Mode and the +N line
        assert lines[-1] == f"+{100 - kept} more</blockquote>"
        assert lines[3 : 3 + kept] == items[:kept]

    def test_a_quote_that_cannot_keep_two_lines_is_dropped_whole(self):
        quote = "<blockquote expandable>Strategy: s\nMode: LIVE\nitem</blockquote>"
        for limit in range(len("<b>T</b>") + 2, len("<b>T</b>") + len(quote) + 5):
            sent = fit(f"<b>T</b>\n{quote}", limit=limit)
            assert len(sent) <= limit
            assert sent.count("<blockquote") == sent.count("</blockquote>")
            assert sent.startswith("<b>T</b>")

    def test_text_within_the_limit_is_untouched(self):
        assert fit("<b>a</b>\nb", limit=10) == "<b>a</b>\nb"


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
