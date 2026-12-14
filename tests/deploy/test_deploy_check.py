"""The database-free image check that `trade.sh` and a deploy repo's CI share."""

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import check_script
import pytest

_module = check_script.load()
check = _module.check
main = _module.main

GOOD_DESCRIPTION = (
    "Trades one index future.\nEnters on a breakout, exits at the close.\nFixed size."
)


def _config(
    tmp_path: Path,
    *,
    account_id: str = "acct",
    currency: str = "USD",
    description: str | None = GOOD_DESCRIPTION,
) -> Path:
    lines = ["strategy:"]
    if description is not None:
        lines.append(f"  description: {json.dumps(description)}")
    lines += ["  account:", f"    account_id: {account_id}", f"    currency: {currency}"]
    path = tmp_path / "config.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _env(config: Path, *, mode: str = "sim", module: str = "json") -> dict[str, str]:
    return {
        "TRADE_RUN_MODULE": module,
        "TRADE_CONFIG_PATH": str(config),
        "TRADE_ACCOUNT_ID": "acct",
        "TRADE_CURRENCY": "USD",
        "TRADE_MODE": mode,
    }


@pytest.mark.parametrize("mode", ["backtest", "sim", "live"])
def test_a_consistent_deployment_has_no_problems(tmp_path: Path, mode: str) -> None:
    assert check(_env(_config(tmp_path), mode=mode)) == []


def test_a_missing_strategy_module_is_reported(tmp_path: Path) -> None:
    problems = check(_env(_config(tmp_path), module="strategies_absent.x.run"))

    assert problems == ["missing strategy module: strategies_absent.x.run"]


def test_an_unreadable_config_is_reported(tmp_path: Path) -> None:
    problems = check(_env(tmp_path / "absent.yaml"))

    assert len(problems) == 1
    assert "cannot read strategy config" in problems[0]


def test_a_config_that_is_not_yaml_or_not_a_mapping_is_reported(tmp_path: Path) -> None:
    broken = tmp_path / "config.yaml"
    broken.write_text("strategy: [unclosed\n", encoding="utf-8")
    assert "not valid YAML" in check(_env(broken))[0]

    broken.write_text("- a\n- b\n", encoding="utf-8")
    assert "must be a mapping" in check(_env(broken))[0]


def test_a_config_without_a_strategy_section_reports_account_and_description(
    tmp_path: Path,
) -> None:
    empty = tmp_path / "config.yaml"
    empty.write_text("", encoding="utf-8")

    problems = check(_env(empty))

    assert any("account_id mismatch" in problem for problem in problems)
    assert any("strategy.description" in problem for problem in problems)


def test_account_currency_and_description_problems_are_all_listed(tmp_path: Path) -> None:
    config = _config(tmp_path, account_id="other", currency="TWD", description="  ")

    problems = check(_env(config, module="strategies_absent.x.run"))

    assert len(problems) == 4
    assert "missing strategy module" in problems[0]
    assert "account_id mismatch: expected 'acct', found 'other'" in problems[1]
    assert "currency mismatch: expected 'USD', found 'TWD'" in problems[2]
    assert "strategy.description" in problems[3]


@pytest.mark.parametrize("mode", ["sim", "live"])
@pytest.mark.parametrize("description", [None, "", "   \n"])
def test_sim_and_live_need_a_description(
    tmp_path: Path, mode: str, description: str | None
) -> None:
    problems = check(_env(_config(tmp_path, description=description), mode=mode))

    assert len(problems) == 1
    assert "strategy.description must be a non-empty string" in problems[0]
    for topic in ("trades", "entry", "exit", "sizes"):
        assert topic in problems[0]


def test_a_description_that_is_not_text_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "strategy:\n  description: [a, b]\n  account:\n    account_id: acct\n    currency: USD\n",
        encoding="utf-8",
    )

    assert "strategy.description" in check(_env(config))[0]


def test_backtest_does_not_need_a_description(tmp_path: Path) -> None:
    assert check(_env(_config(tmp_path, description=None), mode="backtest")) == []


