#!/usr/bin/env bash
# The quickstart runbook (docs/quickstart.md), replayed end to end with no hardware
# (`mini-e39.1`).
#
#   scripts/ci/quickstart_check.sh              replay everything in a throwaway directory
#   scripts/ci/quickstart_check.sh --keep DIR   leave the run store, the plan and the
#                                               verification in DIR and print where
#   scripts/ci/quickstart_check.sh --verbose    keep the commands' own output as well as the
#                                               step headers
#
# Why a script when the page is prose? Because a runbook is a promise that commands work in
# order, and the only honest way to keep that promise without a Flex HT in the room is to run
# the page. Everything here is the *documented* command, on the simulated rig, called as the
# console-script entry point, in a shell that branches on exit codes - so it catches the class
# of mistake a unit test cannot: a flag that was renamed, a step that only works after a
# different step, an exit code that stopped meaning what the page says it means.
#
# What it does NOT prove: anything about real hardware. §17 says which steps those are, and
# docs/quickstart.md repeats the list. `minirew audio probe --self-test` is the fake version of
# the hardware smoke test (scripts/hw_smoke.py runs the same checks in CI).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv auto
resolve_tools

KEEP=""
VERBOSE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep)
      KEEP="${2:?--keep wants a directory}"
      shift 2
      ;;
    --verbose)
      VERBOSE=1
      shift
      ;;
    -h | --help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--keep DIR] [--verbose]" >&2
      exit 2
      ;;
  esac
done

# A second run of this script while one is already going used to destroy the first one's
# work directory: the path was fixed, and the script opened by deleting it. That is not
# hypothetical - the post-commit hook runs the whole CI workflow (`make ci`) while a manual
# `bash scripts/ci/quickstart_check.sh` may still be replaying steps, and the loser died with
# something like "sed: can't read /tmp/minirew-quickstart-check/last.log". So: a private
# directory per run, kept only when somebody asked to look inside it.
WORK="${TMPDIR:-/tmp}/minirew-quickstart-check"
if [[ -n "$KEEP" ]]; then
  mkdir -p "$KEEP"
  WORK="$(cd "$KEEP" && pwd)"
else
  WORK="$(mktemp -d "${WORK}.XXXXXX")"
  trap 'rm -rf "$WORK"' EXIT
fi
mkdir -p "$WORK"

# The vendored references for the two files a reader has to supply: a UMIK calibration and a
# current preset to write the plan onto. Absolute paths, because the run happens in $WORK.
CAL="$ROOT/tests/fixtures/mic/7103798_90deg.txt"
TEMPLATE="$ROOT/tests/fixtures/minidsp/Flex HTx-settings-2.xml"
[[ -f "$CAL" && -f "$TEMPLATE" ]] || {
  echo "missing the vendored fixtures ($CAL, $TEMPLATE): run \`make fixtures\`" >&2
  exit 1
}

RUNS="$WORK/runs"
RIG="$WORK/myroom.toml"
PLAN="$WORK/plan-out"
VERIFY="$WORK/verify-out"
SERVER_PID=""

