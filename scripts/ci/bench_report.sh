#!/usr/bin/env bash
# The benchmark trend block for the run summary and the pull request (mini-hv3.9).
#
#   scripts/ci/bench_report.sh                 summarise benchmarks/last.json
#   scripts/ci/bench_report.sh --no-history    read the history, do not append to it
#   scripts/ci/bench_report.sh --no-comment    do not try to write a PR comment
#   scripts/ci/bench_report.sh --no-summary    stdout only, do not touch the step summary
#
# Knobs, all environment so the workflow step stays one bare command:
#
#   BENCH_REPORT=benchmarks/last.json     the run to summarise
#   BENCH_BASELINE=benchmarks/baseline.json
#   BENCH_HISTORY=benchmarks/history.json the per-case history this run is appended to
#   MINIREW_PR_NUMBER=123                 which pull request to comment on (local runs)
#
# `scripts/ci/bench.sh` already compared this run against the committed baseline and already
# failed the job if anything moved more than 20 %.  What it could not say is the two things this
# block is for: a case that is 12 % slower is **not** a failure and is still worth reading about,
# and one run cannot tell you whether a case has been drifting for a week.  So: the band between
# 10 % and the gate is printed as a WARNING and changes nothing, and every run's per-case medians
# are appended to benchmarks/history.json (bounded, newest last, committed like the baseline -
# `make bench` refreshes it, the job reads it and uploads what it wrote).
#
# The gate itself stays in scripts/benchmark/compare.py.  This script reports: it exits 0 on a
# warning, on a regression, and on a whole table of both, because a second place that decides
# pass or fail is a second place to disagree with the first.
#
# The logic is scripts/ci/bench_report.py; this file only picks the interpreter and forwards.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-history) ARGS+=(--no-history) ;;
    --no-summary) ARGS+=(--no-summary) ;;
    --no-comment) ARGS+=(--no-comment) ;;
    --help | -h)
      sed -n '2,26p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--no-history] [--no-summary] [--no-comment]" >&2
      exit 2
      ;;
  esac
  shift
done

# --allow-missing: same bargain as the coverage block - a report step says SKIPPED rather than
# adding a second red X on top of the benchmark step that actually failed.
exec "$PY" scripts/ci/bench_report.py \
  --allow-missing \
  --report "${BENCH_REPORT:-benchmarks/last.json}" \
  --baseline "${BENCH_BASELINE:-benchmarks/baseline.json}" \
  --history "${BENCH_HISTORY:-benchmarks/history.json}" \
  --json "${BENCH_JSON:-benchmarks/report.json}" \
  ${ARGS[@]+"${ARGS[@]}"}
