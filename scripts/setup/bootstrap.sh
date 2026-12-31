#!/usr/bin/env bash
# One command from a bare clone to a green test run (`mini-hv3.5`).
#
#   scripts/setup/bootstrap.sh              prerequisites, uv, .venv, hook, doctor, `make quick`
#   scripts/setup/bootstrap.sh --dry-run    the plan + the read-only checks; writes nothing,
#                                         touches no network
#   scripts/setup/bootstrap.sh --offline    refuse every step that needs the network
#   scripts/setup/bootstrap.sh --yes        no prompt: CI, and a rebuilt measurement box
#   scripts/setup/bootstrap.sh --skip-tests install everything, leave the test run to you
#   scripts/setup/bootstrap.sh --skip-hooks leave .git/hooks alone
#   scripts/setup/bootstrap.sh --force-install   re-run `uv sync --frozen` on an existing .venv
#   scripts/setup/bootstrap.sh --help       this header
#
# Why one command: bringing this box up used to be four manual steps spread over two documents
# (`apt install libportaudio2`, `uv sync`, `make hooks`, then discover the rest by failure),
# and each one was a different person's first afternoon.  This script is those steps written
# down once, in the order that works, so a new person or a rebuilt measurement box runs
# `make bootstrap` and gets a tree that has already been tested.
#
# What it will NOT do:
#
#   * no sudo, ever.  A missing system package (libportaudio2, make) is reported with the
#     exact `apt`/`dnf` command and left for you, because a setup script that passwords half
#     way through is a setup script nobody trusts.  A missing libportaudio2 is a warning, not
#     a failure: every test here runs against the fake backend and needs no sound card.
#   * no network in `--dry-run` and `--offline`.  Both are exercised by tests/test_bootstrap.py
#     with a stub `curl` that fails the moment it is called.
#   * no re-deciding the install.  `.venv` is built by `scripts/ci/uv_env.sh`, the same helper
#     every `scripts/ci/*.sh` uses: `uv sync --frozen` when uv is on PATH, `pip install -e
#     '.[dev]'` on stderr when it is not.  That split - including uv's own installation, at a
#     pinned version behind a pinned sha256 - is the only install logic in the repository.
#
# Idempotent by construction: each step asks whether its artefact already exists (`.venv`, the
# uv binary, the hook that `install-hooks.sh --status` calls current) and says `reused` if it
# does, so a second run changes nothing and only costs the test run.  A partial failure
# resumes: the step that failed failed, the steps that succeeded are `reused`, and the verdict
# line names what is left.
#
# Writes: `.venv/` in this checkout, the git hooks directory (via install-hooks.sh) and the uv
# install directory (`$UV_INSTALL_DIR`, default `~/.local/bin`).  Nothing else, and no rc file
# is edited (`UV_NO_MODIFY_PATH=1`).
#
# Knobs, all optional: `UV_VERSION`, `UV_INSTALLER_SHA256` and `UV_INSTALLER_URL` (the uv pin,
# and a mirror), `UV_INSTALL_DIR` (where a bootstrapped uv goes), `OS_RELEASE` (which
# distribution file to read, so the `apt`/`dnf` advice can be checked without a Fedora),
# `PYTHON` and `MINIREW` (which interpreter and which console script the checks use).
#
# Exit codes: 0 everything it was asked to do is done (warnings and reported skips included),
# 1 a step failed or a required step was refused (`--offline` with nothing installed yet),
# 2 bad arguments.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=../ci/uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh" # ensure_venv / resolve_tools / python_pin, and the pin's rules

# --------------------------------------------------------------------------------- the pins
# uv, pinned with the sha256 of the installer it downloads, so the tool that resolves the lock
# is as pinned as the lock is.  Raise both together:
#
#   UV_VERSION=0.12.0
#   UV_INSTALLER_SHA256=$(curl -fsSL https://astral.sh/uv/0.12.0/install.sh | sha256sum | cut -d' ' -f1)
#
# and the floor in pyproject.toml's [tool.uv] required-version still has to hold -
# tests/test_bootstrap.py checks that pair.
UV_VERSION="${UV_VERSION:-0.11.13}"
UV_INSTALLER_SHA256="${UV_INSTALLER_SHA256:-48cd5aca5d5671a3b3d5f61538cc8622e4434af63319115159990d8b0dd02416}"
UV_INSTALLER_URL="${UV_INSTALLER_URL:-https://astral.sh/uv/${UV_VERSION}/install.sh}"
UV_INSTALL_DIR="${UV_INSTALL_DIR:-${HOME:-/tmp}/.local/bin}"