cleanup() {
  [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
  [[ -n "$KEEP" ]] || rm -rf "$WORK"
}
trap cleanup EXIT

# Every command runs through $MINIREW: the console script's own entry point with the fake
# backend on, called as a subprocess rather than in-process, because a shell that can branch on
# an exit code is what the page promises. The run store is named per command with --root, so
# the page's `--root runs` stays the page's.
MINIREW=("$PY" -m minirew.cli --backend fake)

step() {
  printf '\n== %s ==\n' "$*"
}

run() {
  # Print the command the way the page prints it, then run it. Output goes to the log unless
  # --verbose, so a green run stays readable and a red one is one --verbose away.
  printf '$ %s\n' "$*"
  if [[ -n "$VERBOSE" ]]; then
    "$@"
  else
    "$@" >"$WORK/last.log" 2>&1 || {
      echo "--- command failed; its output:" >&2
      cat "$WORK/last.log" >&2
      return 1
    }
    sed -n '1,3p' "$WORK/last.log"
  fi
}

expect_exit() {
  # The runbook is full of "exit 1 is the answer, not the failure": the QC gate, the refusal
  # paths. A refusal that stopped being a refusal is a silent documentation bug.
  local want="$1"
  shift
  printf '$ %s   (exit %s expected)\n' "$*" "$want"
  local got=0
  "$@" >"$WORK/last.log" 2>&1 || got=$?
  if [[ "$got" != "$want" ]]; then
    echo "--- expected exit $want, got $got:" >&2
    cat "$WORK/last.log" >&2
    return 1
  fi
  sed -n '1,2p' "$WORK/last.log"
}

REPLAYED=0
count() { REPLAYED=$((REPLAYED + 1)); }

# --------------------------------------------------------------------------------------------
step "01 §1 the no-hardware rehearsal, before any rig file exists"
# `doctor` first, exactly where §1 puts it: on a runner with no sound card and no Flex HT it
# must exit 0 and answer about every check it ran and every one it skipped. Same clause, twice:
# here as a replayed step, and again as step 6 of scripts/ci/test.sh.
expect_exit 0 "${MINIREW[@]}" doctor
run "${MINIREW[@]}" measure --root "$RUNS" --run-id rehearsal --channel L --quiet
count

# --------------------------------------------------------------------------------------------
step "02 §2 what is attached, and the smoke test (fake device names)"
run "${MINIREW[@]}" audio list
expect_exit 0 "${MINIREW[@]}" audio probe --self-test
count

# --------------------------------------------------------------------------------------------
step "03 §3 the rig file: write the built-in 5.2 rig, edit it, read it back, save a profile"
"${MINIREW[@]}" rig --out "$RIG"
# The two edits a reader really makes, done mechanically here: the calibration file (§4) and
# the round-trip delay §2 tells you to write down.
"$PY" - "$RIG" "$CAL" <<'PY'
import sys

path, cal = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
text = text.replace('calibration_file = ""', f'calibration_file = "{cal}"')
text = text.replace("input_latency_correction_s = 0", "input_latency_correction_s = 0.010666")
open(path, "w", encoding="utf-8").write(text)
PY
run "${MINIREW[@]}" rig --rig "$RIG"
run "${MINIREW[@]}" profiles save "$RIG" --name myroom --root "$RUNS"
count

# --------------------------------------------------------------------------------------------
step "04 §3 prove the wiring: which output drives which speaker"
run "${MINIREW[@]}" identify --rig "$RIG"
count

# --------------------------------------------------------------------------------------------
step "05 §4 the calibration file: a bad path refuses, a good one is recorded in the manifest"
sed "s#^calibration_file = .*#calibration_file = \"cal/does-not-exist.txt\"#" "$RIG" >"$WORK/badrig.toml"
expect_exit 2 "${MINIREW[@]}" measure spl --rig "$WORK/badrig.toml" --root "$RUNS" \
  --run-id badcal --positions mlp --quiet
run "${MINIREW[@]}" measure spl --rig "$RIG" --root "$RUNS" --run-id level --quiet
"$PY" - "$RUNS/level/manifest.json" <<'PY'
import json
import sys

manifest = json.load(open(sys.argv[1]))
mic = (manifest.get("spl_calibration") or {}).get("mic") or {}
assert mic.get("serial") == "7103798", f"the calibration file is not in the manifest: {mic}"
assert mic.get("sensitivity_factor_db") == -0.421, mic
print(f'manifest records the mic: serial {mic["serial"]}, {mic["points"]} points, '
      f'Sens Factor {mic["sensitivity_factor_db"]} dB, AGain {mic["analog_gain_db"]} dB')
PY
count

# --------------------------------------------------------------------------------------------
step "06 §5 the SPL run and the trim solve"
run "${MINIREW[@]}" trims --root "$RUNS" --run-id level
count

# --------------------------------------------------------------------------------------------
step "07 §5 the gate: a play level 25 dB low is off-level, and off-level is exit 1"
expect_exit 1 "${MINIREW[@]}" measure spl --rig "$RIG" --root "$RUNS" --run-id tooquiet \
  --positions mlp --level -45 --quiet --fail-on-qc
count

# --------------------------------------------------------------------------------------------
step "07b §5.1 gain staging: a rig 10 dB hot, where every tool is satisfied and the rig is not"
# The page's claim is that a badly staged rig produces no complaint. Replay it and check the
# complaint really is absent: off-level verdicts yes, refusal no, and a negative trim on every
# output that the solver calls reachable.
expect_exit 1 "${MINIREW[@]}" measure spl --rig "$RIG" --root "$RUNS" --run-id hot \
  --positions mlp --level -8 --quiet --fail-on-qc
grep -q "off-level" "$WORK/last.log" || {
  echo "--- a hot play level stopped being off-level: staging has become a verdict, §5.1 is wrong" >&2
  exit 1
}
"${MINIREW[@]}" trims --root "$RUNS" --run-id hot --json >"$WORK/hot.json"
"$PY" - "$WORK/hot.json" <<'PY'
import json
import sys

data = json.load(open(sys.argv[1]))
trims = [float(row["trim_db"]) for row in data["trims"]]
assert trims and all(value < 0 for value in trims), f"expected all-negative trims: {trims}"
assert data["feasible"] and not any(row["clipped"] for row in data["trims"]), (
    f"the page claims the solver stays happy: {data['warnings']}"
)
limits = data["limits"]
assert (limits["min_db"], limits["max_db"], limits["step_db"]) == (-40.0, 15.0, 0.5), limits
print(
    f"hot rig solved to {min(trims):.1f} … {max(trims):.1f} dB of trim, feasible, inside"
    f" {limits['min_db']:+.0f}…{limits['max_db']:+.0f} dB - §5.1 holds"
)
PY
count

# --------------------------------------------------------------------------------------------
step "08 §6 the measurement run: sweeps and impulse responses, every output at every seat"
run "${MINIREW[@]}" measure --rig "$RIG" --root "$RUNS" --run-id pre --quiet
count

# --------------------------------------------------------------------------------------------
step "09 §6 reading the run back, and the QC gate over it"
run "${MINIREW[@]}" summary --root "$RUNS" --run-id pre
run "${MINIREW[@]}" quality-checks --root "$RUNS" --run-id pre
count

# --------------------------------------------------------------------------------------------
step "10 §7 average the seats"
run "${MINIREW[@]}" merge --root "$RUNS" --run-id pre --smoothing 1/6
count

# --------------------------------------------------------------------------------------------
step "11 §7 REW's time-alignment table"
run "${MINIREW[@]}" delays --root "$RUNS" --run-id pre
count

# --------------------------------------------------------------------------------------------
step "12 §8 the plan: trims, delays, bass management, PEQ - and the four artefacts"
run "${MINIREW[@]}" optimize --session "$RUNS/pre" --out "$PLAN" --template "$TEMPLATE"
count

# --------------------------------------------------------------------------------------------
step "12b §8.1 the same plan onto a factory-shaped template: no trims, no delays, no PEQ"
# docs/quickstart.md §8.1's claim is that a template is a starting *file*, not a prior
# calibration. The fixture below is the closest thing on disk to a factory export: no trims,
# no delays, no applied PEQ, and outputs still labelled Output 1..8. Lifted write_plan first,
# because `xml write` wants that block rather than the whole plan (deviation 6).
FACTORY="$ROOT/tests/fixtures/minidsp/channel_and_bm.xml"
"$PY" - "$PLAN/plan.json" "$WORK/wp-factory.json" <<'PY'
import json
import sys

plan = json.load(open(sys.argv[1]))
json.dump(plan["write_plan"], open(sys.argv[2], "w"), indent=1)
print('lifted write_plan for the factory-template write')
PY
printf '$ minirew xml write --template <factory export> --plan write-plan.json --out preset-factory.xml\n'
"${MINIREW[@]}" xml write --template "$FACTORY" --plan "$WORK/wp-factory.json" \
  --out "$WORK/preset-factory.xml" >"$WORK/last.log" 2>&1 || {
  echo "--- the factory-shaped template refused to be written" >&2
  cat "$WORK/last.log" >&2
  exit 1
}
grep -q "none is identified as a subwoofer" "$WORK/last.log" || {
  echo "--- §8.1's factory-label note went missing from the budget" >&2
  cat "$WORK/last.log" >&2
  exit 1
}
echo "  the note §8.1 quotes is there: factory labels hide the sub bus from the budget"
# And the claim the note makes harmless: the plan's own numbers landed anyway, identical to the
# write onto the calibrated preset - on every output the plan names. What a plan does not name
# stays the template's, which is the other half of the same rule, so the comparison is bounded
# by the plan's own output list. Values from the file, not from a table's formatting.
"$PY" - "$WORK/preset-factory.xml" "$PLAN/flex-ht-settings.xml" "$WORK/wp-factory.json" <<'PY'
import json
import sys

from minirew.minidsp import config_io

factory = config_io.parse(sys.argv[1])
calibrated = config_io.parse(sys.argv[2])
planned = sorted(int(item["output"]) for item in json.load(open(sys.argv[3]))["channel"])
for output in planned:
    a, b = factory.channel(output), calibrated.channel(output)
    assert a.gain_db == b.gain_db, (
        f"output {output} trim depends on the template: {a.gain_db} != {b.gain_db}"
    )
    assert a.delay_samples == b.delay_samples, (
        f"output {output} delay depends on the template: "
        f"{a.delay_samples} != {b.delay_samples}"
    )
    assert len(a.active_peq) == len(b.active_peq), (
        f"output {output} PEQ count depends on the template: "
        f"{len(a.active_peq)} != {len(b.active_peq)}"
    )
unplanned = [n for n in range(1, 9) if n not in planned]
print(
    f"same plan, two templates: every trim, delay and PEQ count identical on {planned}; "
    f"{unplanned or 'no'} output(s) the plan did not name stayed the template's"
)
PY
run "${MINIREW[@]}" xml validate "$WORK/preset-factory.xml"
# The cure §8.1 gives: label the outputs, and the sub bus comes back to the budget.
sed -e 's|<label name="Output6" text="Output 6"/>|<label name="Output6" text="SubFront"/>|' \
    -e 's|<label name="Output7" text="Output 7"/>|<label name="Output7" text="SubBack"/>|' \
    "$FACTORY" >"$WORK/preset-labelled.xml"
"${MINIREW[@]}" xml write --template "$WORK/preset-labelled.xml" --plan "$WORK/wp-factory.json" \
  --out "$WORK/preset-labelled-out.xml" >"$WORK/last.log" 2>&1
grep -q "bass bus:" "$WORK/last.log" || {
  echo "--- §8.1's cure stopped working: labelling the outputs no longer restores the sub bus" >&2
  cat "$WORK/last.log" >&2
  exit 1
}
echo "  and §8.1's cure works: labelled outputs put 'bass bus: ... land on' back in the budget"
count

# --------------------------------------------------------------------------------------------
step "13 §9 check the plan, the preset, and what the preset changes"
run "${MINIREW[@]}" report --check "$PLAN"
run "${MINIREW[@]}" xml validate "$PLAN/flex-ht-settings.xml"
run "${MINIREW[@]}" xml inspect "$PLAN/flex-ht-settings.xml"
# `xml diff` exits 1 when a value differs, which for a plan that changed the preset is the
# answer rather than the failure - docs/quickstart.md §9 says so, and the page's own shell
# habits have to match. Accept 0 (nothing moved) or 1 (values moved); anything else is real.
printf '$ minirew xml diff template preset   (exit 1 = values differ, which is the point)\n'
set +e
"${MINIREW[@]}" xml diff "$TEMPLATE" "$PLAN/flex-ht-settings.xml" >"$WORK/last.log" 2>&1
DIFF_CODE=$?
set -e
if [[ "$DIFF_CODE" != 0 && "$DIFF_CODE" != 1 ]]; then
  echo "--- xml diff exited $DIFF_CODE" >&2
  cat "$WORK/last.log" >&2
  exit 1
fi
tail -n 1 "$WORK/last.log"
cp "$TEMPLATE" "$WORK/preset-before.xml"
count

# --------------------------------------------------------------------------------------------
step "14 §10 the same plan as the minidsp-rs payloads (reviewed, never sent)"
"$PY" - "$PLAN/plan.json" "$PLAN/write-plan.json" <<'PY'
import json
import sys

plan = json.load(open(sys.argv[1]))
json.dump(plan["write_plan"], open(sys.argv[2], "w"), indent=1)
print(f'lifted write_plan out of plan.json: {len(plan["write_plan"]["channel"])} output table(s)')
PY
run "${MINIREW[@]}" device push --template "$WORK/preset-before.xml" \
  --plan "$PLAN/write-plan.json" --dry-run
# ADR 0004: the live write is gated, so --apply is a refusal with a pointer, not a write.
expect_exit 2 "${MINIREW[@]}" device push --template "$WORK/preset-before.xml" \
  --plan "$PLAN/write-plan.json" --apply --url http://127.0.0.1:1
count

# --------------------------------------------------------------------------------------------
step "15 §11 the re-measure, and the closed loop over it"
run "${MINIREW[@]}" measure --rig "$RIG" --root "$RUNS" --run-id post --quiet
run "${MINIREW[@]}" verify --session "$RUNS/pre" --plan "$PLAN/plan.json" \
  --post-session "$RUNS/post" --out "$VERIFY" --no-plots --max-passes 1
run "${MINIREW[@]}" report --check "$VERIFY"
run "${MINIREW[@]}" history note session post --note "quickstart replay: preset applied, re-measured" --root "$RUNS"
run "${MINIREW[@]}" history list --root "$RUNS"
count

# --------------------------------------------------------------------------------------------
step "16 §12 the same page from a laptop: a real control API on a real socket"
PORT=$("$PY" -c "import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()")
BOX="http://127.0.0.1:$PORT"
export MINIREW_API_TOKEN=quickstart-check-token
"$PY" -m minirew.cli serve --backend fake --bind 127.0.0.1 --port "$PORT" \
  --token "$MINIREW_API_TOKEN" --root "$WORK/remote-store" --no-ui \
  >"$WORK/serve.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 60); do
  if "${MINIREW[@]}" ping --remote "$BOX" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
run "${MINIREW[@]}" ping --remote "$BOX"
# The page's own warning: save the profile first, or the server measures its one-seat default.
run "${MINIREW[@]}" --remote "$BOX" profiles save "$RIG" --name myroom
SID=$("${MINIREW[@]}" --remote "$BOX" measure --profile myroom --channel L --json --quiet \
  2>/dev/null | "$PY" -c 'import json,sys;print(json.load(sys.stdin)["session_id"])')
printf '$ minirew --remote … measure --profile myroom --channel L  ->  session %s\n' "$SID"
run "${MINIREW[@]}" --remote "$BOX" quality-checks --session "$SID"
run "${MINIREW[@]}" --remote "$BOX" optimize --remote-session "$SID" \
  --template "$WORK/preset-before.xml" --out "$WORK/remote-plan" --no-plots
test -s "$WORK/remote-plan/flex-ht-settings.xml" || {
  echo "--- the remote plan did not deliver the preset" >&2
  exit 1
}
run "${MINIREW[@]}" --remote "$BOX" fetch --session "$SID" --root "$WORK/fetched"
run "${MINIREW[@]}" trims --root "$WORK/fetched" --run-id "$SID"
PID=$("${MINIREW[@]}" --remote "$BOX" optimize --remote-session "$SID" --no-plots --json 2>/dev/null \
  | "$PY" -c 'import json,sys;print(json.load(sys.stdin)["plan_id"])')
run "${MINIREW[@]}" --remote "$BOX" verify --plan-id "$PID" --session "$SID"
# And the refusal the page promises: an unreachable box is exit 2, one line, no traceback.
expect_exit 2 "${MINIREW[@]}" --remote http://127.0.0.1:1 ping
kill "$SERVER_PID" 2>/dev/null
SERVER_PID=""
count

# --------------------------------------------------------------------------------------------
step "18 hardware-only steps: not replayed, no Flex HT attached"
cat <<'TXT'
The checks below need a real UMIK-2, a real Flex HT and a real room, and this script cannot
pretend otherwise. docs/quickstart.md §14 keeps this list next to the commands:

  §2  the device strings, the measured round-trip delay, the noise floor, the udev/audio group
  §4  the 90-degree calibration against a handheld SPL meter
  §5  the off-level arithmetic against a real amp gain, the staging pass of §5.1 (a rig 10 dB
      hot is silent in every tool here), and typing a trim into the box
  §6  real sweep length, clip retries, XRUNs under scheduler load
  §8  a template exported from your own box, and xml diff against a re-export
  §8.1 a settings export from a box in its factory state (the replay stands in for it with
      the vendored preset that has no trims, delays or PEQ in it), and the console's own
      bass-management routing - the mixer cells minirew preserves rather than writes
  §10 the desktop console's Import Settings, and whether a preset survives a power cycle
  §11 whether the re-measured room matches what the plan predicted
  §12 the LAN path with TLS, a firewall and a phone on the console
TXT

echo
echo "quickstart: PASS - $REPLAYED documented steps replayed on the fake backend, 1 hardware-only step left"
if [[ -n "$KEEP" ]]; then
  echo "kept: $RUNS (runs), $PLAN (plan), $VERIFY (verification), $WORK/remote-plan (downloaded over the API)"
fi
