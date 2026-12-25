#!/usr/bin/env bash
# Install (or remove) the post-commit hook that runs the coverage and benchmark workflows
# through act-mcp after every commit.  `make hooks` is this script.
#
#   scripts/dev/install-hooks.sh            install scripts/dev/post-commit into the hooks dir
#   scripts/dev/install-hooks.sh --status   is it installed, and does it match the source?
#   scripts/dev/install-hooks.sh --remove   uninstall (only ever removes our own block)
#   scripts/dev/install-hooks.sh --dir DIR  install into DIR instead, and point
#                                           core.hooksPath at it (kept in .git/config, so it
#                                           can be committed as .githooks for a whole team)
#   scripts/dev/install-hooks.sh --force    replace a foreign hook (backed up, never deleted)
#
# Why post-commit and not pre-commit: the commit already exists, so a red workflow can never
# cost you the work you just did - the hook reports, it does not gate.  Skip it for one commit
# with MACT_HOOK=0 (git's --no-verify does not skip post-commit).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

SOURCE="scripts/dev/post-commit"
MARKER=">>> minirew act-mcp post-commit (scripts/dev/install-hooks.sh) >>>"
END_MARKER="<<< minirew act-mcp post-commit <<<"
HOOK="post-commit"
MODE="install"
FORCE=0
HOOKS_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --status) MODE="status" ;;
    --remove) MODE="remove" ;;
    --force) FORCE=1 ;;
    --dir)
      shift
      [[ $# -gt 0 ]] || { echo "--dir needs a directory" >&2; exit 2; }
      HOOKS_DIR="$1"
      ;;
    -h | --help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "usage: $0 [--status|--remove|--force|--dir DIR]" >&2
      exit 2
      ;;
  esac
  shift
done

if [[ ! -f "$SOURCE" ]]; then
  echo "install-hooks: $SOURCE is missing - nothing to install" >&2
  exit 1
fi

# The block that goes into the hook: the source file under a shebang and markers, so the
# installed hook is executable on its own and --status/--remove can tell ours from somebody
# else's.  The source's own shebang is dropped (tail -n +2) - it becomes this header.
block() {
  echo "#!/usr/bin/env bash"
  echo "# $MARKER"
  echo "# installed from $SOURCE by scripts/dev/install-hooks.sh - edit the source, not this file"
  tail -n +2 "$SOURCE"
  echo "# $END_MARKER"
}

if [[ -n "$HOOKS_DIR" ]]; then
  target_dir="$HOOKS_DIR"
else
  target_dir="$(git -C "$ROOT" rev-parse --git-path hooks)"
  mkdir -p "$target_dir"
  target_dir="$(cd "$target_dir" && pwd)"
fi
target="$target_dir/$HOOK"

install() {
  if [[ -e "$target" ]] && ! grep -qF "$MARKER" "$target"; then
    if [[ "$FORCE" != 1 ]]; then
      echo "install-hooks: $target exists and is not ours; refusing to touch it" >&2
      echo "               re-run with --force (the file is kept as $HOOK.pre-minirew.bak)," >&2
      echo "               or add the block by hand: $SOURCE" >&2
      exit 1
    fi
    backup="$target_dir/$HOOK.pre-minirew.bak"
    cp -p "$target" "$backup"
    echo "install-hooks: kept the existing hook at $backup"
  fi
  tmp="$(mktemp)"
  block >"$tmp"
  # core.hooksPath is only touched when a --dir was asked for: leaving it alone means a
  # clone with its own hooksPath keeps working.
  if [[ -n "$HOOKS_DIR" ]]; then
    mkdir -p "$HOOKS_DIR"
    git -C "$ROOT" config core.hooksPath "$HOOKS_DIR"
    echo "install-hooks: git config core.hooksPath -> $HOOKS_DIR"
  fi
  mv "$tmp" "$target"
  chmod 755 "$target"
  echo "install-hooks: installed $target"
  echo "               every commit now runs scripts/ci/run_all.sh (act-mcp -> act -> local)"
  echo "               skip one commit with MACT_HOOK=0; uninstall with --remove"
}

remove() {
  if [[ ! -e "$target" ]]; then
    echo "install-hooks: no hook at $target"
    return 0
  fi
  if grep -qF "$MARKER" "$target"; then
    rm -f "$target"
    echo "install-hooks: removed $target"
    if [[ -n "$(git -C "$ROOT" config --get core.hooksPath 2>/dev/null || true)" ]]; then
      echo "               core.hooksPath is still set: git config --unset core.hooksPath if you set it here"
    fi
  else
    echo "install-hooks: $target is not ours; left alone" >&2
    exit 1
  fi
}

status() {
  if [[ ! -e "$target" ]]; then
    echo "install-hooks: not installed ($target does not exist)"
    exit 1
  fi
  if ! grep -qF "$MARKER" "$target"; then
    echo "install-hooks: $target exists but is not ours (--status cannot judge it)"
    exit 1
  fi
  if diff <(block) "$target" >/dev/null 2>&1; then
    echo "install-hooks: installed and current ($target)"
  else
    echo "install-hooks: installed but STALE - $SOURCE changed since; re-run to update"
    exit 1
  fi
}

case "$MODE" in
  install) install ;;
  remove) remove ;;
  status) status ;;
esac
