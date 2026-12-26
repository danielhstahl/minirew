#!/usr/bin/env bash
# What kind of run is this, and what may it publish?  One step, and the workflow's `if:` lines
# read its outputs - so the policy lives here, not in expressions (docs/ci.md §5).
#
#   scripts/ci/release_mode.sh                       decide from $GITHUB_REF / $RELEASE_TAG
#   scripts/ci/release_mode.sh --tag v1.2.0-rc1      decide for that tag
#   scripts/ci/release_mode.sh --print-mode          just the word: release | prerelease |
#                                                    dry-run | none
#   DISPATCH_DRY_RUN=true scripts/ci/release_mode.sh a dry run with no tag (the dispatch input)
#   PYPI_PUBLISH=true scripts/ci/release_mode.sh     the repository variable that lets a final
#                                                    tag reach PyPI (absent means: never)
#
# It writes these step outputs to $GITHUB_OUTPUT when Actions provides the file, and always
# prints them, so the same command answers on a laptop:
#
#   mode=release|prerelease|dry-run|none
#   ref_is_release=true|false      is this ref a release (or rehearsal) tag at all
#   tag=v1.2.0                     the tag being shipped
#   version=1.2.0                  the version it names
#   prerelease=true|false          publish the GitHub Release as a pre-release
#   publish_release=true|false     create the GitHub Release
#   publish_pypi=true|false        upload to PyPI (final tag *and* PYPI_PUBLISH=true)
#
# Nothing here is a verdict about the repository - that is scripts/ci/release_check.sh.  And
# nothing is inferred from a commit message: the ref, the tag and two variables decide.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# shellcheck source=./uv_env.sh
. "$ROOT/scripts/ci/uv_env.sh"
resolve_tools

exec "$PY" "$ROOT/scripts/ci/release_check.py" mode "$@"
