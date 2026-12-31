#!/usr/bin/env bash
# Prove that the DEVELOPMENT image really is a box that can run these CI jobs
# (`mini-hv3.8`).  ``make devcontainer-check`` is this script.
#
#   scripts/ci/dev_container_check.sh                 build, check the pins, then bootstrap + lint + quick
#   scripts/ci/dev_container_check.sh --fast          build + the pin check only (a couple of minutes)
#   scripts/ci/dev_container_check.sh --no-build      reuse the image that is already here
#   scripts/ci/dev_container_check.sh --engine none   pretend there is no engine: report the skip
#   scripts/ci/dev_container_check.sh --engine podman force docker|podman (default: podman, then docker)
#   scripts/ci/dev_container_check.sh --image TAG     image to build/inspect (default minirew:dev)
#   scripts/ci/dev_container_check.sh --help          this header
#
# Why a script next to the pytest file: ``tests/test_dev_container.py`` reads the Containerfile
# and fails if a pin disagrees with ``.python-version``, the ``ci.yml`` matrix, pyproject's uv
# floor or bootstrap's uv pin.  That is a strong static contract and it is completely unable to
# notice that the image does not build, that ``libportaudio.so.2`` is not loadable, or that
# ``make quick`` needs something a host happens to have.  This runs those.
#
# With no container engine the run SKIPS and exits 0 after saying so - the same rule
# ``scripts/ci/deploy_check.sh --container`` follows for the runtime image: a check that
# silently skips is a check that stops existing, and a check that reds on a runner with no
# docker is a check people delete.
#
# How it avoids touching your tree: the dev image holds no source (a dev container bind-mounts
# the checkout), so this builds a throwaway image ``FROM`` the dev image that COPYs the
# checkout in.  That is also what makes the check honest about the host: ``.dockerignore`` keeps
# your ``.venv``, your caches and your ``node_modules`` out of the context, so the container
# has to build its own environment from ``uv.lock`` and ``package-lock.json`` and cannot borrow
# yours.
#
# What it prints at the end is one line per step and a verdict:
#
#   PASS  build     minirew:dev
#   PASS  pins      python 3.12, uv 0.11.13, node v20.20.2, act 0.2.99, docker 28.5.1
#   PASS  jobs      bootstrap --skip-tests, make lint, make quick
#   PASS  ci --list runner act (/usr/local/bin/act) - no reachable docker daemon ...
#   dev check: OK
#
# To rehearse the docker-shaped half (``make ci`` under act), hand the socket and the host's
# docker group to the *inner* container:
#
#   CONTAINER_RUN_ARGS="-v /var/run/docker.sock:/var/run/docker.sock --group-add $(getent group docker | cut -d: -f3)" \
#       scripts/ci/dev_container_check.sh
#
# and remember the act caveat (docs/ci.md 3.1): the daemon resolves the workspace path on the
# host, so a job container only sees this checkout if that same absolute path exists there.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

CONTAINERFILE="deploy/container/Containerfile.dev"
IMAGE="minirew:dev"
FAST=0
BUILD=1
ENGINE="${CONTAINER_ENGINE:-}"

usage() { awk 'NR == 1 { next } /^#/ { sub(/^#[[:space:]]?/, ""); print; next } { exit }' "$0"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --fast)
      FAST=1
      shift
      ;;
    --no-build)
      BUILD=0
      shift
      ;;
    --engine)
      ENGINE="${2:?--engine wants docker, podman or none}"
      shift 2
      ;;
    --image)
      IMAGE="${2:?--image wants a tag}"
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "usage: $0 [--fast] [--no-build] [--engine docker|podman|none] [--image TAG] [--help]" >&2
      exit 2
      ;;
  esac
done

n_fail=0
res() {
  local kind="$1"
  shift
  printf '%-6s %-10s %s\n' "$kind" "$1" "${*:2}"
  [[ "$kind" == "FAIL" ]] && n_fail=$((n_fail + 1))
  return 0
}

# --------------------------------------------------------------------------------- the engine
if [[ "$ENGINE" == "none" ]]; then
  ENGINE=""
else
  if [[ -n "$ENGINE" ]] && ! command -v "$ENGINE" >/dev/null 2>&1; then
    echo "dev check: --engine $ENGINE is not on PATH" >&2
    exit 2
  fi
  if [[ -z "$ENGINE" ]]; then
    for candidate in podman docker; do
      command -v "$candidate" >/dev/null 2>&1 && ENGINE="$candidate" && break
    done
  fi
fi

if [[ -z "$ENGINE" ]]; then
  echo "dev check: SKIPPED, not passed - no podman or docker on this box."
  echo "   The image's pins are still checked, statically, by tests/test_dev_container.py"
  echo "   (the interpreter against the ci.yml matrix and .python-version, uv against"
  echo "   [tool.uv] required-version and scripts/setup/bootstrap.sh, node against the"
  echo "   setup-node version and package.json's engines).  What only this script can prove is"
  echo "   that the image BUILDS and that make bootstrap / make lint / make quick pass inside"
  echo "   it - run it on a box with an engine, or start docker in CI."
  exit 0
fi

echo "dev check: engine $ENGINE, image $IMAGE, context $ROOT"
[[ -f "$CONTAINERFILE" ]] || {
  echo "dev check: $CONTAINERFILE is missing" >&2
  exit 2
}

