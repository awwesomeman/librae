"""Pre-start check of a strategy image's configuration, with no database.

Runs inside the image that will trade and reads its inputs from the
environment:

- ``TRADE_RUN_MODULE``: the strategy's runner module, e.g. ``strategies.x.run``
- ``TRADE_CONFIG_PATH``: the strategy config file the runner will read
- ``TRADE_ACCOUNT_ID``, ``TRADE_CURRENCY``: the account the deployment binds to
- ``TRADE_MODE``: ``backtest``, ``sim`` or ``live``

It lists every problem it finds and exits non-zero, so one run reports all of
them. ``deploy/trade.sh`` calls it before starting a container; a deploy
repository calls it through ``trade.sh check-image`` on a pull request, so a
configuration error fails there instead of at deployment time.

``deploy/trade.sh`` mounts this file into the container and runs it as a
script, so the check does not depend on which Librae version the image
carries, and images built before it existed are checked the same way. It
therefore runs on the image's interpreter and imports only the standard
library and PyYAML, never other ``librae`` modules; keep it that way. The
working directory is put on ``sys.path`` as ``python -m`` would, so the
strategy package under it resolves. The same file is importable as
``librae.deploy_check``.

``--check-live-credentials`` also validates the broker credentials in the
environment for a live run; it is meant for the start path, where Docker has
loaded the account's credential files, and is a no-op for other modes.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml

DESCRIPTION_HINT = (
    "strategy.description must be a non-empty string in sim and live mode: "
    "write 1-3 plain lines saying what the strategy trades, its entry rule, "
    "its exit rule and how it sizes positions"
)

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


MODES = ("backtest", "sim", "live")


def _module_problem(module: str) -> str | None:
    try:
        found = importlib.util.find_spec(module) is not None
    except ValueError:
        found = False
    except ModuleNotFoundError as exc:
        # A parent package of the module is absent, or the package imports
        # something that is: only the first is a missing strategy module.
        found = False
        if exc.name is not None and not (module + ".").startswith(exc.name + "."):
            return f"cannot import strategy module {module}: {exc}"
    except ImportError as exc:
        return f"cannot import strategy module {module}: {exc}"
    return None if found else f"missing strategy module: {module}"


def _load_config(config_path: Path) -> tuple[dict[str, object], str | None]:
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        return {}, f"cannot read strategy config {config_path}: {exc.strerror or exc}"
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return {}, f"strategy config {config_path} is not valid YAML: {exc}"
    if loaded is None:
        return {}, None
    if not isinstance(loaded, dict):
        return {}, f"strategy config {config_path} must be a mapping at the top level"
    return loaded, None


def config_problems(config_path: Path, *, account_id: str, currency: str, mode: str) -> list[str]:
    """Problems in the strategy config for this account, currency and mode."""
    config, problem = _load_config(config_path)
    if problem is not None:
        return [problem]

    strategy = config.get("strategy")
    strategy = strategy if isinstance(strategy, dict) else {}
    account = strategy.get("account")
    account = account if isinstance(account, dict) else {}

    problems: list[str] = []
    if account.get("account_id") != account_id:
        problems.append(
            f"strategy account_id mismatch: expected {account_id!r}, "
            f"found {account.get('account_id')!r} in {config_path}"
        )
    if account.get("currency") != currency:
        problems.append(
            f"strategy currency mismatch: expected {currency!r}, "
            f"found {account.get('currency')!r} in {config_path}"
        )
    if mode in ("sim", "live"):
        description = strategy.get("description")
        if not isinstance(description, str) or not description.strip():
            problems.append(f"{DESCRIPTION_HINT} ({config_path})")
    return problems


def live_credential_problems(environ: Mapping[str, str]) -> list[str]:
    """Problems in the broker credentials a live run reads from the environment."""
    if not any(environ.get(name) for name in ("BINANCE_API_KEY", "SHIOAJI_API_KEY", "IBKR_HOST")):
        return ["live credentials must define BINANCE_API_KEY, SHIOAJI_API_KEY, or IBKR_HOST"]
    problems: list[str] = []
    if environ.get("BINANCE_API_KEY") and not environ.get("BINANCE_API_SECRET"):
        problems.append("BINANCE_API_SECRET is required alongside BINANCE_API_KEY")
    if environ.get("SHIOAJI_API_KEY") and not environ.get("SHIOAJI_SECRET_KEY"):
        problems.append("SHIOAJI_SECRET_KEY is required alongside SHIOAJI_API_KEY")
    if environ.get("IBKR_HOST") in _LOOPBACK_HOSTS:
        problems.append(
            "IBKR_HOST cannot use container loopback; use host.docker.internal or a service name"
        )
    return problems


def check(environ: Mapping[str, str], *, live_credentials: bool = False) -> list[str]:
    """Every problem for the deployment the environment describes."""
    names = (
        "TRADE_RUN_MODULE",
        "TRADE_CONFIG_PATH",
        "TRADE_ACCOUNT_ID",
        "TRADE_CURRENCY",
        "TRADE_MODE",
    )
    absent = [name for name in names if not environ.get(name)]
    if absent:
        return [f"missing environment variable: {name}" for name in absent]

    mode = environ["TRADE_MODE"]
    problems: list[str] = []
    if mode not in MODES:
        problems.append(f"TRADE_MODE must be one of {', '.join(MODES)}, got: {mode!r}")
    module_problem = _module_problem(environ["TRADE_RUN_MODULE"])
    if module_problem is not None:
        problems.append(module_problem)
    problems += config_problems(
        Path(environ["TRADE_CONFIG_PATH"]),
        account_id=environ["TRADE_ACCOUNT_ID"],
        currency=environ["TRADE_CURRENCY"],
        mode=mode,
    )
    if live_credentials and mode == "live":
        problems += live_credential_problems(environ)
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deploy_check.py",
        description=__doc__.split("\n\n", 1)[0],
    )
    parser.add_argument(
        "--check-live-credentials",
        action="store_true",
        help="also validate the live broker credentials in the environment",
    )
    args = parser.parse_args(argv)

    problems = check(os.environ, live_credentials=args.check_live_credentials)
    if not problems:
        return 0
    print(f"deploy check failed with {len(problems)} problem(s):", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    # A script run puts its own directory first on sys.path, not the working
    # directory the strategy package lives under.
    sys.path.insert(0, os.getcwd())
    raise SystemExit(main())
