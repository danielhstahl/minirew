# shellcheck shell=bash
# Sourced helper shared by every scripts/ci/*.sh: one place that decides how the dev
# environment gets built and where the tools live, so the CI jobs cannot drift apart.
#
#   ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; cd "$ROOT"
#   . scripts/ci/uv_env.sh
#   ensure_venv auto      # 1 = always `uv sync`, 0 = never, auto = only if .venv is missing
#   resolve_tools         # sets PY, RUFF, MYPY
#   python_pin            # prints the interpreter the repo pins (.python-version), "" if none
#
# uv is the environment manager of record: the committed uv.lock is what CI installs, so a
# green job and a clean local tree mean the same thing.  The pip fallback only exists for a
# machine that has no uv on PATH; it is reported on stderr so nobody mistakes it for the
# normal path.

UV_ENV_SH_LOADED=1

# Which interpreter a `uv sync` is allowed to pick, and where it may come from.
#
# `.python-version` at the repo root pins the interpreter the non-matrix CI jobs use, so a
# bare clone resolves the same one CI does instead of whatever `python3` happens to be on
# PATH.  `UV_PYTHON_DOWNLOADS=never` is the other half of that pin: uv may use an interpreter
# that is already installed, but it may not fetch one behind your back, so a box without the
# pinned interpreter says so (and `ensure_venv` below names the command to run) rather than
# building a .venv on a Python the tests were never written for.  The ci.yml test matrix has
# always set both per job; this is the same rule for `make lint`, `make bench` and every
# other local entry point.  An explicitly exported value always wins, so
# `UV_PYTHON_DOWNLOADS=auto make sync` still opts back in for one command.
export UV_PYTHON_DOWNLOADS="${UV_PYTHON_DOWNLOADS:-never}"

# The pinned interpreter, as one line ("3.12"), or "" when the repo pins none.  Empty lines
# and `#` comments are ignored, so the file stays editable by hand.  Pure bash, because this
# helper gets sourced by scripts that must also run on a PATH with nothing on it.
python_pin() {
  local file="${1:-.python-version}" line
  [[ -f "$file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    line="${line//[[:space:]]/}"
    if [[ -n "$line" ]]; then
      printf '%s\n' "$line"
      return 0
    fi
  done < "$file"
  return 0
}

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
    local pin label
    pin="$(python_pin)"
    if [[ -n "$pin" ]]; then
      label="python $pin, pinned by .python-version"
    else
      label="whatever requires-python allows"
    fi
    echo "== uv sync --frozen (installs the project + dev tools from uv.lock, on ${label}) =="
    if ! uv sync --frozen; then
      # The usual reason on a fresh box: the pinned interpreter is not installed and a silent
      # download is switched off above, so say which command fixes it.
      if [[ -n "$pin" ]]; then
        echo "uv sync failed.  The interpreter is pinned to $pin by .python-version and" >&2
        echo "UV_PYTHON_DOWNLOADS=${UV_PYTHON_DOWNLOADS}, so uv will not fetch it for you:" >&2
        echo "install it deliberately with 'uv python install $pin' (or point PYTHON= at one)." >&2
      fi
      return 1
    fi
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
