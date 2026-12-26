#!/usr/bin/env bash
# The deployment artifacts, checked the way a deployment is: staged into a throwaway root,
# booted for real off the EnvironmentFile systemd would hand it, and validated by whatever
# systemd/udev tools this runner happens to have.  ``docs/deployment.md`` is the contract;
# ``tests/test_deploy_artifacts.py`` is the static half; this is the half that runs something.
#
#   scripts/ci/deploy_check.sh                the whole check (no container engine needed)
#   scripts/ci/deploy_check.sh --container    ... and build the OCI image if podman/docker exist
#   scripts/ci/deploy_check.sh --keep DIR     leave the staged tree in DIR and print the paths
#   scripts/ci/deploy_check.sh --help         this header
#
# Why a script next to the pytest file: the pytest half can read a unit file but it cannot
# start a server.  What this proves, and nothing else can:
#
#   1. ``install.sh`` lays down the tree the document promises, into a prefix, as a normal user;
#   2. the ``EnvironmentFile`` it writes is valid *for systemd's parser* (no shell), and the
#      token, bind, port and data dir in it are what ``minirew serve`` then resolves;
#   3. a server booted that way answers ``/api/health`` without a token, ``401`` without one and
#      ``200`` with one, and serves the console - which is the ticket's acceptance criterion
#      with the ``systemctl`` part replaced by what a runner without systemd can do;
#   4. ``systemd-analyze verify`` and ``udevadm verify`` get run when the runner has them, and
#      their absence is reported rather than treated as a pass (this container has neither).
#
# The container image is NOT built by default: the CI runner has no container engine, and a
# check that silently skips is a check that stops existing.  ``--container`` runs it when
# podman or docker is present and says so either way.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

KEEP=""
WITH_CONTAINER=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep)
      KEEP="${2:?--keep wants a directory}"
      shift 2
      ;;
    --container)
      WITH_CONTAINER=1
      shift
      ;;
    -h | --help)
      sed -n '2,26p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--keep DIR] [--container] [--help]" >&2
      exit 2
      ;;
  esac
done

# The environment comes up only after the arguments are read, so `--help` never installs one.
# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
ensure_venv auto
resolve_tools

WORK="$(mktemp -d "${TMPDIR:-/tmp}/minirew-deploy-check.XXXXXX")"
STAGE="$WORK/stage"
cleanup() { [[ -n "$KEEP" ]] || rm -rf "$WORK"; }
trap cleanup EXIT
[[ -z "$KEEP" ]] || {
  mkdir -p "$KEEP"
  rm -rf "$KEEP"
  mv "$WORK" "$KEEP"
  WORK="$KEEP"
  STAGE="$WORK/stage"
}

fail() {
  printf '\nDEPLOY CHECK FAILED: %s\n' "$1" >&2
  exit 1
}

echo "== 1/5 the artifacts, the installer and the docs (pytest, static half)"
# The static half is a test file rather than more bash because it also has to fail a code
# change: the unit's contract with the settings resolver, the ADR's udev rule vs the shipped
# one, and "the Containerfile may only skip libfftw3 while nothing imports pyfftw".
"$PY" -m pytest -q tests/test_deploy_artifacts.py

echo
echo "== 2/5 stage a whole install into a throwaway root (as this user, no systemd)"
bash scripts/deploy/install.sh --dest "$STAGE" --no-apply --no-user --token "ci-deploy-token" \
  | sed 's/^/   /'
for path in \
  etc/systemd/system/minirew.service \
  etc/systemd/system/minidspd.service \
  etc/udev/rules.d/99-minirew-audio.rules \
  etc/udev/rules.d/99-minirew-minidsp.rules \
  etc/minirew/minirew.toml \
  etc/minirew/minirew.env; do
  [[ -f "$STAGE/$path" ]] || fail "install.sh did not write $path"
done
mode="$(stat -c '%a' "$STAGE/etc/minirew/minirew.env")"
[[ "$mode" == "640" ]] || fail "minirew.env is mode $mode, not 0640 (it holds the token)"
grep -q '^MINIREW_API_TOKEN=ci-deploy-token$' "$STAGE/etc/minirew/minirew.env" \
  || fail "the --token value did not reach the EnvironmentFile"

echo
echo "== 3/5 boot the staged config for real: EnvironmentFile -> serve -> health/401/200/UI"
# Exactly what the unit does, minus systemd: source the EnvironmentFile (systemd reads it
# itself, and `set -a; . file; set +a` is the closest shell equivalent), then run the server.
# The ExecStartPre equivalent runs first, so a bad config fails before anything binds.
ENV_FILE="$STAGE/etc/minirew/minirew.env"
PORT="$("$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
unset MINIREW_API_TOKEN MINIREW_API_BIND MINIREW_API_PORT MINIREW_API_ROOT MINIREW_DATA_DIR || true
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
export MINIREW_API_BIND=127.0.0.1
export MINIREW_API_PORT="$PORT"
export MINIREW_DATA_DIR="$WORK/data"
# `serve --json` prints the settings it resolved and then serves; unbuffered, so the live
# checks below can read that record while the process is still running.
export PYTHONUNBUFFERED=1

