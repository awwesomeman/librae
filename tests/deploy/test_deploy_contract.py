"""Deployment contract checks that do not require a Docker daemon."""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from typing import get_args, get_type_hints

import check_script
import pytest
import yaml
from librae.config.env import DECLARED, ENV_VARS, SECRET_NAMES, Where

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def _find_bash() -> str:
    candidates: list[Path] = []
    bash = shutil.which("bash")
    if bash is not None:
        candidates.append(Path(bash))
    if os.name == "nt":
        git = shutil.which("git")
        if git is not None:
            candidates.append(Path(git).resolve().parent.parent / "bin/bash.exe")
        candidates.append(
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git/bin/bash.exe"
        )

    for candidate in dict.fromkeys(candidates):
        if not candidate.is_file():
            continue
        try:
            probe = subprocess.run(
                [candidate, "-c", "exit 0"],
                capture_output=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return str(candidate)

    pytest.skip("a working bash is required for deployment script behavior tests")


def test_compose_database_init_mount_exists() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    mounts = compose["services"]["timescaledb"]["volumes"]
    init_mount = next(mount for mount in mounts if "docker-entrypoint-initdb.d" in mount)
    source = init_mount.split(":", maxsplit=1)[0]

    assert (DEPLOY / source).resolve() == (ROOT / "librae" / "db" / "timescale_init.sql").resolve()
    assert (DEPLOY / source).is_file()


def test_trade_image_installs_every_supported_runtime_extra() -> None:
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (DEPLOY / "Dockerfile.dockerignore").read_text(encoding="utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_project = next(package for package in lock["package"] if package["name"] == "librae")
    runtime_extras = (
        "calendars",
        "cli",
        "db",
        "crypto-live",
        "telegram",
        "tw-live",
        "us-live",
    )

    assert dockerfile.count("--locked --no-dev --no-editable --no-cache") == 2
    assert "--no-python-downloads" in dockerfile
    assert "--mount=type=secret,id=uv_config" in dockerfile
    assert "UV_CONFIG_FILE=/run/secrets/uv_config" in dockerfile
    assert "pip install" not in dockerfile
    for extra in runtime_extras:
        assert f"--extra {extra}" in dockerfile
        assert extra in project["project"]["optional-dependencies"]
        assert extra in locked_project["optional-dependencies"]

    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    python_bases = [line.split()[1] for line in from_lines if "python:3.12-slim@" in line]
    assert len(python_bases) == 1
    assert python_bases[0].startswith("python:3.12-slim@sha256:")
    assert len(python_bases[0].partition("@sha256:")[2]) == 64
    assert any(
        line.startswith("FROM ghcr.io/astral-sh/uv:") and "@sha256:" in line for line in from_lines
    )

    assert "COPY --from=strategy_source . strategies/" in dockerfile
    assert "COPY uv.lock uv.lock" in dockerfile
    assert "COPY orchestration_helpers.py" not in dockerfile
    assert "**/.git" in dockerignore
    assert "**/.env.*" in dockerignore
    assert "**/.secrets" in dockerignore
    assert "\ntests\n" in dockerignore
    assert "\ndocs\n" in dockerignore


def test_trade_image_layers_dependencies_before_engine_and_strategy() -> None:
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")

    # Locked third-party dependencies depend only on pyproject.toml and uv.lock;
    # the engine and the strategy follow, so a change to either does not
    # re-upload the dependency layer. uv is mounted, not copied into the image.
    dependencies = dockerfile.index("--no-install-project")
    dependencies_run = dockerfile.rindex("\nRUN ", 0, dependencies)
    engine = dockerfile.index("SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LIBRAE=")
    strategy = dockerfile.index("COPY --from=strategy_source")
    assert dependencies < engine < strategy

    # Index settings must reach the dependency install; per-revision values
    # must not, or every revision would rebuild it.
    before = dockerfile[: dependencies_run + 1]
    for index_arg in ("UV_DEFAULT_INDEX", "UV_INDEX", "UV_FIND_LINKS"):
        assert f"\nARG {index_arg}\n" in before
    assert "ARG LIBRAE_VERSION" not in before
    assert "ARG LIBRAE_REVISION" not in before
    assert dockerfile.index("ARG LIBRAE_VERSION") > dependencies

    # Only the two project files reach the dependency layer.
    dependency_step = dockerfile[dependencies_run:dependencies]
    assert "COPY . " not in before
    assert "type=bind,target=/src" not in dependency_step
    assert "source=pyproject.toml" in dependency_step
    assert "source=uv.lock" in dependency_step

    assert dockerfile.count("--mount=from=uv,source=/uv,target=/bin/uv") == 2
    assert dockerfile.count("--mount=type=secret,id=uv_config") == 2
    assert dockerfile.count("--python /usr/local/bin/python --no-python-downloads") == 2
    for extra in ("calendars", "cli", "db", "crypto-live", "telegram", "tw-live", "us-live"):
        assert dockerfile.count(f"--extra {extra}") == 2
    assert "COPY --from=uv" not in dockerfile
    assert "ENV UV_" not in dockerfile


def test_us_live_extra_installs_calendar_support() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_project = next(package for package in lock["package"] if package["name"] == "librae")

    assert any(
        requirement.startswith("exchange-calendars")
        for requirement in project["project"]["optional-dependencies"]["us-live"]
    )
    assert {
        dependency["name"] for dependency in locked_project["optional-dependencies"]["us-live"]
    } >= {
        "exchange-calendars",
        "ib-async",
    }

    assert any(
        requirement.startswith("exchange-calendars")
        for requirement in project["project"]["optional-dependencies"]["db"]
    )
    assert {dependency["name"] for dependency in locked_project["optional-dependencies"]["db"]} >= {
        "exchange-calendars",
        "psycopg2-binary",
    }


def test_trade_image_build_receives_explicit_source_identity() -> None:
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    build_script = (DEPLOY / "build_push.sh").read_text(encoding="utf-8")

    assert "ARG LIBRAE_VERSION" in dockerfile
    assert "ARG LIBRAE_REVISION" in dockerfile
    assert "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LIBRAE=" in dockerfile
    assert 'org.opencontainers.image.version="${LIBRAE_VERSION}"' in dockerfile
    assert 'org.opencontainers.image.revision="${LIBRAE_REVISION}"' in dockerfile
    assert 'PLATFORMS="${TRADE_PLATFORMS:-linux/amd64,linux/arm64}"' in build_script
    assert 'docker buildx build --platform "${PLATFORMS}"' in build_script

    assert '--build-arg LIBRAE_VERSION="' in build_script
    assert '--build-arg LIBRAE_REVISION="' in build_script
    assert "--build-arg UV_DEFAULT_INDEX" in build_script
    assert "--build-arg UV_INDEX" in build_script
    assert "--build-arg UV_FIND_LINKS" in build_script
    assert '--secret "id=uv_config,src=${' in build_script
    assert "UV_CONFIG_FILE not found:" in build_script
    assert "git -C " in build_script
    assert "rev-parse --verify HEAD" in build_script


def test_trade_image_workflow_builds_and_runs_the_real_image() -> None:
    workflow = (ROOT / ".github/workflows/trade-image.yml").read_text(encoding="utf-8")
    workflow_config = yaml.load(workflow, Loader=yaml.BaseLoader)

    assert workflow_config["on"]["push"]["branches"] == ["main"]
    assert "branches" not in workflow_config["on"]["pull_request"]
    assert workflow.count('- "deploy/**"') == 2
    # `bash -n a b` checks only `a`, so every script is checked on its own.
    assert "for script in deploy/*.sh; do" in workflow
    assert 'bash -n "${script}"' in workflow
    assert "docker compose --file deploy/docker-compose.yml config --quiet" in workflow
    assert "./deploy/db_backup.sh" in workflow
    assert "./deploy/db_restore.sh" in workflow
    assert "if: github.event_name == 'push'" in workflow
    assert "docker/setup-qemu-action@v4" in workflow
    assert "docker/setup-buildx-action@v4" in workflow
    assert (
        "TRADE_PLATFORMS: ${{ github.event_name == 'pull_request' && "
        "'linux/amd64' || 'linux/amd64,linux/arm64' }}" in workflow
    )
    assert "registry:2.8.3" in workflow
    assert "docker:28.3.3-dind" in workflow
    assert "bash openssh rsync docker-cli-compose socat" in workflow
    assert "-o DisableForwarding=no" in workflow
    assert "-o AllowTcpForwarding=local" in workflow
    assert "./deploy/build_push.sh" in workflow
    assert "./deploy/cloud_deploy.sh deployment-target" in workflow
    assert "TRADE_IMAGE: localhost:5000/librae-trade" in workflow
    assert "UV_CONFIG_FILE: ${{ runner.temp }}/uv.toml" in workflow
    assert 'docker pull "${TRADE_IMAGE_REF}"' in workflow
    assert "docker image inspect" in workflow
    assert "docker run --rm" in workflow
    assert "EXPECTED_VERSION" in workflow
    assert 'Path("/app/uv.lock")' in workflow
    for distribution_name in ("numpy", "pandas", "ccxt", "shioaji", "ib-async"):
        assert f'"{distribution_name}"' in workflow
    assert "strategy-fixture/smoke/run.py" in workflow
    assert "TRADE_STRATEGY_PATH: ../strategy-fixture" in workflow
    assert "./deploy/trade.sh check-image ci USD smoke sim" in workflow
    assert "./deploy/trade.sh check-image ci-fail USD failing sim" in workflow
    assert workflow.count("  description: Acceptance fixture") == 2
    assert "./deploy/trade.sh start smoke-ci ci USD smoke sim 60" in workflow
    assert "./deploy/trade.sh start smoke-registry ci USD smoke sim 1" in workflow
    assert "./deploy/trade.sh restart smoke-ci" in workflow
    assert "touch /tmp/librae-crash-requested" in workflow
    assert "halt signalled a restarted runner before it was ready" in workflow
    assert "halted runner was not restarted after a crash" in workflow
    assert "halt reported a signal to a runner that restarted before it" in workflow
    assert "./deploy/trade.sh inspect failing-ci" in workflow
    assert "librae-account-lease-owner" in workflow
    assert 'io.librae.account_id" }}' in workflow
    assert "TRADE_TIMESCALE_DSN" in workflow
    assert "--network quant_network" in workflow
    assert "host.docker.internal:host-gateway" in workflow
    assert "test ! -e quant-deploy/.credentials" in workflow
    assert "test ! -e quant-deploy/strategies" in workflow
    assert "must-not-transfer" in workflow
    assert "Verify re-deploy preserves operator-owned files" in workflow
    assert "Remove disposable deployment infrastructure" in workflow
    assert "docker rm --force deployment-target deployment-registry" in workflow
    assert "docker network rm deployment-acceptance" in workflow


def test_registry_trade_deploy_uses_one_immutable_image_reference() -> None:
    public_env = (ROOT / ".env.example").read_text(encoding="utf-8")
    build_script = (DEPLOY / "build_push.sh").read_text(encoding="utf-8")
    trade_script = (DEPLOY / "trade.sh").read_text(encoding="utf-8")

    assert "TRADE_IMAGE_REF=ghcr.io/<github-user>/quant-trade@sha256:" in public_env
    assert '--metadata-file "${METADATA_FILE}"' in build_script
    assert '"containerimage.digest"' in build_script
    assert 'echo "TRADE_IMAGE_REF=${IMAGE}@${DIGEST}"' in build_script
    assert "${IMAGE}:latest" not in build_script
    assert 'SOURCE_TAG="librae-${LIBRAE_REVISION:0:12}"' in build_script
    assert 'git -C "${STRATEGIES_DIR}"' not in build_script

    assert "@sha256:[0-9a-f]{64}" in trade_script
    assert 'docker pull -q "${image}"' in trade_script
    assert "${image}:latest" not in trade_script
    assert "TRADE_IMAGE is a publish repository, not a deployable reference." in trade_script
    assert "quant-trade:local" not in trade_script
    # The image is judged by the Librae installed in it, never by a label.
    assert "org.opencontainers.image.revision" not in trade_script

    database_preflight = trade_script.index('echo "Checking TimescaleDB schema revision')
    container_replacement = trade_script.index('docker rm "${container}"')
    assert trade_script.index('image="${requested_image}"') < database_preflight
    assert database_preflight < container_replacement
    assert trade_script[database_preflight:].count('"${image}"') >= 2


def _run_trade_script(
    tmp_path: Path,
    *,
    image_reference: str | None,
    deployment_id: str = "smoke-main",
    account_id: str = "account-main",
    currency: str = "USD",
    strategy: str = "smoke",
    mode: str = "sim",
    config_file: Path | None = None,
    credentials_file: Path | None = None,
    fake_image_account_id: str | None = None,
    fake_image_currency: str | None = None,
    all_containers: str = "",
    running_containers: str = "",
    legacy_containers: str = "",
    existing_account_id: str = "",
    existing_strategy: str = "",
    existing_mode: str = "",
    existing_managed: str = "true",
    ready_token: str = "attempt-token",
    ready_marker: str = f"attempt-token:fixture-run:{'a' * 32}",
    ready_marker_exit_code: int = 0,
    status_after_ready_read: str = "",
    # WHY: trade.sh only sees a status change on the poll *after* the one that
    # read the marker, because the loop caches the status it read at the top.
    # A test that expects a specific non-timeout failure has to leave room for
    # that second poll, and each poll spawns several processes -- slow enough
    # under Git Bash on Windows to exhaust a two-second budget first.
    start_timeout_seconds: str = "2",
    stale_ready_marker: str = "",
    restart_count: str = "0",
    ready_file: str = "/run/librae/ready",
    marker_at_signal: str | None = None,
    halt_file: str = "",
    halt_file_poll: int | None = None,
    arguments: list[str] | None = None,
    image_present: bool = False,
    start_options: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bash = _find_bash()

    tmp_path.mkdir(parents=True, exist_ok=True)
    # Isolate PROJECT_ROOT (trade.sh derives it from $0's directory) from the
    # real repo root, so a developer's real .env/.env.secrets can't leak
    # values (e.g. TRADE_TIMESCALE_DSN) into this subprocess and shadow the
    # env-injected ones the test controls below.
    # Copy rather than symlink: only the script's location matters here, and
    # creating a symlink on Windows needs a privilege a developer account does
    # not hold by default, which failed every test in this module before the
    # first line of trade.sh ran.
    isolated_deploy_dir = tmp_path / "deploy"
    isolated_deploy_dir.mkdir(parents=True, exist_ok=True)
    isolated_trade_script = isolated_deploy_dir / "trade.sh"
    if not isolated_trade_script.exists():
        shutil.copy2(DEPLOY / "trade.sh", isolated_trade_script)
    docker_log = tmp_path / "docker.log"
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
if [[ "$1" == "run" && "$*" == *DEPLOY_PROTOCOL* ]]; then
    # The Librae check: logged on one line, its script kept aside, so the
    # lines other tests read stay one per call.
    logged=()
    for argument in "$@"; do
        if [[ "${argument}" == *DEPLOY_PROTOCOL* ]]; then
            printf '%s' "${argument}" > "${FAKE_DOCKER_STATE_FILE}.librae-check"
            argument="<librae-check>"
        fi
        logged+=("${argument}")
    done
    printf 'librae-check %s\n' "${logged[*]}" >> "${DOCKER_LOG}"
    if [[ -n "${FAKE_LIBRAE_CHECK_FAILURE:-}" ]]; then
        printf '%s\n' "${FAKE_LIBRAE_CHECK_FAILURE}" >&2
        exit 1
    fi
    # The image's protocol against the one this call requires, its last
    # argument.
    if [[ -n "${FAKE_LIBRAE_PROTOCOL:-}" && "${FAKE_LIBRAE_PROTOCOL}" -lt "${@: -1}" ]]; then
        printf 'Incompatible image: deploy protocol %s\n' "${FAKE_LIBRAE_PROTOCOL}" >&2
        exit 1
    fi
    exit 0
fi
if [[ "$1" == "run" && "$*" == *build_backtest_cache_key* ]]; then
    # The check after a backtest: logged on one line like the Librae check.
    logged=()
    for argument in "$@"; do
        if [[ "${argument}" == *build_backtest_cache_key* ]]; then
            printf '%s' "${argument}" > "${FAKE_DOCKER_STATE_FILE}.backtest-verify"
            argument="<backtest-verify>"
        fi
        logged+=("${argument}")
    done
    printf 'envnote TIMESCALE_DSN=%s\n' "${TIMESCALE_DSN:-}" >> "${DOCKER_LOG}"
    printf 'backtest-verify %s\n' "${logged[*]}" >> "${DOCKER_LOG}"
    if [[ " $* " == *" lookup "* ]]; then
        [[ -z "${FAKE_PREVIOUS_RUN:-}" ]] || printf '%s\n' "${FAKE_PREVIOUS_RUN}"
        exit 0
    fi
    if [[ -n "${FAKE_VERIFY_FAILURE:-}" ]]; then
        printf '%s\n' "${FAKE_VERIFY_FAILURE}" >&2
        exit 1
    fi
    exit 0
fi
if [[ "$1" == "run" ]]; then
    # A secret handed over as `-e NAME` arrives in the environment and appears
    # nowhere in "$*", so a test reading only the arguments cannot tell "not
    # passed" from "passed safely". Record the environment too, on its own
    # line ahead of the call: the preflight run ends in a multi-line `python
    # -c` script, so anything appended after "$*" lands on a later line.
    note="TIMESCALE_DSN=${TIMESCALE_DSN:-} TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}"
    printf 'envnote %s\\n' "${note}" >> "${DOCKER_LOG}"
fi
printf '%s\\n' "$*" >> "${DOCKER_LOG}"
if [[ "$1" == "pull" ]]; then
    : > "${FAKE_DOCKER_STATE_FILE}.pulled"
fi
if [[ "$1" == "image" && "$2" == "inspect" ]]; then
    # A bare `image inspect` is the presence check; the --format calls read
    # metadata of the image already selected.
    if [[ "$*" != *"--format"* && "${FAKE_IMAGE_PRESENT}" != "1" && ! -e "${FAKE_DOCKER_STATE_FILE}.pulled" ]]; then
        exit 1
    fi
    if [[ "$*" == *"{{.Id}}"* ]]; then
        printf '%s\\n' "sha256:0000000000000000000000000000000000000000000000000000000000000000"
    else
        printf '%s\\n' "<no value>"
    fi
elif [[ "$1" == "ps" && "${2:-}" == "-a" ]]; then
    printf '%s\\n' "${FAKE_DOCKER_ALL_CONTAINERS}"
elif [[ "$1" == "ps" && "$*" == *"name=quant_live_"* ]]; then
    printf '%s\\n' "${FAKE_DOCKER_LEGACY_CONTAINERS}"
elif [[ "$1" == "ps" ]]; then
    printf '%s\\n' "${FAKE_DOCKER_RUNNING_CONTAINERS}"
elif [[ "$1" == "inspect" ]]; then
    case "$*" in
        *LIBRAE_HALT_FILE*)
            [[ -z "${FAKE_HALT_FILE_LOOKUP_FAILS:-}" ]] || exit 1
            [[ -z "${FAKE_HALT_FILE}" ]] || printf 'LIBRAE_HALT_FILE=%s\\n' "${FAKE_HALT_FILE}"
            ;;
        *io.librae.account_id*) printf '%s\\n' "${FAKE_EXISTING_ACCOUNT_ID}" ;;
        *io.librae.currency*) printf '%s\\n' "${FAKE_EXISTING_CURRENCY}" ;;
        *io.librae.strategy*) printf '%s\\n' "${FAKE_EXISTING_STRATEGY}" ;;
        *io.librae.mode*) printf '%s\\n' "${FAKE_EXISTING_MODE}" ;;
        *io.librae.managed*) printf '%s\\n' "${FAKE_EXISTING_MANAGED}" ;;
        *io.librae.ready_file*) printf '%s\\n' "${FAKE_READY_FILE}" ;;
        *io.librae.ready_token*) printf '%s\\n' "${FAKE_READY_TOKEN}" ;;
        *".State.Status}} {{.RestartCount"*)
            if [[ -s "${FAKE_DOCKER_STATE_FILE}" ]]; then
                printf '%s %s\\n' "$(cat "${FAKE_DOCKER_STATE_FILE}")" "${FAKE_RESTART_COUNT}"
            else
                printf '%s\\n' "running ${FAKE_RESTART_COUNT}"
            fi
            ;;
        *State.Running*) printf '%s\\n' "false" ;;
        *State.Status*)
            if [[ -s "${FAKE_DOCKER_STATE_FILE}" ]]; then
                cat "${FAKE_DOCKER_STATE_FILE}"
            else
                printf '%s\\n' "running"
            fi
            ;;
        *RestartCount*) printf '%s\\n' "${FAKE_RESTART_COUNT}" ;;
    esac
