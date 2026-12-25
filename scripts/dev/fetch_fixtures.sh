#!/usr/bin/env bash
# Re-pull the vendored miniDSP / REW / MSO reference fixtures from upstream.
#
#   scripts/dev/fetch_fixtures.sh              download everything into tests/fixtures/
#   scripts/dev/fetch_fixtures.sh --check      verify what is already on disk (no network)
#   scripts/dev/fetch_fixtures.sh --list       show the plan and exit
#   scripts/dev/fetch_fixtures.sh --only PATH  fetch one fixture (path as in the manifest)
#
# Where things come from is not hardcoded here: every URL, destination, sha256 and shape
# lives in tests/fixtures/expected.json (the single manifest), and the arithmetic is in
# scripts/dev/fixtures.py - this script only moves bytes.
#
# Downloads are pinned to the commit named in the manifest, so a re-run is byte-reproducible
# and an upstream force-push cannot silently change a fixture: a hash mismatch is an error,
# never a silent update.  After an *intentional* upstream bump you re-record the manifest
# with `scripts/dev/fixtures.py --refresh` and commit the diff (see tests/fixtures/README.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

MANIFEST="tests/fixtures/expected.json"
FIXTURES_DIR="tests/fixtures"
PY="${MINIREW_PY:-}"
if [[ -z "$PY" ]]; then
  if [[ -x .venv/bin/python ]]; then
    PY=.venv/bin/python
  else
    PY="$(command -v python3 || command -v python || true)"
  fi
fi
[[ -n "$PY" ]] || { echo "fetch_fixtures.sh: no python3 found (set MINIREW_PY)" >&2; exit 127; }
[[ -f "$MANIFEST" ]] || { echo "fetch_fixtures.sh: $MANIFEST is missing" >&2; exit 1; }

MODE="fetch"
ONLY=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) MODE="check" ;;
    --list) MODE="list" ;;
    --fetch) MODE="fetch" ;;
    --only)
      shift
      [[ $# -gt 0 ]] || { echo "--only needs a fixture path" >&2; exit 2; }
      ONLY="$1"
      ;;
    -h|--help)
      sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "usage: $0 [--check|--list|--fetch] [--only PATH]" >&2; exit 2 ;;
  esac
  shift
done

if [[ "$MODE" == "check" ]]; then
  exec "$PY" scripts/dev/fixtures.py --check --manifest "$MANIFEST" --fixtures-dir "$FIXTURES_DIR"
fi

PLAN_FILE="$(mktemp)"
trap 'rm -f "$PLAN_FILE"' EXIT
"$PY" scripts/dev/fixtures.py --plan --manifest "$MANIFEST" --fixtures-dir "$FIXTURES_DIR" >"$PLAN_FILE"
if [[ -n "$ONLY" ]]; then
  want="$FIXTURES_DIR/$ONLY"
  awk -F'\t' -v want="$want" '$2 == want' "$PLAN_FILE" >"$PLAN_FILE.only" || true
  if [[ ! -s "$PLAN_FILE.only" ]]; then
    echo "fetch_fixtures.sh: $ONLY is not in $MANIFEST" >&2
    exit 1
  fi
  mv "$PLAN_FILE.only" "$PLAN_FILE"
fi

if [[ "$MODE" == "list" ]]; then
  cut -f1,2 "$PLAN_FILE" | awk -F'\t' '{printf "%s\n  -> %s\n", $1, $2}'
  exit 0
fi

command -v curl >/dev/null 2>&1 || { echo "fetch_fixtures.sh: curl is required" >&2; exit 127; }

fetched=0
while IFS=$'\t' read -r url dest; do
  [[ -n "$url" ]] || continue
  mkdir -p "$(dirname "$dest")"
  echo "curl $url"
  # fail on 404, keep the existing file if the download is truncated
  curl --fail --silent --show-error --location --output "$dest.part" "$url"
  mv "$dest.part" "$dest"
  fetched=$((fetched + 1))
done <"$PLAN_FILE"

echo "fetched $fetched fixture(s); verifying against $MANIFEST"
"$PY" scripts/dev/fixtures.py --check --manifest "$MANIFEST" --fixtures-dir "$FIXTURES_DIR"
echo "fetch_fixtures.sh: OK - every file matches the manifest"
