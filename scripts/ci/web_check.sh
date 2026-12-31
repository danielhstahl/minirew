#!/usr/bin/env bash
# The web console's CI check: the scripts parse, the served page renders, a fake
# measurement goes through the SSE stream, the optimiser plans that measurement and every
# artefact (including the Flex HT preset) downloads and re-parses, and (where jsdom exists)
# the console is executed against a DOM.
#
#   scripts/ci/web_check.sh                 everything below, in a throwaway root
#   scripts/ci/web_check.sh --no-render     skip the jsdom half (no npm install wanted)
#   scripts/ci/web_check.sh --fixtures DIR  where to write the recorded payloads
#   JSDOM_PATH=/path/to/jsdom scripts/ci/web_check.sh
#
# The recorded payloads go to a temporary directory unless FIXTURES/--fixtures says
# otherwise, because a fixed path is a shared path and two runs would read each other's
# half-written fixtures.
#
# Why a script next to ``test.sh`` rather than more pytest? The smoke needs a *real*
# ``minirew serve`` on a real socket (the console is a browser client, not a library), and
# the render half needs node. Both are one step in the CI test job, and
# ``make web-check`` runs exactly what CI runs.
#
# What fails the build: a script that does not parse, the smoke checks, a render check that
# ran and failed. What does not: a missing node or jsdom - the checks degrade to the Python
# half and say so, because "no jsdom on this runner" is not a broken console.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv auto
resolve_tools

FIXTURES="${FIXTURES:-}"
RENDER=1
JSON=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --fixtures)
      FIXTURES="${2:?--fixtures wants a directory}"
      shift 2
      ;;
    --no-render)
      RENDER=0
      shift
      ;;
    --json)
      JSON="${2:?--json wants a file}"
      shift 2
      ;;
    -h | --help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--fixtures DIR] [--no-render] [--json FILE]" >&2
      exit 2
      ;;
  esac
done

status=0
if [[ -z "${FIXTURES:-}" ]]; then
  # A fixed path would be shared by two runs of CI (a post-commit hook fired while a manual
  # `make web-check` is still going), and the render half reads what the smoke wrote.
  FIXTURES="$(mktemp -d "${TMPDIR:-/tmp}/minirew-web-fixtures-XXXXXX")"
  CLEANUP_FIXTURES=1
  trap '[[ -n "${CLEANUP_FIXTURES:-}" ]] && rm -rf "$FIXTURES"' EXIT
fi
mkdir -p "$(dirname "$FIXTURES")"

# 1/3 ---------------------------------------------------------- the scripts parse
echo "== 1/3 console scripts =="
if command -v node >/dev/null 2>&1; then
  for script in "$ROOT"/src/minirew/server/static/*.js; do
    node --check "$script" || {
      echo "  FAIL node --check $(basename "$script")" >&2
      status=1
    }
  done
  echo "  node --check: $(ls "$ROOT"/src/minirew/server/static/*.js | wc -l | tr -d ' ') scripts parse"
else
  echo "  node not installed: syntax checking is covered by tests/test_web_js.py where node exists"
fi

# 2/3 ------------------------------- the live smoke: render, save, measure, stream
echo
echo "== 2/3 console smoke (real server, fake rig, SSE) =="
SMOKE=("$PY" "$ROOT/scripts/ci/web_ui_smoke.py" --fixtures "$FIXTURES")
[[ -n "$JSON" ]] && SMOKE+=(--json "$JSON")
if "${SMOKE[@]}"; then
  :
else
  status=1
fi

# 3/3 ------------------------------------------- the console, executed in a DOM
echo
echo "== 3/3 console render (jsdom) =="
if [[ "$RENDER" != 1 ]]; then
  echo "  skipped (--no-render)"
elif ! command -v node >/dev/null 2>&1; then
  echo "  skipped (no node)"
else
  export JSDOM_PATH="${JSDOM_PATH:-$ROOT/.ci/jsdom/node_modules/jsdom}"
  if node "$ROOT/scripts/ci/web_render_check.js" "$FIXTURES"; then
    :
  else
    code=$?
    if [[ "$code" == 3 ]]; then
      echo "  (install it with: bash scripts/ci/jsdom_install.sh - it installs the pinned jsdom)"
    else
      status=1
    fi
  fi
fi

echo
if [[ "$status" == 0 ]]; then
  echo "web_check.sh: OK"
else
  echo "web_check.sh: FAILED (see the steps above)" >&2
fi
exit "$status"
