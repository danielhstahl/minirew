#!/usr/bin/env bash
# Install minirew as a Linux service: the user, the directories, the config file, the token
# file, the udev rules and the systemd units - in that order, idempotently, and never
# overwriting an operator's edit.  docs/deployment.md is the long version of what this does
# and why each piece is needed; this script is the same steps written down once, so they are
# the same on every box.
#
#   sudo scripts/deploy/install.sh                      install and start
#   sudo scripts/deploy/install.sh --gen-token          ... and fill in a bearer token
#   sudo scripts/deploy/install.sh --venv /srv/minirew  the venv the unit's ExecStart uses
#   sudo scripts/deploy/install.sh --no-apply           write files, run no systemctl/udevadm
#   sudo scripts/deploy/install.sh --dest /tmp/stage    stage into another root (CI, packages)
#   sudo scripts/deploy/install.sh --dry-run            print the actions, change nothing
#   scripts/deploy/install.sh --help                    this header
#
# Idempotence rules, because a deploy script that rewrites /etc is a deploy script that
# loses someone's token one day:
#
#   * /etc/minirew/minirew.toml and /etc/minirew/minirew.env are created from the shipped
#     examples only when absent; an existing file is left alone and reported.
#   * the units and the rules are declarative, so they are always refreshed (that is how an
#     upgrade ships a hardening fix) - into /etc, never into /lib.
#   * the service is enabled and started at the end; --no-apply stops every systemctl,
#     udevadm and user-creation side effect, so the whole thing can be rehearsed.
#
# Exit codes: 0 done, 2 bad arguments or a refused precondition (not root, no systemd),
# 1 a step failed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

DEST="/"
VENV="/opt/minirew"
TOKEN=""
GEN_TOKEN=0
APPLY=1
MAKE_USER=1
DRY=0
MINIDSPD=1

usage() { sed -n '2,27p' "$0"; }
log() { printf '%s\n' "$*"; }
run() {
  if [[ "$DRY" == 1 ]]; then
    printf '  [dry] %s\n' "$*"
    return 0
  fi
  "$@"
}
die() {
  printf 'install: %s\n' "$1" >&2
  exit "${2:-1}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dest) DEST="${2:?--dest wants a directory}"; shift 2 ;;
    --venv) VENV="${2:?--venv wants a virtualenv directory}"; shift 2 ;;
    --token) TOKEN="${2:?--token wants the bearer token}"; shift 2 ;;
    --gen-token) GEN_TOKEN=1; shift ;;
    --no-apply) APPLY=0; shift ;;
    --no-user) MAKE_USER=0; shift ;;
    --no-minidspd) MINIDSPD=0; shift ;;
    --dry-run) DRY=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *)
      echo "usage: $0 [--dest DIR] [--venv DIR] [--token T | --gen-token]" >&2
      echo "       [--no-apply] [--no-user] [--no-minidspd] [--dry-run] [--help]" >&2
      exit 2
      ;;
  esac
done

[[ -d "$ROOT/deploy" ]] || die "no deploy/ next to this script - run it from a checkout" 2
for f in systemd/minirew.service systemd/minidspd.service systemd/minirew.env.example \
  udev/99-minirew-audio.rules udev/99-minirew-minidsp.rules; do
  [[ -f "$ROOT/deploy/$f" ]] || die "deploy/$f is missing from the checkout" 2
done
[[ -f "$ROOT/configs/minirew.example.toml" ]] || die "configs/minirew.example.toml is missing" 2

EUID_NOW="$(id -u)"
if [[ "$EUID_NOW" == 0 ]]; then
  OWNER=root
  GROUP="$(getent group minirew >/dev/null 2>&1 && echo minirew || echo root)"
else
  OWNER="$(id -un)"
  GROUP="$(id -gn)"
fi