#: The interpreter floor, i.e. pyproject.toml's requires-python. `.python-version` (the pin
#: uv resolves with) is checked separately, against what the box actually has.
PYTHON_FLOOR="3.11"

#: Where to read the distribution's own identity from. /etc/os-release is the answer; the knob
#: exists for a sysroot or a container that stages one, and for tests that want to ask what a
#: Fedora box would be told.
OS_RELEASE="${OS_RELEASE:-/etc/os-release}"

DRY=0
OFFLINE=0
ASSUME_YES=0
SKIP_TESTS=0
SKIP_HOOKS=0
FORCE_INSTALL=0

# Print the header comment (everything from line 2 to the first non-comment line), so `--help`
# cannot rot out of step with the header the way a hand-counted `sed -n '2,44p'` does.
usage() { awk 'NR == 1 { next } /^#/ { sub(/^#[[:space:]]?/, ""); print; next } { exit }' "$0"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --offline) OFFLINE=1 ;;
    --yes | -y) ASSUME_YES=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --skip-hooks) SKIP_HOOKS=1 ;;
    --force-install) FORCE_INSTALL=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "usage: $0 [--dry-run] [--offline] [--yes] [--skip-tests] [--skip-hooks] [--force-install]" >&2
      exit 2
      ;;
  esac
  shift
done

# Offline and dry-run both refuse the network; only the first still does the local work.
NET=1
[[ "$OFFLINE" == 1 ]] && NET=0
TMPDIR_BOOT=""
cleanup() { [[ -n "$TMPDIR_BOOT" ]] && rm -rf "$TMPDIR_BOOT"; }
trap cleanup EXIT

# ---------------------------------------------------------------------------- the verdict book
n_did=0 n_reused=0 n_skip=0 n_warn=0 n_fail=0 n_block=0 n_ran=0
NEEDS_PASSWORD="" # one command per line, printed verbatim
NEEDS_HW="" # what needs the rig attached, not the operator's password
NEEDS_YOU="" # anything else a human has to do
NEXT_UP="" # what to run next, in order

# One line per fact. `did` means this run changed something; `reused` means the artefact was
# already there, which is what makes a second run a no-op.
res() {
  local kind="$1"
  shift
  printf '  [%-6s] %s\n' "$kind" "$*"
  case "$kind" in
    did) n_did=$((n_did + 1)) ;;
    ran) n_ran=$((n_ran + 1)) ;;
    reused) n_reused=$((n_reused + 1)) ;;
    skip) n_skip=$((n_skip + 1)) ;;
    warn) n_warn=$((n_warn + 1)) ;;
    fail) n_fail=$((n_fail + 1)) ;;
    # `block` is a step that could not be attempted at all and that nothing downstream can
    # substitute for - offline with no .venv is the case. It is not a failure of the script,
    # but it does make the verdict NOT READY.
    block) n_block=$((n_block + 1)) ;;
  esac
}

step() { printf '\n== %s ==\n' "$*"; }
note() { printf '%s\n' "$*"; }
want_password() { NEEDS_PASSWORD+="$1"$'\n'; }
want_hardware() { NEEDS_HW+="$1"$'\n'; }
want_you() { NEEDS_YOU+="$1"$'\n'; }
then_next() { NEXT_UP+="$1"$'\n'; }

# --------------------------------------------------------------------------------- platform
# `apt` and `dnf` are different words for the same fix, and the fix is only useful as a line you
# can paste - so the package manager is decided before anything is allowed to say "install X".
PKG_KIND=""
FIX_PORTAUDIO=""
FIX_MAKE=""
FIX_GIT=""
detect_pkg() {
  local id="" like=""
  if [[ -r "$OS_RELEASE" ]]; then
    id="$(sed -n 's/^ID=//p' "$OS_RELEASE" | head -n1 | tr -d '"')"
    like="$(sed -n 's/^ID_LIKE=//p' "$OS_RELEASE" | head -n1 | tr -d '"')"
  fi
  case " ${id,,} ${like,,} " in
    *debian* | *ubuntu*) PKG_KIND=apt ;;
    *fedora* | *rhel* | *centos*) PKG_KIND=dnf ;;
    *)
      if command -v apt-get >/dev/null 2>&1; then
        PKG_KIND=apt
      elif command -v dnf >/dev/null 2>&1; then
        PKG_KIND=dnf
      elif command -v brew >/dev/null 2>&1; then
        PKG_KIND=brew
      fi
      ;;
  esac
  case "$PKG_KIND" in
    apt)
      FIX_PORTAUDIO="sudo apt-get install -y libportaudio2 alsa-utils"
      FIX_MAKE="sudo apt-get install -y make"
      FIX_GIT="sudo apt-get install -y git"
      ;;
    dnf)
      FIX_PORTAUDIO="sudo dnf install -y portaudio alsa-utils"
      FIX_MAKE="sudo dnf install -y make"
      FIX_GIT="sudo dnf install -y git"
      ;;
    brew)
      FIX_PORTAUDIO="brew install portaudio"
      FIX_MAKE="brew install make"
      FIX_GIT="brew install git"
      ;;
    *)
      FIX_PORTAUDIO="sudo <your package manager> install portaudio (Debian/Ubuntu: libportaudio2 alsa-utils)"
      FIX_MAKE="sudo <your package manager> install make"
      FIX_GIT="sudo <your package manager> install git"
      ;;
  esac
}
detect_pkg

