"""The image checks live once, as the Python embedded in `deploy/trade.sh`.

Tests read them from there, so what they exercise is what `trade.sh` runs in
the image.
"""

import re
import types
from pathlib import Path

TRADE_SH = Path(__file__).resolve().parents[2] / "deploy" / "trade.sh"
_EMBEDDED = re.compile(r"<<'PY'\n(.*?)\nPY\n", re.DOTALL)
_LIBRAE_CHECK = re.compile(r"<<'LIBRAE_PY'.*?\n(.*?)\nLIBRAE_PY\n", re.DOTALL)
_BACKTEST_VERIFY = re.compile(r"<<'VERIFY_PY'.*?\n(.*?)\nVERIFY_PY\n", re.DOTALL)


def source() -> str:
    found = _EMBEDDED.findall(TRADE_SH.read_text(encoding="utf-8"))
    assert len(found) == 1, "trade.sh must embed exactly one check script"
    return found[0] + "\n"


def load() -> types.ModuleType:
    module = types.ModuleType("deploy_check")
    exec(compile(source(), str(TRADE_SH), "exec"), module.__dict__)
    return module


def librae_check_source() -> str:
    """The script `trade.sh` passes to the image's ``python -c`` to check its Librae."""
    found = _LIBRAE_CHECK.findall(TRADE_SH.read_text(encoding="utf-8"))
    assert len(found) == 1, "trade.sh must define LIBRAE_CHECK_PY exactly once"
    return found[0] + "\n"


def backtest_verify_source() -> str:
    """The script `trade.sh backtest` passes to the image's ``python -c`` after the run."""
    found = _BACKTEST_VERIFY.findall(TRADE_SH.read_text(encoding="utf-8"))
    assert len(found) == 1, "trade.sh must define BACKTEST_VERIFY_PY exactly once"
    return found[0] + "\n"


def load_backtest_verify() -> types.ModuleType:
    module = types.ModuleType("backtest_verify")
    exec(compile(backtest_verify_source(), str(TRADE_SH), "exec"), module.__dict__)
    return module


def required(name: str) -> int:
    """The value `trade.sh` assigns to ``name``, e.g. ``REQUIRED_SCHEMA_REVISION``."""
    found = re.findall(rf"^{name}=(\d+)$", TRADE_SH.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(found) == 1, f"trade.sh must assign {name} exactly once"
    return int(found[0])