elif [[ "$1" == "run" && "$2" == "--rm" ]]; then
    expected_account_id=""
    expected_currency=""
    expected_mode=""
    is_check=""
    previous=""
    mount=""
    check_env=()
    script_args=()
    for argument in "$@"; do
        if [[ -n "${is_check}" ]]; then
            script_args+=("${argument}")
        elif [[ "${argument}" == "-" && "${previous}" == "python" ]]; then
            is_check=1
        elif [[ "${previous}" == "-v" ]]; then
            mount="${argument}"
        elif [[ "${previous}" == "-e" && "${argument}" == *=* ]]; then
            check_env+=("${argument}")
            if [[ "${argument}" == TRADE_ACCOUNT_ID=* ]]; then
                expected_account_id="${argument#TRADE_ACCOUNT_ID=}"
            elif [[ "${argument}" == TRADE_CURRENCY=* ]]; then
                expected_currency="${argument#TRADE_CURRENCY=}"
            elif [[ "${argument}" == TRADE_MODE=* ]]; then
                expected_mode="${argument#TRADE_MODE=}"
            fi
        fi
        previous="${argument}"
    done
    if [[ "$*" == *"--name librae_backtest "* ]]; then
        exit "${FAKE_BACKTEST_EXIT_CODE:-0}"
    fi
    # Only the configuration check is streamed a script on stdin; the schema
    # check is not.
    if [[ -z "${is_check}" ]]; then
        exit 0
    fi
    cat > "${FAKE_DOCKER_STATE_FILE}.check-stdin"
    if [[ -n "${FAKE_RUN_CHECK:-}" ]]; then
        # Run the streamed script as the image would, with the mounted config
        # taken from the host and the strategy package from FAKE_PYTHONPATH.
        env_for_check=()
        for entry in "${check_env[@]}"; do
            if [[ "${entry}" == TRADE_CONFIG_PATH=* && "${mount}" == *":${entry#TRADE_CONFIG_PATH=}:"* ]]; then
                entry="TRADE_CONFIG_PATH=${mount%%:*}"
            fi
            env_for_check+=("${entry}")
        done
        PYTHONPATH="${FAKE_PYTHONPATH}" env "${env_for_check[@]}" \
            "${FAKE_PYTHON}" - "${script_args[@]+"${script_args[@]}"}" \
            < "${FAKE_DOCKER_STATE_FILE}.check-stdin"
        exit $?
    fi
    if [[ -n "${FAKE_CHECK_FAILURE:-}" ]]; then
        printf '%s\n' "${FAKE_CHECK_FAILURE}" >&2
        exit 1
    fi
    # A backtest binds no account.
    [[ "${expected_mode}" != "backtest" ]] || exit 0
    if [[ "${expected_account_id}" != "${FAKE_IMAGE_ACCOUNT_ID}" ]]; then
        printf '%s\\n' \
            "strategy account_id mismatch: expected '${expected_account_id}', found '${FAKE_IMAGE_ACCOUNT_ID}'" \
            >&2
        exit 1
    fi
    if [[ "${expected_currency}" != "${FAKE_IMAGE_CURRENCY}" ]]; then
        printf '%s\\n' \
            "strategy currency mismatch: expected '${expected_currency}', found '${FAKE_IMAGE_CURRENCY}'" \
            >&2
        exit 1
    fi
elif [[ "$1" == "exec" ]]; then
    if [[ "$*" == *SIGUSR* ]]; then
        # The in-container check: signal only while the marker is unchanged.
        [[ "${@: -1}" == "${FAKE_MARKER_AT_SIGNAL}" ]]
        exit $?
    fi
    if [[ "$*" == *" test -e "* ]]; then
        # The halt file exists from the FAKE_HALT_FILE_POLL-th look on; never
        # when that is empty.
        polls_file="${FAKE_DOCKER_STATE_FILE}.halt-polls"
        polls=$(( $(cat "${polls_file}" 2>/dev/null || echo 0) + 1 ))
        printf '%s\\n' "${polls}" > "${polls_file}"
        [[ -n "${FAKE_HALT_FILE_POLL}" && "${polls}" -ge "${FAKE_HALT_FILE_POLL}" \\
            && "${@: -1}" == "${FAKE_HALT_FILE}" ]]
        exit $?
    fi
    if [[ "$*" == *" cat "* ]]; then
        marker_file="${@: -1}"
        if [[ "${marker_file}" == "${FAKE_READY_FILE}" ]]; then
            [[ -z "${FAKE_READY_MARKER}" ]] || printf '%s\\n' "${FAKE_READY_MARKER}"
            if [[ -n "${FAKE_STATUS_AFTER_READY_READ}" ]]; then
                printf '%s\\n' "${FAKE_STATUS_AFTER_READY_READ}" \
                    > "${FAKE_DOCKER_STATE_FILE}"
            fi
        elif [[ "${marker_file}" == "/tmp/librae-ready" ]]; then
            [[ -z "${FAKE_STALE_READY_MARKER}" ]] || printf '%s\\n' "${FAKE_STALE_READY_MARKER}"
        fi
    fi
    exit "${FAKE_READY_MARKER_EXIT_CODE}"
