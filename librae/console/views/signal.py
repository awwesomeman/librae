"""Signal analysis: a run's signals, whichever strategy or none recorded them."""

from __future__ import annotations

from librae.console import common
from librae.console.views import signals


@common.says_when_unread("The signal runs")
def render() -> None:
    header = common.signal_head()
    if header is None:
        return
    selected, controls, body = header
    with body:
        signals.render(selected, controls)
