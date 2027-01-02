#!/usr/bin/env bash
# Is the after-commit act-mcp check installed here, and did it actually run for HEAD?
# `make hooks-status` and `make ci-status` are this script.
#
#   scripts/ci/hook_status.sh          three lines: the hook, the runner, HEAD's run record
#   scripts/ci/hook_status.sh --json   the same answer as one object (what `minirew doctor` reads)
#
# It runs nothing.  The verdict comes from `.ci/last-run.json`, the heartbeat
# scripts/ci/run_all.sh writes when it runs the coverage and benchmark workflows, and from
# `scripts/dev/install-hooks.sh --status`.  Exit 0 means all three lines answered yes;
# anything else names the fix, which is `make hooks` more often than not.
#
#   0 hook installed and current, HEAD has a green run recorded
#   1 the hook is missing, stale, or somebody else's   (fix: make hooks)
#   2 HEAD has no trustworthy run recorded            (fix: make hooks, then commit; or make ci)
#   3 HEAD was checked without act-mcp while act-mcp is available (fix: make ci)
#   4 the recorded run did not pass                   (fix: read .ci/logs/)
#   5 not a git repository - no HEAD to ask about
#
# The logic is in scripts/ci/hook_status.py so it is testable (tests/test_hook_status.py);
# this file only picks an interpreter and forwards - the same split as run_all.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

exec "${PY:-python3}" "$ROOT/scripts/ci/hook_status.py" --workspace "$ROOT" "$@"
