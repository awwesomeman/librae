"""The database-free image check that `trade.sh` and a deploy repo's CI share."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from librae.deploy_check import check, main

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


def test_the_script_runs_standalone_like_the_image_runs_it(tmp_path: Path) -> None:
    """trade.sh mounts the file into an image and runs it, not as librae.deploy_check."""
    script = Path(sys.modules["librae.deploy_check"].__file__ or "")
    mounted = tmp_path / "mounted" / "deploy_check.py"
    mounted.parent.mkdir()
    mounted.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    work = tmp_path / "work"
    (work / "stratpkg").mkdir(parents=True)
    (work / "stratpkg" / "__init__.py").write_text("", encoding="utf-8")
    (work / "stratpkg" / "run.py").write_text("", encoding="utf-8")
    config = _config(tmp_path, description=None)

    result = subprocess.run(
        [sys.executable, str(mounted)],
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
    import ast

    source = Path(sys.modules["librae.deploy_check"].__file__ or "").read_text(encoding="utf-8")
    imported = {
        node.module.split(".")[0]
        if isinstance(node, ast.ImportFrom) and node.module
        else alias.name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }

    assert imported <= set(sys.stdlib_module_names) | {"yaml"}