platform_line() {
  local os arch pretty=""
  os="$(uname -s 2>/dev/null || echo unknown)"
  arch="$(uname -m 2>/dev/null || echo unknown)"
  [[ -r "$OS_RELEASE" ]] && pretty="$(sed -n 's/^PRETTY_NAME=//p' "$OS_RELEASE" | head -n1 | tr -d '"')"
  printf 'bootstrap: platform %s %s' "$os" "$arch"
  [[ -n "$pretty" ]] && printf ' (%s)' "$pretty"
  [[ -n "$PKG_KIND" ]] && printf ' - package manager %s' "$PKG_KIND"
  printf '\n'
}

# --------------------------------------------------------------------------------- pythons
py_version() { "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null; }

# The newest python on PATH, as "<interpreter> <version>", or "" when there is none at all.
# Newest, not first: on a Debian box `python3` is whatever the distro shipped and a 3.12 from
# uv or pyenv sits next to it, and the floor in pyproject.toml is what matters.
best_python() {
  local candidates=("python3" "python" "python3.13" "python3.12" "python3.11")
  local cand ver best="" bestv=""
  [[ -n "${PYTHON:-}" ]] && candidates=("$PYTHON" "${candidates[@]}")
  for cand in "${candidates[@]}"; do
    command -v "$cand" >/dev/null 2>&1 || continue
    ver="$(py_version "$cand")" || ver=""
    [[ -n "$ver" ]] || continue
    if [[ -z "$best" ]]; then
      best="$cand"
      bestv="$ver"
    elif [[ "$(printf '%s\n%s\n' "$bestv" "$ver" | sort -V | tail -n1)" == "$ver" ]]; then
      best="$cand"
      bestv="$ver"
    fi
  done
  [[ -n "$best" ]] && printf '%s %s' "$best" "$bestv"
  return 0
}

# 3.11 <= v ?  (sort -V, so 3.9 does not beat 3.11)
py_at_least() {
  local v="$1" floor="$2"
  [[ -n "$v" ]] || return 1
  [[ "$(printf '%s\n%s\n' "$floor" "$v" | sort -V | head -n1)" == "$floor" ]]
}

# -------------------------------------------------------------------------------- portaudio
# Debian's package is `libportaudio2` and what it installs is `libportaudio.so.2`, which is the
# soname `sounddevice` dlopens; the loader cache is therefore the only honest answer, and
# `import sounddevice` on a box without it fails at the first sweep instead of here.
# Returns 0 present, 1 absent, 2 cannot tell.
portaudio_state() {
  if command -v ldconfig >/dev/null 2>&1; then
    # No `grep -q` here: it closes the pipe on the first match and pipefail would call that a
    # failure of the pipeline.  `grep -c` reads all of it.
    local n
    n="$(ldconfig -p 2>/dev/null | grep -c 'libportaudio\.so\.2' || true)"
    [[ "${n:-0}" -gt 0 ]] && return 0
    return 1
  fi
  local py
  py="$(best_python)"
  [[ -n "$py" ]] || return 2
  "${py%% *}" -c 'import ctypes,ctypes.util,sys
name = ctypes.util.find_library("portaudio") or "libportaudio.so.2"
try:
    ctypes.CDLL(name)
except OSError:
    sys.exit(1)' 2>/dev/null && return 0
  return 1
}

# -------------------------------------------------------------------------------------- node
node_state() {
  command -v node >/dev/null 2>&1 || return 1
  return 0
}
jsdom_state() {
  local prefix="${JSDOM_PREFIX:-$ROOT/.ci/jsdom}"
  local path="${JSDOM_PATH:-$prefix/node_modules/jsdom}"
  node -e 'require(process.argv[1])' "$path" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------------------- uv
# Where uv is allowed to live. `command -v` is not enough on its own: the directory this script
# installs uv into (~/.local/bin by default) is not on a fresh box's PATH, and a bootstrap that
# only looks at PATH would re-download uv on every second run. So the install dir is searched
# too, and prepended to PATH for this process - which is what makes run 2 find what run 1 put
# there, with no network and no prompt.
UV_FROM=""
uv_state() {
  command -v uv >/dev/null 2>&1 && return 0
  local d
  for d in "$UV_INSTALL_DIR" "${HOME:-/tmp}/.local/bin" "${HOME:-/tmp}/.cargo/bin"; do
    [[ -x "$d/uv" ]] || continue
    export PATH="$d:$PATH"
    hash -r 2>/dev/null || true
    UV_FROM="$d"
    return 0
  done
  return 1
}
uv_line() { uv --version 2>/dev/null | head -n1 | sed 's/^uv //'; }

# The installer's own sha256, from the pin above.  Printing the digest it got is the point: an
# operator who raised UV_VERSION alone gets the number they have to paste back.
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    return 1
  fi
}

fetch() {
  local url="$1" dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 2 -o "$dest" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$dest" "$url"
  else
    return 3
  fi
}

# Download the pinned installer, check it against the pinned digest, run it into
# $UV_INSTALL_DIR.  Any failure is reported by the caller as the reason uv is not there, which
# is what decides between `uv sync --frozen` and the pip fallback.
install_uv() {
  local tmp got
  tmp="$TMPDIR_BOOT/uv-install.sh"
  note "  downloading $UV_INSTALLER_URL"
  if ! fetch "$UV_INSTALLER_URL" "$tmp"; then
    res warn "uv ${UV_VERSION} could not be downloaded (no network, or ${UV_INSTALLER_URL} is unreachable)"
    return 1
  fi
  if ! got="$(sha256_of "$tmp")"; then
    res warn "no sha256sum/shasum on PATH, so the uv installer cannot be verified - not running it"
    want_you "install coreutils (sha256sum) or install uv by hand, then re-run bootstrap"
    return 1
  fi
  if [[ "$got" != "$UV_INSTALLER_SHA256" ]]; then
    res fail "uv installer checksum MISMATCH - refusing to run it"
    note "  expected $UV_INSTALLER_SHA256"
    note "  got      $got"
    note "  either the pin in scripts/setup/bootstrap.sh is older than the release, or the"
    note "  download was not what it claims to be. Raise UV_VERSION and UV_INSTALLER_SHA256"
    note "  together (from the upstream release), or point UV_INSTALLER_URL at your mirror."
    want_you "raise UV_VERSION and UV_INSTALLER_SHA256 in scripts/setup/bootstrap.sh together"
    return 1
  fi
  note "  sha256 $got (matches the pin)"
  # UV_NO_MODIFY_PATH: this script must not edit anybody's shell rc; PATH is extended below,
  # for this process, and the operator's own rc file is theirs to edit.
  local out
  if out="$(UV_NO_MODIFY_PATH=1 UV_INSTALL_DIR="$UV_INSTALL_DIR" sh "$tmp" 2>&1)" &&
    [[ -x "$UV_INSTALL_DIR/uv" ]]; then
    export PATH="$UV_INSTALL_DIR:$PATH"
    hash -r 2>/dev/null || true
    res did "installed uv into $UV_INSTALL_DIR (pinned ${UV_VERSION}, sha256 checked)"
    return 0
  fi
  # The usual reason is a $UV_INSTALL_DIR this user cannot write (a root-owned ~/.local/bin in
  # a container), which the installer says and this repeats rather than eating.
  res warn "the uv installer ran but left no $UV_INSTALL_DIR/uv"
  [[ -n "$out" ]] && printf '%s\n' "$out" | sed 's/^/         /'
  want_you "install uv by hand into a directory you can write, or set UV_INSTALL_DIR to one"
  return 1
}

# ------------------------------------------------------------------------------------ doctor
# `minirew doctor` (mini-hv3.2) is the readiness audit.  It ships in this package, so a tree
# that has no environment yet - or an older one - has no right to fail bootstrap over it: the
# answer is a skip that says what was skipped.
doctor_binary() {
  if [[ -n "${MINIREW:-}" ]]; then
    printf '%s' "$MINIREW"
  elif [[ -x "$ROOT/.venv/bin/minirew" ]]; then
    printf '%s' "$ROOT/.venv/bin/minirew"
  else
    command -v minirew 2>/dev/null || true
  fi
}

# ------------------------------------------------------------------------------- the plan
plan() {
  local py pyv pin
  note "bootstrap: the plan, before anything runs:"
  note "  1  prerequisites   git, curl|wget, python >= ${PYTHON_FLOOR}, libportaudio2 (loader cache), node+jsdom   [read-only]"
  if uv_state; then
    note "  2  uv              already here: $(uv_line)   [nothing to do]"
  elif [[ "$NET" == 0 ]]; then
    note "  2  uv              not on PATH and ${NETWORD}: REFUSED, will not touch the network"
  else
    note "  2  uv              install ${UV_VERSION} from ${UV_INSTALLER_URL}, sha256-pinned   [network]"
  fi
  py="$(best_python)"
  pyv="${py#* }"
  pin="$(python_pin)"
  if [[ -x .venv/bin/python ]]; then
    note "  3  environment     .venv exists: reused (scripts/ci/uv_env.sh; --force-install re-syncs)"
  elif [[ "$NET" == 0 ]]; then
    note "  3  environment     no .venv and ${NETWORD}: REFUSED - the install needs the network"
  elif uv_state; then
    note "  3  environment     uv sync --frozen from uv.lock${pin:+, python ${pin} pinned by .python-version}   [network]"
  else
    note "  3  environment     pip install -e '.[dev]' (fallback for no uv, per scripts/ci/uv_env.sh; step 2 may fix that)   [network]"
  fi
  if [[ "$SKIP_HOOKS" == 1 ]]; then
    note "  4  git hook        --skip-hooks: .git/hooks untouched"
  else
    note "  4  git hook        scripts/dev/install-hooks.sh --status, install when it is missing or stale"
  fi
  note "  5  doctor          minirew doctor, when this tree has one (mini-hv3.2)"
  if [[ "$SKIP_TESTS" == 1 ]]; then
    note "  6  tests           --skip-tests: make quick not run"
  else
    note "  6  tests           make quick   (pytest without the slow marks, no coverage)"
  fi
  note "bootstrap: python found: ${pyv:-none} (${py%% *}); libportaudio2 and the rest are checked in step 1"
  note "bootstrap: network steps: $(
    if [[ "$NET" == 0 ]]; then
      echo "none (${NETWORD})"
    elif uv_state; then
      echo "1 (the package install)"
    else
      echo "2 (uv install, the package install)"
    fi
  )"
  note "bootstrap: sudo: never - a missing system package is printed as a command, not run"
  note "bootstrap: writes: $ROOT/.venv, the git hooks directory, ${UV_INSTALL_DIR} (nothing else; no rc file)"
}

