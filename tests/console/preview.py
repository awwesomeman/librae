"""Local Strategy and Overview preview using the same synthetic data as AppTest."""

import streamlit as st
from librae.console import common, db, ui
from librae.console.views import runs, strategy

from tests.console.sample_data import preview_query

db.query = preview_query
st.set_page_config(page_title="Strategy Preview", layout="wide")
ui.apply_style()
st.session_state.setdefault(common.MODE_KEY, "sim")
st.session_state.setdefault(common.STRATEGY_KEY, "Momentum Trend")
pages = [
    st.Page(strategy.render, title="Strategy", url_path="strategy", default=True),
    st.Page(runs.render, title="Overview", url_path="overview"),
]
page = st.navigation(pages)
common.sidebar()
# A run chosen on the Overview opens it on the Strategy page, as the console's entry does.
if common.run_requested() and page.url_path != "strategy":
    st.switch_page(pages[0])
page.run()
