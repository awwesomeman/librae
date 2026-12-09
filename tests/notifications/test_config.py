"""Tests for the TelegramConfig dataclass."""

from __future__ import annotations

from librae.notifications.config import TelegramConfig


class TestTelegramConfig:
    def test_defaults(self):
        cfg = TelegramConfig()
        assert cfg.enabled is True
        assert cfg.chat_id == ""

    def test_from_dict_empty(self):
        assert TelegramConfig.from_dict({}) == TelegramConfig()

    def test_from_dict_reads_enabled_and_chat_id(self):
        cfg = TelegramConfig.from_dict({"enabled": False, "chat_id": "-100"})
        assert cfg.enabled is False
        assert cfg.chat_id == "-100"

    def test_from_dict_none_chat_id_becomes_empty(self):
        assert TelegramConfig.from_dict({"chat_id": None}).chat_id == ""