# ------------------------------------------------------------------------------- the steps
step_prerequisites() {
  local py pyv pin pa
  # git: the hook install needs it, and so does getting here in the first place. Without it the
  # tree still tests - it just cannot be a hooked clone yet, so this is a warning, not a stop.
  if command -v git >/dev/null 2>&1; then
    res reused "git $(git --version 2>/dev/null | awk '{print $3}')"
  else
    res warn "git is missing - the test run works, but there is no post-commit hook to install"
    note "         fix: $FIX_GIT"
    want_password "$FIX_GIT"
  fi
  # curl or wget: only the uv install needs them, so only that step is allowed to miss them.
  if command -v curl >/dev/null 2>&1; then
    res reused "curl $(curl --version 2>/dev/null | head -n1 | awk '{print $2}')"
  elif command -v wget >/dev/null 2>&1; then
    res reused "wget present (used instead of curl)"
  elif uv_state; then
    res reused "no curl or wget needed - uv is already installed"
  else
    res warn "neither curl nor wget is on PATH, so uv cannot be downloaded"
    want_you "install curl (or wget) and re-run bootstrap to install uv ${UV_VERSION}"
  fi
  # The interpreter: the floor is pyproject.toml's, and the pin is .python-version's.
  py="$(best_python)"
  pyv="${py#* }"
  pin="$(python_pin)"
  if [[ -z "$py" ]]; then
    res fail "no python on PATH at all - the floor is ${PYTHON_FLOOR}"
    want_you "install python ${PYTHON_FLOOR}+ (e.g. \`uv python install ${pin:-${PYTHON_FLOOR}}\`)"
  elif py_at_least "$pyv" "$PYTHON_FLOOR"; then
    res reused "python ${pyv} at ${py%% *} (floor ${PYTHON_FLOOR})"
    if [[ -n "$pin" ]] && [[ "$pyv" != "$pin" ]] && ! uv_state; then
      res warn ".python-version pins python ${pin}, this box has ${pyv}, and uv is not here to resolve it"
      want_you "install python ${pin} (the pin) - \`uv python install ${pin}\` once uv exists"
    fi
  else
    res fail "python ${pyv} at ${py%% *} is below the ${PYTHON_FLOOR} floor in pyproject.toml"
    want_you "install python ${PYTHON_FLOOR}+ - \`uv python install ${pin:-${PYTHON_FLOOR}}\`"
  fi
  # PortAudio: printed with the exact command, and never fatal - the fake backend needs no
  # sound card, which is why the whole test suite runs on a box without it.
  pa="$(portaudio_state; echo $?)"
  case "$pa" in
    0) res reused "libportaudio.so.2 is in the loader cache" ;;
    1)
      res warn "libportaudio.so.2 is NOT in the loader cache (ldconfig -p) - real audio I/O will fail"
      note "         fix: $FIX_PORTAUDIO"
      note "         not fatal: the fake backend needs no PortAudio, so make quick still runs"
      want_password "$FIX_PORTAUDIO"
      want_hardware "real capture/playback needs the UMIK-2 (and the ALSA backend): minirew audio probe --backend alsa"
      then_next "minirew doctor --backend alsa   # after the library is in, with the UMIK-2 plugged in"
      ;;
    *)
      res skip "cannot check libportaudio.so.2 (no ldconfig and no python to ask the loader)"
      want_you "check PortAudio by hand: $FIX_PORTAUDIO is the Debian/Ubuntu package"
      ;;
  esac
  # node + jsdom: only the web render check (`make web-check`) wants these, and it installs
  # jsdom itself (scripts/ci/jsdom_install.sh) and skips the half it cannot.
  if node_state; then
    if jsdom_state; then
      res reused "node $(node --version 2>/dev/null) + jsdom (web render check)"
    else
      res reused "node $(node --version 2>/dev/null), no jsdom yet - optional, only make web-check wants it (scripts/ci/jsdom_install.sh)"
    fi
  else
    res reused "no node - optional, only make web-check (the jsdom render check) wants it"
  fi
  # make: `make quick` is step 6, and a box without make is a box that needs one package.
  if command -v make >/dev/null 2>&1; then
    res reused "make $(make --version 2>/dev/null | head -n1 | awk '{print $NF}')"
  else
    res warn "make is missing - step 6 runs the target's own script (scripts/ci/test.sh) instead"
    note "         fix: $FIX_MAKE"
    want_password "$FIX_MAKE"
  fi
}

