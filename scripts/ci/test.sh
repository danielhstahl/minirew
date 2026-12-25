#!/usr/bin/env bash
# Test job for CI and the local equivalent.  Everything here must pass with no audio
# hardware: the fake backend stands in for the UMIK-2 and the Flex HT.
#
#   scripts/ci/test.sh            unit tests + the hardware smoke self-test
#   scripts/ci/test.sh --cov      also write coverage reports (term + coverage.xml)
#   COV_FAIL_UNDER=80 scripts/ci/test.sh --cov    fail the job below that coverage
#   scripts/ci/test.sh --quick    skip the tests marked "slow"
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY=${PYTHON:-.venv/bin/python}
[[ -x "$PY" ]] || PY=$(command -v python3)

COV=0
QUICK=0
for arg in "$@"; do
  case "$arg" in
    --cov) COV=1 ;;
    --quick) QUICK=1 ;;
    *) echo "usage: $0 [--cov] [--quick]" >&2; exit 2 ;;
  esac
done

PYTEST=("$PY" -m pytest -q)
[[ "$QUICK" == 1 ]] && PYTEST+=(-m "not slow")
if [[ "$COV" == 1 ]]; then
  PYTEST+=(
    --cov=minirew
    --cov-report=term-missing
    --cov-report=xml:coverage.xml
  )
  # COV_FAIL_UNDER is how CI turns coverage into a gate (see .github/workflows/ci.yml).
  [[ -n "${COV_FAIL_UNDER:-}" ]] && PYTEST+=(--cov-fail-under="$COV_FAIL_UNDER")
fi

echo "== pytest =="
"${PYTEST[@]}"

echo
echo "== hardware smoke test (simulated rig) =="
"$PY" scripts/hw_smoke.py --self-test --json >smoke-report.json
"$PY" - "$@" <<'PY'
import json
import sys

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

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  echo "smoke_ok=true" >>"$GITHUB_OUTPUT"
  echo "smoke_checks=$(python3 -c "import json;print(len(json.load(open('smoke-report.json'))['checks']))" 2>/dev/null || echo 0)" >>"$GITHUB_OUTPUT"
fi

echo
echo "test.sh: OK"
