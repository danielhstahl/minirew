#!/usr/bin/env bash
# Best-effort install of the pinned jsdom that scripts/ci/web_render_check.js needs.
#
# The render check is the only part of the console checks that wants a DOM, and npm may be
# unreachable (airgapped runner, no network on a fork). That must not turn the console red,
# so this always exits 0 and web_check.sh skips the render half when jsdom is absent - what
# it may never do is say nothing. Every path out of this script prints which half of
# `make web-check` is about to be skipped, and why.
#
# It lives in a script rather than in the workflow because the CI contract
# (tests/test_ci_contract.py) allows exactly one kind of run step: `bash scripts/ci/x.sh`.
#
#   scripts/ci/jsdom_install.sh          install the locked version into .ci/jsdom
#   scripts/ci/jsdom_install.sh --status report what is installed; install nothing
#   JSDOM_PREFIX=/tmp/jsdom scripts/ci/jsdom_install.sh
#
# The version is not a knob any more (`mini-hv3.4`). It used to be
# `JSDOM_VERSION=${JSDOM_VERSION:-jsdom}`, i.e. "whatever npm resolves today", so the render
# check - the step that proves the console still paints - could change behaviour between two
# identical commits. jsdom now lives in the committed package.json and package-lock.json next
# to this repository's own lock file, and it is installed with `npm ci`, which refuses to
# install anything the lock file does not name. Bumping it is `npm install jsdom@<x> && npm
# install --package-lock-only`, then committing both files - the same two-file commit as
# `pyproject.toml` + `uv.lock` (scripts/ci/lock_check.sh).
#
# The tree goes under .ci/jsdom (gitignored scratch) rather than a root node_modules, so a
# Python checkout does not grow a directory nobody imports; the manifests are copied in,
# because `npm ci` wants package.json, the lock file and node_modules in one directory.
set -uo pipefail   # deliberately not -e: a failed install is not an error here

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PREFIX="${JSDOM_PREFIX:-$ROOT/.ci/jsdom}"
MANIFEST_DIR="${JSDOM_MANIFEST_DIR:-$ROOT}"

STATUS_ONLY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --status)
      STATUS_ONLY=1
      shift
      ;;
    -h | --help)
      sed -n '2,30p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--status]" >&2
      exit 2
      ;;
  esac
done

# The version the lock file pins, or "" when it cannot be read. node reads its own JSON: no
# jq dependency, and the same file npm will install from.
locked_version() {
  node -e '
    const path = require("path");
    const dir = process.argv[1];
    let lock;
    try {
      lock = require(path.join(dir, "package-lock.json"));
      const entry = (lock.packages || {})["node_modules/jsdom"];
      if (entry && entry.version) {
        console.log(entry.version);
        process.exit(0);
      }
      const manifest = require(path.join(dir, "package.json"));
      const spec = (manifest.dependencies || {})["jsdom"] || "";
      if (/^[0-9]+\.[0-9]+\.[0-9]+$/.test(spec)) console.log(spec);
    } catch { /* reported by the caller, which says what it skipped */ }
  ' "$MANIFEST_DIR" 2>/dev/null
}

# The version actually sitting in the prefix, or "" when nothing (or garbage) is there.
installed_version() {
  node -e '
    try {
      console.log(require(require("path").join(process.argv[1], "node_modules", "jsdom", "package.json")).version);
    } catch {}
  ' "$PREFIX" 2>/dev/null
}

if ! command -v node >/dev/null 2>&1; then
  echo "jsdom_install: node not found - the render check will be skipped (the smoke half still runs)"
  exit 0
fi

WANT="$(locked_version)"
if [[ -z "$WANT" ]]; then
  printf '%s\n' \
    "jsdom_install: SKIPPED - cannot read a pinned jsdom version from $MANIFEST_DIR." \
    "   wanted:   package.json + package-lock.json, with jsdom pinned exactly (29.1.1 style)" \
    "   the fix:  npm install jsdom@<x> && npm install --package-lock-only, commit both files" \
    "   the render check will be skipped; the rest of make web-check still runs."
  exit 0
fi

HAVE="$(installed_version)"

if [[ "$STATUS_ONLY" == 1 ]]; then
  echo "jsdom_install: --status: locked $WANT, installed ${HAVE:-nothing} under $PREFIX"
  exit 0
fi

if [[ "$HAVE" == "$WANT" ]]; then
  # The second run of CI, or a warm cache restored from `actions/cache`. Nothing to do, and
  # nothing is downloaded to find that out - which is what makes this a no-op rather than a
  # reinstall that happens to end at the same version.
  echo "jsdom_install: already present at $HAVE (the locked version) under $PREFIX - no-op"
  exit 0
fi

if ! command -v npm >/dev/null 2>&1; then
  echo "jsdom_install: npm not found - the render check will be skipped (the smoke half still runs)"
  exit 0
fi

mkdir -p "$PREFIX"
if [[ ! -f "$MANIFEST_DIR/package.json" || ! -f "$MANIFEST_DIR/package-lock.json" ]]; then
  printf '%s\n' \
    "jsdom_install: SKIPPED - $MANIFEST_DIR is missing package.json or package-lock.json," \
    "   so there is nothing pinned to install and the render check will be skipped." \
    "   both files are committed; restore them (see scripts/ci/jsdom_install.sh --help)."
  exit 0
fi
cp -f "$MANIFEST_DIR/package.json" "$MANIFEST_DIR/package-lock.json" "$PREFIX/"

echo "jsdom_install: npm ci --prefix $PREFIX (locked jsdom $WANT${HAVE:+, replacing $HAVE})"
# `npm ci` (not `npm install`): it installs exactly the tree the lock file records and fails
# if package.json and package-lock.json disagree, so two identical commits cannot get two
# different render checks. --no-audit/--no-fund keep the job log about this install.
if ! (cd "$PREFIX" && npm ci --silent --no-audit --no-fund); then
  printf '%s\n' \
    "jsdom_install: npm ci failed (no registry? no token? a lock file npm rejects?) - the" \
    "   render check will be skipped; the rest of make web-check still runs."
  exit 0
fi

NOW="$(installed_version)"
if [[ "$NOW" != "$WANT" ]]; then
  printf '%s\n' \
    "jsdom_install: installed ${NOW:-nothing}, but the lock file pins $WANT - the render" \
    "   check will run against the wrong jsdom; re-run \`npm install --package-lock-only\`."
  exit 0
fi
echo "jsdom_install: installed jsdom $NOW under $PREFIX (the locked version)"
exit 0