step_uv() {
  if uv_state; then
    if [[ -n "$UV_FROM" ]]; then
      res reused "uv $(uv_line) at $UV_FROM (from an earlier run; not on PATH, so this run put it there)"
      want_you "put $UV_FROM on your PATH if you want \`uv\` in your own shell (docs/quickstart.md 1)"
    else
      res reused "uv $(uv_line) on PATH"
    fi
    return 0
  fi
  if [[ "$NET" == 0 ]]; then
    res skip "uv is not on PATH and installing it needs the network - ${NETWORD} refuses it"
    note "         later: curl -LsSf ${UV_INSTALLER_URL} | sh   (or let bootstrap do it, without ${NETWORD})"
    want_you "install uv ${UV_VERSION} (or let bootstrap do it: re-run without ${NETWORD})"
    then_next "make bootstrap   # once there is a network, to install uv and re-lock against it"
    return 0
  fi
  TMPDIR_BOOT="$(mktemp -d)"
  if install_uv; then
    UV_FROM=""
  fi
}

step_environment() {
  local before=0
  [[ -x .venv/bin/python ]] && before=1
  if [[ "$NET" == 0 && "$before" == 0 ]]; then
    res block "no .venv and ${NETWORD}: the install needs the network (uv sync --frozen, or pip)"
    note "         on a machine with a network:  make bootstrap"
    note "         from a local wheelhouse:      pip install --no-index --find-links DIR -e '.[dev]'"
    want_you "install the package set offline (a wheelhouse, or an image that carries .venv)"
    return 1
  fi
  local mode=auto
  [[ "$FORCE_INSTALL" == 1 ]] && mode=1
  [[ "$NET" == 0 ]] && mode=0
  if [[ "$mode" == 0 ]]; then
    res reused "reusing .venv (${NETWORD}: no install attempted)"
  elif ! ensure_venv "$mode"; then
    res block "the environment install failed (see scripts/ci/uv_env.sh output above)"
    want_you "fix what uv reported, then re-run bootstrap (it resumes: nothing else is red)"
    return 1
  fi
  resolve_tools
  if [[ ! -x .venv/bin/python ]] && command -v uv >/dev/null 2>&1; then
    res reused "installed without a .venv: run the tools through \`uv run\`"
  elif [[ -x .venv/bin/python ]]; then
    local v pin
    v="$(py_version .venv/bin/python)"
    v="${v:-unknown}"
    pin="$(python_pin)"
    if [[ -n "$pin" && "$v" != "$pin" ]]; then
      res warn ".venv is python ${v}, .python-version pins ${pin}"
      want_you "make the venv match the pin: uv python install ${pin} && uv sync --frozen"
    else
      if [[ "$before" == 0 ]]; then
        res did ".venv created by this run: python ${v}"
      else
        res reused ".venv python ${v} (already there)"
      fi
    fi
  fi
  if ! "$PY" -c 'import minirew' >/dev/null 2>&1; then
    res block "$PY cannot import minirew - the environment install did not finish"
    want_you "re-run the install: uv sync --frozen   (or: pip install -e '.[dev]')"
    return 1
  fi
  res reused "minirew imports from $("$PY" -c 'import minirew,os;print(os.path.dirname(minirew.__file__))' 2>/dev/null)"
  return 0
}

