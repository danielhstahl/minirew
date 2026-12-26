#!/usr/bin/env bash
# The release gate: does this commit deserve a version, and does the changelog say why?
#
#   scripts/ci/release_check.sh                       preflight the release this tree would cut
#   scripts/ci/release_check.sh --consistency         only the always-true rules (what ci.yml
#                                                     runs on every commit)
#   scripts/ci/release_check.sh --gate-ref            do nothing unless the ref is a v* tag
#   scripts/ci/release_check.sh --tag v1.2.0-rc1      pretend the tag being pushed is this one
#   scripts/ci/release_check.sh --json                machine-readable report
#   RELEASE_REF=refs/tags/v1.2.0 scripts/ci/release_check.sh   which ref to judge (Actions:
#                                                     GITHUB_REF is read when it is not set)
#
# What it fails for - see ``docs/ci.md`` §5 for the procedure these rules encode:
#
# * ``pyproject.toml`` has no ``[project] version``, or it is not ``X.Y.Z``;
# * a version literal is hard-coded somewhere under ``src/`` (it must come from
#   ``importlib.metadata``, so there is exactly one place to bump);
# * ``docs/CHANGELOG.md`` is missing, has no ``## [<version>] - YYYY-MM-DD`` section for the
#   version being shipped, or that section has none of Added/Fixed/Breaking, no bullets, or a
#   subsection this format does not know;
# * the version is not ahead of the last tag, or ``docs/CHANGELOG.md`` was not touched in the
#   commits since it;
# * the tag being pushed does not name the version, or that version is already tagged.
#
# On a dry-run (``v1.2.0-dryrun``) tag the last two - the rules about the release not having
# happened yet - are reported as notes instead of problems, and with ``--consistency`` only
# the format rules run, so an ordinary commit on a branch never goes red.
#
# Exit codes: 0 pass, 1 at least one problem, 2 the question cannot be asked (no repository).
#
# The rules live in scripts/ci/release_check.py, so they are unit-tested against fixture git
# repos (tests/test_release_flow.py) rather than only sampled by this wrapper.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

exec "$PY" "$ROOT/scripts/ci/release_check.py" check "$@"
