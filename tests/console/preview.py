"""Local Strategy preview using the same synthetic data as AppTest."""

import streamlit as st
from librae.console import common, db, ui
from librae.console.views import strategy

from tests.console.sample_data import preview_query

db.query = preview_query
st.set_page_config(page_title="Strategy Preview", layout="wide")
ui.apply_style()
st.session_state.setdefault(common.MODE_KEY, "sim")
st.session_state.setdefault(common.STRATEGY_KEY, "Momentum Trend")
common.sidebar()
strategy.render()