step_hook() {
  if [[ "$SKIP_HOOKS" == 1 ]]; then
    res skip "--skip-hooks: .git/hooks untouched"
    then_next "make hooks   # the act-mcp post-commit hook (docs/ci.md 2)"
    return 0
  fi
  if [[ ! -f scripts/dev/install-hooks.sh ]]; then
    res skip "no scripts/dev/install-hooks.sh in this tree - nothing to install"
    return 0
  fi
  if ! command -v git >/dev/null 2>&1; then
    res skip "git is missing, so the hook cannot be installed"
    return 0
  fi
  local status=0 out
  out="$(bash scripts/dev/install-hooks.sh --status 2>&1)" || status=$?
  if [[ "$status" == 0 ]]; then
    res reused "$out"
    return 0
  fi
  note "  install-hooks --status: $out"
  if out="$(bash scripts/dev/install-hooks.sh 2>&1)"; then
    while IFS= read -r line; do
      [[ -n "$line" ]] && note "  $line"
    done <<<"$out"
    res did "installed the act-mcp post-commit hook"
  else
    res warn "the hook could not be installed - every commit still runs its own checks manually"
    note "  $(printf '%s\n' "$out" | head -n1)"
    want_you "install the hook by hand: bash scripts/dev/install-hooks.sh --status   (docs/ci.md 2)"
  fi
  status=0
  out="$(bash scripts/dev/install-hooks.sh --status 2>&1)" || status=$?
  note "  final status: $out"
  [[ "$status" == 0 ]] || want_you "re-run \`bash scripts/dev/install-hooks.sh --status\` and read what it says"
}

