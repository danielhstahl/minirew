# shellcheck shell=bash
# Sourced helper shared by every scripts/ci/*.sh: one place that decides how the dev
# environment gets built and where the tools live, so the CI jobs cannot drift apart.
#
#   ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; cd "$ROOT"
#   . scripts/ci/uv_env.sh
#   ensure_venv auto      # 1 = always `uv sync`, 0 = never, auto = only if .venv is missing
#   resolve_tools         # sets PY, RUFF, MYPY
#   python_pin            # prints the interpreter the repo pins (.python-version), "" if none
#   uv_sync_retry uv sync --frozen   # the install, retried (see UV_SYNC_ATTEMPTS below)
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

# How many times the install command is tried, and the base wait between tries (linear: delay,
# 2xdelay, so 5 s then 10 s by default).  Both are knobs on purpose:
#
#   UV_SYNC_ATTEMPTS=1     make the install strict again - one try, fail immediately
#   UV_SYNC_RETRY_DELAY=0  no waiting (what the retry test uses)
#
# The retry lives here rather than as a retry step in the YAML so that the local run, `act` and
# the hosted runner all retry the same way, and so the workflow keeps its rule of containing no
# logic (tests/test_ci_contract.py).  One dropped connection to an index during `uv sync` is a
# flake, not a broken tree; without this it shows up as an unrelated red X and someone re-runs
# the job.
UV_SYNC_ATTEMPTS="${UV_SYNC_ATTEMPTS:-3}"
UV_SYNC_RETRY_DELAY="${UV_SYNC_RETRY_DELAY:-5}"

# Is this failure worth another attempt?  Yes by default - the point is the network/index flakes
# that cannot be recognised from an exit code.  No for the two refusals this repo can name and
# that no amount of retrying fixes: uv could not find the interpreter this repo pins (the
# `UV_PYTHON_DOWNLOADS=never` rule above), and uv.lock does not match pyproject.toml (which
# `scripts/ci/lock_check.sh` already gates).  Retrying those only delays the real message.
uv_sync_is_flake() {
  case "$1" in
    *"No interpreter found"*) return 1 ;;
    *"needs to be updated"*) return 1 ;;
  esac
  return 0
}

# Run one install command with UV_SYNC_ATTEMPTS attempts, printing which attempt is running.
# The attempt line goes to stdout so a job log says, without guessing, that the second try is
# what made the install green.
#
# The command's output is captured and re-printed rather than streamed through `tee`, for two
# reasons: the verdict has to be readable to decide whether to retry, and it keeps this helper
# free of any external binary - it is sourced by scripts that must also work on a PATH with
# nothing on it (see the uv-less fallback below).
uv_retry() {
  if [[ $# -lt 1 ]]; then
    echo "usage: uv_retry LABEL command [args...]" >&2
    return 2
  fi
  local label="$1"
  shift
  local attempt=1 attempts="$UV_SYNC_ATTEMPTS" delay="$UV_SYNC_RETRY_DELAY" out rc wait
  if [[ ! "$attempts" =~ ^[0-9]+$ ]] || ((attempts < 1)); then
    echo "uv_retry: UV_SYNC_ATTEMPTS must be a positive integer (got '$attempts')" >&2
    return 2
  fi
  if [[ ! "$delay" =~ ^[0-9]+$ ]]; then
    echo "uv_retry: UV_SYNC_RETRY_DELAY must be a non-negative integer (got '$delay')" >&2
    return 2
  fi
  while :; do
    printf '%s: attempt %s of %s\n' "$label" "$attempt" "$attempts"
    rc=0
    out="$("$@" 2>&1)" || rc=$?
    if [[ -n "$out" ]]; then
      printf '%s\n' "$out"
    fi
    if ((rc == 0)); then
      if ((attempt > 1)); then
        printf '%s: OK on attempt %s of %s (the earlier attempts were flakes)\n' \
          "$label" "$attempt" "$attempts"
      fi
      return 0
    fi
    if ! uv_sync_is_flake "$out"; then
      printf '%s: failed, and this is not a retryable failure - giving up after attempt %s of %s\n' \
        "$label" "$attempt" "$attempts" >&2
      return "$rc"
    fi
    if ((attempt >= attempts)); then
      printf '%s: still failing after %s attempt(s) - it is not a flake\n' \
        "$label" "$attempts" >&2
      return "$rc"
    fi
    wait=$((delay * attempt))
    printf '%s: attempt %s of %s failed; retrying in %ss\n' \
      "$label" "$attempt" "$attempts" "$wait" >&2
    if ((wait > 0)); then
      sleep "$wait"
    fi
    attempt=$((attempt + 1))
  done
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
    # Retried, because an index that drops a connection is not a broken tree; see uv_retry above.
    if ! uv_retry "uv sync --frozen" uv sync --frozen; then
      # Either a real flake that did not fix itself, or the usual reason on a fresh box: the
      # pinned interpreter is not installed and a silent download is switched off above.  Say
      # which command fixes it.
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
