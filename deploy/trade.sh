#!/usr/bin/env bash
# Supervise one account-specific sim or live trading container.
#
# Usage:
#   ./deploy/trade.sh start <deployment_id> <account_id> <currency> <strategy> \
#       [mode] [poll_seconds] [--config <path>] [--credentials <path>]... \
#       [--image <repository>@sha256:<digest>]
#   ./deploy/trade.sh check-image <account_id> <currency> <strategy> \
#       [mode] [--config <path>] [--image <repository>@sha256:<digest>]
#   ./deploy/trade.sh inspect <deployment_id>
#   ./deploy/trade.sh restart <deployment_id>
#   ./deploy/trade.sh halt <deployment_id>
#   ./deploy/trade.sh reset <deployment_id>     (reset the halt; outcome by alert)
#   ./deploy/trade.sh stop <deployment_id> [--force]
#   ./deploy/trade.sh stop --all [--force]
#   ./deploy/trade.sh backtest <strategy> --start <YYYY-MM-DD> --end <YYYY-MM-DD> \
#       [--config <path>] [--credentials <path>]... \
#       [--image <repository>@sha256:<digest>] [--memory <size>] [--force]
#   mode: sim (default, no real orders) | live (places real orders)
#   poll_seconds: seconds between poll cycles. Left out, the runner picks its
#       own default, a tenth of the timeframe within 5 to 300 seconds.
#
# Examples:
#   ./deploy/trade.sh start momentum-paper paper USD momentum
#   ./deploy/trade.sh start momentum-live ibkr_main USD momentum live 30 \
#       --config configs/ibkr-main.yaml \
#       --credentials .credentials/ibkr-main.env
#   ./deploy/trade.sh start momentum-paper paper USD momentum sim 60 \
#       --credentials .credentials/shioaji-data.env \
#       --credentials .credentials/market-db.env
#   ./deploy/trade.sh inspect momentum-live
#   ./deploy/trade.sh restart momentum-live
#   ./deploy/trade.sh halt momentum-live
#   ./deploy/trade.sh reset momentum-live
#   ./deploy/trade.sh stop momentum-live
#   ./deploy/trade.sh backtest momentum --start 2024-01-01 --end 2024-12-31 \
#       --credentials .credentials/market-db.env
#
# check-image runs the database-free checks in the image start would use, and
# starts no deployment. First it checks that the Librae installed in the image
# is one this script can drive (REQUIRED_SCHEMA_REVISION and
# REQUIRED_DEPLOY_PROTOCOL below) and prints its version. Then it runs the
# configuration check, Python embedded in this script and streamed to the
# image's interpreter, so this file is all a deployment target or a CI job
# needs. It takes start's account, currency, strategy, mode, --config and
# --image, and has no --credentials: the check container has no network and
# receives no credentials or DSN, and the check needs no TRADE_TIMESCALE_DSN,
# so a pull-request CI job can run it after pulling the pinned image. It
# fails, listing every problem, when the strategy module is missing, the
# config cannot be read, its strategy.account differs from the account and
# currency given, or sim or live mode has no strategy.description. start runs
# the same checks before it touches the database or replaces a container, and
# then checks the database's schema revision as the final gate.
#
# Strategy code comes from the immutable image selected by --image, else the
# TRADE_IMAGE_REF in the process environment, else TRADE_IMAGE_REF in .env (see
# build_push.sh); it is pulled only when not already present locally. An
# optional host config is mounted read-only and passed to the strategy's
# existing --config option.
#
# Containers join the Docker network named by TRADE_DOCKER_NETWORK (default
# quant_network; the process environment wins over .env). Each carries the
# label io.librae.credentials, the --credentials arguments exactly as given,
# in order and joined by commas (empty when none; a path containing a comma is
# refused), so a caller can compare it with the list it intends and restart on
# a difference.
#
# --credentials may be repeated, one Docker env file each, passed to Docker in
# the order given. Each file must hold only blank lines, `#` comments at column
# 0 and `NAME=value` lines with NAME at column 0, and no variable may be
# defined twice, within a file or across files; otherwise the start is refused,
# naming files, line numbers and variables, never a line or value. Live mode requires at
# least one; sim mode accepts the flag optionally, for brokers that require
# authentication even for read-only market data (e.g. Shioaji) and for logins
# the strategy reads from the environment. Copy .env.credentials.example to a
# file under the ignored .credentials/ directory on the machine that trades. Shioaji CA files remain under the
# ignored .secrets/ directory; a live run mounts the selected account's CA
# file and refuses to start without it, and a sim run never asks for one.
#
# A live run also mounts the named volume quant_<deployment_id>_halt, which
# holds its halt until `reset` clears it, so a restart, or a start that
# replaces the container, stays halted even when the state store never
# recorded the halt. Nothing here removes that volume. `halt` on such a run
# succeeds only once the engine has written the halt file there, within
# TRADE_HALT_TIMEOUT_SECONDS (default 30).
#
# backtest runs one strategy's backtest in the selected image and saves it to
# the database, then checks what was saved. It runs the same Librae,
# configuration and schema checks as start, requiring
# REQUIRED_BACKTEST_PROTOCOL, with mode backtest, which binds no account and
# needs no description. The run is a foreground `docker run --rm`
# named BACKTEST_CONTAINER, with no restart policy, readiness, halt or
# notifications, limited to --memory (default 2g, no swap); the fixed name
# lets one backtest run on a host at a time. The runner receives --mode
# backtest, --start, --end, --backtest-revision set to the image ID (the
# runtime revision a sim of the same image gets, so both carry the same
# strategy version), and --force to replace a run already saved under the same
# key. Afterwards a check in the same image rebuilds the run's configuration
# with Librae's build_run under the strategy's package name and fails unless
# backtest_runs has the row with that configuration's backtest_cache_key, its
# last bar lies in the window, run_bars holds bars for every symbol, and, with
# --force, it is not the run saved under that key before. A runner that builds
# its own configuration, ignores the window, the revision or --force, or saves
# nothing fails here. --credentials works as for start; a backtest that reads market data
# from a database names that login here.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
READY_FILE="/tmp/librae-ready"
# The ready marker lives on a tmpfs, which Docker mounts empty at every
# container start, restart-policy restarts included, so a previous runner's
# marker never reads as readiness of one still starting. Source: "When the
# container stops, the tmpfs mount is removed"
# (https://docs.docker.com/engine/storage/tmpfs/); observed empty after both
# an automatic and a manual restart on Docker Engine 29.4.0, 2026-09-26.
READY_MOUNT="/run/librae"
# A named volume, unlike the container's own filesystem, outlives the
# container: "Using a volume ensures that the data is persisted even if the
# container using it is removed"
# (https://docs.docker.com/engine/storage/volumes/).
HALT_MOUNT="/var/lib/librae"
START_TIMEOUT_SECONDS="${TRADE_START_TIMEOUT_SECONDS:-30}"
STOP_TIMEOUT_SECONDS="${TRADE_STOP_TIMEOUT_SECONDS:-90}"
HALT_TIMEOUT_SECONDS="${TRADE_HALT_TIMEOUT_SECONDS:-30}"
# Not quant_<deployment_id>, so no deployment can take the name, and not
# managed, so stop --all leaves a running backtest alone.
BACKTEST_CONTAINER="librae_backtest"
BACKTEST_MEMORY="2g"
# An image is compatible with this script when the Librae installed in it has
# - librae.db.schema.CURRENT_SCHEMA_REVISION equal to REQUIRED_SCHEMA_REVISION:
#   the runner refuses a database at any other revision, and start migrates
#   nothing;
# - librae.orchestration.live.DEPLOY_PROTOCOL, 0 when absent, at least
#   REQUIRED_DEPLOY_PROTOCOL for start and check-image, and at least
#   REQUIRED_BACKTEST_PROTOCOL for backtest: the runner then speaks the ready,
#   halt, signal and argument contract that subcommand uses. Each subcommand
#   requires only what it uses, so a new backtest flag does not refuse the
#   images sim and live deployments already run.
# Tests fail when the schema revision, or the higher of the two protocols,
# differs from the Librae beside this script.
REQUIRED_SCHEMA_REVISION=17
REQUIRED_DEPLOY_PROTOCOL=0
REQUIRED_BACKTEST_PROTOCOL=1

