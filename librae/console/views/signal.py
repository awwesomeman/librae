"""Signal analysis: the Strategy page's mode filter, cards and run header over runs with signals."""

from __future__ import annotations

from librae.console import common, ui
from librae.console.views import signals


@common.says_when_unread("The signal runs")
def render() -> None:
    ui.page_topline("Signal")
    header = common.run_selectors(signal=True)
    selected = common.signal_selection()
    if selected is None or header is None:
        return
    run = selected.run
    with header.panel:
        # Before the title changes to the chosen strategy's, this clears the last one's figures.
        areas = signals.lay_out()
    with header.title:
        common.title_line(
            run["run_id"],
            run["strategy_name"],
            run["mode"],
            run["timeframe"],
            run["strategy_version"],
            run["code_revision"],
        )
    with header.facts:
        common.freshness_line(run["run_id"], run["mode"])
        common.refresh_button("signal")
    signals.render(selected, areas)