if [[ "$DEST" == "/" ]]; then
  [[ "$EUID_NOW" == 0 ]] || die "installing to / needs root: sudo $0" 2
  if [[ "$DRY" == 0 && ! -d /run/systemd/system ]]; then
    # WSL1, a chroot and most containers have no systemd: the units would install and never
    # run.  --dry-run stays allowed, so the docs can show the plan on any machine.
    die "no systemd here (/run/systemd/system is missing). Run the steps in docs/deployment.md" 2
  fi
fi

ETC="$DEST/etc/minirew"
ETC_SYSTEMD="$DEST/etc/systemd/system"
ETC_UDEV="$DEST/etc/udev/rules.d"

log "== minirew service install (dest=$DEST venv=$VENV apply=$APPLY dry=$DRY)"

# -- 1. the user and its groups -------------------------------------------------------------
# minirew needs its own uid so the state directory has an owner, and the `audio` group so
# /dev/snd (mode 0660 group audio) opens for it.  A desktop user does NOT need this: logind
# hands the console session's user the sound nodes through a uaccess ACL, which is exactly
# the grant a system service never gets.
if [[ "$MAKE_USER" == 1 && "$EUID_NOW" == 0 && "$DRY" == 0 ]]; then
  getent group minirew >/dev/null || run groupadd --system minirew
  getent passwd minirew >/dev/null \
    || run useradd --system --gid minirew --home-dir /var/lib/minirew \
      --shell /usr/sbin/nologin --comment "minirew service user" minirew
  # -aG, never a bare -G: the bare form replaces the whole supplementary list.
  run usermod -aG audio minirew || log "  (no audio group here: a rig-less install, fine for API-only)"
  if [[ "$MINIDSPD" == 1 ]]; then
    getent group minidsp >/dev/null || run groupadd --system minidsp || true
  fi
else
  log "  [skip] user minirew (--no-user, not root, or --dry-run)"
fi
# Re-derived: on a fresh install the group did not exist when OWNER/GROUP were computed.
if [[ "$EUID_NOW" == 0 ]] && getent group minirew >/dev/null 2>&1; then
  GROUP=minirew
fi

# -- 2. the directories ---------------------------------------------------------------------
run install -d -m 0750 -o "$OWNER" -g "$GROUP" "$ETC"
run install -d -m 0755 "$ETC_SYSTEMD" "$ETC_UDEV"
run install -d -m 0750 -o "$OWNER" -g "$GROUP" "$DEST/var/lib/minirew" "$DEST/var/cache/minirew"

# -- 3. the config file (created once, never overwritten) -----------------------------------
if [[ -f "$ETC/minirew.toml" ]]; then
  log "  [keep] $ETC/minirew.toml already exists (not overwritten)"
else
  run install -m 0640 "$ROOT/configs/minirew.example.toml" "$ETC/minirew.toml"
  log "  wrote $ETC/minirew.toml from configs/minirew.example.toml"
  log "       -> set [audio] backend = \"alsa\" and the two device names in it before measuring"
fi

# -- 4. the EnvironmentFile (the secret) ----------------------------------------------------
# systemd reads this file itself: no `export`, no `$(...)`, no quotes - see its header.
# Root:group minirew 0640, because it carries the bearer token.
new_token="$TOKEN"
if [[ -z "$new_token" && "$GEN_TOKEN" == 1 ]]; then
  if command -v openssl >/dev/null 2>&1; then
    new_token="$(openssl rand -hex 32)"
  else
    new_token="$(tr -dc 'a-f0-9' </dev/urandom | head -c 64)"
  fi
fi
if [[ -f "$ETC/minirew.env" ]]; then
  log "  [keep] $ETC/minirew.env already exists - rotate the token by editing it in place"
elif [[ "$DRY" == 1 ]]; then
  log "  [dry] write $ETC/minirew.env (mode 0640)$([[ -n "$new_token" ]] && echo ", token filled in")"
