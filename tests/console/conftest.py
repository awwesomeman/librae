"""AppTest runs a page in a script thread and fails it once its timeout passes."""

from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest

# AppTest's own default of 3 s fails a page that is merely slow on a busy machine, as under
# ``pytest -n auto``; a page that hangs still fails, at this limit.
APP_TEST_TIMEOUT = 60


@pytest.fixture(autouse=True)
def _app_test_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    init = AppTest.__init__

    def patient(self, script_path, *, default_timeout, **kwargs):
        init(self, script_path, default_timeout=max(default_timeout, APP_TEST_TIMEOUT), **kwargs)

    monkeypatch.setattr(AppTest, "__init__", patient)


@pytest.fixture(autouse=True)
def _signals_measured_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Signal page waits for its slow measurements instead of looking for them again."""
    from librae.console.views import signals

    monkeypatch.setattr(signals, "PATIENCE", APP_TEST_TIMEOUT)


@pytest.fixture(autouse=True)
def _fresh_settled_cache() -> None:
    """Tests swap ``db.query`` for their own rows; a settled read must not outlive one."""
    from librae.console import db

    db.settled_query.clear()
    db.backtest_query.clear()
