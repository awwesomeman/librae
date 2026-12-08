"""The image check lives once, as the Python embedded in `deploy/trade.sh`.

Tests read it from there, so what they exercise is what `trade.sh` streams to
the image.
"""

import re
import types
from pathlib import Path

TRADE_SH = Path(__file__).resolve().parents[2] / "deploy" / "trade.sh"
_EMBEDDED = re.compile(r"<<'PY'\n(.*?)\nPY\n", re.DOTALL)


def source() -> str:
    found = _EMBEDDED.findall(TRADE_SH.read_text(encoding="utf-8"))
    assert len(found) == 1, "trade.sh must embed exactly one check script"
    return found[0] + "\n"


def load() -> types.ModuleType:
    module = types.ModuleType("deploy_check")
    exec(compile(source(), str(TRADE_SH), "exec"), module.__dict__)
    return module
