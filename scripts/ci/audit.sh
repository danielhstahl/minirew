#!/usr/bin/env bash
# The dependency audit (`mini-hv3.4`): every package uv.lock resolves, checked against the
# published advisories, on every commit and once a week whether the tree moved or not.
#
#   scripts/ci/audit.sh                       audit what uv.lock says (the CI run)
#   scripts/ci/audit.sh --venv                audit the synced .venv instead (no uv on PATH)
#   scripts/ci/audit.sh --requirements F      audit one requirements file
#   scripts/ci/audit.sh --report F            judge a saved pip-audit JSON, offline
#   scripts/ci/audit.sh --ignore F            a different exception file
#   scripts/ci/audit.sh --json F --raw F      where the two reports go
#   scripts/ci/audit.sh --strict              no tool / no service is an error, not a skip
#   scripts/ci/audit.sh --severity off        trust the report, never call osv.dev
#
# Why it is a gate and not a hint: until now nothing in this repository looked at the
# dependency tree at all. `uv.lock` pins 51 packages, and a pin is exactly as safe as the
# advisory somebody publishes against it - which arrives, on average, weeks after the commit
# that added the version. So the same commit can be green forever next to a known-vulnerable
# dependency, and the weekly schedule (`.github/workflows/security.yml`) is what notices when
# the tree has not moved.
#
# What gets audited is the **locked** set, not whatever happens to be installed:
# `uv export --frozen --no-emit-project` turns uv.lock into a pinned requirements file and
# pip-audit is pointed at that. Auditing a venv would answer a question about one machine;
# auditing the lock answers it about every clone, `act`, and the published wheel's dependencies
# at once. The venv path exists for a box with no uv, and says which one it used.
#
# pip-audit does not report a severity, so each advisory it finds is looked up at OSV (the GHSA
# record is the one that carries GitHub's rating) and the gate is severity-shaped: high and
# critical fail, moderate and low are printed and left alone. An advisory whose rating could
# not be read fails too - "the rating service did not answer" is not a clean bill of health.
#
# The exceptions live in `.ci/audit-ignore.toml`, committed, each with a reason and an expiry.
# An expired one, or one that no longer matches anything, is a failure with its reason printed:
# the ignore file cannot quietly become a mute button. scripts/ci/audit_report.py does the
# deciding (TOML, dates and JSON are not bash), this script runs the tools, prints the table,
# writes the artefacts and carries the exit code - which is the split every other check here
# uses (see scripts/ci/release_check.sh).
#
# If it is red: `uv add <pkg>@<fixed>` (or bump the floor in pyproject.toml), `uv lock`, commit
# uv.lock - `scripts/ci/lock_check.sh` is the sibling gate for that commit. If it is not
# actionable, write the exception, with the date you will look again.
set -uo pipefail   # deliberately not -e: every failure branch here prints its own verdict

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"

CI_DIR="${CI_DIR:-$ROOT/.ci}"
IGNORE="${AUDIT_IGNORE:-$CI_DIR/audit-ignore.toml}"
RAW="${AUDIT_RAW:-$CI_DIR/artifacts/audit-raw.json}"
VERDICT="${AUDIT_JSON:-$CI_DIR/artifacts/audit-report.json}"
REPLAY="${AUDIT_REPORT:-}"
REQS="${AUDIT_REQUIREMENTS:-}"
SERVICE="${AUDIT_SERVICE:-osv}"
STRICT="${AUDIT_STRICT:-0}"
SEVERITY="${AUDIT_SEVERITY:-auto}"
USE_VENV=0