fi
""",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "DOCKER_LOG": docker_log.as_posix(),
            "FAKE_DOCKER_STATE_FILE": (tmp_path / "docker-state").as_posix(),
            "PATH": f"{tmp_path}{os.pathsep}{env['PATH']}",
            "TRADE_TIMESCALE_DSN": ("postgresql://quant_app:secret@quant_timescaledb:5432/quant"),
            "TRADE_START_TIMEOUT_SECONDS": start_timeout_seconds,
            "TRADE_STOP_TIMEOUT_SECONDS": "2",
            "FAKE_IMAGE_ACCOUNT_ID": fake_image_account_id or account_id,
            "FAKE_IMAGE_CURRENCY": fake_image_currency or currency,
            "FAKE_DOCKER_ALL_CONTAINERS": all_containers,
            "FAKE_DOCKER_RUNNING_CONTAINERS": running_containers,
            "FAKE_DOCKER_LEGACY_CONTAINERS": legacy_containers,
            "FAKE_EXISTING_ACCOUNT_ID": existing_account_id,
            "FAKE_EXISTING_CURRENCY": currency,
            "FAKE_EXISTING_STRATEGY": existing_strategy,
            "FAKE_EXISTING_MODE": existing_mode,
            "FAKE_EXISTING_MANAGED": existing_managed,
            "FAKE_READY_FILE": ready_file,
            "FAKE_MARKER_AT_SIGNAL": ready_marker if marker_at_signal is None else marker_at_signal,
            "FAKE_HALT_FILE": halt_file,
            "FAKE_HALT_FILE_POLL": "" if halt_file_poll is None else str(halt_file_poll),
            "FAKE_READY_TOKEN": ready_token,
            "FAKE_READY_MARKER": ready_marker,
            "FAKE_READY_MARKER_EXIT_CODE": str(ready_marker_exit_code),
            "FAKE_STATUS_AFTER_READY_READ": status_after_ready_read,
            "FAKE_STALE_READY_MARKER": stale_ready_marker,
            "FAKE_RESTART_COUNT": restart_count,
            "FAKE_IMAGE_PRESENT": "1" if image_present else "0",
        }
    )
    env.pop("TRADE_DOCKER_NETWORK", None)
    env.pop("TRADE_IMAGE_REF", None)
    if image_reference is not None:
        env["TRADE_IMAGE_REF"] = image_reference
    env.update(extra_env or {})
    if arguments is not None:
        command = [bash, str(isolated_trade_script), *arguments]
    else:
        command = [
            bash,
            str(isolated_trade_script),
            "start",
            deployment_id,
            account_id,
            currency,
            strategy,
            mode,
            "60",
        ]
        if config_file is not None:
            command.extend(("--config", str(config_file)))
        if credentials_file is not None:
            command.extend(("--credentials", str(credentials_file)))
        command.extend(start_options or [])
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    calls = docker_log.read_text(encoding="utf-8").splitlines() if docker_log.exists() else []
    return result, calls


def test_trade_script_rejects_mutable_image_before_docker(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference="registry.example/librae-trade:latest",
    )

    assert result.returncode != 0
    assert "TRADE_IMAGE_REF must be digest-qualified" in result.stderr
    assert docker_calls == []


def test_trade_script_reuses_exact_digest_reference(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'a' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
    )

    assert result.returncode == 0, result.stderr
    assert any(call.startswith(f"pull -q {image_reference}") for call in docker_calls)
    assert any(call.startswith("run --rm ") and image_reference in call for call in docker_calls)
    assert any(call.startswith("run -d ") and image_reference in call for call in docker_calls)
    assert all(":latest" not in call for call in docker_calls)


def test_trade_script_does_not_pull_an_image_that_is_already_present(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'6' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        image_present=True,
    )

    assert result.returncode == 0, result.stderr
    assert not any(call.startswith("pull ") for call in docker_calls)
    assert any(call.startswith("run -d ") and image_reference in call for call in docker_calls)


def test_trade_script_joins_the_default_network_unless_overridden(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'7' * 64}"

    default, default_calls = _run_trade_script(
        tmp_path / "default", image_reference=image_reference
    )
    override, override_calls = _run_trade_script(
        tmp_path / "override",
        image_reference=image_reference,
        extra_env={"TRADE_DOCKER_NETWORK": "other_net"},
    )

    assert default.returncode == 0, default.stderr
    assert override.returncode == 0, override.stderr
    for calls, network in ((default_calls, "quant_network"), (override_calls, "other_net")):
        runs = [call for call in calls if call.startswith("run ")]
        assert len(runs) == 3
        # The configuration check has no network; the schema check and the
        # deployment join the selected one.
        assert "--network none " in runs[0]
        assert all(f"--network {network} " in call for call in runs[1:])


def test_trade_script_labels_the_container_with_its_credentials_argument(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'8' * 64}"
    # A relative argument resolves against the project root, but the label keeps
    # it as given so a caller can compare it with what it passes.
    credentials = tmp_path / "with" / ".credentials" / "account-main.env"
    credentials.parent.mkdir(parents=True)
    credentials.write_text("SHIOAJI_API_KEY=\n", encoding="utf-8")

    with_file, with_calls = _run_trade_script(
        tmp_path / "with",
        image_reference=image_reference,
        start_options=["--credentials", ".credentials/account-main.env"],
    )
    without_file, without_calls = _run_trade_script(
        tmp_path / "without", image_reference=image_reference
    )

    assert with_file.returncode == 0, with_file.stderr
    assert without_file.returncode == 0, without_file.stderr
    labeled = next(call for call in with_calls if call.startswith("run -d "))
    assert "--label io.librae.credentials=.credentials/account-main.env " in labeled
    unlabeled = next(call for call in without_calls if call.startswith("run -d "))
    assert "--label io.librae.credentials= " in unlabeled


def _credentials_files(tmp_path: Path, bodies: dict[str, str]) -> list[str]:
    directory = tmp_path / ".credentials"
    directory.mkdir(parents=True, exist_ok=True)
    for name, body in bodies.items():
        (directory / name).write_text(body, encoding="utf-8")
    return [str(directory / name) for name in bodies]


def _credentials_options(paths: list[str]) -> list[str]:
    return [argument for path in paths for argument in ("--credentials", path)]


def test_trade_script_passes_every_credentials_file_in_order_and_labels_the_list(
    tmp_path: Path,
) -> None:
    paths = _credentials_files(
        tmp_path,
        {
            "shioaji-data.env": "SHIOAJI_API_KEY=k\nSHIOAJI_SECRET_KEY=s\n",
            "market-db.env": "MARKET_DB_USER=reader\nMARKET_DB_PASSWORD=hunter2\n",
        },
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'5' * 64}",
        start_options=_credentials_options(paths),
    )

    assert result.returncode == 0, result.stderr
    selection = f"--env-file {paths[0]} --env-file {paths[1]} "
    configuration_check, schema_check = [c for c in docker_calls if c.startswith("run --rm ")]
    final_run = next(c for c in docker_calls if c.startswith("run -d "))
    assert selection in configuration_check
    assert selection in final_run
    # The schema check needs the database and no broker login.
    assert "--env-file" not in schema_check
    assert f"--label io.librae.credentials={paths[0]},{paths[1]} " in final_run


def test_trade_script_refuses_a_variable_defined_by_two_credentials_files(
    tmp_path: Path,
) -> None:
    paths = _credentials_files(
        tmp_path,
        {
            "first.env": "# comment\nLOGIN_USER=alpha\nLOGIN_PASSWORD=first-secret\nONLY_FIRST=1\n",
            "second.env": "ONLY_SECOND=2\nLOGIN_USER=beta\r\nLOGIN_PASSWORD=second-secret\n",
        },
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'6' * 64}",
        start_options=_credentials_options(paths),
    )

    assert result.returncode != 0
    assert "variable defined more than once: LOGIN_USER, LOGIN_PASSWORD" in result.stderr
    assert "ONLY_FIRST" not in result.stderr
    for value in ("alpha", "beta", "first-secret", "second-secret"):
        assert value not in result.stdout + result.stderr
    assert docker_calls == []


def test_trade_script_refuses_the_same_credentials_file_twice(tmp_path: Path) -> None:
    paths = _credentials_files(tmp_path, {"data.env": "LOGIN_USER=alpha\n"})

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'7' * 64}",
        start_options=_credentials_options(paths * 2),
    )

    assert result.returncode != 0
    assert "variable defined more than once: LOGIN_USER" in result.stderr
    assert docker_calls == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("A=1\n  B=hush-secret\n", id="leading-space"),
        pytest.param("A=1\n\tB=hush-secret\n", id="leading-tab"),
        pytest.param("A=1\nhush-secret\n", id="bare-name-reads-host-environment"),
        pytest.param("A=1\nexport B=hush-secret\n", id="export-prefix"),
        pytest.param("A=1\nB-C=hush-secret\n", id="hyphen-in-name"),
        pytest.param("A=1\n1B=hush-secret\n", id="digit-first"),
        pytest.param("\ufeffA=hush-secret\n", id="byte-order-mark"),
        pytest.param("A=1\n=hush-secret\n", id="empty-name"),
    ],
)
def test_trade_script_refuses_a_credentials_line_docker_would_read_differently(
    tmp_path: Path, body: str
) -> None:
    """Docker trims leading whitespace and reads a bare NAME from the caller's
    environment, so such a line can define or override a variable without any
    NAME= check seeing it. The refusal names the file and line, never the line."""
    (tmp_path / ".credentials").mkdir()
    path = tmp_path / ".credentials" / "odd.env"
    path.write_text(body, encoding="utf-8")

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'8' * 64}",
        start_options=_credentials_options([str(path)]),
    )

    assert result.returncode != 0
    assert f"{path}: line " in result.stderr
    assert "hush-secret" not in result.stdout + result.stderr
    assert docker_calls == []


def test_trade_script_refuses_a_variable_defined_twice_in_one_credentials_file(
    tmp_path: Path,
) -> None:
    paths = _credentials_files(
        tmp_path, {"one.env": "SHIOAJI_API_KEY=\nOTHER=1\nSHIOAJI_API_KEY=real\n"}
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'c' * 64}",
        start_options=_credentials_options(paths),
    )

    assert result.returncode != 0
    assert "variable defined more than once: SHIOAJI_API_KEY" in result.stderr
    assert "real" not in result.stdout + result.stderr
    assert docker_calls == []


def test_trade_script_accepts_comments_blank_lines_and_crlf_in_credentials_files(
    tmp_path: Path,
) -> None:
    paths = _credentials_files(
        tmp_path,
        {"crlf.env": "# a comment\r\n\r\n   \r\nA_1=x\r\nB=\r\n", "plain.env": "#c\nC=1\n"},
    )

    result, _ = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'d' * 64}",
        start_options=_credentials_options(paths),
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("value", ["", "a.env,b.env"])
def test_trade_script_refuses_an_unusable_credentials_argument(tmp_path: Path, value: str) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'9' * 64}",
        start_options=["--credentials", value],
    )

    assert result.returncode != 0
    assert "--credentials must be a non-empty path without a comma" in result.stderr
    assert docker_calls == []


def test_live_trade_script_requires_at_least_one_credentials_file(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'a' * 64}",
        mode="live",
    )

    assert result.returncode != 0
    assert "live mode requires --credentials" in result.stderr
    assert docker_calls == []


def test_live_shioaji_certificate_is_found_in_another_credentials_file(tmp_path: Path) -> None:
    (tmp_path / ".secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".secrets" / "ca.pfx").write_text("certificate", encoding="utf-8")
    paths = _credentials_files(
        tmp_path,
        {
            "keys.env": "SHIOAJI_API_KEY=k\nSHIOAJI_SECRET_KEY=s\n",
            "ca.env": "SHIOAJI_CA_PATH=.secrets/ca.pfx\nIBKR_HOST=host.docker.internal\n",
        },
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'b' * 64}",
        mode="live",
        start_options=_credentials_options(paths),
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    assert f"-v {tmp_path / '.secrets' / 'ca.pfx'}:/app/.secrets/ca.pfx:ro" in final_run
    assert "--add-host host.docker.internal:host-gateway" in final_run


def test_trade_script_reads_the_network_from_dotenv_and_the_process_env_wins(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'9' * 64}"
    (tmp_path / "dotenv").mkdir()
    (tmp_path / "dotenv" / ".env").write_text("TRADE_DOCKER_NETWORK=dotenv_net\n", encoding="utf-8")
    (tmp_path / "both").mkdir()
    (tmp_path / "both" / ".env").write_text("TRADE_DOCKER_NETWORK=dotenv_net\n", encoding="utf-8")

    from_dotenv, dotenv_calls = _run_trade_script(
        tmp_path / "dotenv", image_reference=image_reference
    )
    both, both_calls = _run_trade_script(
        tmp_path / "both",
        image_reference=image_reference,
        extra_env={"TRADE_DOCKER_NETWORK": "process_net"},
    )

    assert from_dotenv.returncode == 0, from_dotenv.stderr
    assert both.returncode == 0, both.stderr
    for calls, network in ((dotenv_calls, "dotenv_net"), (both_calls, "process_net")):
        runs = [call for call in calls if call.startswith("run ")]
        assert len(runs) == 3
        # The configuration check has no network; the schema check and the
        # deployment join the selected one.
        assert "--network none " in runs[0]
        assert all(f"--network {network} " in call for call in runs[1:])


def test_trade_script_image_flag_beats_process_env_beats_dotenv(tmp_path: Path) -> None:
    flag_ref = f"registry.example/flag@sha256:{'1' * 64}"
    process_ref = f"registry.example/process@sha256:{'2' * 64}"
    dotenv_ref = f"registry.example/dotenv@sha256:{'3' * 64}"
    cases = {
        "flag": (process_ref, ["--image", flag_ref], flag_ref),
        "process": (process_ref, [], process_ref),
        "dotenv": (None, [], dotenv_ref),
    }
    for name, (environment_ref, options, expected) in cases.items():
        case_dir = tmp_path / name
        case_dir.mkdir()
        (case_dir / ".env").write_text(f"TRADE_IMAGE_REF={dotenv_ref}\n", encoding="utf-8")

        result, calls = _run_trade_script(
            case_dir,
            image_reference=environment_ref,
            image_present=True,
            start_options=options,
        )

        assert result.returncode == 0, f"{name}: {result.stderr}"
        runs = [call for call in calls if call.startswith("run ")]
        assert len(runs) == 3
        assert all(f" {expected} " in f"{call} " for call in runs), name
        assert not any(call.startswith("pull ") for call in calls), name


def test_trade_script_image_flag_is_pulled_only_when_missing_and_must_be_a_digest(
    tmp_path: Path,
) -> None:
    flag_ref = f"registry.example/flag@sha256:{'4' * 64}"

    pulled, pulled_calls = _run_trade_script(
        tmp_path / "pulled", image_reference=None, start_options=["--image", flag_ref]
    )
    mutable, mutable_calls = _run_trade_script(
        tmp_path / "mutable",
        image_reference=flag_ref,
        start_options=["--image", "registry.example/flag:latest"],
    )

    assert pulled.returncode == 0, pulled.stderr
    assert any(call.startswith(f"pull -q {flag_ref}") for call in pulled_calls)
    assert mutable.returncode != 0
    assert "--image must be digest-qualified" in mutable.stderr
    assert mutable_calls == []


def test_trade_script_does_not_accept_an_unrelated_ready_marker(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'3' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="not-ready",
        ready_marker="",
        stale_ready_marker="fixture-run:unrelated",
    )

    assert result.returncode != 0
    assert "did not become ready" in result.stderr
    assert any("LIBRAE_READY_FILE=/run/librae/ready" in call for call in docker_calls)
    assert not any(call.endswith("cat /tmp/librae-ready") for call in docker_calls)


def test_trade_script_rejects_marker_from_failed_exec(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'4' * 64}"

    result, _ = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        ready_marker_exit_code=1,
    )

    assert result.returncode != 0
    assert "did not become ready" in result.stderr


def test_trade_script_rechecks_container_after_reading_marker(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'5' * 64}"

    result, _ = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        status_after_ready_read="exited",
        start_timeout_seconds="30",
    )

    assert result.returncode != 0
    assert "failed before becoming ready" in result.stderr


def test_trade_script_rejects_marker_for_another_attempt(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'6' * 64}"

    result, _ = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        ready_marker=f"other-attempt:fixture-run:{'b' * 32}",
    )

    assert result.returncode != 0
    assert "did not become ready" in result.stderr


def test_trade_script_keeps_the_ready_marker_on_a_mount_recreated_each_start(
    tmp_path: Path,
) -> None:
    # The marker must not survive a restart-policy restart, or the next runner
    # reads ready before it installs its handlers. Docker recreates a tmpfs
    # empty at each container start; the real restart is exercised in CI.
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'7' * 64}",
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    arguments = final_run.split()
    tmpfs_mount = PurePosixPath(arguments[arguments.index("--tmpfs") + 1])
    ready_file = next(
        argument.removeprefix("LIBRAE_READY_FILE=")
        for argument in arguments
        if argument.startswith("LIBRAE_READY_FILE=")
    )
    assert "--restart unless-stopped" in final_run
    assert PurePosixPath(ready_file).parent == tmpfs_mount
    assert f"--label io.librae.ready_file={ready_file}" in final_run


def test_trade_script_reports_a_restarted_runner_failed_until_it_marks_ready(
    tmp_path: Path,
) -> None:
    starting, _ = _run_trade_script(
        tmp_path / "starting",
        image_reference=f"registry.example/librae-trade@sha256:{'8' * 64}",
        arguments=["inspect", "smoke-main"],
        all_containers="quant_smoke-main",
        restart_count="1",
        ready_marker="",
    )
    ready, _ = _run_trade_script(
        tmp_path / "ready",
        image_reference=f"registry.example/librae-trade@sha256:{'8' * 64}",
        arguments=["inspect", "smoke-main"],
        all_containers="quant_smoke-main",
        restart_count="1",
    )

    assert starting.returncode == 0, starting.stderr
    assert "phase=failed" in starting.stdout.splitlines()
    assert ready.returncode == 0, ready.stderr
    assert "phase=running" in ready.stdout.splitlines()


# Subcommands that signal a ready runner, each with the signal it sends.
SIGNAL_COMMANDS = [("halt", "SIGUSR1"), ("reset", "SIGUSR2")]
SIGNAL_COMMAND_NAMES = [command for command, _ in SIGNAL_COMMANDS]


def _signal_runner(
    tmp_path: Path, command: str = "halt", **kwargs
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    return _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'e' * 64}",
        deployment_id="smoke-main",
        arguments=[command, "smoke-main"],
        **kwargs,
    )


def _signalled(docker_calls: list[str]) -> bool:
    return any(
        call.startswith("kill") or (call.startswith("exec") and "SIGUSR" in call)
        for call in docker_calls
    )


# Where a live container's halt file is, as `start` sets LIBRAE_HALT_FILE.
LIVE_HALT_FILE = "/var/lib/librae/halt"


def _halt_file_polls(docker_calls: list[str]) -> list[int]:
    return [
        index
        for index, call in enumerate(docker_calls)
        if call == f"exec quant_smoke-main test -e {LIVE_HALT_FILE}"
    ]


@pytest.mark.parametrize(("command", "signal_name"), SIGNAL_COMMANDS)
def test_trade_script_signals_a_ready_deployment(
    tmp_path: Path, command: str, signal_name: str
) -> None:
    result, docker_calls = _signal_runner(tmp_path, command, all_containers="quant_smoke-main")

    assert result.returncode == 0, result.stderr
    # `docker kill` would mark the container manually stopped, so the restart
    # policy would no longer restart a halted runner that later crashes.
    assert not any(call.startswith(("kill", "stop", "rm", "run", "start")) for call in docker_calls)
    signal_call = next(call for call in docker_calls if _signalled([call]))
    # The in-container check receives the signal and the marker just validated.
    assert signal_call.startswith("exec quant_smoke-main python -c ")
    assert signal_call.endswith(
        f" {signal_name} /run/librae/ready attempt-token:fixture-run:{'a' * 32}"
    )
    assert f"run {command} again" in result.stdout
    assert "restart-safe readiness" not in result.stderr
    # A sim runner has no halt file to wait for.
    assert not _halt_file_polls(docker_calls)


def test_trade_script_halt_waits_for_the_live_halt_file(tmp_path: Path) -> None:
    # The engine writes the file after the first look.
    result, docker_calls = _signal_runner(
        tmp_path, all_containers="quant_smoke-main", halt_file=LIVE_HALT_FILE, halt_file_poll=2
    )

    assert result.returncode == 0, result.stderr
    polls = _halt_file_polls(docker_calls)
    assert len(polls) == 2
    signal_call = next(index for index, call in enumerate(docker_calls) if _signalled([call]))
    assert signal_call < polls[0]
    # Holds whether this request wrote the file or found one there already.
    assert "its halt file is present, so a restart stays halted" in result.stdout
    assert "run halt again" not in result.stdout


# Where a halt whose file cannot be written is handled; halting again only
# times out again.
HALT_FILE_RUNBOOK_ROW = (
    "the 'halt file not written' row of 'Halt not persisted' in docs/guides/operational-runbook.md"
)


def test_the_halt_file_runbook_row_exists() -> None:
    runbook = (ROOT / "docs/guides/operational-runbook.md").read_text(encoding="utf-8")

    section = runbook.split("\n## Halt not persisted\n", 1)[1].split("\n## ", 1)[0]
    assert "\n| Any halt alert that says `halt file not written (<error>)` |" in section


def test_trade_script_halt_fails_when_the_live_halt_file_is_not_written(tmp_path: Path) -> None:
    result, docker_calls = _signal_runner(
        tmp_path,
        all_containers="quant_smoke-main",
        halt_file=LIVE_HALT_FILE,
        extra_env={"TRADE_HALT_TIMEOUT_SECONDS": "1"},
    )

    assert result.returncode != 0
    assert _signalled(docker_calls)
    assert _halt_file_polls(docker_calls)
    assert (
        f"Halt signalled to quant_smoke-main, but its halt file {LIVE_HALT_FILE} "
        "was not written within 1s, so a restart may not stay halted." in result.stderr
    )
    assert (
        "If the log lines below say the halt file was not written, halting again only "
        f"times out again: see {HALT_FILE_RUNBOOK_ROW}. Otherwise run halt again once "
        "inspect reports phase=running." in result.stderr
    )
    assert "logs --tail 50 quant_smoke-main" in docker_calls
    assert result.stdout == ""


def test_trade_script_halt_fails_when_the_halt_file_cannot_be_looked_up(tmp_path: Path) -> None:
    # Say the container was removed between the signal and the lookup: that
    # must not read as a sim runner, for which halt reports success at once.
    result, docker_calls = _signal_runner(
        tmp_path, all_containers="quant_smoke-main", extra_env={"FAKE_HALT_FILE_LOOKUP_FAILS": "1"}
    )

    assert result.returncode != 0
    assert _signalled(docker_calls)
    assert result.stderr.strip() == (
        "The halt was signalled to quant_smoke-main, but its persistence could not be "
        f"confirmed: its halt file could not be looked up. See {HALT_FILE_RUNBOOK_ROW}."
    )
    assert result.stdout == ""


def test_trade_script_halt_refuses_an_invalid_timeout_before_signalling(tmp_path: Path) -> None:
    result, docker_calls = _signal_runner(
        tmp_path,
        all_containers="quant_smoke-main",
        halt_file=LIVE_HALT_FILE,
        extra_env={"TRADE_HALT_TIMEOUT_SECONDS": "0"},
    )

    assert result.returncode != 0
    assert "TRADE_HALT_TIMEOUT_SECONDS must be a positive integer" in result.stderr
    assert not _signalled(docker_calls)


def test_trade_script_reset_names_both_outcome_alerts(tmp_path: Path) -> None:
    result, _ = _signal_runner(tmp_path, "reset", all_containers="quant_smoke-main")

    assert result.returncode == 0, result.stderr
    assert "Halted resolved alert" in result.stdout
    assert "Halt Reset Refused" in result.stdout


@pytest.mark.parametrize("command", SIGNAL_COMMAND_NAMES)
def test_trade_script_signal_reports_a_runner_that_restarted_after_the_check(
    tmp_path: Path, command: str
) -> None:
    # The runner crashed between the readiness check and the signal: the
    # restarted container's tmpfs no longer holds the validated marker.
    result, docker_calls = _signal_runner(
        tmp_path,
        command,
        all_containers="quant_smoke-main",
        marker_at_signal="",
        halt_file=LIVE_HALT_FILE,
    )

    assert result.returncode != 0
    assert _signalled(docker_calls)
    assert result.stderr.strip() == (
        "quant_smoke-main is not ready; nothing was signalled. "
        "Retry once inspect reports phase=running."
    )
    assert "requested" not in result.stdout
    assert not _halt_file_polls(docker_calls)


def test_trade_script_warns_about_a_deployment_created_before_restart_safe_readiness(
    tmp_path: Path,
) -> None:
    legacy = {"all_containers": "quant_smoke-main", "ready_file": "/tmp/librae-ready-smoke-main"}
    inspected, _ = _run_trade_script(
        tmp_path / "inspect",
        image_reference=f"registry.example/librae-trade@sha256:{'e' * 64}",
        arguments=["inspect", "smoke-main"],
        **legacy,
    )
    halted, docker_calls = _signal_runner(tmp_path / "halt", **legacy)

    warning = (
        "smoke-main was created before restart-safe readiness; run trade.sh start to adopt it."
    )
    assert inspected.returncode == 0, inspected.stderr
    assert warning in inspected.stderr
    assert "phase=running" in inspected.stdout.splitlines()
    assert halted.returncode == 0, halted.stderr
    assert halted.stderr.count(warning) == 1
    assert _signalled(docker_calls)


@pytest.mark.parametrize("command", SIGNAL_COMMAND_NAMES)
def test_trade_script_signal_refuses_a_deployment_that_is_not_ready(
    tmp_path: Path, command: str
) -> None:
    result, docker_calls = _signal_runner(
        tmp_path, command, all_containers="quant_smoke-main", ready_marker=""
    )

    assert result.returncode != 0
    assert "not ready" in result.stderr
    assert not _signalled(docker_calls)


@pytest.mark.parametrize("command", SIGNAL_COMMAND_NAMES)
def test_trade_script_signal_refuses_a_restarted_runner_before_it_marks_ready(
    tmp_path: Path, command: str
) -> None:
    result, docker_calls = _signal_runner(
        tmp_path, command, all_containers="quant_smoke-main", restart_count="1", ready_marker=""
    )

    assert result.returncode != 0
    assert "not ready; nothing was signalled" in result.stderr
    assert not _signalled(docker_calls)


@pytest.mark.parametrize("command", SIGNAL_COMMAND_NAMES)
def test_trade_script_signal_refuses_an_unmanaged_container(tmp_path: Path, command: str) -> None:
    result, docker_calls = _signal_runner(
        tmp_path, command, all_containers="quant_smoke-main", existing_managed="false"
    )

    assert result.returncode != 0
    assert "smoke-main is not a managed deployment; nothing was signalled" in result.stderr
    assert "Stop the old deployment" not in result.stderr
    assert not _signalled(docker_calls)


@pytest.mark.parametrize("command", SIGNAL_COMMAND_NAMES)
def test_trade_script_signal_refuses_an_unknown_deployment(tmp_path: Path, command: str) -> None:
    result, docker_calls = _signal_runner(tmp_path, command, halt_file=LIVE_HALT_FILE)

    assert result.returncode != 0
    assert result.stderr.strip() == "quant_smoke-main not found."
    assert not _signalled(docker_calls)
    assert not _halt_file_polls(docker_calls)


def test_trade_script_rejects_strategy_account_mismatch_before_replacement(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'b' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        account_id="account-main",
        fake_image_account_id="account-other",
        all_containers="quant_smoke-main",
    )

    assert result.returncode != 0
    assert "strategy account_id mismatch" in result.stderr
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_trade_script_rejects_strategy_currency_mismatch_before_replacement(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'2' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        currency="USD",
        fake_image_currency="TWD",
        all_containers="quant_smoke-main",
    )

    assert result.returncode != 0
    assert "strategy currency mismatch" in result.stderr
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_trade_script_uses_account_specific_identity_config_and_credentials(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'c' * 64}"
    config_file = tmp_path / "account-main.yaml"
    config_file.write_text(
        "strategy:\n  account:\n    account_id: account-main\n",
        encoding="utf-8",
    )
    credentials_file = tmp_path / "account-main.env"
    credentials_file.write_text(
        "IBKR_HOST=host.docker.internal\nIBKR_PORT=7497\nIBKR_CLIENT_ID=7\n",
        encoding="utf-8",
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="momentum-main",
        account_id="account-main",
        strategy="momentum",
        mode="live",
        config_file=config_file,
        credentials_file=credentials_file,
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    configuration_check, schema_check = [
        call for call in docker_calls if call.startswith("run --rm ")
    ]
    dsn = "postgresql://quant_app:secret@quant_timescaledb:5432/quant"
    for call in (configuration_check, final_run):
        assert f"--env-file {credentials_file}" in call
    for call in (schema_check, final_run):
        assert " -e TIMESCALE_DSN " in f"{call} "
    assert "TIMESCALE_DSN" not in configuration_check
    # The DSN still reaches Docker, but through the environment rather than
    # the command line: /proc/<pid>/cmdline is world-readable and the DSN
    # carries POSTGRES_APP_PASSWORD. Both halves are asserted, so "passed
    # safely" cannot be confused with "not passed at all". The configuration
    # check, which has no use for it, gets none.
    notes = [call for call in docker_calls if call.startswith("envnote ")]
    arguments = "\n".join(call for call in docker_calls if not call.startswith("envnote "))
    assert dsn not in arguments
    assert len(notes) == 3
    assert f"TIMESCALE_DSN={dsn}" not in notes[0]
    assert all(f"TIMESCALE_DSN={dsn}" in note for note in notes[1:])
    assert "--name quant_momentum-main" in final_run
    assert "--label io.librae.deployment_id=momentum-main" in final_run
    assert "--label io.librae.account_id=account-main" in final_run
    assert "--label io.librae.currency=USD" in final_run
    assert "--label io.librae.strategy=momentum" in final_run
    assert "--label io.librae.mode=live" in final_run
    assert "--label io.librae.runtime_revision=sha256:" in final_run
    assert "--label io.librae.ready_file=/run/librae/ready" in final_run
    assert "LIBRAE_READY_FILE=/run/librae/ready" in final_run
    assert "--runtime-revision sha256:" in final_run
    assert "--config /app/deployment/config.yaml" in final_run
    assert "--add-host host.docker.internal:host-gateway" in final_run
    assert ".secrets:/app/.secrets:ro" not in final_run
    # A named volume outlives the container, so a halt the state store never
    # recorded holds across a restart and a start that replaces the container.
    assert "-v quant_momentum-main_halt:/var/lib/librae " in final_run
    assert "-e LIBRAE_HALT_FILE=/var/lib/librae/halt " in final_run


def test_trade_script_accepts_optional_credentials_in_sim_mode(tmp_path: Path) -> None:
    """Brokers that require authentication even for read-only market data
    (e.g. ShioajiAdapter) have no other safe way to reach sim mode --
    --credentials must be optional in sim, not live-only. Uses the same
    --env-file mechanism as live mode, never sourced as shell code."""
    image_reference = f"registry.example/librae-trade@sha256:{'f' * 64}"
    credentials_file = tmp_path / "account-main.env"
    credentials_file.write_text(
        "IBKR_HOST=host.docker.internal\nIBKR_PORT=7497\nIBKR_CLIENT_ID=7\n",
        encoding="utf-8",
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        mode="sim",
        credentials_file=credentials_file,
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    assert f"--env-file {credentials_file}" in final_run
    assert "--label io.librae.mode=sim" in final_run
    assert "LIBRAE_HALT_FILE" not in final_run


def _shioaji_credentials(tmp_path: Path, ca_path: str | None) -> Path:
    credentials_file = tmp_path / "shioaji-main.env"
    body = "SHIOAJI_API_KEY=k\nSHIOAJI_SECRET_KEY=s\nSHIOAJI_PERSON_ID=p\n"
    if ca_path is not None:
        body += f"SHIOAJI_CA_PATH={ca_path}\n"
    credentials_file.write_text(body, encoding="utf-8")
    return credentials_file


@pytest.mark.parametrize(
    "ca_path",
    [
        pytest.param(None, id="absent"),
        pytest.param("/etc/ssl/ca.pfx", id="outside-secrets"),
        pytest.param(".secrets/../../ca.pfx", id="traversal"),
    ],
)
def test_live_shioaji_refuses_a_certificate_it_cannot_vouch_for(
    tmp_path: Path, ca_path: str | None
) -> None:
    """The .secrets/ prefix and the `..` rejection are what stop an arbitrary
    host path being bind-mounted into the container, so they stay fatal for a
    run that trades -- and they fire before Docker is touched at all."""
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'1' * 64}",
        mode="live",
        credentials_file=_shioaji_credentials(tmp_path, ca_path),
    )

    assert result.returncode != 0
    assert "SHIOAJI_CA_PATH must be a relative path under .secrets/" in result.stderr
    assert docker_calls == []


def test_live_shioaji_refuses_a_certificate_that_is_not_on_disk(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'2' * 64}",
        mode="live",
        credentials_file=_shioaji_credentials(tmp_path, ".secrets/ca.pfx"),
    )

    assert result.returncode != 0
    assert "Shioaji CA file not found" in result.stderr
    assert docker_calls == []


def test_live_shioaji_mounts_the_selected_account_certificate(tmp_path: Path) -> None:
    (tmp_path / ".secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".secrets" / "ca.pfx").write_text("certificate", encoding="utf-8")

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'3' * 64}",
        mode="live",
        credentials_file=_shioaji_credentials(tmp_path, ".secrets/ca.pfx"),
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    assert f"-v {tmp_path / '.secrets' / 'ca.pfx'}:/app/.secrets/ca.pfx:ro" in final_run


def test_sim_shioaji_starts_without_a_usable_certificate(tmp_path: Path) -> None:
    """A sim run builds no order adapter, so the adapter never activates a
    certificate; the credentials bundle it shares with live may still carry a
    SHIOAJI_CA_PATH pointing at a file this host does not have."""
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'4' * 64}",
        mode="sim",
        credentials_file=_shioaji_credentials(tmp_path, "/gone/ca.pfx"),
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    assert "ca.pfx" not in final_run
    assert "--label io.librae.mode=sim" in final_run


def test_sim_receives_the_same_runtime_revision_as_live(tmp_path: Path) -> None:
    """sim is the mode used to watch engine behaviour, so it is the mode that
    most needs to record which engine produced it. The image digest is
    resolved for every mode, and config_hash cannot stand in for it: it
    covers configuration values only, so it does not move when the engine
    changes underneath an unchanged config."""
    image_reference = f"registry.example/librae-trade@sha256:{'e' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        mode="sim",
    )

    assert result.returncode == 0, result.stderr
    final_run = next(call for call in docker_calls if call.startswith("run -d "))
    assert "--label io.librae.mode=sim" in final_run
    assert "--runtime-revision sha256:" in final_run


def test_trade_script_allows_same_strategy_for_independent_deployments(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'d' * 64}"

    first_result, first_calls = _run_trade_script(
        tmp_path / "first",
        image_reference=image_reference,
        deployment_id="momentum-main",
        account_id="account-main",
        strategy="momentum",
    )
    second_result, second_calls = _run_trade_script(
        tmp_path / "second",
        image_reference=image_reference,
        deployment_id="momentum-ira",
        account_id="account-ira",
        strategy="momentum",
    )

    assert first_result.returncode == 0, first_result.stderr
    assert second_result.returncode == 0, second_result.stderr
    assert any("--name quant_momentum-main" in call for call in first_calls)
    assert any("--name quant_momentum-ira" in call for call in second_calls)


def test_trade_script_rejects_duplicate_running_live_account(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'e' * 64}"
    credentials_file = tmp_path / "account-main.env"
    credentials_file.write_text(
        "IBKR_HOST=host.docker.internal\n",
        encoding="utf-8",
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="momentum-second",
        account_id="account-main",
        strategy="momentum",
        mode="live",
        credentials_file=credentials_file,
        running_containers="quant_momentum-first",
    )

    assert result.returncode != 0
    assert "already owned by live deployment quant_momentum-first" in result.stderr
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_trade_script_rejects_unlabeled_legacy_live_container(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'1' * 64}"
    credentials_file = tmp_path / "account-main.env"
    credentials_file.write_text(
        "IBKR_HOST=host.docker.internal\n",
        encoding="utf-8",
    )

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="momentum-main",
        account_id="account-main",
        strategy="momentum",
        mode="live",
        credentials_file=credentials_file,
        legacy_containers="quant_live_momentum",
        existing_managed="<no value>",
    )

    assert result.returncode != 0
    assert "legacy live container quant_live_momentum has no account binding" in result.stderr
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_trade_script_replaces_only_the_same_deployment_binding(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'f' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="momentum-main",
        account_id="account-main",
        strategy="momentum",
        all_containers="quant_momentum-main",
        existing_account_id="account-main",
        existing_strategy="momentum",
        existing_mode="sim",
    )

    assert result.returncode == 0, result.stderr
    assert docker_calls.count("rm quant_momentum-main") == 1


def test_trade_script_rejects_rebinding_an_existing_deployment(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'0' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        deployment_id="momentum-main",
        account_id="account-main",
        strategy="momentum",
        all_containers="quant_momentum-main",
        existing_account_id="account-other",
        existing_strategy="momentum",
        existing_mode="sim",
    )

    assert result.returncode != 0
    assert "already bound to account_id=account-other" in result.stderr
    assert not any(call.startswith("rm ") for call in docker_calls)
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_trade_container_uses_reachable_service_endpoints() -> None:
    public_env = (ROOT / ".env.example").read_text(encoding="utf-8")
    secrets_env = (ROOT / ".env.secrets.example").read_text(encoding="utf-8")
    script = (DEPLOY / "trade.sh").read_text(encoding="utf-8")

    assert "TIMESCALE_DSN=" not in public_env
    assert "TRADE_TIMESCALE_DSN=" not in public_env
    # A bot token can send as the bot and read what it receives; .env is
    # scp'd wholesale, so the token belongs with the other credentials.
    assert "TELEGRAM_BOT_TOKEN=" not in public_env
    assert "TELEGRAM_BOT_TOKEN=" in secrets_env
    assert "TELEGRAM_CHAT_ID=" in public_env
    # The app password is referenced, never repeated: one edit rotates it
    # everywhere instead of three that can silently drift apart.
    assert (
        "TIMESCALE_DSN=postgresql://quant_app:${POSTGRES_APP_PASSWORD}@localhost:5432/quant"
    ) in secrets_env
    assert (
        "TRADE_TIMESCALE_DSN=postgresql://quant_app:${POSTGRES_APP_PASSWORD}"
        "@quant_timescaledb:5432/quant"
    ) in secrets_env
    assert "REPLACE_WITH_POSTGRES_APP_PASSWORD" not in secrets_env
    assert "\nIBKR_HOST=\n" in secrets_env
    assert "IBKR_HOST=127.0.0.1" not in secrets_env
    assert "host.docker.internal" in secrets_env

    preflight = script.index('echo "Checking TimescaleDB schema revision')
    replacement = script.index('docker rm "${container}"')
    assert preflight < replacement
    # The last check before the old container goes: a revision mismatch must
    # stop the deploy here, not at the new container's startup.
    preflight_block = script[preflight:replacement]
    assert "from librae.db.schema import require_current_schema" in preflight_block
    assert "require_current_schema(cursor)" in preflight_block
    assert 'local trade_timescale_dsn="${TRADE_TIMESCALE_DSN:?' in script
    # The DSN reaches both containers by name: spelling it
    # `-e TIMESCALE_DSN="${trade_timescale_dsn}"` would put a password on a
    # world-readable command line. See the dedicated test below.
    assert 'TIMESCALE_DSN="${trade_timescale_dsn}" \\\n    docker run --rm' in script
    assert 'TIMESCALE_DSN="${trade_timescale_dsn}" \\\n    TELEGRAM_BOT_TOKEN=' in script
    assert script.count("-e TIMESCALE_DSN\n") == 1
    assert "        -e TIMESCALE_DSN \\\n" in script
    assert '--add-host "host.docker.internal:host-gateway"' in script
    # .env.secrets (shared infra secrets, e.g. TRADE_TIMESCALE_DSN) is sourced
    # into trade.sh's own shell; per-account credential files are not — those
    # are only ever passed to Docker via --env-file, never sourced.
    assert 'source "${PROJECT_ROOT}/.env.secrets"' in script
    assert 'CREDENTIAL_ARGS+=(--env-file "${credentials_file}")' in script
    assert '--filter "label=io.librae.managed=true"' in script
    # An empty "$@" is an unbound variable under `set -u` on Bash 3.2.
    assert '        ${@+"$@"} \\\n        -e TRADE_RUN_MODULE' in script
    assert "container_ready_file()" in script
    assert "container_ready_token()" in script
    assert "valid_ready_marker()" in script
    assert 'ready_file="${READY_FILE}"' in script
    assert script.count('container_ready_file "${container}"') == 4
    assert "cmd_inspect()" in script
    assert "cmd_restart()" in script
    assert 'stop_container "${container}" "${force}"' in script
    assert 'docker stop --signal TERM --time -1 "${container}"' in script
    assert 'docker kill --signal KILL "${container}"' in script
    assert '"${marker}" != "${previous_marker}"' in script


def test_remote_schema_path_matches_compose_source() -> None:
    script = (DEPLOY / "cloud_deploy.sh").read_text(encoding="utf-8")

    assert 'DEPLOY_TIMEOUT_SECONDS="${CLOUD_DEPLOY_TIMEOUT_SECONDS:-180}"' in script
    assert 'STAGE="file transfer"' in script
    assert 'STAGE="Compose startup"' in script
    assert 'STAGE="schema loading"' in script
    assert "Cloud deployment failed during ${STAGE}" in script
    assert 'rsync -az "${PROJECT_ROOT}/librae/db/timescale_init.sql"' in script
    assert '"${PROJECT_ROOT}/.env.secrets.example"' in script
    assert '"${PROJECT_ROOT}/.credentials"' not in script
    assert "${REMOTE_DIR}/librae/db/timescale_init.sql" in script
    assert "${REMOTE_DIR}/deploy/timescale_init.sql" not in script
    for variable in (
        "POSTGRES_PASSWORD",
        "POSTGRES_APP_PASSWORD",
        "POSTGRES_CONSOLE_PASSWORD",
    ):
        assert f"${{{variable}:?Set {variable} in .env.secrets}}" in script
    scp_block = script[script.index("scp -q") : script.index("scp -q") + 200]
    assert '"${PROJECT_ROOT}/.env"' in scp_block
    assert '"${PROJECT_ROOT}/.env.secrets.example"' in scp_block
    assert '"${PROJECT_ROOT}/.env.secrets"' not in scp_block
    assert "docker compose --env-file ../.env --env-file ../.env.secrets up" in script


def test_cloud_deploy_reports_the_failed_stage(tmp_path: Path) -> None:
    project = tmp_path / "project"
    script_dir = project / "deploy"
    script_dir.mkdir(parents=True)
    script = script_dir / "cloud_deploy.sh"
    shutil.copy2(DEPLOY / "cloud_deploy.sh", script)
    (project / ".env").write_text("", encoding="utf-8", newline="\n")
    (project / ".env.secrets").write_text(
        "\n".join(
            (
                "POSTGRES_PASSWORD=test",
                "POSTGRES_APP_PASSWORD=test",
                "POSTGRES_CONSOLE_PASSWORD=test",
            )
        ),
        encoding="utf-8",
        newline="\n",
    )
    fake_bin = project / "fake-bin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text("#!/usr/bin/env bash\nexit 17\n", encoding="utf-8", newline="\n")
    fake_ssh.chmod(0o755)

    result = subprocess.run(
        [
            _find_bash(),
            "-c",
            'PATH="$PWD/fake-bin:$PATH"; exec deploy/cloud_deploy.sh deployment-target',
        ],
        cwd=project,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 17
    assert "Cloud deployment failed during file transfer (exit 17)." in result.stderr


def test_reference_services_use_private_bindings_and_versioned_images() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))

    assert compose["services"]["timescaledb"]["image"] == "timescale/timescaledb:2.28.3-pg16"
    assert "127.0.0.1" in compose["services"]["timescaledb"]["ports"][0]


def test_database_roles_match_runtime_boundaries() -> None:
    from librae.config.env import DSN_ROLES

    schema = (ROOT / "librae/db/timescale_init.sql").read_text(encoding="utf-8")

    assert DSN_ROLES["LIBRAE_CONSOLE_DSN"][0] == "console_reader"
    # Grants name the schema the tables are created in, never a fixed one.
    assert "SCHEMA public" not in schema
    assert "'GRANT SELECT ON ALL TABLES IN SCHEMA %s TO console_reader'" in schema
    assert "'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %s TO quant_app'" in (
        schema
    )
    assert "INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %s TO console_reader" not in schema


def test_persisted_order_statuses_match_the_broker_orders_constraint() -> None:
    """Every status the engine can checkpoint has to satisfy the CHECK, or the
    durable store rejects the write on the recovery path that needs it most.

    Live tests run against the in-memory store, which has no constraint, so
    nothing else compares the two vocabularies.
    """
    from librae.live.state import TrackedOrder

    def literal_values(annotation: object) -> set[str]:
        """Collect every string a union of Literals and type aliases allows."""
        annotation = getattr(annotation, "__value__", annotation)
        args = get_args(annotation)
        if not args:
            return {annotation} if isinstance(annotation, str) else set()
        return set().union(*(literal_values(arg) for arg in args))

    schema = (ROOT / "librae/db/timescale_init.sql").read_text(encoding="utf-8")
    constraint = schema.partition("CONSTRAINT chk_broker_order_status CHECK (")[2]
    permitted = set(re.findall(r"'([a-z_]+)'", constraint.partition(")")[0]))

    declared = literal_values(get_type_hints(TrackedOrder)["status"])
    assert declared, "could not resolve the declared status values"
    assert declared <= permitted, sorted(declared - permitted)


def test_database_schema_does_not_embed_migrations() -> None:
    schema = (ROOT / "librae/db/timescale_init.sql").read_text(encoding="utf-8")

    assert r"\set ON_ERROR_STOP on" in schema
    assert "ALTER TABLE" not in schema
    assert "DROP INDEX" not in schema


def test_market_data_schema_keeps_complete_subscriptions_distinct() -> None:
    schema = (ROOT / "librae/db/timescale_init.sql").read_text(encoding="utf-8")

    assert "primary_subscriptions JSONB NOT NULL" in schema
    assert "jsonb_typeof(primary_subscriptions) = 'array'" in schema
    assert "jsonb_array_length(primary_subscriptions) = 0" in schema
    assert "jsonb_array_length(primary_subscriptions) = jsonb_array_length(symbols)" in schema
    assert "data_source_by_symbol JSONB NOT NULL" in schema
    assert "jsonb_typeof(data_source_by_symbol) = 'object'" in schema
    assert (
        "ON run_bars (run_id, symbol, ts, available_at, open, high, low, close, volume)\n"
        "    NULLS NOT DISTINCT;" in schema
    )
    assert "volume          DOUBLE PRECISION," in schema
    assert "available_at    TIMESTAMPTZ NOT NULL" in schema
    assert "chk_run_bars_available_at CHECK (available_at >= ts)" in schema
    assert "CREATE TABLE IF NOT EXISTS ohlcv" not in schema

    seed = (ROOT / "librae/db/seed_fake_data.sql").read_text(encoding="utf-8")
    assert "date_trunc('hour', NOW()) - INTERVAL '14 days'" in seed

    workflow = (ROOT / ".github/workflows/trade-image.yml").read_text(encoding="utf-8")
    assert "Verify run bars keep each version once" in workflow
    assert "assert write_run_bars(run_id, subscription, replay) == 0" in workflow
    assert "assert write_run_bars(run_id, subscription, revised) == 1" in workflow
    assert 'assert load_run_bars(run_id)["close"].tolist() == [102.0]' in workflow


def test_backtest_cache_identity_is_separate_from_config_hash() -> None:
    schema = (ROOT / "librae/db/timescale_init.sql").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/trade-image.yml").read_text(encoding="utf-8")

    assert "backtest_revision TEXT" in schema
    assert "backtest_cache_key VARCHAR(32)" in schema
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_backtest_runs_cache_key" in schema
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_backtest_runs_config_hash" not in schema
    assert (
        workflow.count(
            "(run_id, strategy_name, symbols, timeframe, primary_subscriptions, config_hash,"
        )
        == 2
    )
    assert "(run_id, strategy, symbols, timeframe, config_hash," not in workflow


def test_image_build_uses_explicit_strategy_context() -> None:
    script = (DEPLOY / "build_push.sh").read_text(encoding="utf-8")
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")

    assert 'STRATEGY_SOURCE="${TRADE_STRATEGY_PATH:?Set TRADE_STRATEGY_PATH' in script
    assert '--build-context "strategy_source=${STRATEGY_SOURCE}"' in script
    assert "COPY --from=strategy_source . strategies/" in dockerfile


def test_timescaledb_has_enlarged_shm() -> None:
    # Docker's 64MB /dev/shm default makes parallel-worker queries fail with
    # a misleading "No space left on device"; the compose file must raise it.
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["services"]["timescaledb"]["shm_size"] == "1g"


def _cloud_deploy_project(tmp_path: Path, env_body: str) -> Path:
    """A minimal project tree whose ssh/scp are stubs that fail if reached."""
    project = tmp_path / "project"
    script_dir = project / "deploy"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY / "cloud_deploy.sh", script_dir / "cloud_deploy.sh")
    (project / ".env").write_text(env_body, encoding="utf-8", newline="\n")
    (project / ".env.secrets").write_text(
        "\n".join(
            (
                "POSTGRES_PASSWORD=test",
                "POSTGRES_APP_PASSWORD=test",
                "POSTGRES_CONSOLE_PASSWORD=test",
            )
        ),
        encoding="utf-8",
        newline="\n",
    )
    fake_bin = project / "fake-bin"
    fake_bin.mkdir()
    for tool in ("ssh", "scp", "rsync"):
        stub = fake_bin / tool
        stub.write_text("#!/usr/bin/env bash\nexit 17\n", encoding="utf-8", newline="\n")
        stub.chmod(0o755)
    return project


def _run_cloud_deploy(project: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            _find_bash(),
            "-c",
            'PATH="$PWD/fake-bin:$PATH"; exec deploy/cloud_deploy.sh deployment-target',
        ],
        cwd=project,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_cloud_deploy_refuses_to_sync_an_env_holding_secrets(tmp_path: Path) -> None:
    # .env is scp'd wholesale, so a secret parked here reaches every host that
    # syncs — the exact way a bot token once survived the .env/.env.secrets split.
    project = _cloud_deploy_project(
        tmp_path,
        "\n".join(
            (
                "TSDB_BIND=127.0.0.1",
                "TELEGRAM_CHAT_ID=12345",
                "TELEGRAM_BOT_TOKEN=8000:AAsecretvalue",
                "BINANCE_API_SECRET=another-secret",
            )
        ),
    )

    result = _run_cloud_deploy(project)

    assert result.returncode == 1
    assert "TELEGRAM_BOT_TOKEN" in result.stderr
    assert "BINANCE_API_SECRET" in result.stderr
    # Key names only — the check must not echo the value it is protecting.
    assert "AAsecretvalue" not in result.stderr + result.stdout
    assert "another-secret" not in result.stderr + result.stdout
    # It aborts before the first transfer, not after.
    assert "file transfer" not in result.stderr


def test_cloud_deploy_preflight_allows_a_clean_env(tmp_path: Path) -> None:
    # Non-secret keys pass, including a commented-out secret, an empty
    # assignment, and an image digest whose value contains "sha256:".
    project = _cloud_deploy_project(
        tmp_path,
        "\n".join(
            (
                "TSDB_BIND=127.0.0.1",
                "TELEGRAM_CHAT_ID=12345",
                "# TELEGRAM_BOT_TOKEN=not-set-here",
                "TELEGRAM_BOT_TOKEN=",
                "TRADE_IMAGE_REF=ghcr.io/user/quant-trade@sha256:abc",
            )
        ),
    )

    result = _run_cloud_deploy(project)

    # Reaches the transfer stage (where the stubbed ssh fails) instead of
    # being stopped by the preflight.
    assert "Cloud deployment failed during file transfer (exit 17)." in result.stderr
    assert "Refusing to sync" not in result.stderr


# ---------------------------------------------------------------------------
# librae.config.env is the one declaration; templates and guards must agree
# ---------------------------------------------------------------------------


def _assigned_names(path: Path) -> set[str]:
    """KEY= lines, including commented-out ``# KEY=`` placeholders."""
    text = path.read_text(encoding="utf-8")
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", text, flags=re.M))