step_doctor() {
  local bin rc=0
  bin="$(doctor_binary)"
  if [[ -z "$bin" ]]; then
    res skip "minirew doctor is not here yet (no .venv/bin/minirew and no minirew on PATH) - skipped"
    want_hardware "the readiness audit itself (rig, devices, calibration, miniDSP, udev) has not been run: minirew doctor once the environment is built"
    then_next "minirew doctor   # is this box ready to measure (docs/quickstart.md 1)"
    return 0
  fi
  if ! "$bin" doctor --help >/dev/null 2>&1; then
    res skip "$bin has no \`doctor\` subcommand yet - skipped (mini-hv3.2 is what ships it)"
    want_hardware "the readiness audit was not run (this minirew has no doctor): upgrade the environment, then minirew doctor"
    return 0
  fi
  note "  running: $bin doctor"
  "$bin" doctor || rc=$?
  if [[ "$rc" == 0 ]]; then
    res reused "minirew doctor is happy with this box"
  else
    res warn "minirew doctor exited ${rc} - the box is not ready to measure (the lines above say what is missing)"
    want_hardware "whatever doctor warned or skipped: rerun \`minirew doctor --backend alsa\` with the UMIK-2 and the Flex HT attached"
    want_you "read minirew doctor's fix column; hardware-shaped checks need the rig attached"
  fi
  return 0
}

step_tests() {
  if [[ "$n_block" -gt 0 ]]; then
    res skip "the environment is not installed, so the suite cannot run yet (step 3 above says why)"
    then_next "make bootstrap   # re-run once the install works; it resumes where it stopped"
    return 0
  fi
  if [[ "$SKIP_TESTS" == 1 ]]; then
    res skip "--skip-tests: the suite was not run"
    then_next "make quick   # the fast suite, no slow marks, no coverage"
    return 0
  fi
  if command -v make >/dev/null 2>&1; then
    note "  running: make quick"
    if make quick; then
      res ran "make quick is green"
    else
      res fail "make quick is RED - the tree is installed but the tests say no (their output is above)"
      want_you "read the pytest output; scripts/ci/test.sh is what ran (make quick == that script)"
      return 1
    fi
  else
    note "  running: bash scripts/ci/test.sh --no-lint --no-cov --quick   (make is missing)"
    if bash scripts/ci/test.sh --no-lint --no-cov --quick; then
      res ran "the test run is green (run through the target's script, because make is missing)"
    else
      res fail "the test run is RED (scripts/ci/test.sh --no-lint --no-cov --quick)"
      want_you "read the pytest output; scripts/ci/test.sh is what ran"
      return 1
    fi
  fi
  return 0
}