# --------------------------------------------------------------------------------- 1 the build
if [[ "$BUILD" == 1 ]]; then
  echo "   $ENGINE build -f $CONTAINERFILE (a few minutes cold: apt, uv, act, the locked wheels)"
  if "$ENGINE" build -f "$CONTAINERFILE" -t "$IMAGE" .; then
    res PASS build "$IMAGE (and its own self-check: the pinned versions answered, libportaudio.so.2 loaded)"
  else
    res FAIL build "$ENGINE build -f $CONTAINERFILE"
    echo "dev check: NOT OK - the image does not build; nothing below can be attempted" >&2
    exit 1
  fi
else
  res SKIP build "--no-build: using $IMAGE as it is"
fi

# A throwaway image that carries this checkout, so the checks run against the tree you are
# working on without ever writing into it (see the header).
CHECK_IMAGE="$IMAGE:check"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
{
  echo "FROM $IMAGE"
  echo "COPY --chown=dev:dev . /workspaces/minirew"
} >"$WORK/Containerfile"
if "$ENGINE" build -q -f "$WORK/Containerfile" -t "$CHECK_IMAGE" . >/dev/null; then
  res PASS context "the checkout, copied in (host .venv and caches stay out - see .dockerignore)"
else
  res FAIL context "could not stage the checkout into $CHECK_IMAGE"
  exit 1
fi

# `--env-file` style extras for the inner container, e.g. the docker socket (see the header).
# The `${ARR[@]+...}` form is for the bash 3.2 a macOS host still ships: an empty array there is
# an unbound variable, and the empty case (no CONTAINER_RUN_ARGS) is the common one.
read -r -a RUN_ARGS <<<"${CONTAINER_RUN_ARGS:-}"
inner() {
  "$ENGINE" run --rm ${RUN_ARGS[@]+"${RUN_ARGS[@]}"} -w /workspaces/minirew "$CHECK_IMAGE" bash -lc "$1"
}

# --------------------------------------------------------------------------------- 2 the pins
echo
echo "== the tools the image promises"
PINS='
want() { sed -n "s/^ARG $1=//p" deploy/container/Containerfile.dev | head -n1; }
fail=0
say() { printf "   %-8s %-12s %s\n" "$1" "$2" "$3"; }
py="$(python -c "import sys; print(\"%d.%d\" % sys.version_info[:2])")"
[ "$py" = "$(want PYTHON_VERSION)" ] || fail=1
say python "$py" "pinned $(want PYTHON_VERSION)"
uvv="$(uv --version | awk "{print \$2}")"
[ "$uvv" = "$(want UV_VERSION)" ] || fail=1
say uv "$uvv" "pinned $(want UV_VERSION)"
nov="$(node --version | sed "s/^v//")"
[ "$nov" = "$(want NODE_VERSION)" ] || fail=1
say node "$nov" "pinned $(want NODE_VERSION)"
say npm "$(npm --version)" "from the same tree"
say act "$(act --version | awk "{print \$3}")" "pinned $(want ACT_VERSION)"
say docker "$(docker --version | awk "{print \$3}" | tr -d ",")" "client only: the daemon is the host"
say git "$(git --version | awk "{print \$3}")" "act and the hook both need it"
python -c "import ctypes; ctypes.CDLL(\"libportaudio.so.2\")" \
  && say portaudio "loaded" "libportaudio.so.2 (sounddevice)" \
  || { say portaudio MISSING "libportaudio.so.2 does not load"; fail=1; }
jsdom_tree="$(ls -d /opt/npm-cache 2>/dev/null)"
[ -n "$jsdom_tree" ] && say npm-cache ready "npm ci ran at build time (package-lock.json)"
exit "$fail"'
if inner "$PINS"; then
  res PASS pins "every tool answers with the version the Containerfile pins"
else
  res FAIL pins "an installed tool is not the pinned one (see the table above)"
fi

# --------------------------------------------------------------------------------- 3 the jobs
if [[ "$FAST" == 1 ]]; then
  echo
  res SKIP jobs "--fast: bootstrap, lint and quick were not run"
else
  echo
  echo "== make bootstrap, make lint, make quick - inside the image, on the copied tree"
  if inner "make bootstrap BOOTSTRAP_ARGS='--yes --skip-tests' && .venv/bin/python -m pytest tests/test_dev_container.py -q && make lint && make quick"; then
    res PASS jobs "bootstrap --skip-tests, the container's own contract test, make lint, make quick"
  else
    res FAIL jobs "one of bootstrap / lint / quick is red inside the image (output above)"
  fi
fi

# --------------------------------------------------------------------------------- 4 the honest verdict on act
echo
echo "== make ci: what runner would these workflows get in here?"
if inner "bash scripts/ci/run_all.sh --list --no-record"; then
  res PASS "ci --list" "see the runner line above; docs/ci.md 3.1 says what each one costs"
else
  res FAIL "ci --list" "run_all.sh could not even list the workflows in the container"
fi

echo
if [[ "$n_fail" == 0 ]]; then
  echo "dev check: OK"
else
  echo "dev check: NOT OK - $n_fail step(s) failed"
fi
exit "$((n_fail > 0 ? 1 : 0))"
