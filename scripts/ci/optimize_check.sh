#!/usr/bin/env bash
# The optimiser end to end, with no hardware: measure, plan, write the four artefacts, check
# them - then plan the vendored REW exports, so the optimizer is graded against a real room.
#
#   scripts/ci/optimize_check.sh              do it all in a temp directory
#   scripts/ci/optimize_check.sh --keep DIR   leave the artefacts in DIR and print them
#   scripts/ci/optimize_check.sh --no-measure DIR
#                                             plan a session that is already on disk
#
# Why a script when ``tests/test_report_cli.py`` covers the same ground? Because the tests call
# ``minirew.cli.main`` in-process; this runs the installed console script, so it catches the
# packaging mistakes a test cannot (an entry point that is not wired, an artefact the writer
# skipped, a non-zero exit that should have been zero).  It is the step the ticket asks CI to
# run: generate all four artefacts, then validate them.
#
# Everything here runs on the fake backend, so CI needs no sound card and no miniDSP.  The
# verdict is ``minirew report --check``'s own: a table of named checks and exit 1 if any fail.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv auto
resolve_tools

KEEP=""
NO_MEASURE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep)
      KEEP="${2:?--keep wants a directory}"
      shift 2
      ;;
    --no-measure)
      NO_MEASURE="${2:?--no-measure wants an existing session directory}"
      shift 2
      ;;
    -h | --help)
      sed -n '2,17p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--keep DIR] [--no-measure DIR]" >&2
      exit 2
      ;;
  esac
done

WORK="${TMPDIR:-/tmp}/minirew-optimize-check"
if [[ -n "$KEEP" ]]; then
  mkdir -p "$KEEP"
  WORK="$(cd "$KEEP" && pwd)"
fi
rm -rf "$WORK"
mkdir -p "$WORK"
trap '[[ -n "$KEEP" ]] || rm -rf "$WORK"' EXIT

RIG="$WORK/rig.json"
TEMPLATE="$ROOT/tests/fixtures/minidsp/Flex HTx-settings-2.xml"
# One satellite and a sub pair at two seats: enough for every engine in the plan to run
# (trims, delays, bass management, the multi-sub search, PEQ) and small enough to measure in
# a few seconds.  Same rig as tests/conftest.py::write_report_rig.
"$PY" - "$RIG" <<'PY'
import json
import sys

json.dump(
    {
        "name": "optimize-check",
        "ir_length_s": 0.3,
        "smoothing": ["1/6"],
        "channels": [
            {
                "name": "L",
                "output": 1,
                "kind": "satellite",
                "group": "mains",
                "spl_target_db": 75.0,
                "position_m": [-1.5, 2.6, 0.9],
                "sweep": {"fstart": 100.0, "fend": 8000.0, "duration_s": 1.0},
            },
            {
                "name": "SubFront",
                "output": 6,
                "kind": "sub",
                "group": "subs",
                "spl_target_db": 78.0,
                "position_m": [-2.2, 3.0, 0.0],
                "sweep": {"fstart": 20.0, "fend": 100.0, "duration_s": 1.0},
            },
            {
                "name": "SubBack",
                "output": 7,
                "kind": "sub",
                "group": "subs",
                "spl_target_db": 78.0,
                "position_m": [2.7, -2.4, 0.0],
                "sweep": {"fstart": 20.0, "fend": 100.0, "duration_s": 1.0},
            },
        ],
        "positions": [
            {"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]},
            {"name": "seat-2", "xyz_m": [0.6, 0.2, 1.0]},
        ],
    },
    open(sys.argv[1], "w"),
    indent=2,
)
PY

if [[ -n "$NO_MEASURE" ]]; then
  SESSION="$NO_MEASURE"
else
  echo "== 1/4 measure (fake backend) =="
  # --backend is a global flag, so it goes before the subcommand; the sweep each channel
  # plays is the one its rig entry names, which is why there is no --sweep-signal here.
  "$PY" -m minirew.cli --backend fake measure --rig "$RIG" \
    --root "$WORK/runs" --run-id check --quiet
  SESSION="$WORK/runs/check"
fi

echo
echo "== 2/4 optimize =="
# --stamp so a re-run of this script is byte-comparable; --template so the fourth artefact
# (the Flex HT preset) is written too, which is the one an operator would flash.
"$PY" -m minirew.cli optimize \
  --session "$SESSION" \
  --out "$WORK/artifacts" \
  --template "$TEMPLATE" \
  --stamp 2026-12-25T10:00:00+00:00

echo
echo "== 3/4 optimize --from-rew (the vendored REW exports: a real room, no measurement) =="
# The optimizer graded against measurements somebody actually made (mini-lu3.9): the six REW
# exports under tests/fixtures/ are MSO's own inputs for the reference rig - two subs at three
# seats.  No template here: an imported plan is PEQ, and the preset it would write belongs to
# the session run above, not to a folder of text exports.
"$PY" -m minirew.cli optimize \
  --from-rew "$ROOT/tests/fixtures/rew" \
  --out "$WORK/artifacts-rew" \
  --no-plots \
  --stamp 2026-12-25T10:00:00+00:00

echo
echo "== 4/4 report --check (both plans) =="
"$PY" -m minirew.cli report --check "$WORK/artifacts"
"$PY" -m minirew.cli report --check "$WORK/artifacts-rew"

if [[ -n "$KEEP" ]]; then
  echo
  echo "artefacts kept in $WORK/artifacts (session) and $WORK/artifacts-rew (REW import)"
fi