container_name() {
    local deployment_id="$1"
    echo "quant_${deployment_id}"
}

validate_deployment_id() {
    local deployment_id="$1"
    if [[ ! "${deployment_id}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
        echo "deployment_id must contain only letters, digits, '.', '_', or '-': ${deployment_id}" >&2
        exit 1
    fi
}

validate_account_id() {
    local account_id="$1"
    if [[ ! "${account_id}" =~ ^[A-Za-z0-9][A-Za-z0-9_.:-]*$ ]]; then
        echo "account_id must contain only letters, digits, '.', '_', ':', or '-': ${account_id}" >&2
        exit 1
    fi
}

validate_currency() {
    local currency="$1"
    if [[ ! "${currency}" =~ ^[A-Z][A-Z0-9]{1,11}$ ]]; then
        echo "currency must be an uppercase code, got: ${currency}" >&2
        exit 1
    fi
}

validate_strategy_name() {
    local strategy="$1"
    if [[ ! "${strategy}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        echo "strategy must be a Python package name, got: ${strategy}" >&2
        exit 1
    fi
}

validate_timeout() {
    local value="$1" name="$2"
    if [[ ! "${value}" =~ ^[1-9][0-9]*$ ]]; then
        echo "${name} must be a positive integer, got: ${value}" >&2
        exit 1
    fi
}

resolve_project_path() {
    local path="$1"
    if [[ "${path}" != /* && ! "${path}" =~ ^[A-Za-z]:[\\/] ]]; then
        path="${PROJECT_ROOT}/${path}"
    fi
    printf '%s\n' "${path}"
}

read_env_file_value() {
    local file="$1" key="$2"
    awk -v key="${key}" '
        {
            sub(/\r$/, "")
            prefix = key "="
            if (index($0, prefix) == 1) {
                print substr($0, length(prefix) + 1)
                exit
            }
        }
    ' "${file}"
}

# The first non-empty value of a variable across the given env files, which
# env_file_problems has already shown to define it at most once.
read_env_files_value() {
    local key="$1" file value
    shift
    for file in "$@"; do
        value="$(read_env_file_value "${file}" "${key}")"
        if [[ -n "${value}" ]]; then
            printf '%s\n' "${value}"
            return 0
        fi
    done
}

# Problems that make the given env files unsafe to hand to `docker run
# --env-file`, one per line; nothing is printed for a clean set. Docker trims
# leading whitespace, reads a bare `NAME` from the caller's environment (which
# here holds .env.secrets), and lets the last of two definitions win, so the
# files are held to one strict form: each line is blank, a `#` comment at
# column 0, or `NAME=value` with NAME at column 0, and no variable is defined
# twice, within a file or across files. Only file names, line numbers and
# variable names are printed, never a line, so a secret pasted in the wrong
# shape cannot reach the output.
env_file_problems() {
    awk '
        {
            sub(/\r$/, "")
            if ($0 ~ /^[ \t]*$/ || $0 ~ /^#/) {
                next
            }
            if ($0 ~ /^[A-Za-z_][A-Za-z0-9_]*=/) {
                key = substr($0, 1, index($0, "=") - 1)
                if (key in seen) {
                    if (!(key in reported)) {
                        reported[key] = 1
                        repeated = repeated (repeated == "" ? "" : ", ") key
                    }
                } else {
                    seen[key] = 1
                }
                next
            }
            printf "%s: line %d is not blank, a # comment, or NAME=value\n", FILENAME, FNR
        }
        END {
            if (repeated != "") {
                print "variable defined more than once: " repeated
            }
        }
    ' "$@"
}

# Resolve the --credentials files given and refuse a missing or unsafe one.
# Sets CREDENTIAL_FILES (the resolved paths) and CREDENTIAL_ARGS (one
# --env-file per file, in order) for the caller.
resolve_credential_files() {
    CREDENTIAL_FILES=()
    CREDENTIAL_ARGS=()
    local credentials_file credentials_problems
    [[ $# -gt 0 ]] || return 0
    for credentials_file in "$@"; do
        credentials_file="$(resolve_project_path "${credentials_file}")"
        if [[ ! -f "${credentials_file}" ]]; then
            echo "Credential file not found: ${credentials_file}" >&2
            exit 1
        fi
        CREDENTIAL_FILES+=("${credentials_file}")
        CREDENTIAL_ARGS+=(--env-file "${credentials_file}")
    done

    credentials_problems="$(env_file_problems "${CREDENTIAL_FILES[@]}")"
    if [[ -n "${credentials_problems}" ]]; then
        echo "Credential files cannot be used:" >&2
        echo "${credentials_problems}" >&2
        exit 1
    fi
}

container_exists() {
    local container="$1"
    docker ps -a --format '{{.Names}}' | grep -Fxq "${container}"
}

container_status() {
    docker inspect --format '{{.State.Status}}' "$1"
}

container_running() {
    [[ "$(docker inspect --format '{{.State.Running}}' "$1")" == "true" ]]
}

container_ready_file() {
    local container="$1" ready_file
    ready_file="$(
        docker inspect \
            --format '{{ index .Config.Labels "io.librae.ready_file" }}' \
            "${container}"
    )"
    if [[ -z "${ready_file}" || "${ready_file}" == "<no value>" ]]; then
        ready_file="${READY_FILE}"
    fi
    printf '%s\n' "${ready_file}"
}

container_ready_token() {
    local container="$1" ready_token
    ready_token="$(
        docker inspect \
            --format '{{ index .Config.Labels "io.librae.ready_token" }}' \
            "${container}"
    )"
    if [[ "${ready_token}" == "<no value>" ]]; then
        ready_token=""
    fi
    printf '%s\n' "${ready_token}"
}

valid_ready_marker() {
    local marker="$1" ready_token="$2"
    local marker_body generation
    generation="${marker##*:}"
    marker_body="${marker%:*}"
    if [[ ! "${generation}" =~ ^[0-9a-f]{32}$ ]]; then
        return 1
    fi
    if [[ -n "${ready_token}" ]]; then
        [[ "${marker_body}" == "${ready_token}:"* \
            && -n "${marker_body#"${ready_token}:"}" ]]
        return
    fi
    [[ -n "${marker_body}" ]]
}

wait_until_stopped() {
    local container="$1"
    local deadline=$((SECONDS + STOP_TIMEOUT_SECONDS))
    while container_running "${container}"; do
        if (( SECONDS >= deadline )); then
            echo "${container} did not stop within ${STOP_TIMEOUT_SECONDS}s." >&2
            echo "Inspect it, then retry with --force." >&2
            return 1
        fi
        sleep 1
    done
}

stop_container() {
    local container="$1" force="${2:-false}"
    if ! container_running "${container}"; then
        return 0
    fi
    if [[ "${force}" == "true" ]]; then
        docker kill --signal KILL "${container}" >/dev/null
        return 0
    fi
    docker stop --signal TERM --time -1 "${container}" >/dev/null &
    local stop_pid=$!
    if wait_until_stopped "${container}"; then
        wait "${stop_pid}"
        return 0
    fi
    kill "${stop_pid}" 2>/dev/null || true
    wait "${stop_pid}" 2>/dev/null || true
    return 1
}

wait_until_ready() {
    local container="$1" previous_marker="${2:-}"
    local initial_restart_count deadline status restart_count marker ready_file ready_token
    local confirmed_state confirmed_status confirmed_restart_count
    ready_file="$(container_ready_file "${container}")"
    ready_token="$(container_ready_token "${container}")"
    initial_restart_count="$(docker inspect --format '{{.RestartCount}}' "${container}")"
    deadline=$((SECONDS + START_TIMEOUT_SECONDS))
    while true; do
        status="$(container_status "${container}")"
        restart_count="$(docker inspect --format '{{.RestartCount}}' "${container}")"
        if [[ "${status}" == "running" ]]; then
            marker=""
            if marker="$(docker exec "${container}" cat "${ready_file}" 2>/dev/null)" \
                && valid_ready_marker "${marker}" "${ready_token}" \
                && [[ "${marker}" != "${previous_marker}" ]]; then
                confirmed_state="$(
                    docker inspect \
                        --format '{{.State.Status}} {{.RestartCount}}' \
                        "${container}"
                )"
                confirmed_status="${confirmed_state%% *}"
                confirmed_restart_count="${confirmed_state##* }"
                if [[ "${confirmed_status}" == "running" \
                    && "${confirmed_restart_count}" == "${restart_count}" ]]; then
                    return 0
                fi
            fi
        fi
        if [[ "${status}" == "exited" || "${status}" == "dead" \
            || "${status}" == "restarting" || "${restart_count}" != "${initial_restart_count}" ]]; then
            echo "${container} failed before becoming ready (status=${status}, restarts=${restart_count})." >&2
            docker logs --tail 50 "${container}" >&2 || true
            return 1
        fi
        if (( SECONDS >= deadline )); then
            echo "${container} did not become ready within ${START_TIMEOUT_SECONDS}s." >&2
            docker logs --tail 50 "${container}" >&2 || true
            return 1
        fi
        sleep 1
    done
}

validate_existing_binding() {
    local container="$1" label="$2" expected="$3"
    local actual
    actual="$(
        docker inspect \
            --format "{{ index .Config.Labels \"io.librae.${label}\" }}" \
            "${container}"
    )"
    if [[ "${actual}" != "${expected}" ]]; then
        echo "deployment_id is already bound to ${label}=${actual}; expected ${expected}" >&2
        echo "Stop the old deployment before reusing its id for a different binding." >&2
        exit 1
    fi
}

# Select the immutable trade image from the first argument (the --image
# value, possibly empty), else TRADE_IMAGE_REF, pull it only when it is not
# local, and print what was selected. Sets SELECTED_IMAGE and
# SELECTED_RUNTIME_REVISION for the caller.
select_trade_image() {
    local image="" image_source="TRADE_IMAGE_REF"
    local requested_image="${TRADE_IMAGE_REF:-}"
    if [[ -n "${1:-}" ]]; then
        requested_image="${1:-}"
        image_source="--image"
    fi
    if [[ -n "${requested_image}" ]]; then
        if [[ ! "${requested_image}" =~ ^[^[:space:]]+@sha256:[0-9a-f]{64}$ ]]; then
            echo "${image_source} must be digest-qualified: <repository>@sha256:<64 hex>" >&2
            exit 1
        fi
        image="${requested_image}"
        # A digest names exact bytes, so a local copy is the selected image and
        # needs no registry access; only a missing one is pulled.
        if docker image inspect "${image}" >/dev/null 2>&1; then
            echo "Using local trade image ${image}"
        else
            echo "Pulling immutable trade image ${image}..."
            docker pull -q "${image}" >/dev/null
        fi
    else
        if [[ -n "${TRADE_IMAGE:-}" ]]; then
            echo "TRADE_IMAGE is a publish repository, not a deployable reference." >&2
        fi
        echo "Set TRADE_IMAGE_REF to the digest printed by build_push.sh." >&2
        exit 1
    fi

    local runtime_revision
    runtime_revision="$(
        docker image inspect \
            --format '{{.Id}}' \
            "${image}"
    )"
    if [[ -z "${runtime_revision}" ]]; then
        echo "Cannot resolve runtime revision from selected image: ${image}" >&2
        exit 1
    fi
    echo "Selected trade image: ${image}"
    echo "Runtime revision: ${runtime_revision}"
    SELECTED_IMAGE="${image}"
    SELECTED_RUNTIME_REVISION="${runtime_revision}"
}

# Run in the image, with no network, by check_image_librae. It reads what is
# installed rather than image labels, which a caller-owned Dockerfile can leave
# wrong; the version and the commit come from the package metadata (the commit
# only for an install from Git). read exits non-zero at the end of the
# here-document, which is where it stops reading.
IFS= read -r -d '' LIBRAE_CHECK_PY <<'LIBRAE_PY' || true
import importlib
import json
import sys
from importlib import metadata

required_schema, required_protocol = (int(value) for value in sys.argv[1:3])


def constant(module, name, absent):
    try:
        return getattr(importlib.import_module(module), name, absent)
    except ImportError as exc:
        print(f"Cannot import {module}: {exc}", file=sys.stderr)
        return None


try:
    distribution = metadata.distribution("librae")
except metadata.PackageNotFoundError:
    sys.exit("Librae is not installed in the image; rebuild it with Librae installed.")
direct_url = json.loads(distribution.read_text("direct_url.json") or "{}")
commit = (direct_url.get("vcs_info") or {}).get("commit_id")
print(f"Installed librae {distribution.version}" + (f", commit {commit}" if commit else ""))

schema = constant("librae.db.schema", "CURRENT_SCHEMA_REVISION", None)
# A Librae from before the constant speaks protocol 0.
protocol = constant("librae.orchestration.live", "DEPLOY_PROTOCOL", 0)
if schema != required_schema or type(protocol) is not int or protocol < required_protocol:
    schema = "none" if schema is None else schema
    protocol = "none" if protocol is None else protocol
    sys.exit(
        f"Incompatible image: its librae has schema revision {schema} and deploy "
        f"protocol {protocol}; this trade.sh requires schema revision "
        f"{required_schema} and deploy protocol >= {required_protocol}. Rebuild the image "
        f"with a librae commit that has schema revision {required_schema} and deploy "
        f"protocol >= {required_protocol}."
    )
LIBRAE_PY

# Check that the Librae installed in the image meets REQUIRED_SCHEMA_REVISION
# and the deploy protocol given (default REQUIRED_DEPLOY_PROTOCOL), and print
# its version.
check_image_librae() {
    local image="$1" required_protocol="${2:-${REQUIRED_DEPLOY_PROTOCOL}}"
    echo "Checking Librae in ${image}..."
    docker run --rm --network none "${image}" \
        python -c "${LIBRAE_CHECK_PY}" "${REQUIRED_SCHEMA_REVISION}" "${required_protocol}"
}

# Check, from the image on the given network, that the database is at the
# schema revision the image's Librae requires.
check_database_schema() {
    local image="$1" network="$2" timescale_dsn="$3"
    echo "Checking TimescaleDB schema revision from ${image} on ${network}..."
    # WHY the DSN is passed by name only: the assignment in front of the
    # command puts it in this script's environment for Docker to read, so it
    # never reaches /proc/<pid>/cmdline, which every local user can read. The
    # DSN embeds POSTGRES_APP_PASSWORD, so `-e NAME=value` would publish that
    # password to anyone with a shell here. This does not change what
    # `docker inspect` shows -- the value lands in Config.Env either way, and
    # so would --env-file -- so do not fold it back into the argument list.
    TIMESCALE_DSN="${timescale_dsn}" \
    docker run --rm \
        --network "${network}" \
        -e TIMESCALE_DSN \
        "${image}" \
        python -c '
import os

import psycopg2
from librae.db.schema import require_current_schema

connection = psycopg2.connect(os.environ["TIMESCALE_DSN"])
try:
    with connection.cursor() as cursor:
        require_current_schema(cursor)
finally:
    connection.close()
'
}

# Run the database-free configuration check in the image: strategy module
# present, config readable, account and currency matching the deployment,
# description written for sim and live. The Python below is streamed to the
# image's interpreter on stdin, so this script stays the only file a
# deployment target needs and the check does not depend on the Librae version
# the image carries; it imports only the standard library and PyYAML. The
# container has no network. Extra arguments after the seventh go to
# `docker run` ahead of the image (config mount, credentials); a seventh
# argument of "true" also checks the live broker credentials those carry.
run_image_check() {
    local image="$1" strategy="$2" container_config="$3" account_id="$4"
    local currency="$5" mode="$6" check_credentials="$7"
    shift 7
    local check_args=()
    if [[ "${check_credentials}" == "true" ]]; then
        check_args+=(--check-live-credentials)
    fi
    docker run --rm -i \
        --network none \
        ${@+"$@"} \
        -e TRADE_RUN_MODULE="strategies.${strategy}.run" \
        -e TRADE_CONFIG_PATH="${container_config}" \
        -e TRADE_ACCOUNT_ID="${account_id}" \
        -e TRADE_CURRENCY="${currency}" \
        -e TRADE_MODE="${mode}" \
        "${image}" \
        python - "${check_args[@]+"${check_args[@]}"}" <<'PY'
"""Pre-start check of a strategy image's configuration, with no database.

Runs inside the image that will trade and reads its inputs from the
environment:

- ``TRADE_RUN_MODULE``: the strategy's runner module, e.g. ``strategies.x.run``
- ``TRADE_CONFIG_PATH``: the strategy config file the runner will read
- ``TRADE_ACCOUNT_ID``, ``TRADE_CURRENCY``: the account the deployment binds
  to; a backtest binds none, so it needs neither
- ``TRADE_MODE``: ``backtest``, ``sim`` or ``live``

It lists every problem it finds and exits non-zero, so one run reports all of
them.

This text is embedded in ``deploy/trade.sh`` and streamed to the image's
interpreter on stdin, so ``trade.sh`` stays the one file a deployment target
needs and the check does not depend on which Librae version the image carries;
images built before it existed are checked the same way. It therefore imports
only the standard library and PyYAML, never ``librae``; keep it that way.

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
    if mode == "backtest":
        # A backtest binds no account: the config's own account is the one it
        # simulates, and it needs no description.
        return problems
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
    names = ["TRADE_RUN_MODULE", "TRADE_CONFIG_PATH", "TRADE_MODE"]
    if environ.get("TRADE_MODE") != "backtest":
        names[2:2] = ["TRADE_ACCOUNT_ID", "TRADE_CURRENCY"]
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
        account_id=environ.get("TRADE_ACCOUNT_ID", ""),
        currency=environ.get("TRADE_CURRENCY", ""),
        mode=mode,
    )
    if live_credentials and mode == "live":
        problems += live_credential_problems(environ)
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trade.sh check-image",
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
    raise SystemExit(main())
PY
}

cmd_check_image() {
    local usage="Usage: trade.sh check-image <account_id> <currency> <strategy> [mode] [--config <path>] [--image <repository>@sha256:<digest>]"
    local account_id="${1:?${usage}}"
    local currency="${2:?${usage}}"
    local strategy="${3:?${usage}}"
    shift 3

    local mode="sim"
    if [[ $# -gt 0 && "${1}" != --* ]]; then
        mode="$1"
        shift
    fi

    local config_file="" image_flag=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --config)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                config_file="$2"
                shift 2
                ;;
            --image)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                image_flag="$2"
                shift 2
                ;;
            *)
                echo "Unknown check-image option: $1" >&2
                echo "${usage}" >&2
                exit 1
                ;;
        esac
    done

    if [[ "${mode}" != "sim" && "${mode}" != "live" ]]; then
        echo "mode must be 'sim' or 'live', got: ${mode}" >&2
        exit 1
    fi
    validate_account_id "${account_id}"
    validate_currency "${currency}"
    validate_strategy_name "${strategy}"

    local container_config="/app/strategies/${strategy}/config.yaml"
    local config_mount_args=()
    if [[ -n "${config_file}" ]]; then
        config_file="$(resolve_project_path "${config_file}")"
        if [[ ! -f "${config_file}" ]]; then
            echo "Strategy config file not found: ${config_file}" >&2
            exit 1
        fi
        container_config="/app/deployment/config.yaml"
        config_mount_args+=(-v "${config_file}:${container_config}:ro")
    fi

    select_trade_image "${image_flag}"
    check_image_librae "${SELECTED_IMAGE}"
    echo "Checking strategy configuration in ${SELECTED_IMAGE}..."
    run_image_check "${SELECTED_IMAGE}" "${strategy}" "${container_config}" \
        "${account_id}" "${currency}" "${mode}" false \
        "${config_mount_args[@]+"${config_mount_args[@]}"}"
    echo "Image check passed."
}

cmd_start() {
    local usage="Usage: trade.sh start <deployment_id> <account_id> <currency> <strategy> [mode] [poll_seconds] [--config <path>] [--credentials <path>]... [--image <repository>@sha256:<digest>]"
    local deployment_id="${1:?${usage}}"
    local account_id="${2:?${usage}}"
    local currency="${3:?${usage}}"
    local strategy="${4:?${usage}}"
    shift 4

    local mode="sim"
    local poll_seconds=""
    if [[ $# -gt 0 && "${1}" != --* ]]; then
        mode="$1"
        shift
    fi
    if [[ $# -gt 0 && "${1}" != --* ]]; then
        poll_seconds="$1"
        shift
    fi

    local config_file=""
    local credentials_given=()
    local image_flag=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --config)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                config_file="$2"
                shift 2
                ;;
            --credentials)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                if [[ -z "$2" || "$2" == *,* ]]; then
                    echo "--credentials must be a non-empty path without a comma, got: $2" >&2
                    exit 1
                fi
                credentials_given+=("$2")
                shift 2
                ;;
            --image)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                image_flag="$2"
                shift 2
                ;;
            *)
                echo "Unknown start option: $1" >&2
                echo "${usage}" >&2
                exit 1
                ;;
        esac
    done

    if [[ "${mode}" != "sim" && "${mode}" != "live" ]]; then
        echo "mode must be 'sim' or 'live', got: ${mode}" >&2
        exit 1
    fi
    validate_deployment_id "${deployment_id}"
    validate_account_id "${account_id}"
    validate_currency "${currency}"
    validate_strategy_name "${strategy}"
    validate_timeout "${START_TIMEOUT_SECONDS}" "TRADE_START_TIMEOUT_SECONDS"
    validate_timeout "${STOP_TIMEOUT_SECONDS}" "TRADE_STOP_TIMEOUT_SECONDS"

    local container
    container="$(container_name "${deployment_id}")"
    local ready_file="${READY_MOUNT}/ready"
    local ready_token="${deployment_id}-$(date +%s)-$$-${RANDOM}-${RANDOM}"
    local trade_timescale_dsn="${TRADE_TIMESCALE_DSN:?Set TRADE_TIMESCALE_DSN in .env.secrets}"

    local credential_args=()
    # The arguments as given, never content: lets a caller compare them with
    # the files it intends and recreate the container when the selection
    # changes.
    local credentials_label=""
    if [[ ${#credentials_given[@]} -gt 0 ]]; then
        credentials_label="$(IFS=,; printf '%s' "${credentials_given[*]}")"
    fi
    # Docker network the containers join; it must already exist.
    local network="${TRADE_DOCKER_NETWORK:-quant_network}"
    local secret_mount_args=()
    local host_args=()
    if [[ "${mode}" == "live" && ${#credentials_given[@]} -eq 0 ]]; then
        echo "live mode requires --credentials <account-env-file>" >&2
        exit 1
    fi
    # sim mode accepts --credentials too (optional): brokers that require
    # authentication even for read-only market data (e.g. ShioajiAdapter)
    # have no other safe way to reach sim mode. --env-file is the same
    # mechanism live mode already uses -- values only ever reach the
    # container's process environment via Docker, never sourced as shell
    # code in this script.
    if [[ ${#credentials_given[@]} -gt 0 ]]; then
        resolve_credential_files "${credentials_given[@]}"
        local credentials_files=("${CREDENTIAL_FILES[@]}")
        credential_args=("${CREDENTIAL_ARGS[@]}")

        local ibkr_host
        ibkr_host="$(read_env_files_value "IBKR_HOST" "${credentials_files[@]}")"
        if [[ "${ibkr_host}" == "host.docker.internal" ]]; then
            host_args+=(--add-host "host.docker.internal:host-gateway")
        fi

        local shioaji_api_key
        shioaji_api_key="$(read_env_files_value "SHIOAJI_API_KEY" "${credentials_files[@]}")"
        # Only a live run activates the certificate: a sim run builds no order
        # adapter, so a mount there would be inert and a stale SHIOAJI_CA_PATH
        # in the credentials bundle would block a data-only run for nothing.
        if [[ "${mode}" == "live" && -n "${shioaji_api_key}" ]]; then
            local shioaji_ca_path
            shioaji_ca_path="$(read_env_files_value "SHIOAJI_CA_PATH" "${credentials_files[@]}")"
            if [[ "${shioaji_ca_path}" != .secrets/* || "${shioaji_ca_path}" == *..* ]]; then
                echo "SHIOAJI_CA_PATH must be a relative path under .secrets/" >&2
                exit 1
            fi
            local shioaji_ca_file="${PROJECT_ROOT}/${shioaji_ca_path}"
            if [[ ! -f "${shioaji_ca_file}" ]]; then
                echo "Shioaji CA file not found: ${shioaji_ca_file}" >&2
                exit 1
            fi
            secret_mount_args+=(-v "${shioaji_ca_file}:/app/${shioaji_ca_path}:ro")
        fi
    fi

    local container_config="/app/strategies/${strategy}/config.yaml"
    local config_mount_args=()
    local runner_config_args=()
    if [[ -n "${config_file}" ]]; then
        config_file="$(resolve_project_path "${config_file}")"
        if [[ ! -f "${config_file}" ]]; then
            echo "Strategy config file not found: ${config_file}" >&2
            exit 1
        fi
        container_config="/app/deployment/config.yaml"
        config_mount_args+=(-v "${config_file}:${container_config}:ro")
        runner_config_args+=(--config "${container_config}")
    fi

    local image runtime_revision
    select_trade_image "${image_flag}"
    image="${SELECTED_IMAGE}"
    runtime_revision="${SELECTED_RUNTIME_REVISION}"

    check_image_librae "${image}"
    echo "Checking strategy configuration in ${image}..."
    run_image_check "${image}" "${strategy}" "${container_config}" \
        "${account_id}" "${currency}" "${mode}" true \
        "${credential_args[@]+"${credential_args[@]}"}" \
        "${config_mount_args[@]+"${config_mount_args[@]}"}"

    check_database_schema "${image}" "${network}" "${trade_timescale_dsn}"

    if container_exists "${container}"; then
        validate_existing_binding "${container}" "account_id" "${account_id}"
        validate_existing_binding "${container}" "currency" "${currency}"
        validate_existing_binding "${container}" "strategy" "${strategy}"
        validate_existing_binding "${container}" "mode" "${mode}"
    fi

    if [[ "${mode}" == "live" ]]; then
        local legacy_container legacy_managed
        while IFS= read -r legacy_container; do
            [[ -z "${legacy_container}" ]] && continue
            legacy_managed="$(
                docker inspect \
                    --format '{{ index .Config.Labels "io.librae.managed" }}' \
                    "${legacy_container}"
            )"
            if [[ "${legacy_managed}" != "true" ]]; then
                echo "legacy live container ${legacy_container} has no account binding" >&2
                echo "Stop it explicitly before starting account-specific live deployments." >&2
                exit 1
            fi
        done < <(
            docker ps \
                --filter "name=quant_live_" \
                --format '{{.Names}}'
        )

        local conflicting_container
        while IFS= read -r conflicting_container; do
            if [[ -n "${conflicting_container}" && "${conflicting_container}" != "${container}" ]]; then
                echo "account_id ${account_id} is already owned by live deployment ${conflicting_container}" >&2
                exit 1
            fi
        done < <(
            docker ps \
                --filter "label=io.librae.managed=true" \
                --filter "label=io.librae.mode=live" \
                --filter "label=io.librae.account_id=${account_id}" \
                --format '{{.Names}}'
        )
    fi

    # The DSN and the bot token are named here and assigned in front of
    # `docker run` below, for the reason given at the preflight run above. A
    # chat id and a time zone name a destination or a presentation rather
    # than an identity, so they stay inline.
    local env_args=(
        -e TIMESCALE_DSN
        -e TELEGRAM_BOT_TOKEN
        -e TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
        -e TELEGRAM_OPS_CHAT_ID="${TELEGRAM_OPS_CHAT_ID:-}"
        -e NOTIFY_TZ="${NOTIFY_TZ:-}"
        -e LIBRAE_READY_FILE="${ready_file}"
        -e LIBRAE_READY_TOKEN="${ready_token}"
    )
    local halt_args=()
    if [[ "${mode}" == "live" ]]; then
        halt_args=(
            -v "${container}_halt:${HALT_MOUNT}"
            -e LIBRAE_HALT_FILE="${HALT_MOUNT}/halt"
        )
    fi
    if container_exists "${container}"; then
        echo "Stopping existing ${container}..."
        stop_container "${container}"
        docker rm "${container}" >/dev/null
    fi

    local poll_args=()
    local poll_label="default"
    if [[ -n "${poll_seconds}" ]]; then
        poll_args=(--poll-seconds "${poll_seconds}")
        poll_label="${poll_seconds}s"
    fi

    echo "Starting ${container}: account=${account_id}, currency=${currency}, strategy=${strategy}, mode=${mode}, poll=${poll_label}"

    TIMESCALE_DSN="${trade_timescale_dsn}" \
    TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}" \
    docker run -d \
        --name "${container}" \
        --network "${network}" \
        --restart unless-stopped \
        --tmpfs "${READY_MOUNT}" \
        --label "io.librae.managed=true" \
        --label "io.librae.deployment_id=${deployment_id}" \
        --label "io.librae.account_id=${account_id}" \
        --label "io.librae.currency=${currency}" \
        --label "io.librae.strategy=${strategy}" \
        --label "io.librae.mode=${mode}" \
        --label "io.librae.runtime_revision=${runtime_revision}" \
        --label "io.librae.ready_file=${ready_file}" \
        --label "io.librae.ready_token=${ready_token}" \
        --label "io.librae.credentials=${credentials_label}" \
        "${credential_args[@]+"${credential_args[@]}"}" \
        "${env_args[@]}" \
        "${halt_args[@]+"${halt_args[@]}"}" \
        "${config_mount_args[@]+"${config_mount_args[@]}"}" \
        "${secret_mount_args[@]+"${secret_mount_args[@]}"}" \
        "${host_args[@]+"${host_args[@]}"}" \
        "${image}" \
        python -m "strategies.${strategy}.run" \
        --mode "${mode}" \
        "${poll_args[@]+"${poll_args[@]}"}" \
        --runtime-revision "${runtime_revision}" \
        "${runner_config_args[@]+"${runner_config_args[@]}"}"

    wait_until_ready "${container}" ""
    echo "Ready. Logs: docker logs -f ${container}"
}

cmd_inspect() {
    local deployment_id="${1:?Usage: trade.sh inspect <deployment_id>}"
    validate_deployment_id "${deployment_id}"
    local container
    container="$(container_name "${deployment_id}")"
    if ! container_exists "${container}"; then
        echo "${container} not found." >&2
        return 1
    fi

    local account_id currency status restart_count process_id exit_code reason ready run_id phase
    local ready_file ready_token marker_body
    account_id="$(docker inspect --format '{{ index .Config.Labels "io.librae.account_id" }}' "${container}")"
    currency="$(docker inspect --format '{{ index .Config.Labels "io.librae.currency" }}' "${container}")"
    status="$(container_status "${container}")"
    restart_count="$(docker inspect --format '{{.RestartCount}}' "${container}")"
    process_id="$(docker inspect --format '{{.State.Pid}}' "${container}")"
    exit_code="$(docker inspect --format '{{.State.ExitCode}}' "${container}")"
    reason="$(docker inspect --format '{{.State.Error}}' "${container}")"
    ready_file="$(container_ready_file "${container}")"
    ready_token="$(container_ready_token "${container}")"
    if [[ "${ready_file}" != "${READY_MOUNT}/"* ]]; then
        echo "${deployment_id} was created before restart-safe readiness; run trade.sh start to adopt it." >&2
    fi
    ready="false"
    run_id=""
    if [[ "${status}" == "running" ]]; then
        if run_id="$(docker exec "${container}" cat "${ready_file}" 2>/dev/null)" \
            && valid_ready_marker "${run_id}" "${ready_token}"; then
            ready="true"
            marker_body="${run_id%:*}"
            if [[ -n "${ready_token}" ]]; then
                marker_body="${marker_body#"${ready_token}:"}"
            fi
            run_id="${marker_body}"
        fi
    fi

    if [[ "${ready}" != "true" && "${restart_count}" != "0" ]]; then
        phase="failed"
    else
        case "${status}" in
            running)    [[ "${ready}" == "true" ]] && phase="running" || phase="starting" ;;
            created)    phase="starting" ;;
            restarting) phase="failed" ;;
            exited)     [[ "${exit_code}" == "0" ]] && phase="stopped" || phase="failed" ;;
            dead)       phase="failed" ;;
            *)          phase="unknown" ;;
        esac
    fi
    if [[ "${status}" == "running" || "${status}" == "created" ]]; then
        exit_code=""
    fi
    if [[ "${process_id}" == "0" ]]; then
        process_id=""
    fi

    printf '%s\n' \
        "deployment_id=${deployment_id}" \
        "account_id=${account_id}" \
        "currency=${currency}" \
        "phase=${phase}" \
        "run_id=${run_id}" \
        "process_id=${process_id}" \
        "exit_code=${exit_code}" \
        "restart_count=${restart_count}" \
        "reason=${reason}"
}

read_ready_marker() {
    local container="$1" marker_file marker="" ready_file
    ready_file="$(container_ready_file "${container}")"
    if container_running "${container}"; then
        docker exec "${container}" cat "${ready_file}" 2>/dev/null || true
        return 0
    fi
    marker_file="$(mktemp)"
    if docker cp "${container}:${ready_file}" "${marker_file}" >/dev/null 2>&1; then
        marker="$(cat "${marker_file}")"
    fi
    rm -f -- "${marker_file}"
    printf '%s\n' "${marker}"
}

cmd_restart() {
    local deployment_id="${1:?Usage: trade.sh restart <deployment_id>}"
    validate_deployment_id "${deployment_id}"
    validate_timeout "${START_TIMEOUT_SECONDS}" "TRADE_START_TIMEOUT_SECONDS"
    validate_timeout "${STOP_TIMEOUT_SECONDS}" "TRADE_STOP_TIMEOUT_SECONDS"
    local container
    container="$(container_name "${deployment_id}")"
    if ! container_exists "${container}"; then
        echo "${container} not found." >&2
        return 1
    fi
    validate_existing_binding "${container}" "managed" "true"

    local previous_marker
    previous_marker="$(read_ready_marker "${container}")"
    stop_container "${container}"
    docker start "${container}" >/dev/null
    wait_until_ready "${container}" "${previous_marker}"
    cmd_inspect "${deployment_id}"
}

# Send the runner of a ready, managed deployment the named signal, or refuse.
signal_ready_runner() {
    local deployment_id="$1" signal_name="$2"
    validate_deployment_id "${deployment_id}"
    local container status ready_file ready_token marker refused
    container="$(container_name "${deployment_id}")"
    if ! container_exists "${container}"; then
        echo "${container} not found." >&2
        return 1
    fi
    refused="${container} is not ready; nothing was signalled. Retry once inspect reports phase=running."
    # Not validate_existing_binding: its advice to stop would leave resting
    # orders working, which neither a halt nor its reset wants.
    if [[ "$(docker inspect --format '{{ index .Config.Labels "io.librae.managed" }}' \
        "${container}")" != "true" ]]; then
        echo "${deployment_id} is not a managed deployment; nothing was signalled." >&2
        return 1
    fi
    # The runner publishes readiness only after installing its signal
    # handlers. Before that, the container's PID 1 would drop the signal.
    status="$(cmd_inspect "${deployment_id}")"
    ready_file="$(container_ready_file "${container}")"
    ready_token="$(container_ready_token "${container}")"
    marker="$(docker exec "${container}" cat "${ready_file}" 2>/dev/null)" || marker=""
    if ! grep -Fxq "phase=running" <<<"${status}" \
        || ! valid_ready_marker "${marker}" "${ready_token}"; then
        echo "${refused}" >&2
        return 1
    fi
    # Signal the runner from inside, not with `docker kill`: after
    # `docker kill --signal USR1` the unless-stopped policy did not restart
    # the container's next exit, while a signal sent through `docker exec`
    # left it restarting (Docker Engine 29.4.0, observed 2026-09-26).
    # The signal is sent only while the validated marker is still in place:
    # a container that restarted since has an empty tmpfs, and its new PID 1
    # would drop the signal before installing its handler. A crash after the
    # check takes this exec'd process with it: the kernel kills every process
    # in a PID namespace whose init exits (pid_namespaces(7)).
    if ! docker exec "${container}" python -c \
        'import os, signal, sys; from pathlib import Path; ready = Path(sys.argv[2]).read_text(encoding="utf-8").strip() == sys.argv[3]; os.kill(1, signal.Signals[sys.argv[1]]) if ready else sys.exit(1)' \
        "${signal_name}" "${ready_file}" "${marker}" >/dev/null 2>&1; then
        echo "${refused}" >&2
        return 1
    fi
}

# The halt file the runner was started with, empty for one without (sim).
# The template prints only that variable: Config.Env also holds secrets.
container_halt_file() {
    local entry
    entry="$(
        docker inspect \
            --format '{{range .Config.Env}}{{if eq (index (split . "=") 0) "LIBRAE_HALT_FILE"}}{{println .}}{{end}}{{end}}' \
            "$1"
    )" || return 1
    printf '%s\n' "${entry#LIBRAE_HALT_FILE=}"
}

# Poll from outside the runner: the file is on a volume that outlives the
# process, so a container that restarted since the signal still answers once
# it runs again, and a failed exec in between is just another miss.
wait_for_halt_file() {
    local container="$1" halt_file="$2"
    local deadline=$((SECONDS + HALT_TIMEOUT_SECONDS))
    until docker exec "${container}" test -e "${halt_file}" >/dev/null 2>&1; do
        if (( SECONDS >= deadline )); then
            return 1
        fi
        sleep 1
    done
}

cmd_halt() {
    local deployment_id="${1:?Usage: trade.sh halt <deployment_id>}"
    validate_timeout "${HALT_TIMEOUT_SECONDS}" "TRADE_HALT_TIMEOUT_SECONDS"
    signal_ready_runner "${deployment_id}" SIGUSR1 || return 1
    local container halt_file
    local runbook="the 'halt file not written' row of 'Halt not persisted' in docs/guides/operational-runbook.md"
    container="$(container_name "${deployment_id}")"
    # A failed lookup must not read as sim, which would report success.
    if ! halt_file="$(container_halt_file "${container}")"; then
        echo "The halt was signalled to ${container}, but its persistence could not be confirmed: its halt file could not be looked up. See ${runbook}." >&2
        return 1
    fi
    if [[ -z "${halt_file}" ]]; then
        # Sim keeps a requested halt in memory only, so a restart drops it.
        echo "Halt requested for ${container}; it is in effect once the Manual Halt alert arrives. If the container restarts before that, run halt again."
        return 0
    fi
    # The engine writes the halt file as it takes the request, unless one is
    # there already; either way a restart from then on comes up halted.
    if ! wait_for_halt_file "${container}" "${halt_file}"; then
        echo "Halt signalled to ${container}, but its halt file ${halt_file} was not written within ${HALT_TIMEOUT_SECONDS}s, so a restart may not stay halted." >&2
        echo "If the log lines below say the halt file was not written, halting again only times out again: see ${runbook}. Otherwise run halt again once inspect reports phase=running." >&2
        docker logs --tail 50 "${container}" >&2 || true
        return 1
    fi
    echo "Halt requested for ${container} and its halt file is present, so a restart stays halted; it is in effect once the Manual Halt alert arrives."
}

cmd_reset() {
    local deployment_id="${1:?Usage: trade.sh reset <deployment_id>}"
    signal_ready_runner "${deployment_id}" SIGUSR2 || return 1
    echo "Halt reset requested for $(container_name "${deployment_id}"); the Halted resolved alert confirms it, or Halt Reset Refused gives the reason. If the container restarts before either, run reset again."
}

cmd_stop() {
    local force="false"
    if [[ "${*: -1}" == "--force" ]]; then
        force="true"
        set -- "${@:1:$(($# - 1))}"
    fi
    validate_timeout "${STOP_TIMEOUT_SECONDS}" "TRADE_STOP_TIMEOUT_SECONDS"

    if [[ "${1:-}" == "--all" ]]; then
        local containers=()
        local container
        while IFS= read -r container; do
            [[ -n "${container}" ]] && containers+=("${container}")
        done < <(
            docker ps -a \
                --filter "label=io.librae.managed=true" \
                --format '{{.Names}}'
        )
        if [[ ${#containers[@]} -eq 0 ]]; then
            echo "No trade containers found."
            return 0
        fi
        echo "Stopping all trade containers..."
        for container in "${containers[@]}"; do
            stop_container "${container}" "${force}"
        done
        echo "Done."
        return 0
    fi

    local deployment_id="${1:?Usage: trade.sh stop <deployment_id> [--force] | --all [--force]}"
    validate_deployment_id "${deployment_id}"
    local container
    container="$(container_name "${deployment_id}")"
    if container_exists "${container}"; then
        stop_container "${container}" "${force}"
        echo "Stopped ${container}."
    else
        echo "${container} not found." >&2
        return 1
    fi
}

# Run in the image, on the database network, by cmd_backtest before a --force
# run and after every run. read exits non-zero at the end of the
# here-document, which is where it stops reading.
IFS= read -r -d '' BACKTEST_VERIFY_PY <<'VERIFY_PY' || true
"""Check, around ``trade.sh backtest``, that the run saved what the platform reads.

Runs in the image that runs the backtest, on the database network, as
``python -c <this> <action> <strategy> <previous> <runner arguments>...``. It
rebuilds the run's configuration with the image's ``build_run`` under the
strategy's package name, so a runner that builds its own configuration,
ignores the revision, or saves nothing finds no row under that
configuration's ``backtest_cache_key``.

- ``lookup`` prints the run saved under that key, as ``<run_id>|<run_at>``,
  or nothing; ``trade.sh`` keeps it as ``previous`` before a ``--force`` run.
- ``verify`` fails unless a run is saved under the key, its last bar lies in
  the requested window, ``run_bars`` holds bars for every symbol, and, when
  ``previous`` is not ``-``, it is not that earlier run. Without ``--force`` an
  earlier identical run passes as a cache hit.
"""

import importlib.util
import sys
from datetime import UTC, datetime, timedelta


def _as_utc(value):
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def cache_key(strategy, runner_args):
    """The run's configuration and its backtest_cache_key, or a problem."""
    from librae.backtest.cache import build_backtest_cache_key
    from librae.orchestration.cli import build_run

    module = f"strategies.{strategy}.run"
    try:
        spec = importlib.util.find_spec(module)
    except ImportError:
        spec = None
    if spec is None or spec.origin is None:
        return None, None, f"missing strategy module: {module}"
    argv = sys.argv
    sys.argv = [spec.origin, *runner_args]
    try:
        config, options = build_run(strategy, spec.origin)
    finally:
        sys.argv = argv
    key = build_backtest_cache_key(config.config_hash, options.backtest_revision)
    return config, key, None


def verify(strategy, runner_args, *, previous, find_run, count_bars):
    """Problems with the saved backtest, or an empty list and a summary line.

    ``find_run(key)`` returns the run saved under ``key`` as a mapping with
    ``run_id``, ``run_at``, ``started_at`` and ``ended_at``, or None;
    ``previous`` is the ``lookup`` output before a ``--force`` run, or ``-``.
    """
    config, key, problem = cache_key(strategy, runner_args)
    if problem is not None:
        return [problem], ""
    run = find_run(key)
    if run is None:
        return [
            f"backtest_runs has no row with backtest_cache_key {key} (config_hash "
            f"{config.config_hash}). The runner must take its config from "
            f"build_run({strategy!r}, __file__) and pass options.backtest_revision to "
            "save_strategy_results."
        ], ""
    run_id = run["run_id"]
    problems = []
    if previous != "-":
        previous_id, _, previous_run_at = previous.partition("|")
        if run_id == previous_id and _as_utc(run["run_at"]) <= _as_utc(previous_run_at):
            problems.append(
                f"--force was given, but run {run_id} saved before this backtest is still the "
                "one under this key: the runner must pass options.replace_existing to "
                "save_strategy_results."
            )
    window_start = _as_utc(config.start)
    window_end = _as_utc(config.end) + timedelta(days=1)
    ended_at = run.get("ended_at")
    if ended_at is None or not window_start <= _as_utc(ended_at) < window_end:
        problems.append(
            f"run {run_id} ends at {ended_at}, outside the requested window {config.start} to "
            f"{config.end}: the runner must read config.start and config.end."
        )
    bars = count_bars(run_id)
    missing = [symbol for symbol in config.symbols if not bars.get(symbol)]
    if missing:
        problems.append(
            f"run {run_id} has no run_bars for {missing}; save it with "
            "save_strategy_results(..., store_bars=True), and rerun with --force when an "
            "earlier run under this key was saved without bars."
        )
    if problems:
        return problems, ""
    counts = ", ".join(f"{symbol}={bars[symbol]}" for symbol in config.symbols)
    return [], f"run_id={run_id} backtest_cache_key={key} run_bars: {counts}"


def main():
    from librae.db import get_conn

    def find_run(key):
        with get_conn() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT run_id, run_at, started_at, ended_at FROM backtest_runs "
                "WHERE backtest_cache_key = %s ORDER BY run_at DESC LIMIT 1",
                (key,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return dict(zip(("run_id", "run_at", "started_at", "ended_at"), row, strict=True))

    def count_bars(run_id):
        with get_conn() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT symbol, count(*) FROM run_bars WHERE run_id = %s GROUP BY symbol",
                (run_id,),
            )
            return dict(cursor.fetchall())

    action, strategy, previous, *runner_args = sys.argv[1:]
    if action == "lookup":
        _, key, problem = cache_key(strategy, runner_args)
        if problem is not None:
            print(problem, file=sys.stderr)
            return 1
        run = find_run(key)
        if run is not None:
            print(f"{run['run_id']}|{_as_utc(run['run_at']).isoformat()}")
        return 0
    problems, summary = verify(
        strategy, runner_args, previous=previous, find_run=find_run, count_bars=count_bars
    )
    if problems:
        print("backtest verification failed:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"Backtest saved: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
VERIFY_PY

validate_backtest_date() {
    local value="$1" name="$2" year month day days_in_month
    if [[ ! "${value}" =~ ^([0-9]{4})-([0-9]{2})-([0-9]{2})$ ]]; then
        echo "${name} must be a date, YYYY-MM-DD, got: ${value}" >&2
        exit 1
    fi
    year=$((10#${BASH_REMATCH[1]}))
    month=$((10#${BASH_REMATCH[2]}))
    day=$((10#${BASH_REMATCH[3]}))
    case "${month}" in
        1|3|5|7|8|10|12) days_in_month=31 ;;
        4|6|9|11) days_in_month=30 ;;
        2)
            if (( (year % 4 == 0 && year % 100 != 0) || year % 400 == 0 )); then
                days_in_month=29
            else
                days_in_month=28
            fi
            ;;
        *) days_in_month=0 ;;
    esac
    if (( day < 1 || day > days_in_month )); then
        echo "${name} is not a calendar date: ${value}" >&2
        exit 1
    fi
}

cmd_backtest() {
    local usage="Usage: trade.sh backtest <strategy> --start <YYYY-MM-DD> --end <YYYY-MM-DD> [--config <path>] [--credentials <path>]... [--image <repository>@sha256:<digest>] [--memory <size>] [--force]"
    local strategy="${1:?${usage}}"
    shift

    local start="" end="" config_file="" image_flag="" memory="${BACKTEST_MEMORY}" force="false"
    local credentials_given=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --start|--end|--config|--image|--memory)
                [[ $# -ge 2 ]] || { echo "${usage}" >&2; exit 1; }
                case "$1" in
                    --start) start="$2" ;;
                    --end) end="$2" ;;
                    --config) config_file="$2" ;;
                    --image) image_flag="$2" ;;
                    --memory) memory="$2" ;;
                esac
                shift 2
                ;;
            --credentials)
                [[ $# -ge 2 && -n "$2" ]] || { echo "${usage}" >&2; exit 1; }
                credentials_given+=("$2")
                shift 2
                ;;
            --force)
                force="true"
                shift
                ;;
            *)
                echo "Unknown backtest option: $1" >&2
                echo "${usage}" >&2
                exit 1
                ;;
        esac
    done

    validate_strategy_name "${strategy}"
    [[ -n "${start}" && -n "${end}" ]] || { echo "${usage}" >&2; exit 1; }
    validate_backtest_date "${start}" "--start"
    validate_backtest_date "${end}" "--end"
    if [[ ! "${start}" < "${end}" ]]; then
        echo "--start ${start} must be before --end ${end}" >&2
        exit 1
    fi
    if [[ ! "${memory}" =~ ^[1-9][0-9]*[kmg]$ ]]; then
        echo "--memory must be a Docker size such as 2g or 512m, got: ${memory}" >&2
        exit 1
    fi
    local trade_timescale_dsn="${TRADE_TIMESCALE_DSN:?Set TRADE_TIMESCALE_DSN in .env.secrets}"
    local network="${TRADE_DOCKER_NETWORK:-quant_network}"

    resolve_credential_files "${credentials_given[@]+"${credentials_given[@]}"}"
    local credential_args=("${CREDENTIAL_ARGS[@]+"${CREDENTIAL_ARGS[@]}"}")

    local container_config="/app/strategies/${strategy}/config.yaml"
    local config_mount_args=()
    local runner_config_args=()
    if [[ -n "${config_file}" ]]; then
        config_file="$(resolve_project_path "${config_file}")"
        if [[ ! -f "${config_file}" ]]; then
            echo "Strategy config file not found: ${config_file}" >&2
            exit 1
        fi
        container_config="/app/deployment/config.yaml"
        config_mount_args+=(-v "${config_file}:${container_config}:ro")
        runner_config_args+=(--config "${container_config}")
    fi

    local image backtest_revision
    select_trade_image "${image_flag}"
    image="${SELECTED_IMAGE}"
    backtest_revision="${SELECTED_RUNTIME_REVISION}"

    check_image_librae "${image}" "${REQUIRED_BACKTEST_PROTOCOL}"
    echo "Checking strategy configuration in ${image}..."
    run_image_check "${image}" "${strategy}" "${container_config}" "" "" backtest false \
        "${config_mount_args[@]+"${config_mount_args[@]}"}"
    check_database_schema "${image}" "${network}" "${trade_timescale_dsn}"

    if container_exists "${BACKTEST_CONTAINER}"; then
        echo "${BACKTEST_CONTAINER} exists: another backtest is running on this host." >&2
        echo "Wait for it to finish, or remove a stale one with: docker rm --force ${BACKTEST_CONTAINER}" >&2
        exit 1
    fi

    local runner_args=(
        --mode backtest
        --start "${start}"
        --end "${end}"
        --backtest-revision "${backtest_revision}"
        "${runner_config_args[@]+"${runner_config_args[@]}"}"
    )
    # A run --force must replace; without it an earlier run under the same key
    # is a cache hit and passes.
    local previous_run="-"
    if [[ "${force}" == "true" ]]; then
        runner_args+=(--force)
        echo "Looking up the run saved under this backtest's key..."
        previous_run="$(
            TIMESCALE_DSN="${trade_timescale_dsn}" \
            docker run --rm \
                --network "${network}" \
                -e TIMESCALE_DSN \
                "${config_mount_args[@]+"${config_mount_args[@]}"}" \
                "${image}" \
                python -c "${BACKTEST_VERIFY_PY}" lookup "${strategy}" - "${runner_args[@]}"
        )"
        previous_run="${previous_run:--}"
    fi

    echo "Running backtest of ${strategy} from ${start} to ${end} in ${image} (memory ${memory})..."
    local exit_code=0
    # The DSN is passed by name only, for the reason given in
    # check_database_schema.
    TIMESCALE_DSN="${trade_timescale_dsn}" \
    docker run --rm \
        --name "${BACKTEST_CONTAINER}" \
        --network "${network}" \
        --memory "${memory}" \
        --memory-swap "${memory}" \
        --label "io.librae.strategy=${strategy}" \
        --label "io.librae.mode=backtest" \
        --label "io.librae.backtest_revision=${backtest_revision}" \
        "${credential_args[@]+"${credential_args[@]}"}" \
        -e TIMESCALE_DSN \
        "${config_mount_args[@]+"${config_mount_args[@]}"}" \
        "${image}" \
        python -m "strategies.${strategy}.run" \
        "${runner_args[@]}" || exit_code=$?
    if [[ "${exit_code}" != "0" ]]; then
        echo "Backtest of ${strategy} failed with exit code ${exit_code}; nothing was verified." >&2
        if [[ "${exit_code}" == "137" ]]; then
            echo "Exit code 137 is a kill, often the memory limit; retry with a larger --memory." >&2
        fi
        exit 1
    fi

    echo "Verifying the saved backtest from ${image}..."
    TIMESCALE_DSN="${trade_timescale_dsn}" \
    docker run --rm \
        --network "${network}" \
        -e TIMESCALE_DSN \
        "${config_mount_args[@]+"${config_mount_args[@]}"}" \
        "${image}" \
        python -c "${BACKTEST_VERIFY_PY}" verify "${strategy}" "${previous_run}" \
        "${runner_args[@]}"
    echo "Backtest of ${strategy} saved and verified."
}

SUBCOMMAND="${1:?Usage: trade.sh <start|stop|inspect|restart|halt|reset|check-image|backtest> ...}"
shift

# Load non-trading deployment settings from the project root. Live credentials
# are never sourced by this shell; start passes the explicitly selected files to
# Docker with --env-file. .env.secrets carries TRADE_TIMESCALE_DSN (and other
# infra secrets); it is not the trading-credential file the previous
# paragraph refers to.
# The process environment wins over .env for the settings a caller selects per
# invocation, so remember them across the source.
process_image_ref="${TRADE_IMAGE_REF:-}"
process_docker_network="${TRADE_DOCKER_NETWORK:-}"
if [[ -f "${PROJECT_ROOT}/.env" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "${PROJECT_ROOT}/.env"
    set +a
fi
if [[ -f "${PROJECT_ROOT}/.env.secrets" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "${PROJECT_ROOT}/.env.secrets"
    set +a
fi
[[ -z "${process_image_ref}" ]] || export TRADE_IMAGE_REF="${process_image_ref}"
[[ -z "${process_docker_network}" ]] || export TRADE_DOCKER_NETWORK="${process_docker_network}"

case "${SUBCOMMAND}" in
    start) cmd_start "$@" ;;
    stop)  cmd_stop "$@" ;;
    inspect) cmd_inspect "$@" ;;
    restart) cmd_restart "$@" ;;
    halt) cmd_halt "$@" ;;
    reset) cmd_reset "$@" ;;
    check-image) cmd_check_image "$@" ;;
    backtest) cmd_backtest "$@" ;;
    *)
        echo "Unknown subcommand: ${SUBCOMMAND} (expected start|stop|inspect|restart|halt|reset|check-image|backtest)" >&2
        exit 1
        ;;
esac