def test_live_credentials_are_checked_only_when_asked(tmp_path: Path) -> None:
    environ = _env(_config(tmp_path), mode="live")

    assert check(environ) == []
    assert check(environ, live_credentials=True) == [
        "live credentials must define BINANCE_API_KEY, SHIOAJI_API_KEY, or IBKR_HOST"
    ]
    assert check({**environ, "BINANCE_API_KEY": "k"}, live_credentials=True) == [
        "BINANCE_API_SECRET is required alongside BINANCE_API_KEY"
    ]
    assert check({**environ, "SHIOAJI_API_KEY": "k"}, live_credentials=True) == [
        "SHIOAJI_SECRET_KEY is required alongside SHIOAJI_API_KEY"
    ]
    assert "loopback" in check({**environ, "IBKR_HOST": "localhost"}, live_credentials=True)[0]
    assert check({**environ, "IBKR_HOST": "gateway"}, live_credentials=True) == []
    assert check(_env(_config(tmp_path), mode="sim"), live_credentials=True) == []


@pytest.mark.parametrize("mode", ["LIVE", "paper", "prod", " sim"])
def test_an_unknown_mode_is_refused_rather_than_skipping_the_mode_checks(
    tmp_path: Path, mode: str
) -> None:
    problems = check(_env(_config(tmp_path, description=None), mode=mode), live_credentials=True)

    assert problems == ["TRADE_MODE must be one of backtest, sim, live, got: " + repr(mode)]


