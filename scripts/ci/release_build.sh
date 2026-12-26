#!/usr/bin/env bash
# Build what a release ships - the sdist and the wheel - and prove they carry the version.
#
#   scripts/ci/release_build.sh                      build into ./dist (and verify it)
#   DIST=build/wheels scripts/ci/release_build.sh    somewhere else
#   NOTES=build/notes.md scripts/ci/release_build.sh  where the release body goes
#   scripts/ci/release_build.sh --gate-ref           build nothing unless the ref is a release
#                                                    or dry-run tag (what the workflow passes,
#                                                    so `make ci` on a branch does not build)
#   RELEASE_REF=refs/tags/v1.2.0-dryrun scripts/ci/release_build.sh   rehearse a tag locally
#
# Three promises, in this order:
#
# 1. the artefacts exist: ``uv build`` (the environment manager of record) makes an sdist and a
#    wheel, with ``python -m build`` as the fallback for a box with no uv;
# 2. they carry the version: ``release_check.py built`` opens the wheel's METADATA and the
#    sdist's own pyproject.toml and refuses either whose version is not the one declared -
#    that is what "single source of truth" means when someone bumps one file and not the other;
# 3. there is a release body: the changelog section for this version is written to
#    ``release-notes.md`` for the GitHub Release step to attach.  A missing section is a note
#    here, not a failure, because a dry run exists precisely to be run on a tree that is not
#    ready.
#
# Exit codes: 0 built (or deliberately nothing), 1 build or verification failed, 127 no build
# tool at all.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

GATE=0
for arg in "$@"; do
  case "$arg" in
    --gate-ref) GATE=1 ;;
    *)
      echo "usage: $0 [--gate-ref]" >&2
      exit 2
      ;;
  esac
done

DIST_DIR="${DIST-dist}"
NOTES_FILE="${NOTES-release-notes.md}"
MODE="$("$PY" "$ROOT/scripts/ci/release_check.py" mode --print-mode --quiet)"

if [[ "$GATE" == 1 && "$MODE" == "none" ]]; then
  echo "release_build: not a release ref - nothing to build, nothing to publish"
  echo "release_build: (a release tag is v<version>; see docs/ci.md §5)"
  exit 0
fi

echo "== build the sdist and the wheel ($MODE, -> $DIST_DIR) =="
if command -v uv >/dev/null 2>&1; then
  # `uv build` renamed its output flag (--out -> --out-dir) along the way; ask the binary
  # rather than assume the box has the newest one.
  OUT_FLAG=--out
  uv build --help 2>&1 | grep -q -- "--out-dir" && OUT_FLAG=--out-dir
  # Build with the interpreter this script resolved, not whatever `uv` would pick: CI pins
  # UV_PYTHON to a matrix row (and UV_PYTHON_DOWNLOADS=never), and the artefacts a release
  # ships have to come from the interpreter that row is testing.
  uv build "$OUT_FLAG" "$DIST_DIR" --python "$PY"
elif "$PY" -c "import build" >/dev/null 2>&1; then
  echo "uv not on PATH: falling back to python -m build" >&2
  "$PY" -m build --outdir "$DIST_DIR"
else
  echo "release_build: neither uv nor the 'build' module is available" >&2
  echo "release_build: install uv (https://docs.astral.sh/uv/) or: $PY -m pip install build" >&2
  exit 127
fi

echo "== the artefacts carry the declared version =="
"$PY" "$ROOT/scripts/ci/release_check.py" built --dist "$DIST_DIR"

echo "== the release body =="
# The changelog section for this version, then the SHA-256 of every artefact.  They go in the
# release *notes* rather than in dist/: the PyPI action uploads everything it finds in dist/,
# and PyPI refuses anything that is not an sdist or a wheel.
if ! "$PY" "$ROOT/scripts/ci/release_check.py" notes --out "$NOTES_FILE"; then
  echo "  note: no changelog section for this version yet - the body starts empty"
  printf '# %s of %s\n' "$MODE" "$("$PY" "$ROOT/scripts/ci/release_check.py" version)" >"$NOTES_FILE"
fi

{
  echo ""
  echo "SHA-256:"
  echo ""
  echo '```'
  (cd "$DIST_DIR" && sha256sum -- ./*)
  echo '```'
} >>"$NOTES_FILE"
echo "wrote $NOTES_FILE"

ls -l "$DIST_DIR"
