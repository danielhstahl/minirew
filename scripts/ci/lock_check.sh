#!/usr/bin/env bash
# The lock-drift gate (`mini-hv3.1`): uv.lock must say the same thing pyproject.toml says.
#
#   scripts/ci/lock_check.sh          check; non-zero exit when uv.lock is stale
#   scripts/ci/lock_check.sh --fix    run `uv lock` here, then commit both files
#
# Why this is a gate and not a hint: every install path in this repository - every CI job,
# every fresh clone, `make sync`, `docs/quickstart.md` §1 - is `uv sync --frozen`, which
# installs what **uv.lock** says and never looks at pyproject.toml again. So a dependency
# bump that forgot `uv lock` is not a local-only mistake: the test job stays green while
# testing a package set nobody declared, and the first person to notice is whoever runs
# `uv lock` three commits later and gets a diff of eleven unrelated upgrades. `uv lock
# --check` is the one command that notices, so it runs as a step of its own in the lint job
# (`Lock file is current`) and as `make lock-check`.
#
# The interpreter it resolves with is the pinned one (.python-version, via
# scripts/ci/uv_env.sh). Where that interpreter is not installed - a box with only a newer
# Python, and `UV_PYTHON_DOWNLOADS=never` - the check re-runs against an interpreter that
# does exist and says so: drift depends on `[project] requires-python`, which uv.lock
# records, not on which patch release did the resolving.
#
# A machine with no uv at all gets a skip that names what it skipped and why, in the shape
# every other scripts/ci check uses for a tool it cannot install (jsdom, mypy, podman): the
# job that has to go red on drift is the one that installs with uv, and a red that is really
# "this box has no uv" only teaches people to ignore the step.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"

FIX=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --fix)
      FIX=1
      shift
      ;;
    -h | --help)
      printf '%s\n' \
        "usage: $0 [--fix]" \
        "  (no args)  uv lock --check: non-zero exit when uv.lock is stale" \
        "  --fix      run uv lock, then commit pyproject.toml and uv.lock together"
      exit 0
      ;;
    *)
      echo "usage: $0 [--fix]" >&2
      exit 2
      ;;
  esac
done

PIN="$(python_pin)"

# uv is not there: report the skip rather than guessing at the answer.  Nothing else in this
# script needs an external command, so that stays true on a bare PATH.
if ! command -v uv >/dev/null 2>&1; then
  printf '%s\n' \
    "== lock check: SKIPPED - uv is not on PATH ==" \
    "   skipped:  uv lock --check   (does uv.lock still match pyproject.toml?)" \
    "   why it matters: uv sync --frozen installs what uv.lock says, not what pyproject.toml" \
    "   says, so a uv.lock left behind a dependency bump has the test job measuring a" \
    "   package set nobody declared." \
    "   to get the gate: install uv (https://docs.astral.sh/uv/get-started/installation/)" \
    "   and re-run: bash scripts/ci/lock_check.sh"
  exit 0
fi

# UV_OUT collects uv's own words, so the caller can print them under a sentence that says
# what they mean.  run_uv returns 0 (current), 1 (uv said no: drift, or uv's own problem) or
# 3 (the question could not be asked - see the two interpreter branches below).
UV_OUT=""
run_uv() {
  local status=0 fallback
  UV_OUT="$(uv "$@" 2>&1)" || status=$?
  if [[ "$status" != 0 && ( "$UV_OUT" == *"No interpreter found"* || "$UV_OUT" == *"no interpreter found"* ) ]]; then
    # A missing interpreter is not drift, and uv's hint would be "download one", which the
    # pin in uv_env.sh refuses on purpose.  So: answer the question with whatever this box
    # has, and tell the reader how to get the pinned one instead.
    resolve_tools
    fallback="$PY"
    [[ -x "$fallback" ]] || fallback="$(command -v python3 || true)"
    if [[ -z "$fallback" ]]; then
      printf '%s\n' \
        "lock check: SKIPPED - uv needs an interpreter to resolve with, and this box has" \
        "   neither the pinned one (uv python install ${PIN:-3.12}) nor a python3 on PATH." \
        "   what uv said: ${UV_OUT}"
      return 3
    fi
    printf '%s\n' \
      "   note: the pinned interpreter (${PIN:-none}) is not installed here and python" \
      "   downloads are off (UV_PYTHON_DOWNLOADS=${UV_PYTHON_DOWNLOADS}), so the check runs" \
      "   against ${fallback} instead - the drift verdict is the same.  The pinned one:" \
      "   uv python install ${PIN:-3.12}"
    status=0
    UV_OUT="$(uv "$@" --python "$fallback" 2>&1)" || status=$?
  fi
  return "$status"
}

drift_help() {
  printf '%s\n' \
    "lock check: FAILED - uv.lock is stale: it no longer matches pyproject.toml." \
    "   fix:    uv lock                (or: bash scripts/ci/lock_check.sh --fix)" \
    "   commit: BOTH files, in one commit:  git add pyproject.toml uv.lock" \
    "   A uv.lock that disagrees with pyproject.toml is a --frozen install of something else," \
    "   which is exactly what this step exists to refuse."
}

if [[ "$FIX" == 1 ]]; then
  echo "== lock check --fix: uv lock (rewriting uv.lock from pyproject.toml) =="
  status=0
  run_uv lock || status=$?
  if [[ "$status" == 0 ]]; then
    printf '%s\n' "$UV_OUT"
    printf '%s\n' \
      "lock check: uv.lock rewritten.  Commit BOTH files together:" \
      "   git add pyproject.toml uv.lock && git commit"
    exit 0
  fi
  # Exit 3 is the skip, already printed; anything else is uv's own refusal.
  if [[ "$status" == 3 ]]; then
    exit 0
  fi
  printf '%s\n' "$UV_OUT" >&2
  drift_help >&2
  exit 1
fi

echo "== lock check: uv lock --check (is uv.lock current?) =="
status=0
run_uv lock --check || status=$?
if [[ "$status" == 0 ]]; then
  printf '%s\n' "$UV_OUT"
  printf '%s\n' "lock check: OK - uv.lock matches pyproject.toml (nothing to re-lock)."
  exit 0
fi
if [[ "$status" == 3 ]]; then
  exit 0
fi
printf '%s\n' "$UV_OUT" >&2
drift_help >&2
exit 1