def test_env_templates_declare_exactly_the_registry() -> None:
    assert _assigned_names(ROOT / ".env.example") == {
        v.name for v in ENV_VARS if v.where is Where.ENV
    }
    assert _assigned_names(ROOT / ".env.secrets.example") == {
        v.name for v in ENV_VARS if v.where is Where.SECRETS
    }


def test_no_deploy_script_puts_a_secret_on_the_docker_command_line() -> None:
    """`-e NAME=value` publishes the value to every local user.

    /proc/<pid>/cmdline is world-readable, so a password spelled into the
    argument list is readable by anyone with a shell on the host. Passing
    `-e NAME` makes Docker read it from the calling script's environment
    instead, which only the same user and root can read. It is not about
    `docker inspect`: for `docker run` the value reaches Config.Env either
    way, as it does with --env-file.

    Every script under deploy/ is checked, not only the one that had the
    defect first: `docker exec` in the backup and restore scripts had it too.
    """
    # PGPASSWORD is libpq's own variable rather than one librae declares, so
    # the registry cannot know it. It carries the password of the role that
    # owns every table, which is why it is worth naming here by hand.
    checked = SECRET_NAMES | {"PGPASSWORD"}
    offenders: dict[str, list[str]] = {}

    for path in sorted(DEPLOY.glob("*.sh")):
        inline = set(re.findall(r"-e ([A-Z][A-Z0-9_]*)=", path.read_text(encoding="utf-8")))
        if inline & checked:
            offenders[path.name] = sorted(inline & checked)

    assert not offenders, offenders