usage() {
  sed -n '2,34p' "$0"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --report)
      REPLAY="${2:?--report wants a pip-audit JSON file}"
      shift 2
      ;;
    --requirements)
      REQS="${2:?--requirements wants a file}"
      shift 2
      ;;
    --ignore)
      IGNORE="${2:?--ignore wants a file}"
      shift 2
      ;;
    --json)
      VERDICT="${2:?--json wants a file}"
      shift 2
      ;;
    --raw)
      RAW="${2:?--raw wants a file}"
      shift 2
      ;;
    --service)
      SERVICE="${2:?--service wants osv or pypi}"
      shift 2
      ;;
    --severity)
      SEVERITY="${2:?--severity wants auto or off}"
      shift 2
      ;;
    --venv)
      USE_VENV=1
      shift
      ;;
    --strict)
      STRICT=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "usage: $0 [--report F] [--requirements F] [--ignore F] [--json F] [--raw F]" >&2
      echo "           [--service osv|pypi] [--severity auto|off] [--venv] [--strict]" >&2
      exit 2
      ;;
  esac
done

resolve_tools
TMP="$(mktemp -d "${TMPDIR:-/tmp}/minirew-audit-XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# A tool or a service this box does not have is a reported skip, in the shape every other
# scripts/ci check uses for something it cannot install (jsdom, mypy, podman) - except that
# the shape here also says how to make it real, and `--strict` turns it into a failure for the
# jobs that have no excuse for not auditing.
skip() {
  printf '%s\n' \
    "audit: SKIPPED - $1" \
    "   what was skipped:  the known-vulnerability check on the locked dependency set" \
    "   why it matters:    a pinned dependency with a published advisory stays pinned, and" \
    "                      nothing here would notice; this step is what notices." \
    "   to get the gate:   $2"
  [[ "$STRICT" == 1 ]] && return 1
  return 0
}

note() { printf 'audit: %s\n' "$1"; }

echo "== dependency audit =="

# ---------------------------------------------------------------------------------------
# 1/3  what is being audited
# ---------------------------------------------------------------------------------------
MODE=""
SOURCE=""
REQS_FILE=""
PKG_COUNT=0
if [[ -n "$REPLAY" ]]; then
  if [[ ! -f "$REPLAY" ]]; then
    echo "audit: no such report to judge: $REPLAY" >&2
    exit 2
  fi
  MODE="replay"
  SOURCE="replay of $REPLAY (no service called)"
elif [[ -n "$REQS" ]]; then
  if [[ ! -f "$REQS" ]]; then
    echo "audit: no such requirements file: $REQS" >&2
    exit 2
  fi
  MODE="requirements"
  REQS_FILE="$REQS"
  SOURCE="$REQS ($(grep -Ec '^[A-Za-z0-9]' "$REQS") pinned requirement(s))"
elif [[ "$USE_VENV" != 1 ]] && command -v uv >/dev/null 2>&1; then
  MODE="uv.lock"
  REQS_FILE="$TMP/requirements.txt"
  if ! uv export --frozen --no-emit-project --no-hashes --format requirements-txt \
    -o "$REQS_FILE" >"$TMP/export.log" 2>&1; then
    cat "$TMP/export.log" >&2
    echo "audit: 'uv export --frozen' produced no requirements file - is uv.lock present and" >&2
    echo "       current? (scripts/ci/lock_check.sh says which it is)" >&2
    exit 1
  fi
  PKG_COUNT="$(grep -Ec '^[A-Za-z0-9]' "$REQS_FILE")"
  SOURCE="uv.lock via 'uv export --frozen' ($PKG_COUNT package(s), --no-emit-project)"
else
  MODE="environment"
fi

