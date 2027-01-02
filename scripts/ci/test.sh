#!/usr/bin/env bash
# Lint + tests + coverage: the entry point the CI test job runs, and the local equivalent
# of it.  Everything here must pass with no audio hardware: the fake backend stands in for
# the UMIK-2 and the Flex HT.
#
#   scripts/ci/test.sh                 install if needed, lint, test, gate coverage at 85
#   scripts/ci/test.sh --no-lint       skip ruff/mypy (what CI does; `make lint` runs them)
#   scripts/ci/test.sh --quick         skip the tests marked "slow"
#   scripts/ci/test.sh --no-cov        pytest without coverage (no floor, no coverage.xml)
#   scripts/ci/test.sh --install       force `uv sync` even with a healthy .venv
#   COV_FAIL_UNDER=90 scripts/ci/test.sh    raise the floor for one run
#   MINIREW_TEST_NETWORK=allow scripts/ci/test.sh   let one run reach the internet
#
# Any step that fails fails the script with a non-zero exit.  The last thing printed is
# always exactly one machine-readable coverage line, e.g.
#
#   COVERAGE: 85.3%
#
# COV_FAIL_UNDER is the coverage floor and it defaults to 85.  That floor is deliberate:
# scripts/ci/check_coverage_floor.py (and tests/test_ci_contract.py) fail the build if it
# is lowered below 85 without a `coverage-floor-justify: <reason>` comment next to it.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# The coverage floor.  To lower it, add a `coverage-floor-justify: <reason>` comment here.
COV_FAIL_UNDER="${COV_FAIL_UNDER:-85}"

# ---------------------------------------------------------------------------------
# Hermeticity (mini-hv3.6): the job is reproducible from the committed tree alone.
#
# MINIREW_TEST_NETWORK=deny is the default, and it is the default *here* so a CI job cannot
# forget to set it: tests/conftest.py refuses every outbound connect out of the pytest
# process - loopback stays open, because the serve + --remote smokes talk to a server the test
# itself started on 127.0.0.1.  Loosen exactly one run with
#
#   MINIREW_TEST_NETWORK=allow scripts/ci/test.sh
#
# and nothing else: a value that is not exactly `allow` keeps the guard on, so a typo is never
# a hole.  A test that needs the internet says so with the `allow_network` fixture.
#
# TZ and the locale are pinned next to it, because they change results quietly: run ids,
# manifest stamps and the report goldens are formatted times, and a locale decides how a
# decimal point prints.  conftest.py pins them again inside the process; exporting them here is
# what makes the CLI subprocesses this script runs (smoke, doctor, optimize) agree with pytest.
export MINIREW_TEST_NETWORK="${MINIREW_TEST_NETWORK:-deny}"
export TZ=UTC

# The first UTF-8 locale the box actually has - `C.UTF-8` on a runner, whatever a mac calls it
# locally, `C` rather than a lie if there is none.  Pinned outright rather than defaulted: an
# operator's shell is exactly the thing being pinned away from.
pin_locale() {
  local candidate
  for candidate in C.UTF-8 C.utf8 en_US.UTF-8; do
    if locale -a 2>/dev/null | grep -qxF "$candidate"; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  printf '%s' C
}
export LC_ALL="$(pin_locale)"
export LANG="$LC_ALL"

COV=1
LINT=1
INSTALL=auto
QUICK=0
for arg in "$@"; do
  case "$arg" in
    --cov) COV=1 ;;
    --no-cov) COV=0 ;;
    --no-lint) LINT=0 ;;
    --install) INSTALL=1 ;;
    --no-install) INSTALL=0 ;;
    --quick) QUICK=1 ;;
    *)
      echo "usage: $0 [--cov|--no-cov] [--quick] [--no-lint] [--install|--no-install]" >&2
      exit 2
      ;;
  esac
done

# 1/6 --------------------------------------------------------------- install with uv
# A fresh checkout (CI, act) has no .venv, so `uv sync --frozen` from the committed lock
# file is the install.  A developer tree already has one, so there it is only a no-op.
# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"

echo "== 1/6 environment =="
ensure_venv "$INSTALL"
resolve_tools

# 2/6 ----------------------------------------------------------- the coverage floor
# Cheap, so it runs before anything slow: a floor that slid down should fail immediately.
echo "== 2/6 coverage floor guard (COV_FAIL_UNDER=${COV_FAIL_UNDER}) =="
"$PY" scripts/ci/check_coverage_floor.py

# 3/6 ------------------------------------------------------------------ ruff + mypy
if [[ "$LINT" == 1 ]]; then
  echo "== 3/6 ruff + mypy =="
  bash scripts/ci/lint.sh
else
  echo "== 3/6 lint skipped (--no-lint): scripts/ci/lint.sh runs the same checks =="
fi

# 4/6 ------------------------------------------------------ pytest + the coverage gate
PYTEST=("$PY" -m pytest -q)
if [[ "$QUICK" == 1 ]]; then
  PYTEST+=(-m "not slow")