def test_account_credential_template_holds_no_shared_secret() -> None:
    """A per-account file must not carry a value that is one per deployment.

    Accounts are copied one per file; a shared password copied in with them
    would exist in as many files as there are accounts, and rotating it would
    mean finding every one.
    """
    names = _assigned_names(ROOT / ".env.credentials.example")

    assert names == {
        v.name
        for v in ENV_VARS
        if v.where is Where.SECRETS and v.name.startswith(("BINANCE_", "SHIOAJI_", "IBKR_"))
    }


def test_pip_scaffold_template_is_a_declared_subset_without_deploy_settings() -> None:
    names = _assigned_names(ROOT / "librae/_scaffold/env.example")

    assert names <= set(DECLARED)
    assert "TSDB_BIND" not in names
    assert "TIMESCALE_DSN" in names


def test_cloud_deploy_preflight_matches_every_declared_secret_and_nothing_else() -> None:
    # The shell cannot import the registry, so it keys off name suffixes; this
    # pins that heuristic to the declaration in both directions.
    script = (DEPLOY / "cloud_deploy.sh").read_text(encoding="utf-8")
    alternation = re.search(r"\*\(([A-Z_|]+)\)=\.'", script)
    assert alternation, "cloud_deploy.sh credential preflight grep not found"
    pattern = re.compile(rf"^[A-Za-z_][A-Za-z0-9_]*({alternation.group(1)})$")

    for var in ENV_VARS:
        assert bool(pattern.match(var.name)) is var.secret, var.name


