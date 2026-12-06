#!/usr/bin/env python3
"""Documentation gate for current docs (CONTRIBUTING, "Writing docs and comments").

Fails on, in every current Markdown doc:

- issue or PR references of three or more digits, such as ``#123`` (history
  belongs in commit messages; shorter numbers are left alone because they are
  as often a step number as an issue);
- history wording: ``formerly``, ``added in`` or ``fixed in`` followed by a
  version or issue number, and ``as of`` followed by a year, a version or a
  month name. ``previously``, ``no longer`` and ``used to`` are not checked,
  since they mostly state a current fact ("previously queued", "a key that no
  longer resolves"), nor is ``as of`` before anything else ("as of market
  close");
- ISO dates in prose (``2026-01-31``); a date that stamps evidence carries
  ``<!-- date-ok -->`` on the same line, which also exempts ``as of <date>``;
- a file over ``MAX_LINES_WITHOUT_TOC`` lines with no ``## Contents`` heading.

Code fences, inline code and link targets are not checked. Files come from
``git ls-files`` (tracked and not ignored); outside a repository the tree is
walked. Historical directories (decisions, plans, research, spikes) and the
changelog are out of scope.

Usage: ``python scripts/check_docs.py [--root DIR]``; stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

MAX_LINES_WITHOUT_TOC = 400
DATE_OK = "<!-- date-ok -->"

# Historical or log-like locations, relative to the root, matched by prefix.
EXCLUDED_PREFIXES = (
    "docs/decisions/",
    "docs/plans/",
    "docs/research/",
    "docs/spikes/",
    "CHANGELOG",
)
# Directories never walked outside a git repository.
_PRUNED_DIRS = {".git", ".venv", ".claude", "build", "node_modules", "librae.egg-info"}

_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_NOT_ALNUM_BEFORE = r"(?<![A-Za-z0-9])"

# name, pattern, exempted by DATE_OK on the same line
RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("issue", re.compile(r"(?<![A-Za-z0-9/&#_-])#\d{3,}(?![0-9])"), False),
    (
        "history",
        re.compile(
            _NOT_ALNUM_BEFORE + r"(?:formerly(?![A-Za-z])|(?:added|fixed) in (?=v?\d|#))",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "history",
        re.compile(
            _NOT_ALNUM_BEFORE
            + r"[Aa]s of (?:(?:19|20)\d\d(?![0-9])|v\d|"
            + _MONTH
            + r"(?![A-Za-z]))"
        ),
        True,
    ),
    (
        "date",
        re.compile(r"(?<![0-9])(?:19|20)\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![0-9])"),
        True,
    ),
)

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_LINK_TARGET = re.compile(r"\]\([^)]*\)|<https?://[^>]*>|https?://\S+")
_HTML_COMMENT = re.compile(r"<!--.*?-->")
_TOC_HEADING = re.compile(r"^#{2,3}\s+(?:table of )?contents\s*$", re.IGNORECASE)


def _is_excluded(rel: str) -> bool:
    return rel.startswith(EXCLUDED_PREFIXES)


def current_docs(root: Path) -> list[Path]:
    rels: list[str] = []
    try:
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "*.md"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        rels = [rel for rel in listed.split("\0") if rel]
    except (OSError, subprocess.CalledProcessError):
        for directory, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS)
            rels += [
                (Path(directory) / name).relative_to(root).as_posix()
                for name in files
                if name.endswith(".md")
            ]
    return [root / rel for rel in sorted(rels) if not _is_excluded(rel) and (root / rel).is_file()]


def prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield (line number, line) outside code fences, with inline code and link targets blanked."""
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        if fence is None:
            opened = _FENCE_OPEN.match(line)
            if opened:
                fence = opened.group(1)
                continue
        else:
            closing = line.strip()
            if closing and set(closing) == {fence[0]} and len(closing) >= len(fence):
                fence = None
            continue
        yield number, _LINK_TARGET.sub(" ", _INLINE_CODE.sub(" ", line))


def check_text(rel: str, text: str) -> list[str]:
    problems = []
    has_toc = False
    for number, line in prose_lines(text):
        has_toc = has_toc or bool(_TOC_HEADING.match(line.strip()))
        marked = DATE_OK in line
        prose = _HTML_COMMENT.sub(" ", line)
        for rule, pattern, exempt_by_marker in RULES:
            match = pattern.search(prose)
            if match and not (exempt_by_marker and marked):
                problems.append(f"{rel}:{number}: {rule}: {match.group(0)!r}")
    line_count = len(text.splitlines())
    if line_count > MAX_LINES_WITHOUT_TOC and not has_toc:
        problems.append(
            f"{rel}: toc: {line_count} lines, over {MAX_LINES_WITHOUT_TOC}, has no '## Contents'"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    problems = []
    for path in current_docs(args.root):
        rel = path.relative_to(args.root).as_posix()
        problems += check_text(rel, path.read_text(encoding="utf-8"))
    for problem in problems:
        print(problem)
    if problems:
        print(
            f"\n{len(problems)} documentation problem(s); see scripts/check_docs.py",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