# --------------------------------------------------------------------------------- verdict
# What the whole run amounts to, in one line a human reads and a script can grep: READY or NOT
# READY, the counts behind that word, and then the three lists that say what is still the
# operator's job. Returns 0 ready, 1 not ready - the script's own exit code.
print_needs() {
  if [[ -n "$NEEDS_PASSWORD" ]]; then
    printf 'bootstrap: needs your password (bootstrap never runs sudo):\n'
    while IFS= read -r l; do [[ -n "$l" ]] && printf '                 %s\n' "$l"; done <<<"$NEEDS_PASSWORD"
  fi
  if [[ -n "$NEEDS_HW" ]]; then
    printf 'bootstrap: needs hardware (bootstrap cannot see the rig, and nothing here can fix it):\n'
    while IFS= read -r l; do [[ -n "$l" ]] && printf '                 %s\n' "$l"; done <<<"$NEEDS_HW"
  fi
  if [[ -n "$NEEDS_YOU" ]]; then
    printf 'bootstrap: needs you:\n'
    while IFS= read -r l; do [[ -n "$l" ]] && printf '                 %s\n' "$l"; done <<<"$NEEDS_YOU"
  fi
  if [[ -n "$NEXT_UP" ]]; then
    printf 'bootstrap: next:\n'
    while IFS= read -r l; do [[ -n "$l" ]] && printf '                 %s\n' "$l"; done <<<"$NEXT_UP"
  fi
}

verdict() {
  local ready=1 line=""
  [[ "$n_fail" -gt 0 || "$n_block" -gt 0 ]] && ready=0
  printf '\nbootstrap: %s\n' "------------------------------------------------------------"
  line="${n_did} installed/renewed, ${n_reused} already in place, ${n_ran} run(s), ${n_skip} skipped, ${n_warn} warning(s), ${n_block} blocked, ${n_fail} failed"
  if [[ "$ready" == 1 ]]; then
    printf 'bootstrap: READY - %s\n' "$line"
  else
    printf 'bootstrap: NOT READY - %s\n' "$line"
  fi
  if [[ "$n_did" == 0 && "$n_fail" == 0 && "$n_block" == 0 ]]; then
    printf 'bootstrap: nothing changed on disk - the second run is a no-op, by design\n'
  fi
  print_needs
  if [[ "$ready" == 1 ]]; then
    printf 'bootstrap: then commit - the post-commit hook runs both workflows (docs/ci.md)\n'
    return 0
  fi
  return 1
}

# -------------------------------------------------------------------------------------- run
NETWORD="offline mode (--offline)"
platform_line
note "bootstrap: repo $ROOT"
note "bootstrap: mode $(
  if [[ "$DRY" == 1 ]]; then
    echo 'dry run (--dry-run): plan only'
  elif [[ "$OFFLINE" == 1 ]]; then
    echo 'offline (--offline): no network'
  else
    echo 'full'
  fi
)"
plan

if [[ "$DRY" == 1 ]]; then
  # The prerequisite probes are read-only (a `command -v`, an `ldconfig -p`, a version string),
  # so a dry run gets to be useful rather than only careful: it says what this box is missing,
  # with the same commands a real run would print. Nothing below this point is reached.
  step "dry run: the read-only checks only"
  step_prerequisites
  print_needs
  printf 'bootstrap: DRY RUN - that plan is the whole run; nothing was written and no network was touched\n'
  printf 'bootstrap: re-run without --dry-run to do it\n'
  exit 0
fi

if [[ "$ASSUME_YES" != 1 && -t 0 ]]; then
  printf 'bootstrap: run that plan? [Y/n] '
  read -r reply
  case "$reply" in
    n* | N*)
      printf 'bootstrap: STOPPED - nothing ran (--yes skips this prompt)\n'
      exit 0
      ;;
  esac
fi

step "1/6 prerequisites"
step_prerequisites
step "2/6 uv"
step_uv
step "3/6 environment (.venv)"
step_environment
step "4/6 git hook"
step_hook
step "5/6 doctor"
step_doctor
step "6/6 tests"
step_tests

verdict
exit $?
