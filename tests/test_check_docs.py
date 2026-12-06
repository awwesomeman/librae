"""The documentation gate flags what it claims to and leaves current-state prose alone."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_docs", ROOT / "scripts" / "check_docs.py")
assert _spec is not None and _spec.loader is not None
check_docs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_docs)


def _rules(text: str) -> list[str]:
    return [problem.split(": ")[1] for problem in check_docs.check_text("doc.md", text)]


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("Fixed by #123 in the engine.", "issue"),
        ("The loader formerly accepted it.", "history"),
        ("Behavior as of 2026 differs.", "history"),
        ("Behavior as of v1.2 differs.", "history"),
        ("Behavior as of March 5 differs.", "history"),
        ("Behavior as of Sept differs.", "history"),
        ("Added in v0.4 of the engine.", "history"),
        ("fixed in #12", "history"),
        ("Fixed by (#1234).", "issue"),
        ("見#1234已修正,formerly 如此。", "issue"),
        ("Quoted `<!-- date-ok -->` does not exempt 2026-11-02 here.", "date"),
        ("Tested on 2026-09-26 against the venue.", "date"),
    ],
)
def test_flags_history(text: str, rule: str) -> None:
    assert rule in _rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "A previously queued bar is retried.",
        "A key that no longer resolves is skipped.",
        "Equity as of its last mark is stored.",
        "The ledger is valued as of market close.",
        "A decision is judged as of decision time and as of 00:00 UTC.",
        "Counted as of separate marks, as of 1 bar ago, as of mayhem.",
        "Fixed in the next release; added in the adapter; see step #12.",
        "Observed as of 2026-11-02 <!-- date-ok -->.",
        "Run `#1234` and `2026-09-26` in code spans.",
        "```\nrefs #1234 on 2026-09-26\n```",
        "See [the ADR](decisions/2026-09-09-x.md) and #12 and #section.",
        "Observed on 2026-11-02 <!-- date-ok -->.",
    ],
)
def test_leaves_current_prose_alone(text: str) -> None:
    assert _rules(text) == []


def test_a_longer_fence_is_not_closed_by_a_shorter_one() -> None:
    text = "````\n```\nrefs #1234\n```\nand #5678\n````\nafter fence\n"
    assert _rules(text) == []
    assert _rules(text + "then #9999\n") == ["issue"]


def test_long_file_needs_a_table_of_contents() -> None:
    body = "line\n" * (check_docs.MAX_LINES_WITHOUT_TOC + 1)
    assert "toc" in _rules(body)
    assert "toc" not in _rules("## Contents\n\n" + body)
    assert "toc" in _rules("```\n## Contents\n```\n" + body)


def test_historical_directories_are_out_of_scope(tmp_path: Path) -> None:
    for rel in ("docs/plans/a.md", "docs/decisions/b.md", "docs/guides/c.md"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("see #1234\n", encoding="utf-8")
    checked = [p.relative_to(tmp_path).as_posix() for p in check_docs.current_docs(tmp_path)]
    assert checked == ["docs/guides/c.md"]


def test_repository_docs_pass_the_gate() -> None:
    assert check_docs.main(["--root", str(ROOT)]) == 0
