#!/usr/bin/env bash
# Run both GitHub Actions workflows - the coverage one (ci.yml) and the benchmark one
# (benchmark.yml) - on this machine, through the act-mcp action runner.  `make ci` is this
# script, and scripts/dev/install-hooks.sh makes git run it after every commit.
#
#   scripts/ci/run_all.sh                    every workflow in .github/workflows, on the best
#                                          runner available (act-mcp -> act -> local)
#   scripts/ci/run_all.sh --list             what would run, and on which runner; runs nothing
#   scripts/ci/run_all.sh --dryrun           plan only (act --dryrun; local runs no steps)
#   scripts/ci/run_all.sh --workflow benchmark   ONE workflow only (repeatable: ci, ci.yml,
#                                          benchmark.yml, or a glob)
#   scripts/ci/run_all.sh --job test         only jobs whose id/name matches (repeatable)
#   scripts/ci/run_all.sh --runner local     force a runner: act-mcp | act | local
#   scripts/ci/run_all.sh --require-mcp      no fallback: fail (3) unless act-mcp answered
#   scripts/ci/run_all.sh --no-record        do not leave a .ci/last-run.json heartbeat
#
# MINIREW_RUNNER=local is --runner in environment form (the post-commit hook passes it on);
# MINIREW_HEARTBEAT=0 is --no-record the same way, and MINIREW_RUN_BY names who recorded it.
#
# Per-job pass/fail goes to stdout as a table and to .ci/summary.json; one log per job goes
# to .ci/logs/; and .ci/last-run.json records the run itself (commit, runner, verdicts,
# timestamps) for scripts/ci/hook_status.sh - see docs/ci.md 2.1.  Exit code: 0 everything passed, 1 something failed, 2 this workspace has no
# workflows to run (the mact.log "no .github directory" case), 3 the required act-mcp runner
# was not usable.
#
# The logic - workflow discovery, matrix expansion, runner detection, the MCP call - lives in
# scripts/ci/run_workflows.py so it is testable (tests/test_run_all.py); this file only picks
# an interpreter and forwards.  See docs/ci.md for what act needs (docker, labels, USB) and
# for how to run one workflow only.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# The shared helper decides the interpreter; no `uv sync` here, because the jobs' own steps
# (scripts/ci/test.sh, scripts/ci/bench.sh) install what they need inside the job.
# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

exec "${PY:-python3}" "$ROOT/scripts/ci/run_workflows.py" --workspace "$ROOT" "$@"
