"""Local preview of the console's pages using the same synthetic data as AppTest."""

import streamlit as st
from librae.console import common, db, ui
from librae.console.views import runs, signal, strategy

from tests.console.sample_data import preview_query
from tests.console.signal_samples import with_signal_runs

db.query = with_signal_runs(preview_query)
st.set_page_config(page_title="Console Preview", layout="wide")
ui.apply_style()
st.session_state.setdefault(common.MODE_KEY, "sim")
st.session_state.setdefault(common.STRATEGY_KEY, "Momentum Trend")
pages = [
    st.Page(strategy.render, title="Strategy", url_path="strategy", default=True),
    st.Page(runs.render, title="Overview", url_path="overview"),
    st.Page(signal.render, title="Signal", url_path="signal"),
]
page = st.navigation(pages)
common.sidebar()
# A run opened from another page switches to its own, as the console's entry does.
if common.run_requested() and page.url_path != "strategy":
    st.switch_page(pages[0])
if common.signal_requested() and page.url_path != "signal":
    st.switch_page(pages[2])
page.run()