preflight="$("$PY" -m minirew.cli serve --print-config)"
printf '%s\n' "$preflight" | "$PY" -c '
import json, sys
cfg = json.load(sys.stdin)
assert cfg["auth"] is True, "the token from the EnvironmentFile did not apply: %s" % cfg
assert str(cfg["port"]) == sys.argv[1], cfg
assert cfg["data_dir"] == sys.argv[2], cfg
print("   preflight ok:", cfg["url"], "auth=", cfg["auth"], "root=", cfg["root"])
' "$PORT" "$WORK/data" || fail "the ExecStartPre preflight disagrees with the EnvironmentFile"

"$PY" -m minirew.cli --json serve >"$WORK/serve.json" 2>"$WORK/serve.log" &
SERVER=$!
cleanup_server() { kill "$SERVER" 2>/dev/null || true; }
trap 'cleanup_server; cleanup' EXIT
for _ in $(seq 1 60); do
  curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/health" 2>/dev/null && break
  sleep 0.5
done
curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/health" \
  || {
    cat "$WORK/serve.log" >&2
    fail "the server never answered /api/health on port $PORT"
  }

"$PY" - "$PORT" "$WORK/serve.json" "$MINIREW_API_TOKEN" <<'PY' || fail "the live server failed a check"
import json
import sys
import urllib.error
import urllib.request

port, config_path, token = sys.argv[1], sys.argv[2], sys.argv[3]
base = f"http://127.0.0.1:{port}"
# `minirew serve --json` prints the settings it resolved, which is the record that the
# EnvironmentFile reached the process; it never contains the token.
resolved = json.loads(open(config_path).read())
assert resolved["auth"] is True, resolved


def get(path, bearer=None):
    request = urllib.request.Request(base + path)
    if bearer:
        request.add_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


checks = []


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))


status, body = get("/api/health")
health = json.loads(body)
check("health answers without a token (a healthcheck needs no secret)", status == 200, str(status))
check("health says auth is on", health.get("auth") is True, str(health))
check("health reports the backend", health.get("backend") == "fake", str(health.get("backend")))

status, _ = get("/api/devices")
check("401 without the bearer token", status == 401, str(status))
status, body = get("/api/devices", token)
check("200 with the bearer token in the header", status == 200, str(status))
status, _ = get("/ui")
check("the console is served (the ticket's UI-over-the-LAN half)", status == 200, str(status))
status, _ = get("/docs")
check("the OpenAPI docs are served", status == 200, str(status))

width = max(len(name) for name, _, _ in checks)
for name, ok, detail in checks:
    print(f"   [{'ok' if ok else 'FAIL'}] {name.ljust(width)} {detail}")
if not all(ok for _, ok, _ in checks):
    sys.exit(1)
PY

kill "$SERVER" 2>/dev/null || true
wait "$SERVER" 2>/dev/null || true
trap cleanup EXIT

echo
echo "== 4/5 the system's own validators, when this runner has them"
if command -v systemd-analyze >/dev/null 2>&1; then
  echo "   systemd-analyze verify:"
  systemd-analyze verify "$STAGE/etc/systemd/system/minirew.service" 2>&1 | sed 's/^/     /'
else
  echo "   (no systemd-analyze here: the unit is checked structurally by the pytest half)"
fi
if command -v udevadm >/dev/null 2>&1 && udevadm verify --help >/dev/null 2>&1; then
  echo "   udevadm verify:"
  udevadm verify "$STAGE"/etc/udev/rules.d/*.rules 2>&1 | sed 's/^/     /'
else
  echo "   (no udevadm verify here: the rules are parsed by the pytest half instead)"
fi

echo
echo "== 5/5 the OCI image"
ENGINE=""
for candidate in podman docker; do
  if command -v "$candidate" >/dev/null 2>&1; then
    ENGINE="$candidate"
    break
  fi
done
if [[ "$WITH_CONTAINER" == 1 && -n "$ENGINE" ]]; then
  echo "   $ENGINE build -f deploy/container/Containerfile (this pulls wheels; a minute)"
  "$ENGINE" build -q -f deploy/container/Containerfile -t minirew:deploy-check . >/dev/null
  echo "   built minirew:deploy-check"
elif [[ -z "$ENGINE" ]]; then
  echo "   (no podman/docker on this runner: skipped, not passed - pass --container on a box"
  echo "    that has one; the Containerfile's content is checked by the pytest half)"
else
  echo "   (--container not given and an engine is present: run it explicitly)"
fi

echo
echo "deploy check: ok ($( [[ -n "$KEEP" ]] && echo "staged tree kept in $WORK" || echo "throwaway root cleaned up"))"