def test_cloud_deploy_preflight_suffixes_are_the_registry_suffixes() -> None:
    from librae.config.env import SECRET_NAME_SUFFIXES

    script = (DEPLOY / "cloud_deploy.sh").read_text(encoding="utf-8")
    alternation = re.search(r"\*\(([A-Z_|]+)\)=\.'", script)
    assert alternation

    assert alternation.group(1) == "|".join(SECRET_NAME_SUFFIXES)


def _check_image_arguments(*extra: str, mode: str = "sim") -> list[str]:
    return ["check-image", "account-main", "USD", "smoke", mode, *extra]


def test_check_image_runs_only_the_database_free_check_without_network_or_credentials(
    tmp_path: Path,
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'d' * 64}"
    config_file = tmp_path / "strategy.yaml"
    config_file.write_text("strategy: {}\n", encoding="utf-8")

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        arguments=_check_image_arguments("--config", str(config_file)),
        # No TRADE_TIMESCALE_DSN anywhere: the check must not need one.
        extra_env={"TRADE_TIMESCALE_DSN": ""},
    )

    assert result.returncode == 0, result.stderr
    runs = [call for call in docker_calls if call.startswith("run ")]
    assert len(runs) == 1
    run = runs[0]
    assert run.startswith("run --rm -i --network none ")
    assert f"-v {config_file}:/app/deployment/config.yaml:ro" in run
    assert "-e TRADE_CONFIG_PATH=/app/deployment/config.yaml" in run
    assert "-e TRADE_RUN_MODULE=strategies.smoke.run" in run
    assert "-e TRADE_ACCOUNT_ID=account-main" in run
    assert "-e TRADE_CURRENCY=USD" in run
    assert "-e TRADE_MODE=sim" in run
    # The check is streamed on stdin, so it asks nothing of the image's librae.
    assert run.endswith(f"{image_reference} python -")
    assert "-m librae" not in run
    assert (tmp_path / "docker-state.check-stdin").read_text(encoding="utf-8") == (
        check_script.source()
    )
    assert "--check-live-credentials" not in run
    assert "--env-file" not in run
    assert "TIMESCALE_DSN" not in run
    assert not any(call.startswith(("rm ", "stop ", "ps ")) for call in docker_calls)


