"""Typed configuration for Telegram notifications.

Behavior settings come from the YAML ``telegram:`` block; secrets and the
platform-level ops chat come from environment variables via
``TelegramCredentials.from_env()``. What is pushed, to which audience and how
loud is the engine's (``librae/live/alerts.py``), not configuration.

Usage:
    config = TelegramConfig.from_dict(yaml_dict.get("telegram", {}))
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TelegramConfig:
    """Top-level Telegram behavior config (from YAML, not env vars).

    ``chat_id`` is the strategy's own chat, overriding ``TELEGRAM_CHAT_ID``.
    ``enabled`` turns that chat on or off; the ops chat, ``TELEGRAM_OPS_CHAT_ID``,
    is the platform's and is not switched here.
    """

    enabled: bool = True
    chat_id: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> TelegramConfig:
        """Build from YAML dict. Missing keys use dataclass defaults."""
        return cls(
            enabled=bool(d.get("enabled", cls.enabled)),
            chat_id=str(d.get("chat_id", cls.chat_id) or ""),
        )
