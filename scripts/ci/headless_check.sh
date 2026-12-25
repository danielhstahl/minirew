#!/usr/bin/env bash
# The headless CLI's CI check: a real control API on a real socket, driven by the installed
# ``minirew`` console script - the same commands an operator types on a laptop that has no
# sound card in it (``mini-pep.6``).
#
#   scripts/ci/headless_check.sh                        everything, in a throwaway root
#   HEADLESS_JSON=report.json scripts/ci/headless_check.sh   where the report goes (default
#                                                          ./headless-report.json, "" for none)
#   scripts/ci/headless_check.sh --keep /tmp/headless   leave the runs and the plan on disk
#   scripts/ci/headless_check.sh --no-json              write no report at all
#
# Why a script next to ``test.sh`` rather than more pytest: the pytest half
# (``tests/test_cli_remote.py``) proves the contract in-process with a real socket, and this
# half proves what only a subprocess can - the *installed* console script, a *separate*
# server process, and a shell that branches on exit codes. Both use the fake backend, so
# neither needs a sound card, a UMIK-2 or a miniDSP.
#
# What fails the build: any failed check - a JSON document that does not parse, a QC gate
# that exits the wrong way, an artefact whose SHA-256 does not match what the server listed,
# a refusal that came out as a traceback. There is nothing to skip: no network, no node, no
# hardware.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv auto
resolve_tools

# The report path is an environment default rather than a flag so the workflow step stays the
# single `bash scripts/ci/x.sh` the CI contract allows (scripts/ci/check_coverage_floor.py).
JSON="${HEADLESS_JSON-headless-report.json}"
ARGS=()
[[ -n "$JSON" ]] && ARGS+=(--json "$JSON")
if [[ "${1:-}" == "--no-json" ]]; then
  ARGS=()
  shift
fi

exec "$PY" "$ROOT/scripts/ci/headless_cli_smoke.py" "${ARGS[@]}" "$@"