fi
if [[ "$COV" == 1 ]]; then
  PYTEST+=(
    --cov=src/minirew
    --cov-report=xml # coverage.xml: the CI artifact and the Codecov input
    --cov-report=term-missing # the per-module table in the job log
    --cov-fail-under="$COV_FAIL_UNDER"
  )
fi

echo "== 4/6 pytest (coverage floor ${COV_FAIL_UNDER}%) =="
status=0
"${PYTEST[@]}" || status=$?

# The one parseable coverage line, printed even when the run or the gate failed.
COVERAGE_PCT=""
COVERAGE_NOTE="off"
if [[ "$COV" == 1 ]]; then
  COVERAGE_PCT=$("$PY" -m coverage report --format=total 2>/dev/null || echo "")
  [[ -n "$COVERAGE_PCT" ]] || COVERAGE_PCT=0.0
  COVERAGE_NOTE="${COVERAGE_PCT}%"
  echo "COVERAGE: ${COVERAGE_PCT}%"
  if awk -v got="$COVERAGE_PCT" -v floor="$COV_FAIL_UNDER" 'BEGIN { exit !(got + 0 < floor + 0) }'; then
    echo "test.sh: FAILED - coverage ${COVERAGE_PCT}% is under the ${COV_FAIL_UNDER}% floor" >&2
    echo "  raise it with tests, or justify a lower floor (see scripts/ci/check_coverage_floor.py)" >&2
    status=1
  fi
fi

# 5/6 ------------------------------------------------ hardware smoke (simulated rig)
echo
echo "== 5/6 hardware smoke test (simulated rig) =="
smoke=0
"$PY" scripts/hw_smoke.py --self-test --json >smoke-report.json || smoke=1
if [[ "$smoke" == 0 ]]; then
  if ! "$PY" - <<'PY'
import json

report = json.loads(open("smoke-report.json").read())
print(f"smoke: {report['summary'] if 'summary' in report else str(len(report['checks'])) + ' checks'}")
bad = [c for c in report["checks"] if not c["ok"] and not c["skipped"]]
for check in bad:
    print(f"  FAIL {check['name']}: {check['detail']} {check.get('hint') or ''}".rstrip())
if not report["ok"]:
    raise SystemExit(1)
print(f"  all {len(report['checks'])} checks passed (backend={report['backend']})")
if report.get("latency_ms") is not None:
    print(f"  measured round-trip latency: {report['latency_ms']:.3f} ms")
PY
  then
    smoke=1
  fi
fi
if [[ "$smoke" != 0 ]]; then
  status=1
fi

CHECKS=$("$PY" -c "import json;print(len(json.load(open('smoke-report.json'))['checks']))" 2>/dev/null || echo 0)

# 6/6 -------------------------------------------------------- doctor: ready to measure?
# The readiness command, run on the runner itself. Nothing is attached here - no sound card,
# no Flex HT - so every hardware-shaped check has to come back ok/skip and the command has to
# exit 0. When this step goes red the check suite broke, not the rig: that is the point of
# running a hardware audit in a job that has no hardware (mini-hv3.2).
echo
echo "== 6/6 doctor (no hardware attached: ok/skip only) =="
doctor=0
"$PY" -m minirew.cli doctor --json >doctor-report.json || doctor=1
if ! "$PY" - <<'PY'
import json

report = json.loads(open("doctor-report.json").read())
counts = report["counts"]
print(
    f"doctor ({report['backend']}): {counts['ok']} ok, {counts['warn']} warn,"
    f" {counts['fail']} failed, {counts['skip']} skipped"
)
for check in report["checks"]:
    if check["status"] != "ok":
        print(f"  {check['status']:>4} {check['name']}: {check['detail']}")
        if check.get("hint"):
            print(f"        fix: {check['hint']}")
if report["exit_code"] != 0:
    raise SystemExit(report["exit_code"])
PY
then
  doctor=1
fi
if [[ "$doctor" != 0 ]]; then
  echo "test.sh: FAILED - doctor says this box is not ready to measure (see doctor-report.json)" >&2
  status=1
fi

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  smoke_ok=false
  if [[ "$smoke" == 0 ]]; then
    smoke_ok=true
  fi
  echo "smoke_ok=$smoke_ok" >>"$GITHUB_OUTPUT"
  echo "smoke_checks=$CHECKS" >>"$GITHUB_OUTPUT"
  if [[ -n "$COVERAGE_PCT" ]]; then
    echo "coverage=$COVERAGE_PCT" >>"$GITHUB_OUTPUT"
  fi
  echo "coverage_floor=$COV_FAIL_UNDER" >>"$GITHUB_OUTPUT"
fi

echo
if [[ "$status" == 0 ]]; then
  echo "test.sh: OK ($CHECKS smoke checks, coverage $COVERAGE_NOTE, floor ${COV_FAIL_UNDER}%)"
else
  echo "test.sh: FAILED (see the steps above)" >&2
fi
exit "$status"
