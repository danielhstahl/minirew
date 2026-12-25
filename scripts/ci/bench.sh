#!/usr/bin/env bash
# Benchmark entry point for CI and for `make bench` (mini-me4.3).
#
#   scripts/ci/bench.sh                   run the benchmarks and print the per-case table
#   scripts/ci/bench.sh --compare         ... and fail on a >20 % regression vs the baseline
#   scripts/ci/bench.sh --update          re-record benchmarks/baseline.json on this machine
#   scripts/ci/bench.sh --reps 9          more repetitions (quieter medians)
#   scripts/ci/bench.sh --tolerance 0.3   move the gate for one run (the baseline keeps 0.20)
#   scripts/ci/bench.sh --case smoothing  only the cases matching a term (repeatable; such a
#                                         filtered run writes benchmarks/last-partial.json)
#   scripts/ci/bench.sh --install         force `uv sync` even with a healthy .venv
#
# Two scripts, one job: run_benchmarks.py measures (fixed-seed synthetic workloads, JSON
# with ns/op and MB/s per case), compare.py owns the gate and the committed
# benchmarks/baseline.json.  Nothing here rewrites a baseline unless you said --update, and
# the point of that commit is that a human looked at the diff.
#
# GitHub-hosted runners are shared and noisy, so the numbers compared are medians of
# --reps repetitions; the 20 % gate is there to catch a 3x "oops", not to argue about 5 %.
# The per-case table goes to the job log and, under Actions, to $GITHUB_STEP_SUMMARY.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

REPS=5
TOL=""
COMPARE=0
UPDATE=0
INSTALL=auto
CASES=()

usage() {
  echo "usage: $0 [--compare|--update] [--reps N] [--tolerance F] [--case TERM] [--install|--no-install]" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --compare) COMPARE=1 ;;
    --update) UPDATE=1 ;;
    --install) INSTALL=1 ;;
    --no-install) INSTALL=0 ;;
    --reps)
      shift
      [[ $# -gt 0 ]] || { echo "--reps needs a number" >&2; exit 2; }
      REPS="$1"
      ;;
    --tolerance)
      shift
      [[ $# -gt 0 ]] || { echo "--tolerance needs a number" >&2; exit 2; }
      TOL="$1"
      ;;
    --case)
      shift
      [[ $# -gt 0 ]] || { echo "--case needs a term" >&2; exit 2; }
      CASES+=("$1")
      ;;
    *)
      usage
      exit 2
      ;;
  esac
  shift
done

echo "== environment =="
# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv "$INSTALL"
resolve_tools

RUN=(--reps "$REPS")
OUT=benchmarks/last.json
if [[ ${#CASES[@]} -gt 0 ]]; then
  # A filtered run must not masquerade as the real report: the artifact path keeps holding
  # the full set, a --case run lands next to it.
  OUT=benchmarks/last-partial.json
  for term in "${CASES[@]}"; do
    RUN+=(--case "$term")
  done
fi
RUN+=(--out "$OUT")

echo "== benchmarks (reps=${REPS}) =="
"$PY" scripts/benchmark/run_benchmarks.py "${RUN[@]}"

if [[ "$UPDATE" == 1 ]]; then
  echo
  echo "== re-baselining benchmarks/baseline.json (explicit) =="
  ARGS=(--report "$OUT" --update --no-summary)
  [[ -n "$TOL" ]] && ARGS+=(--tolerance "$TOL")
  [[ ${#CASES[@]} -gt 0 ]] && ARGS+=(--partial)
  "$PY" scripts/benchmark/compare.py "${ARGS[@]}"
  echo
  echo "bench.sh: OK (baseline updated - review and commit benchmarks/baseline.json)"
  exit 0
fi

if [[ "$COMPARE" == 1 ]]; then
  if [[ ! -f benchmarks/baseline.json ]]; then
    echo "no benchmarks/baseline.json - run '$0 --update' and commit it" >&2
    exit 2
  fi
  echo
  echo "== comparing with benchmarks/baseline.json =="
  ARGS=(--report "$OUT")
  [[ -n "$TOL" ]] && ARGS+=(--tolerance "$TOL")
  [[ ${#CASES[@]} -gt 0 ]] && ARGS+=(--partial)
  status=0
  "$PY" scripts/benchmark/compare.py "${ARGS[@]}" || status=$?
  if [[ "$status" != 0 ]]; then
    echo "bench.sh: FAILED (exit ${status}; 1 = regression over tolerance, 2 = stale baseline)" >&2
    exit "$status"
  fi
  echo
fi

echo "bench.sh: OK"
