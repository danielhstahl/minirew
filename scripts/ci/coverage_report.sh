#!/usr/bin/env bash
# The coverage block for the run summary and the pull request (mini-hv3.9).
#
#   scripts/ci/coverage_report.sh              report coverage.xml against the base ref
#   scripts/ci/coverage_report.sh --no-comment   do not try to write a PR comment
#   scripts/ci/coverage_report.sh --no-summary   stdout only, do not touch the step summary
#   scripts/ci/coverage_report.sh --no-diff      the package block only
#
# Knobs, all environment so the workflow step stays one bare command:
#
#   COV_XML=coverage.xml            which Cobertura file to read
#   COV_FAIL_UNDER=85               the floor to show against (the same variable as test.sh)
#   MINIREW_COV_BASE=origin/main    the ref to diff against
#   MINIREW_PR_NUMBER=123           which pull request to comment on (local runs)
#
# What it answers, in one block that goes to stdout, to $GITHUB_STEP_SUMMARY and - when there is
# a token that may write one - to the pull request: the package total against the 85 % floor,
# the top uncovered files, and diff coverage for the source files this patch touches.
#
# Two deliberate limits.  The floor is **reported, not enforced** here: scripts/ci/test.sh owns
# that gate, and a second copy of it would be a second place for it to drift.  And the step runs
# with `if: always()` in the workflow, which is why this script installs nothing and needs only
# the standard library: the run where a reviewer most wants the coverage block is the one the
# coverage floor just turned red, and a broken .venv must not swallow the number with it.
#
# The logic is scripts/ci/coverage_report.py; this file only picks the interpreter and forwards,
# like every other scripts/ci entry point.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
# resolve_tools only: no ensure_venv. See the header - a report step must not install, and must
# still run when the install is what failed.
resolve_tools

ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-summary) ARGS+=(--no-summary) ;;
    --no-comment) ARGS+=(--no-comment) ;;
    --no-diff) ARGS+=(--no-diff) ;;
    --help | -h)
      sed -n '2,26p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--no-summary] [--no-comment] [--no-diff]" >&2
      exit 2
      ;;
  esac
  shift
done

# --allow-missing: a report step is never the red X for a missing input (see the header), so a
# run whose pytest step died before writing coverage.xml says "SKIPPED" and leaves the verdict to
# the step that actually failed.
exec "$PY" scripts/ci/coverage_report.py \
  --allow-missing \
  --coverage "${COV_XML:-coverage.xml}" \
  --fail-under "${COV_FAIL_UNDER:-85}" \
  --json "${COV_JSON:-coverage-report.json}" \
  ${ARGS[@]+"${ARGS[@]}"}
