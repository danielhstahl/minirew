# shellcheck shell=bash
# Sourced helper shared by every scripts/ci/*.sh: one place that decides how the dev
# environment gets built and where the tools live, so the CI jobs cannot drift apart.
#
#   ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; cd "$ROOT"
#   . scripts/ci/uv_env.sh
#   ensure_venv auto      # 1 = always `uv sync`, 0 = never, auto = only if .venv is missing
#   resolve_tools         # sets PY, RUFF, MYPY
#
# uv is the environment manager of record: the committed uv.lock is what CI installs, so a
# green job and a clean local tree mean the same thing.  The pip fallback only exists for a
# machine that has no uv on PATH; it is reported on stderr so nobody mistakes it for the
# normal path.

UV_ENV_SH_LOADED=1

ensure_venv() {
  local mode="${1:-auto}"
  local need=0
  case "$mode" in
    1) need=1 ;;
    0) need=0 ;;
    auto)
      [[ -x .venv/bin/python ]] || need=1
      ;;
    *)
      echo "ensure_venv: pass 1, 0 or auto (got '$mode')" >&2
      return 2
      ;;
  esac

  if [[ "$need" == 0 ]]; then
    echo "== environment: reusing .venv (uv sync skipped; --install forces it) =="
    return 0
  fi

  if command -v uv >/dev/null 2>&1; then
    echo "== uv sync --frozen (installs the project + dev tools from uv.lock) =="
    uv sync --frozen
  else
    echo "uv not on PATH: falling back to pip install -e '.[dev]'" >&2
    "${PYTHON:-python3}" -m pip install --quiet -e ".[dev]"
  fi
}

# PY is the interpreter everything runs on, RUFF/MYPY the linters.  An explicitly exported
# value always wins, so `PYTHON=python3.11 make lint` still works.
resolve_tools() {
  PY=${PYTHON:-.venv/bin/python}
  [[ -x "$PY" ]] || PY=$(command -v python3)
  RUFF="${RUFF:-.venv/bin/ruff}"
  [[ -x "$RUFF" ]] || RUFF=$(command -v ruff || true)
  MYPY="${MYPY:-.venv/bin/mypy}"
  [[ -x "$MYPY" ]] || MYPY=$(command -v mypy || true)
}
