#!/usr/bin/env bash
# Lint/format/type job for CI.
#
#   scripts/ci/lint.sh            ruff check + ruff format --check + mypy
#   scripts/ci/lint.sh --fix      apply ruff and format fixes locally
#   scripts/ci/lint.sh --no-install   never run `uv sync` (default: only if .venv is missing)
#
# The three tools are the ones the dev extra installs (ruff, ruff-format, mypy), so a
# local `make lint` and the CI lint job can never disagree.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"

FIX=0
INSTALL=auto
for arg in "$@"; do
  case "$arg" in
    --fix) FIX=1 ;;
    --install) INSTALL=1 ;;
    --no-install) INSTALL=0 ;;
    *) echo "usage: $0 [--fix] [--install|--no-install]" >&2; exit 2 ;;
  esac
done

echo "== environment =="
ensure_venv "$INSTALL"
resolve_tools

if [[ -z "$RUFF" ]]; then
  echo "ruff not found (install uv and run 'uv sync', or pip install -e '.[dev]')" >&2
  exit 127
fi

status=0
echo "== ruff check =="
if [[ "$FIX" == 1 ]]; then
  "$RUFF" check --fix src scripts tests || status=1
  "$RUFF" format src scripts tests || status=1
else
  "$RUFF" check src scripts tests || status=1
  "$RUFF" format --check src scripts tests || status=1
fi

# mypy is the configured type checker (see [tool.mypy] in pyproject.toml): src/ must be
# clean.  A machine with no mypy installed gets a warning, not a red build.
if [[ -n "$MYPY" ]]; then
  echo "== mypy src =="
  "$MYPY" src || status=1
else
  echo "== mypy: not installed, skipping (pip install -e '.[dev]') ==" >&2
fi

# pyrefly is optional and never fails the job: it is not in the dev extra, so whether it
# is here at all depends on the machine.
if "$PY" -c "import pyrefly" >/dev/null 2>&1 || command -v pyrefly >/dev/null 2>&1; then
  echo "== pyrefly check (optional) =="
  "$PY" -m pyrefly check src scripts tests || true
fi

if [[ "$status" == 0 ]]; then
  echo "lint.sh: OK"
else
  echo "lint.sh: FAILED" >&2
fi
exit "$status"
