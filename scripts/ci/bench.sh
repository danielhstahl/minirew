#!/usr/bin/env bash
# Benchmark job for CI (ticket mini-7ys.7).
#
#   scripts/ci/bench.sh                 run the benchmarks and print the table
#   scripts/ci/bench.sh --compare       also fail on a regression vs baselines.json
#   scripts/ci/bench.sh --update        rewrite baselines.json from this machine
#   scripts/ci/bench.sh --reps 7        more repetitions (quieter numbers)
#
# GitHub-hosted runners are shared and noisy, so the default tolerance is generous;
# the point is to catch a 3x "oops", not to argue about 10 %.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"

ARGS=(--out scripts/benchmark/last.json --reps 5)
COMPARE=0
INSTALL=auto
while [[ $# -gt 0 ]]; do
  case "$1" in
    --compare)
      COMPARE=1
      ARGS+=(--compare)
      ;;
    --update) ARGS+=(--update-baseline) ;;
    --install) INSTALL=1 ;;
    --no-install) INSTALL=0 ;;
    --reps)
      shift
      [[ $# -gt 0 ]] || { echo "--reps needs a number" >&2; exit 2; }
      ARGS=(--out scripts/benchmark/last.json --reps "$1")
      [[ "$COMPARE" == 1 ]] && ARGS+=(--compare)
      ;;
    *)
      echo "usage: $0 [--compare] [--update] [--reps N] [--install|--no-install]" >&2
      exit 2
      ;;
  esac
  shift
done

echo "== environment =="
ensure_venv "$INSTALL"
resolve_tools

if [[ "$COMPARE" == 1 && ! -f scripts/benchmark/baselines.json ]]; then
  echo "no scripts/benchmark/baselines.json - run '$0 --update' and commit it" >&2
  exit 2
fi

echo "== benchmarks =="
"$PY" scripts/benchmark/run_benchmarks.py "${ARGS[@]}"

if [[ "$COMPARE" == 1 ]]; then
  echo
  echo "benchmarks within tolerance of scripts/benchmark/baselines.json"
fi
echo
echo "bench.sh: OK"
