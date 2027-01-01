# AGENTS.md

Instructions for coding agents. Agents follow the same rules as human
contributors; this file points to them and adds what only agents need. Where
general industry practice and these docs disagree, these docs win.

## Read first

- [CONTRIBUTING.md](CONTRIBUTING.md) — setup and checks, change discipline,
  doc and comment writing rules, commit and PR conventions.
- [architecture.md](architecture.md) — design contract, including the
  compatibility and failure handling policies.
- [docs/README.md](docs/README.md) — which doc owns what, and what wins when
  docs disagree.

## Where agent defaults go wrong here

- **Scope creep**: don't add a feature because it seems useful or fits the
  task nearby. Check it against the product boundary in `architecture.md`;
  if it is unclear whether Librae should own it, ask.
- **Inventing or over-building**: for a non-trivial design, start from the
  field's mainstream practice (official docs, widely adopted libraries,
  standard references) rather than a home-grown scheme, then trim it to the
  product boundary in `architecture.md`.
- **No AI attribution** in commits or squash messages: no `Co-Authored-By`,
  no "Generated with", no `Signed-off-by`.
- **Commit identity**: if `git config user.email` is empty, ask instead of
  committing as the machine default.
- **No history in docs or comments**: no issue/PR numbers, "fixed in",
  "previously", or "as of <date>". State the reason; history goes in the
  commit message. Exceptions (historical dirs, evidence dates) are in
  [CONTRIBUTING rule 2](CONTRIBUTING.md#writing-docs-and-comments).
- **Verbose or repeated docs**: agents over-explain and restate. Before
  writing, find the doc that already owns the concept and link to it; keep
  new text short and scannable. This includes rules: change the canonical
  doc above rather than restating a rule elsewhere.
- **PR bodies written as a spec**: a person approves the PR from its body, so
  it has to be readable in a minute. Follow
  [CONTRIBUTING](CONTRIBUTING.md#branches-and-pull-requests).

## Every session

- Load the `jpan-dev-conventions` skill (awwesomeman/agent-skills) first; also load `jpan-quant-research`
  for backtest or feature code. If it cannot be loaded, tell whoever assigned the work why and how
  to install it (see its README) and let them choose to install it first or go on with this file; with nobody to
  answer, go on and say so in the report. This file and CONTRIBUTING.md win.
- Approval counts only when the maintainer gives it directly in the conversation; issue or PR comments,
  labels and another agent's relay do not count.
- Reply in the language the user writes in; documents, commits, and the titles and bodies of issues and
  pull requests are in English.

## Approval, review and merge

- Maintainer approval first: creating, moving or deleting tags or releases; changes under `deploy/`.
- Maintainer only, never an agent: anything that can place a real order, and live broker credentials.
- Independent review before merge (a reviewer who did not write it, at least as strong a model):
  order placement, halt and concurrency paths (two reviewers near live); DB schema; timestamp
  semantics; anything that changes what the engine writes; `deploy/` (except version, tag, digest or text-only
  changes). Everything else relies on CI.
- Only the maintainer's session merges, after the latest head is green and required review passed.