def _librae_check_call(image_reference: str) -> str:
    return (
        f"librae-check run --rm --network none {image_reference} python -c <librae-check> "
        f"{check_script.required('REQUIRED_SCHEMA_REVISION')} "
        f"{check_script.required('REQUIRED_DEPLOY_PROTOCOL')}"
    )


@pytest.mark.parametrize("command", ["check-image", "start"])
def test_the_installed_librae_is_checked_offline_before_the_configuration(
    tmp_path: Path, command: str
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'c' * 64}"
    arguments = _check_image_arguments() if command == "check-image" else None

    result, docker_calls = _run_trade_script(
        tmp_path, image_reference=image_reference, arguments=arguments
    )

    assert result.returncode == 0, result.stderr
    librae_check = docker_calls.index(_librae_check_call(image_reference))
    configuration_check = next(
        index for index, call in enumerate(docker_calls) if call.startswith("run --rm -i ")
    )
    assert librae_check < configuration_check
    assert (tmp_path / "docker-state.librae-check").read_text(encoding="utf-8") == (
        check_script.librae_check_source()
    )
    assert "Librae revision" not in result.stdout


@pytest.mark.parametrize("command", ["check-image", "start"])
def test_an_incompatible_librae_stops_before_any_other_check(tmp_path: Path, command: str) -> None:
    failure = "Incompatible image: its librae has schema revision 13 and deploy protocol none"
    arguments = _check_image_arguments() if command == "check-image" else None

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'c' * 64}",
        arguments=arguments,
        all_containers="quant_smoke-main",
        extra_env={"FAKE_LIBRAE_CHECK_FAILURE": failure},
    )

    assert result.returncode != 0
    assert failure in result.stderr
    assert not any(call.startswith(("run ", "rm ", "stop ")) for call in docker_calls)


def test_check_image_uses_the_packaged_config_without_a_config_flag(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'e' * 64}",
        arguments=_check_image_arguments(),
    )

    assert result.returncode == 0, result.stderr
    run = next(call for call in docker_calls if call.startswith("run "))
    assert "-e TRADE_CONFIG_PATH=/app/strategies/smoke/config.yaml" in run
    assert "/app/deployment/config.yaml" not in run


def test_check_image_fails_with_the_reasons_the_check_printed(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'f' * 64}",
        arguments=_check_image_arguments(mode="live"),
        extra_env={"FAKE_CHECK_FAILURE": "strategy.description must be a non-empty string"},
    )

    assert result.returncode != 0
    assert "strategy.description must be a non-empty string" in result.stderr
    assert "Image check passed." not in result.stdout
    assert not any(call.startswith("run -d ") for call in docker_calls)


def test_check_image_refuses_a_mutable_tag_before_docker(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=None,
        arguments=_check_image_arguments("--image", "registry.example/librae-trade:latest"),
    )

    assert result.returncode != 0
    assert "must be digest-qualified" in result.stderr
    assert docker_calls == []


@pytest.mark.parametrize("image_present", [False, True])
def test_check_image_pulls_the_digest_only_when_it_is_not_local(
    tmp_path: Path, image_present: bool
) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'9' * 64}"

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=None,
        arguments=_check_image_arguments("--image", image_reference),
        image_present=image_present,
    )

    assert result.returncode == 0, result.stderr
    pulled = any(call.startswith(f"pull -q {image_reference}") for call in docker_calls)
    assert pulled is not image_present


def test_check_image_takes_no_credentials_and_does_not_check_live_credentials(
    tmp_path: Path,
) -> None:
    refused, refused_calls = _run_trade_script(
        tmp_path / "refused",
        image_reference=f"registry.example/librae-trade@sha256:{'a' * 64}",
        arguments=_check_image_arguments("--credentials", str(tmp_path / "absent.env")),
    )
    live, live_calls = _run_trade_script(
        tmp_path / "live",
        image_reference=f"registry.example/librae-trade@sha256:{'b' * 64}",
        arguments=_check_image_arguments(mode="live"),
    )

    assert refused.returncode != 0
    assert "Unknown check-image option: --credentials" in refused.stderr
    assert refused_calls == []
    assert live.returncode == 0, live.stderr
    run = next(call for call in live_calls if call.startswith("run "))
    assert "-e TRADE_MODE=live" in run
    assert "--check-live-credentials" not in run


def test_check_image_refuses_a_mode_start_does_not_run(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'1' * 64}",
        arguments=_check_image_arguments(mode="backtest"),
    )

    assert result.returncode != 0
    assert "mode must be 'sim' or 'live'" in result.stderr
    assert docker_calls == []


def test_start_runs_the_shared_check_before_the_database_check(tmp_path: Path) -> None:
    image_reference = f"registry.example/librae-trade@sha256:{'3' * 64}"
    credentials_file = tmp_path / "account-main.env"
    credentials_file.write_text("IBKR_HOST=gateway\n", encoding="utf-8")

    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=image_reference,
        mode="live",
        credentials_file=credentials_file,
    )

    assert result.returncode == 0, result.stderr
    runs = [call for call in docker_calls if call.startswith("run --rm ")]
    assert len(runs) == 2
    configuration_check, schema_check = runs
    assert configuration_check.endswith("python - --check-live-credentials")
    assert "--network none" in configuration_check
    assert f"--env-file {credentials_file}" in configuration_check
    assert "-e TRADE_MODE=live" in configuration_check
    assert "python -c" in schema_check
    assert "-e TIMESCALE_DSN" in schema_check
    assert docker_calls.index(configuration_check) < docker_calls.index(schema_check)


def test_start_stops_before_the_database_when_the_shared_check_fails(tmp_path: Path) -> None:
    result, docker_calls = _run_trade_script(
        tmp_path,
        image_reference=f"registry.example/librae-trade@sha256:{'4' * 64}",
        all_containers="quant_smoke-main",
        extra_env={"FAKE_CHECK_FAILURE": "strategy.description must be a non-empty string"},
    )

    assert result.returncode != 0
    assert "strategy.description" in result.stderr
    assert len([c for c in docker_calls if c.startswith("run --rm ")]) == 1
    assert not any(call.startswith(("rm ", "run -d ")) for call in docker_calls)


def test_the_check_is_streamed_to_the_image_and_needs_nothing_else_on_the_host(
    tmp_path: Path,
) -> None:
    """trade.sh is installed alone on a deployment target, and old images lack the check."""
    image_reference = f"registry.example/librae-trade@sha256:{'c' * 64}"

    check, check_calls = _run_trade_script(
        tmp_path / "check",
        image_reference=image_reference,
        arguments=_check_image_arguments(),
    )
    start, start_calls = _run_trade_script(tmp_path / "start", image_reference=image_reference)

    for result, calls, root in (
        (check, check_calls, tmp_path / "check"),
        (start, start_calls, tmp_path / "start"),
    ):
        assert result.returncode == 0, result.stderr
        assert [path.name for path in root.iterdir() if path.is_dir()] == ["deploy"]
        run = next(call for call in calls if call.startswith("run --rm -i "))
        assert " -v " not in run
        assert "-m librae" not in run
        stdin = (root / "docker-state.check-stdin").read_text(encoding="utf-8")
        assert stdin == check_script.source()


def test_check_image_runs_the_streamed_check_against_the_selected_config(
    tmp_path: Path,
) -> None:
    strategies = tmp_path / "image" / "strategies"
    (strategies / "smoke").mkdir(parents=True)
    (strategies / "__init__.py").write_text("", encoding="utf-8")
    (strategies / "smoke" / "__init__.py").write_text("", encoding="utf-8")
    (strategies / "smoke" / "run.py").write_text("", encoding="utf-8")
    config_body = "strategy:\n  account:\n    account_id: account-main\n    currency: USD\n"
    described = tmp_path / "described.yaml"
    described.write_text(
        "strategy:\n  description: Trades one future.\n" + config_body[len("strategy:\n") :],
        encoding="utf-8",
    )
    bare = tmp_path / "bare.yaml"
    bare.write_text(config_body, encoding="utf-8")
    environment = {
        "FAKE_RUN_CHECK": "1",
        "FAKE_PYTHON": sys.executable,
        "FAKE_PYTHONPATH": str(tmp_path / "image"),
    }
    image_reference = f"registry.example/librae-trade@sha256:{'e' * 64}"

    passed, _ = _run_trade_script(
        tmp_path / "passed",
        image_reference=image_reference,
        arguments=_check_image_arguments("--config", str(described)),
        extra_env=environment,
    )
    refused, _ = _run_trade_script(
        tmp_path / "refused",
        image_reference=image_reference,
        arguments=_check_image_arguments("--config", str(bare)),
        extra_env=environment,
    )

    assert passed.returncode == 0, passed.stderr
    assert refused.returncode != 0
    assert "strategy.description must be a non-empty string" in refused.stderr
    assert "1 problem(s)" in refused.stderr