def test_an_import_error_inside_the_strategy_package_is_not_called_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "brokenstrategy"
    package.mkdir()
    (package / "__init__.py").write_text("import not_a_real_dependency_xyz\n", encoding="utf-8")
    (package / "run.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    problems = check(_env(_config(tmp_path), module="brokenstrategy.run"))

    assert len(problems) == 1
    assert problems[0].startswith("cannot import strategy module brokenstrategy.run")
    assert "not_a_real_dependency_xyz" in problems[0]


def test_missing_inputs_are_named() -> None:
    assert check({"TRADE_MODE": "sim"}) == [
        "missing environment variable: TRADE_RUN_MODULE",
        "missing environment variable: TRADE_CONFIG_PATH",
        "missing environment variable: TRADE_ACCOUNT_ID",
        "missing environment variable: TRADE_CURRENCY",
    ]


def test_main_lists_every_problem_and_exits_non_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in _env(
        _config(tmp_path, currency="TWD", description=None), module="strategies_absent.x.run"
    ).items():
        monkeypatch.setenv(name, value)

    assert main([]) == 1

    err = capsys.readouterr().err
    assert "3 problem(s)" in err
    assert err.count("\n  - ") == 3


def test_main_exits_zero_for_a_consistent_deployment_and_checks_credentials_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in _env(_config(tmp_path), mode="live").items():
        monkeypatch.setenv(name, value)
    for name in ("BINANCE_API_KEY", "SHIOAJI_API_KEY", "IBKR_HOST"):
        monkeypatch.delenv(name, raising=False)

    assert main([]) == 0
    assert main(["--check-live-credentials"]) == 1


def test_the_script_runs_on_stdin_like_the_image_runs_it(tmp_path: Path) -> None:
    """trade.sh streams the check to `python -`, with the strategy under the cwd."""
    work = tmp_path / "work"
    (work / "stratpkg").mkdir(parents=True)
    (work / "stratpkg" / "__init__.py").write_text("", encoding="utf-8")
    (work / "stratpkg" / "run.py").write_text("", encoding="utf-8")
    config = _config(tmp_path, description=None)

    result = subprocess.run(
        [sys.executable, "-"],
        input=check_script.source(),
        env={**os.environ, **_env(config, module="stratpkg.run")},
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )

    # The package under the working directory resolves; only the description
    # is wrong.
    assert result.returncode == 1
    assert "missing strategy module" not in result.stderr
    assert "strategy.description" in result.stderr
    assert "1 problem(s)" in result.stderr


def test_the_check_imports_only_the_standard_library_and_pyyaml() -> None:
    imported = {
        node.module.split(".")[0]
        if isinstance(node, ast.ImportFrom) and node.module
        else alias.name.split(".")[0]
        for node in ast.walk(ast.parse(check_script.source()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }

    assert imported <= set(sys.stdlib_module_names) | {"yaml"}


# --- The Librae check: whether the image's installed Librae is one trade.sh can drive ---


def test_trade_sh_requires_the_schema_revision_and_protocol_of_the_librae_beside_it() -> None:
    from librae.db.schema import CURRENT_SCHEMA_REVISION
    from librae.orchestration.live import DEPLOY_PROTOCOL

    assert check_script.required("REQUIRED_SCHEMA_REVISION") == CURRENT_SCHEMA_REVISION
    # Each subcommand requires only the protocol it uses; the newest equals the
    # Librae beside this script.
    required = (
        check_script.required("REQUIRED_DEPLOY_PROTOCOL"),
        check_script.required("REQUIRED_BACKTEST_PROTOCOL"),
    )
    assert max(required) == DEPLOY_PROTOCOL


def test_a_protocol_0_image_passes_the_sim_and_live_check_and_not_the_backtest_one(
    tmp_path: Path,
) -> None:
    """Deployments already running protocol-0 images keep starting."""
    path = _fake_librae(
        tmp_path / "site", schema=check_script.required("REQUIRED_SCHEMA_REVISION"), protocol=None
    )

    start = _run_librae_check(
        tmp_path, path, protocol=check_script.required("REQUIRED_DEPLOY_PROTOCOL")
    )
    backtest = _run_librae_check(
        tmp_path, path, protocol=check_script.required("REQUIRED_BACKTEST_PROTOCOL")
    )

    assert start.returncode == 0, start.stderr
    assert backtest.returncode == 1
    assert "deploy protocol 0;" in backtest.stderr


def _run_librae_check(
    tmp_path: Path,
    path: Path | None = None,
    *,
    schema: int | None = None,
    protocol: int | None = None,
    no_site: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the Librae check under this interpreter on this checkout, ``path`` shadowing it.

    It runs from ``tmp_path``: ``python -c`` puts the working directory first
    on ``sys.path``, ahead of ``PYTHONPATH``. ``no_site`` leaves out
    site-packages and this checkout, so only ``path`` can provide Librae.
    """
    paths = [] if path is None else [str(path)]
    if not no_site:
        paths.append(str(check_script.TRADE_SH.parents[1]))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    return subprocess.run(
        [
            sys.executable,
            *(["-S"] if no_site else []),
            "-c",
            check_script.librae_check_source(),
            str(check_script.required("REQUIRED_SCHEMA_REVISION") if schema is None else schema),
            str(
                check_script.required("REQUIRED_DEPLOY_PROTOCOL") if protocol is None else protocol
            ),
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_librae(
    tmp_path: Path, *, schema: int | None, protocol: int | None, commit: str | None = None
) -> Path:
    """A Librae installed from Git at ``commit``, with those constants (None: absent)."""
    package = tmp_path / "librae"
    for module, line in (
        ("db/schema.py", None if schema is None else f"CURRENT_SCHEMA_REVISION = {schema}"),
        ("orchestration/live.py", None if protocol is None else f"DEPLOY_PROTOCOL = {protocol}"),
    ):
        (package / module).parent.mkdir(parents=True, exist_ok=True)
        (package / module).write_text(f"{line or ''}\n", encoding="utf-8")
    for init in (package, package / "db", package / "orchestration"):
        (init / "__init__.py").write_text("", encoding="utf-8")
    dist_info = tmp_path / "librae-1.2.3.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: librae\nVersion: 1.2.3\n", encoding="utf-8"
    )
    if commit is not None:
        direct_url = {
            "url": "https://example.invalid/librae.git",
            "vcs_info": {"vcs": "git", "commit_id": commit},
        }
        (dist_info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("required_protocol", [0, 1])
def test_a_librae_without_deploy_protocol_speaks_protocol_0(
    tmp_path: Path, required_protocol: int
) -> None:
    path = _fake_librae(
        tmp_path / "site", schema=check_script.required("REQUIRED_SCHEMA_REVISION"), protocol=None
    )

    result = _run_librae_check(tmp_path, path, protocol=required_protocol)

    assert result.returncode == (0 if required_protocol == 0 else 1)
    assert ("deploy protocol 0;" in result.stderr) is (required_protocol == 1)


def test_an_image_without_librae_fails(tmp_path: Path) -> None:
    result = _run_librae_check(tmp_path, tmp_path, no_site=True)

    assert result.returncode == 1
    assert result.stderr == (
        "Librae is not installed in the image; rebuild it with Librae installed.\n"
    )


def test_a_librae_whose_runner_module_cannot_import_fails_rather_than_counting_as_protocol_0(
    tmp_path: Path,
) -> None:
    path = _fake_librae(
        tmp_path / "site", schema=check_script.required("REQUIRED_SCHEMA_REVISION"), protocol=0
    )
    (path / "librae/orchestration/live.py").write_text(
        "import librae_absent_dependency\n", encoding="utf-8"
    )

    result = _run_librae_check(tmp_path, path, protocol=0)

    assert result.returncode == 1
    assert "Cannot import librae.orchestration.live: No module named" in result.stderr
    assert "and deploy protocol none;" in result.stderr


def test_the_librae_beside_trade_sh_passes_and_is_named(tmp_path: Path) -> None:
    result = _run_librae_check(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Installed librae ")


def test_a_compatible_librae_installed_from_git_is_named_with_its_commit(tmp_path: Path) -> None:
    required_protocol = check_script.required("REQUIRED_DEPLOY_PROTOCOL")
    path = _fake_librae(
        tmp_path / "site",
        schema=check_script.required("REQUIRED_SCHEMA_REVISION"),
        protocol=required_protocol + 1,
        commit="a" * 40,
    )

    result = _run_librae_check(tmp_path, path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"Installed librae 1.2.3, commit {'a' * 40}\n"


@pytest.mark.parametrize(
    ("schema_offset", "protocol_offset", "found"),
    [
        (-1, 0, "schema revision {schema} and deploy protocol {protocol}"),
        (1, 0, "schema revision {schema} and deploy protocol {protocol}"),
        (0, -1, "schema revision {schema} and deploy protocol {protocol}"),
        (None, 0, "schema revision none and deploy protocol {protocol}"),
    ],
)
def test_an_incompatible_librae_fails_with_one_line_saying_what_to_rebuild_with(
    tmp_path: Path, schema_offset: int | None, protocol_offset: int | None, found: str
) -> None:
    required_schema = check_script.required("REQUIRED_SCHEMA_REVISION")
    required_protocol = check_script.required("REQUIRED_DEPLOY_PROTOCOL")
    schema = None if schema_offset is None else required_schema + schema_offset
    protocol = None if protocol_offset is None else required_protocol + protocol_offset

    path = _fake_librae(tmp_path / "site", schema=schema, protocol=protocol)

    result = _run_librae_check(tmp_path, path)

    assert result.returncode == 1
    assert result.stdout == "Installed librae 1.2.3\n"
    assert result.stderr == (
        f"Incompatible image: its librae has {found.format(schema=schema, protocol=protocol)}; "
        f"this trade.sh requires schema revision {required_schema} and deploy protocol >= "
        f"{required_protocol}. Rebuild the image with a librae commit that has schema revision "
        f"{required_schema} and deploy protocol >= {required_protocol}.\n"
    )


# --- A backtest binds no account ---


def test_a_backtest_needs_no_account_currency_or_description(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("strategy:\n  symbol: MU\n", encoding="utf-8")
    environ = {
        "TRADE_RUN_MODULE": "json",
        "TRADE_CONFIG_PATH": str(config),
        "TRADE_MODE": "backtest",
    }

    assert check(environ) == []
    assert check({**environ, "TRADE_ACCOUNT_ID": "", "TRADE_CURRENCY": ""}) == []


def test_a_backtest_ignores_an_account_the_config_names(tmp_path: Path) -> None:
    environ = _env(_config(tmp_path, account_id="other", currency="TWD"), mode="backtest")

    assert check(environ) == []


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_sim_and_live_still_need_the_account(tmp_path: Path, mode: str) -> None:
    environ = _env(_config(tmp_path), mode=mode)
    del environ["TRADE_ACCOUNT_ID"]

    assert check(environ) == ["missing environment variable: TRADE_ACCOUNT_ID"]


def test_a_backtest_still_needs_its_strategy_module(tmp_path: Path) -> None:
    environ = _env(_config(tmp_path), mode="backtest", module="strategies_absent.x.run")

    assert check(environ) == ["missing strategy module: strategies_absent.x.run"]


# --- The check after `trade.sh backtest`: the run saved what the platform reads ---


@pytest.fixture()
def backtest_strategy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An importable ``strategies.window_probe.run`` with a two-symbol config."""
    package = tmp_path / "image" / "strategies" / "window_probe"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "run.py").write_text("", encoding="utf-8")
    (package / "config.yaml").write_text(
        "strategy:\n  symbols: [TXFR1, MXFR1]\n  timeframe: 1d\n  params:\n    lookback: 5\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "image"))
    for name in [name for name in sys.modules if name.split(".")[0] == "strategies"]:
        monkeypatch.delitem(sys.modules, name)
    return package


_RUNNER_ARGS = [
    "--mode",
    "backtest",
    "--start",
    "2024-01-01",
    "--end",
    "2024-06-30",
    "--backtest-revision",
    "sha256:" + "0" * 64,
]


def _expected_key(package: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> str:
    from librae.backtest.cache import build_backtest_cache_key
    from librae.orchestration.cli import build_run

    monkeypatch.setattr(sys, "argv", ["run", *args])
    config, options = build_run("window_probe", str(package / "run.py"))
    return build_backtest_cache_key(config.config_hash, options.backtest_revision)


def _run(run_id: str = "run-1", **fields: str) -> dict[str, object]:
    """A saved run as ``find_run`` returns it, inside the requested window."""
    return {
        "run_id": run_id,
        "run_at": "2026-12-11T10:00:00+00:00",
        "started_at": "2024-01-02T00:00:00+00:00",
        "ended_at": "2024-06-28T00:00:00+00:00",
        **fields,
    }


_BARS = {"TXFR1": 120, "MXFR1": 121}


def _verify(**kwargs: object) -> tuple[list[str], str]:
    arguments = {
        "previous": "-",
        "find_run": lambda key: _run(),
        "count_bars": lambda run_id: _BARS,
        **kwargs,
    }
    return check_script.load_backtest_verify().verify("window_probe", _RUNNER_ARGS, **arguments)


def test_a_run_saved_under_the_rebuilt_key_with_bars_passes(
    backtest_strategy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _expected_key(backtest_strategy, monkeypatch, _RUNNER_ARGS)
    asked: list[object] = []

    def find_run(cache_key: str) -> dict[str, object] | None:
        asked.append(cache_key)
        return _run() if cache_key == key else None

    def count_bars(run_id: str) -> dict[str, int]:
        asked.append(run_id)
        return _BARS

    problems, summary = _verify(find_run=find_run, count_bars=count_bars)

    assert problems == []
    assert asked == [key, "run-1"]
    assert summary == f"run_id=run-1 backtest_cache_key={key} run_bars: TXFR1=120, MXFR1=121"


@pytest.mark.parametrize(
    "saved_args",
    [
        # The runner ignored --start/--end and used its configured window.
        [
            arg
            for arg in _RUNNER_ARGS
            if arg not in ("--start", "2024-01-01", "--end", "2024-06-30")
        ],
        # The runner ignored --backtest-revision.
        _RUNNER_ARGS[:-2],
    ],
)
def test_a_run_saved_under_another_key_fails(
    backtest_strategy: Path, monkeypatch: pytest.MonkeyPatch, saved_args: list[str]
) -> None:
    saved_key = _expected_key(backtest_strategy, monkeypatch, saved_args)

    problems, _ = _verify(find_run=lambda key: _run() if key == saved_key else None)

    assert len(problems) == 1
    assert "backtest_runs has no row with backtest_cache_key" in problems[0]
    assert "build_run('window_probe', __file__)" in problems[0]


@pytest.mark.parametrize(
    "ended_at",
    [None, "2023-12-29T00:00:00+00:00", "2024-07-01T00:00:00+00:00", "2026-12-10T00:00:00+00:00"],
)
def test_a_run_that_ends_outside_the_window_fails(
    backtest_strategy: Path, ended_at: str | None
) -> None:
    """A runner that saves under the right key but reads its own window."""
    problems, _ = _verify(find_run=lambda key: _run(ended_at=ended_at))

    assert len(problems) == 1
    assert "outside the requested window 2024-01-01 to 2024-06-30" in problems[0]


def test_the_last_day_of_the_window_counts(backtest_strategy: Path) -> None:
    problems, _ = _verify(find_run=lambda key: _run(ended_at="2024-06-30T13:30:00+00:00"))

    assert problems == []


def test_a_forced_run_that_left_the_earlier_run_in_place_fails(backtest_strategy: Path) -> None:
    """The runner exited 0 without replacing: a cache hit or an ignored --force."""
    previous = "run-1|2026-12-11T10:00:00+00:00"

    problems, _ = _verify(previous=previous)

    assert len(problems) == 1
    assert "--force was given, but run run-1 saved before this backtest" in problems[0]


@pytest.mark.parametrize("saved", [_run(run_id="run-2"), _run(run_at="2026-12-11T10:05:00+00:00")])
def test_a_forced_run_that_replaced_the_earlier_run_passes(
    backtest_strategy: Path, saved: dict[str, object]
) -> None:
    problems, _ = _verify(previous="run-1|2026-12-11T10:00:00+00:00", find_run=lambda key: saved)

    assert problems == []


def test_a_run_without_bars_for_a_symbol_fails(backtest_strategy: Path) -> None:
    problems, _ = _verify(count_bars=lambda run_id: {"TXFR1": 120})

    assert problems == [
        "run run-1 has no run_bars for ['MXFR1']; save it with "
        "save_strategy_results(..., store_bars=True), and rerun with --force when an "
        "earlier run under this key was saved without bars."
    ]


def test_a_missing_strategy_module_fails_the_verification(backtest_strategy: Path) -> None:
    problems, _ = check_script.load_backtest_verify().verify(
        "absent_probe",
        _RUNNER_ARGS,
        previous="-",
        find_run=lambda key: pytest.fail("no lookup without a module"),
        count_bars=lambda run_id: {},
    )

    assert problems == ["missing strategy module: strategies.absent_probe.run"]


def test_the_verification_restores_argv(backtest_strategy: Path) -> None:
    argv = list(sys.argv)

    _verify(find_run=lambda key: None)

    assert sys.argv == argv


@pytest.mark.parametrize("force", [False, True], ids=["new", "force"])
def test_the_run_strategy_example_saves_what_the_check_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    """examples/simple_sma, deployed as ``strategies.simple_sma``, passes ``verify``.

    The run's save is captured instead of written; ``find_run`` and
    ``count_bars`` answer from what it was given, as the database would.
    """
    import runpy
    import shutil
    from unittest.mock import patch

    from librae.backtest.cache import build_backtest_cache_key

    image = tmp_path / "image"
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "examples" / "simple_sma",
        image / "strategies" / "simple_sma",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (image / "strategies" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(image))
    for name in [name for name in sys.modules if name.split(".")[0] == "strategies"]:
        monkeypatch.delitem(sys.modules, name)
    runner_args = [
        "--mode",
        "backtest",
        "--start",
        "2024-02-01",
        "--end",
        "2024-02-07",
        "--backtest-revision",
        "sha256:" + "1" * 64,
        *(["--force"] if force else []),
    ]
    monkeypatch.setattr(sys, "argv", ["run", *runner_args])

    with (
        patch("librae.orchestration.cli.check_existing_run", return_value=None),
        patch("librae.db.timescale_writer.save_strategy_results") as save,
    ):
        runpy.run_module("strategies.simple_sma.run", run_name="__main__")

    output, stored, config = save.call_args.args
    saved = save.call_args.kwargs
    assert saved["replace_existing"] is force
    assert saved["store_bars"] is True
    saved_key = build_backtest_cache_key(config.config_hash, saved["backtest_revision"])
    run = {
        "run_id": output.run_metadata.run_id,
        "run_at": "2026-12-11T10:05:00+00:00",
        "started_at": output.run_metadata.started_at,
        "ended_at": output.run_metadata.ended_at,
    }
    bars = stored.groupby(level="symbol").size().to_dict()

    problems, summary = check_script.load_backtest_verify().verify(
        "simple_sma",
        runner_args,
        previous="run-0|2026-12-11T10:00:00+00:00" if force else "-",
        find_run=lambda key: run if key == saved_key else None,
        count_bars=lambda run_id: bars if run_id == run["run_id"] else {},
    )

    assert problems == []
    assert summary.startswith(f"run_id={run['run_id']} ")
