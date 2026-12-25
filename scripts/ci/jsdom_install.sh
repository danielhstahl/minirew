#!/usr/bin/env bash
# Best-effort install of jsdom for scripts/ci/web_render_check.js.
#
# The render check is the only part of the console checks that needs a DOM, and npm may be
# unreachable (airgapped runner, no network on a fork). That must not turn the console red,
# so this always exits 0 and web_check.sh skips the render half when jsdom is absent.
#
# It lives in a script rather than in the workflow because the CI contract
# (tests/test_ci_contract.py) allows exactly one kind of run step: `bash scripts/ci/x.sh`.
#
#   scripts/ci/jsdom_install.sh          install into .ci/jsdom
#   JSDOM_VERSION=24 scripts/ci/jsdom_install.sh
set -uo pipefail   # deliberately not -e: a failed install is not an error here

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PREFIX="${JSDOM_PREFIX:-$ROOT/.ci/jsdom}"
VERSION="${JSDOM_VERSION:-jsdom}"

if ! command -v npm >/dev/null 2>&1; then
  echo "jsdom_install: npm not found - the render check will be skipped"
  exit 0
fi

if node -e 'require(process.argv[1])' "${JSDOM_PATH:-$PREFIX/node_modules/jsdom}" >/dev/null 2>&1; then
  echo "jsdom_install: already present"
  exit 0
fi

mkdir -p "$PREFIX"
if npm install --no-save --silent --prefix "$PREFIX" "$VERSION"; then
  echo "jsdom_install: installed under $PREFIX"
else
  echo "jsdom_install: install failed - the render check will be skipped"
fi
exit 0