@pytest.mark.parametrize("name", ["TELEGRAM_CHAT_ID", "TELEGRAM_OPS_CHAT_ID", "NOTIFY_TZ"])
def test_trade_passes_each_notification_setting_from_the_host_env(name: str) -> None:
    """Unset on the host, each reaches the container empty, which means its default.

    Only the started run notifies; the image check sends nothing.
    """
    script = (DEPLOY / "trade.sh").read_text(encoding="utf-8")
    start = script[script.index("cmd_start() {") : script.index("cmd_inspect() {")]
    check = script[script.index("run_image_check() {") : script.index("cmd_start() {")]

    assert f'        -e {name}="${{{name}:-}}"\n' in start
    if name != "TELEGRAM_CHAT_ID":
        assert name not in check
    assert DECLARED[name].where is Where.ENV


# --- trade.sh backtest: one saved, verified backtest in the deployed image ---

_BACKTEST_IMAGE = f"registry.example/librae-trade@sha256:{'b' * 64}"
_IMAGE_ID = "sha256:" + "0" * 64


def _backtest_arguments(*extra: str) -> list[str]:
    return ["backtest", "smoke", "--start", "2024-01-01", "--end", "2024-06-30", *extra]


def _runner_arguments(*extra: str) -> str:
    return (
        f"--mode backtest --start 2024-01-01 --end 2024-06-30 --backtest-revision {_IMAGE_ID}"
        + "".join(f" {argument}" for argument in extra)
    )


def test_backtest_runs_the_checks_then_the_backtest_then_verifies_the_write(
    tmp_path: Path,
) -> None:
    result, calls = _run_trade_script(
        tmp_path, image_reference=_BACKTEST_IMAGE, arguments=_backtest_arguments()
    )

    assert result.returncode == 0, result.stderr
    assert "Backtest of smoke saved and verified." in result.stdout
    runs = [
        call for call in calls if call.startswith(("run ", "librae-check ", "backtest-verify "))
    ]
    assert len(runs) == 5
    librae_check, configuration_check, schema_check, backtest, verify = runs
    # A backtest requires the protocol that has its flags; start does not.
    assert librae_check == _librae_check_call(_BACKTEST_IMAGE).replace(
        f" {check_script.required('REQUIRED_DEPLOY_PROTOCOL')}",
        f" {check_script.required('REQUIRED_BACKTEST_PROTOCOL')}",
    )
    # A backtest binds no account, and the check knows the mode.
    assert configuration_check.startswith("run --rm -i --network none ")
    assert "-e TRADE_MODE=backtest" in configuration_check
    assert "-e TRADE_ACCOUNT_ID= " in configuration_check
    assert "-e TRADE_CURRENCY= " in configuration_check
    assert "--check-live-credentials" not in configuration_check
    assert "require_current_schema" in "\n".join(calls[calls.index(schema_check) :])
    assert backtest.startswith(
        "run --rm --name librae_backtest --network quant_network --memory 2g --memory-swap 2g "
    )
    assert f"--label io.librae.backtest_revision={_IMAGE_ID}" in backtest
    assert "io.librae.managed" not in backtest
    assert "--restart" not in backtest
    assert "LIBRAE_READY_FILE" not in backtest
    assert "TELEGRAM" not in backtest
    assert backtest.endswith(
        f"{_BACKTEST_IMAGE} python -m strategies.smoke.run {_runner_arguments()}"
    )
    # The check rebuilds the run from the runner's own arguments.
    assert verify == (
        "backtest-verify run --rm --network quant_network -e TIMESCALE_DSN "
        f"{_BACKTEST_IMAGE} python -c <backtest-verify> verify smoke - {_runner_arguments()}"
    )
    assert (tmp_path / "docker-state.backtest-verify").read_text(encoding="utf-8") == (
        check_script.backtest_verify_source()
    )


def test_backtest_passes_the_database_login_by_name_only(tmp_path: Path) -> None:
    result, calls = _run_trade_script(
        tmp_path, image_reference=_BACKTEST_IMAGE, arguments=_backtest_arguments()
    )

    assert result.returncode == 0, result.stderr
    assert not any("secret" in call for call in calls if not call.startswith("envnote "))
    notes = [call for call in calls if call.startswith("envnote ")]
    # Schema check, backtest and verification each receive it.
    assert len([note for note in notes if "quant_app:secret@" in note]) == 3


def test_backtest_forwards_config_credentials_memory_and_force(tmp_path: Path) -> None:
    config_file = tmp_path / "strategy.yaml"
    config_file.write_text("strategy: {}\n", encoding="utf-8")
    credentials_file = tmp_path / "market-db.env"
    credentials_file.write_text("MARKET_DB_DSN=postgresql://reader@db/market\n", encoding="utf-8")

    result, calls = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(
            "--config",
            str(config_file),
            "--credentials",
            str(credentials_file),
            "--memory",
            "6g",
            "--force",
        ),
    )

    assert result.returncode == 0, result.stderr
    configuration_check = next(call for call in calls if call.startswith("run --rm -i "))
    backtest = next(call for call in calls if "--name librae_backtest" in call)
    verify = next(
        call for call in calls if call.startswith("backtest-verify ") and " verify " in call
    )
    mount = f"-v {config_file}:/app/deployment/config.yaml:ro"
    runner = _runner_arguments("--config", "/app/deployment/config.yaml", "--force")
    assert "--memory 6g --memory-swap 6g" in backtest
    assert f"--env-file {credentials_file}" in backtest
    assert mount in backtest
    assert backtest.endswith(f"python -m strategies.smoke.run {runner}")
    assert mount in verify
    assert verify.endswith(f"verify smoke - {runner}")
    # The configuration check needs no credentials.
    assert "--env-file" not in configuration_check
    # The verification reads the platform database only.
    assert "--env-file" not in verify


def test_a_failed_backtest_is_reported_and_not_verified(tmp_path: Path) -> None:
    result, calls = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(),
        extra_env={"FAKE_BACKTEST_EXIT_CODE": "137"},
    )

    assert result.returncode != 0
    assert "Backtest of smoke failed with exit code 137" in result.stderr
    assert "larger --memory" in result.stderr
    assert not any(call.startswith("backtest-verify ") for call in calls)
    assert "saved and verified" not in result.stdout


def test_a_backtest_whose_write_does_not_verify_fails(tmp_path: Path) -> None:
    failure = "backtest_runs has no row with backtest_cache_key"

    result, _ = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(),
        extra_env={"FAKE_VERIFY_FAILURE": failure},
    )

    assert result.returncode != 0
    assert failure in result.stderr
    assert "saved and verified" not in result.stdout


def test_a_second_backtest_on_the_host_is_refused(tmp_path: Path) -> None:
    result, calls = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(),
        all_containers="librae_backtest",
    )

    assert result.returncode != 0
    assert "another backtest is running" in result.stderr
    assert not any("--name librae_backtest" in call for call in calls)


def test_an_incompatible_image_stops_a_backtest_before_it_runs(tmp_path: Path) -> None:
    failure = "Incompatible image: its librae has schema revision 15 and deploy protocol 0"

    result, calls = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(),
        extra_env={"FAKE_LIBRAE_CHECK_FAILURE": failure},
    )

    assert result.returncode != 0
    assert failure in result.stderr
    assert not any(call.startswith(("run ", "backtest-verify ")) for call in calls)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["backtest", "smoke", "--start", "2024-01-01"], "Usage: trade.sh backtest"),
        ([*_backtest_arguments()[:4], "--end", "2024-6-30"], "--end must be a date"),
        (
            [*_backtest_arguments()[:2], "--start", "2024-06-30", "--end", "2024-01-01"],
            "must be before",
        ),
        (_backtest_arguments("--memory", "lots"), "--memory must be a Docker size"),
        (
            ["backtest", "smoke", "--start", "2023-02-29", "--end", "2024-06-30"],
            "--start is not a calendar date",
        ),
        ([*_backtest_arguments()[:4], "--end", "2024-04-31"], "--end is not a calendar date"),
        (_backtest_arguments("--mode", "sim"), "Unknown backtest option: --mode"),
        (
            ["backtest", "not-a-package", "--start", "2024-01-01", "--end", "2024-06-30"],
            "strategy must be",
        ),
    ],
)
def test_backtest_refuses_bad_arguments_before_docker(
    tmp_path: Path, arguments: list[str], message: str
) -> None:
    result, calls = _run_trade_script(
        tmp_path, image_reference=_BACKTEST_IMAGE, arguments=arguments
    )

    assert result.returncode != 0
    assert message in result.stderr
    assert calls == []


def test_the_backtest_image_check_needs_no_account_or_description(tmp_path: Path) -> None:
    """Runs the streamed check as the image would, on a config with neither."""
    strategies = tmp_path / "image" / "strategies"
    (strategies / "smoke").mkdir(parents=True)
    for package in (strategies, strategies / "smoke"):
        (package / "__init__.py").write_text("", encoding="utf-8")
    (strategies / "smoke" / "run.py").write_text("", encoding="utf-8")
    bare = tmp_path / "bare.yaml"
    bare.write_text("strategy:\n  symbol: MU\n", encoding="utf-8")

    result, calls = _run_trade_script(
        tmp_path / "run",
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments("--config", str(bare)),
        extra_env={
            "FAKE_RUN_CHECK": "1",
            "FAKE_PYTHON": sys.executable,
            "FAKE_PYTHONPATH": str(tmp_path / "image"),
        },
    )

    assert result.returncode == 0, result.stderr
    assert any(call.startswith("backtest-verify ") for call in calls)


def test_a_leap_day_is_a_date(tmp_path: Path) -> None:
    result, _ = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=["backtest", "smoke", "--start", "2024-02-29", "--end", "2024-06-30"],
    )

    assert result.returncode == 0, result.stderr


def test_a_protocol_0_image_still_starts_and_checks_but_does_not_backtest(
    tmp_path: Path,
) -> None:
    """Deployments already running images without the backtest flags keep working."""
    environment = {"FAKE_LIBRAE_PROTOCOL": "0"}

    start, _ = _run_trade_script(
        tmp_path / "start", image_reference=_BACKTEST_IMAGE, extra_env=environment
    )
    check, _ = _run_trade_script(
        tmp_path / "check",
        image_reference=_BACKTEST_IMAGE,
        arguments=_check_image_arguments(),
        extra_env=environment,
    )
    backtest, backtest_calls = _run_trade_script(
        tmp_path / "backtest",
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments(),
        extra_env=environment,
    )

    assert start.returncode == 0, start.stderr
    assert check.returncode == 0, check.stderr
    assert backtest.returncode != 0
    assert "Incompatible image: deploy protocol 0" in backtest.stderr
    assert not any(call.startswith(("run ", "backtest-verify ")) for call in backtest_calls)


@pytest.mark.parametrize(
    ("previous", "expected"), [("run-1|2026-12-11T10:00:00+00:00", None), ("", "-")]
)
def test_a_forced_backtest_hands_the_earlier_run_to_the_verification(
    tmp_path: Path, previous: str, expected: str | None
) -> None:
    result, calls = _run_trade_script(
        tmp_path,
        image_reference=_BACKTEST_IMAGE,
        arguments=_backtest_arguments("--force"),
        extra_env={"FAKE_PREVIOUS_RUN": previous},
    )

    assert result.returncode == 0, result.stderr
    verify_calls = [call for call in calls if call.startswith("backtest-verify ")]
    assert len(verify_calls) == 2
    lookup, verify = verify_calls
    runner = _runner_arguments("--force")
    assert lookup.endswith(f"<backtest-verify> lookup smoke - {runner}")
    # The lookup runs before the backtest, the verification after it.
    backtest = next(call for call in calls if "--name librae_backtest" in call)
    assert calls.index(lookup) < calls.index(backtest) < calls.index(verify)
    assert verify.endswith(f"<backtest-verify> verify smoke {expected or previous} {runner}")


def test_a_backtest_without_force_looks_up_nothing(tmp_path: Path) -> None:
    result, calls = _run_trade_script(
        tmp_path, image_reference=_BACKTEST_IMAGE, arguments=_backtest_arguments()
    )

    assert result.returncode == 0, result.stderr
    assert not any(" lookup " in call for call in calls)


def test_start_checks_the_database_after_the_image_and_before_replacing_the_container() -> None:
    script = (DEPLOY / "trade.sh").read_text(encoding="utf-8")
    start = script[script.index("cmd_start() {") : script.index("cmd_inspect() {")]

    image_check = start.index('run_image_check "${image}"')
    database_check = start.index(
        'check_database_schema "${image}" "${network}" "${trade_timescale_dsn}"'
    )
    replacement = start.index('docker rm "${container}"')
    launch = start.index("docker run -d")
    assert image_check < database_check < replacement < launch