else
  if [[ -n "$new_token" ]]; then
    sed "s|^MINIREW_API_TOKEN=.*|MINIREW_API_TOKEN=$new_token|" \
      "$ROOT/deploy/systemd/minirew.env.example" >"$ETC/minirew.env"
  else
    cp "$ROOT/deploy/systemd/minirew.env.example" "$ETC/minirew.env"
  fi
  chmod 0640 "$ETC/minirew.env"
  [[ "$EUID_NOW" == 0 ]] && chown "root:$GROUP" "$ETC/minirew.env" || true
  log "  wrote $ETC/minirew.env (mode 0640)$([[ -n "$new_token" ]] && echo ", token filled in")"
fi

# -- 5. the udev rules ----------------------------------------------------------------------
for rule in 99-minirew-audio.rules 99-minirew-minidsp.rules; do
  run install -m 0644 "$ROOT/deploy/udev/$rule" "$ETC_UDEV/$rule"
done
log "  installed 99-minirew-audio.rules and 99-minirew-minidsp.rules into $ETC_UDEV"

# -- 6. the units ---------------------------------------------------------------------------
install_unit() {
  local unit="$1"
  if [[ "$DRY" == 1 ]]; then
    log "  [dry] install deploy/systemd/$unit -> $ETC_SYSTEMD/$unit"
    return 0
  fi
  # The venv path is the one machine-specific field in the file.  Rewriting the installed
  # copy beats editing a shipped artefact, and keeps the copy in the repo verifiable by the
  # test suite (tests/test_deploy_artifacts.py reads the repo file, not this one).
  sed "s|/opt/minirew/bin|$VENV/bin|g" "$ROOT/deploy/systemd/$unit" >"$ETC_SYSTEMD/$unit"
  chmod 0644 "$ETC_SYSTEMD/$unit"
}
install_unit minirew.service
if [[ "$MINIDSPD" == 1 ]]; then
  install_unit minidspd.service
fi
log "  installed minirew.service$([[ "$MINIDSPD" == 1 ]] && echo " and minidspd.service") into $ETC_SYSTEMD"

# -- 7. hand it to the system ---------------------------------------------------------------
if [[ "$APPLY" == 0 ]]; then
  log "  [skip] udevadm and systemctl (--no-apply).  To activate:"
  log "         sudo udevadm control --reload-rules && sudo udevadm trigger --action=add"
  log "         sudo systemctl daemon-reload && sudo systemctl enable --now minirew"
  exit 0
fi

log "== telling udev and systemd about it"
if command -v udevadm >/dev/null 2>&1; then
  run udevadm control --reload-rules
  # --action=add, not the default `change`: the rules below are ACTION=="add" rules, so a
  # plain `udevadm trigger` reloads them and re-applies nothing to the devices already there.
  run udevadm trigger --action=add --subsystem-match=sound
  run udevadm trigger --action=add --subsystem-match=usb
else
  log "  (no udevadm: reload the rules by hand)"
fi
run systemctl daemon-reload
run systemctl enable --now minirew

log
log "== done.  Now check it:"
cat <<CHECK
  systemctl status minirew --no-pager
  journalctl -u minirew -n 30 --no-pager
  # what the service resolved, and where it says it will listen:
  sudo -u minirew sh -c 'set -a; . $ETC/minirew.env; set +a; exec $VENV/bin/minirew serve --print-config'
  # liveness, no secret needed (the health route is unauthenticated on purpose):
  curl -s http://127.0.0.1:8080/api/health
  # one authenticated call, using the token from the file the service reads:
  TOKEN=\$(sh -c 'set -a; . $ETC/minirew.env; set +a; echo "\$MINIREW_API_TOKEN"')
  curl -s -H "Authorization: Bearer \$TOKEN" http://127.0.0.1:8080/api/devices
  # the rig it will measure - the part that needs the udev rules and the audio group:
  minirew --backend alsa audio list
  minirew --backend alsa smoke --input UMIK-2 --output "Flex HT"
CHECK
