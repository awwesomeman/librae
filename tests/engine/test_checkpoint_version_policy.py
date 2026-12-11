"""The checkpoint version contract, and how it explains itself.

Rejecting an older checkpoint is deliberate: this document holds positions,
cash, in-flight orders and the halted flag, so a silently defaulted field
means the local book disagrees with the broker. Classifying the recent
version bumps showed the provably-additive case is a minority, and
misclassifying one produces exactly that divergence — so the rule is exact
equality, except for the previous versions ``state.py`` names as additive.

The refusal therefore has to explain itself: which version is which, why
nothing migrates automatically, and what the operator does next.
"""

from __future__ import annotations

import pytest
from librae.live.state import (
    _ADDITIVE_PREVIOUS_SCHEMA_VERSIONS,
    _STATE_SCHEMA_VERSION,
    LiveRuntimeState,
)

# The newest earlier version that is not loadable.
_REFUSED_PREVIOUS = max(
    version
    for version in range(_STATE_SCHEMA_VERSION)
    if version not in _ADDITIVE_PREVIOUS_SCHEMA_VERSIONS
)


def _document(version: object) -> dict:
    return {
        "schema_version": version,
        "state_key": "sim:abc",
        "run_id": "r1",
        "config_hash": "abc",
        "mode": "sim",
        "account_id": "default",
        "cash": 1_000.0,
    }


class TestOlderCheckpointsAreStillRejected:
    """Anything but the current version, or a previous one named additive, is refused."""

    @pytest.mark.parametrize(
        "version",
        [
            *(
                version
                for version in range(_STATE_SCHEMA_VERSION - 5, _STATE_SCHEMA_VERSION)
                if version not in _ADDITIVE_PREVIOUS_SCHEMA_VERSIONS
            ),
            _STATE_SCHEMA_VERSION + 1,
            None,
            "26",
        ],
    )
    def test_anything_but_a_loadable_version_is_refused(self, version: object) -> None:
        with pytest.raises(ValueError):
            LiveRuntimeState.from_dict(_document(version))


class TestTheRefusalIsActionable:
    @pytest.fixture
    def message(self) -> str:
        with pytest.raises(ValueError) as excinfo:
            LiveRuntimeState.from_dict(_document(_REFUSED_PREVIOUS))
        return str(excinfo.value)

    def test_it_still_reports_both_versions(self, message: str) -> None:
        assert str(_STATE_SCHEMA_VERSION) in message
        assert str(_REFUSED_PREVIOUS) in message

    def test_it_says_why_no_automatic_migration_happens(self, message: str) -> None:
        """Otherwise this reads as a missing feature rather than a decision."""
        assert "not migrated automatically" in message

    def test_it_names_the_operator_action(self, message: str) -> None:
        assert "stop flat" in message.lower()

    def test_it_points_at_the_documented_procedure(self, message: str) -> None:
        assert "optional-infrastructure" in message

    def test_it_distinguishes_this_from_the_database_revision(self, message: str) -> None:
        """Both are easily called a "revision". A database schema upgrade is
        the wrong tool here: nothing migrates a stored checkpoint document."""
        assert "not the database schema revision" in message
        assert "does not transform a stored checkpoint" in message

    def test_it_does_not_enumerate_versions(self, message: str) -> None:
        """A per-version changelog in an error string is drift-prone: it would
        need editing on every bump and would silently go stale when it was
        not. The procedure is the same whatever the stored version is."""
        for version in range(_STATE_SCHEMA_VERSION - 9, _REFUSED_PREVIOUS):
            assert str(version) not in message