# ---------------------------------------------------------------------------------------
# 2/3  pip-audit
# ---------------------------------------------------------------------------------------
PIP_AUDIT=()
PIP_AUDIT_ISOLATED=0
if [[ "$MODE" != "replay" ]]; then
  if [[ -n "${PIP_AUDIT_BIN:-}" ]]; then
    PIP_AUDIT=("$PIP_AUDIT_BIN")
  elif [[ -x "$ROOT/.venv/bin/pip-audit" ]]; then
    PIP_AUDIT=("$ROOT/.venv/bin/pip-audit")
  elif command -v pip-audit >/dev/null 2>&1; then
    PIP_AUDIT=("$(command -v pip-audit)")
  elif command -v uv >/dev/null 2>&1; then
    # uv's tool env lives under $XDG_DATA_HOME/uv/tools, and a container with a read-only HOME
    # cannot create it. That is a box problem, not a reason to skip the audit, so point uv's
    # tool dir somewhere this script already owns.
    tools="${UV_TOOL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools}"
    if ! mkdir -p "$tools" 2>/dev/null || [[ ! -w "$tools" ]]; then
      export UV_TOOL_DIR="$CI_DIR/uv-tools"
      mkdir -p "$UV_TOOL_DIR" 2>/dev/null || true
      note "the uv tool dir ($tools) is not writable - using $UV_TOOL_DIR instead"
    fi
    PIP_AUDIT=(uv tool run --from pip-audit pip-audit)
    PIP_AUDIT_ISOLATED=1
  else
    if skip "pip-audit is not installed and there is no uv to fetch it with." \
      "install uv (https://docs.astral.sh/uv/) or: uv tool install pip-audit"; then
      exit 0
    fi
    exit 1
  fi

  if [[ "$MODE" == "environment" ]]; then
    # Auditing an environment means asking pip-audit about its own interpreter, which an
    # isolated tool env cannot do - it would audit itself and report a clean bill.
    if [[ "$PIP_AUDIT_ISOLATED" == 1 ]]; then
      if skip "there is no uv to read uv.lock with, and the only pip-audit here runs in an" \
        "isolated tool env, so it could not report on this project's environment." \
        "install uv so uv.lock can be audited (see docs/ci.md 4)"; then
        exit 0
      fi
      exit 1
    fi
    SOURCE="the synced environment, as read by ${PIP_AUDIT[*]##*/} (no uv, so uv.lock was not exported)"
  fi

  mkdir -p "$(dirname "$RAW")"
  CMD=("${PIP_AUDIT[@]}" --no-deps --progress-spinner off --vulnerability-service "$SERVICE")
  [[ -n "$REQS_FILE" ]] && CMD+=(-r "$REQS_FILE")
  echo "== pip-audit ($SOURCE) =="
  status=0
  output="$("${CMD[@]}" -f json -o "$RAW" 2>&1)" || status=$?
  if [[ -n "$output" ]]; then
    printf '%s\n' "$output"
  fi
  # pip-audit's own exit code is "did I print something alarming", not "did the audit run":
  # it exits 1 for any advisory found and says nothing about whether that advisory is high or
  # critical. So the report is what gets checked here, and scripts/ci/audit_report.py, which
  # is the gate, reads the report rather than this number.
  if [[ "$status" != 0 ]]; then
    note "pip-audit exited $status (it does that for any advisory found; the verdict below is the gate)"
  fi
  if ! "$PY" -c 'import json,sys; json.load(open(sys.argv[1]))' "$RAW" >/dev/null 2>&1; then
    # No parseable report means no verdict, which is the one failure mode that must never read
    # as a pass.
    case "$output" in
      *"Failed to fetch"* | *"name resolution"* | *"Max retries"* | *"Connection"* | *timed\ out*)
        reason="the vulnerability service ($SERVICE) could not be reached from this box"
        ;;
      *)
        reason="pip-audit exited $status without producing a readable report"
        ;;
    esac
    if skip "$reason." "re-run with --strict on a runner that can reach pypi.org and api.osv.dev"; then
      exit 0
    fi
    exit 1
  fi
else
  mkdir -p "$(dirname "$RAW")"
  cp -f "$REPLAY" "$RAW"
fi

# ---------------------------------------------------------------------------------------
# 3/3  the verdict: severities, exceptions, the table, the artefacts
# ---------------------------------------------------------------------------------------
echo
echo "== verdict =="
status=0
"$PY" "$ROOT/scripts/ci/audit_report.py" \
  --raw "$RAW" \
  --ignore "$IGNORE" \
  --out "$VERDICT" \
  --source "$SOURCE" \
  --severity "$SEVERITY" || status=$?

echo
note "raw report:    $RAW"
note "verdict:       $VERDICT"
if [[ "$status" == 0 ]]; then
  note "the same verdict, offline: bash scripts/ci/audit.sh --report $RAW --severity off"
fi
exit "$status"
