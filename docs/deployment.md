# Deploying the box: `minirew serve` as a Linux service (`mini-pep.5`)

Scope: taking this repo from a checkout to a **headless box that measures and answers over the
LAN** - a dedicated user, a systemd unit, udev rules for the two USB devices, a token, TLS or a
tunnel, a firewall rule, an optional OCI image, and the USB-audio gotchas (44.1 kHz, PipeWire vs
`plughw`, block latency) that make the difference between a measurement and a story.

Written against Debian 12 and Ubuntu 22.04/24.04 (systemd + udev + ALSA, no desktop). Every
artefact referenced here is in the repo, and `scripts/ci/deploy_check.sh` (`make deploy-check`)
checks them the way CI does:

| artefact | what it is |
| --- | --- |
| `deploy/systemd/minirew.service` | the service: `Type=exec`, `User=minirew` + `audio`, `EnvironmentFile`, hardening |
| `deploy/systemd/minirew.env.example` | the `EnvironmentFile` - bind, port, **token** |
| `deploy/systemd/minidspd.service` | optional sidecar: the minidsp-rs daemon (ADR 0004) |
| `deploy/udev/99-minirew-audio.rules` | stable ALSA card names + no USB autosuspend for the mic and the Flex HT/HTx (the product matches glob `Flex HT*`, because `"Flex HT"` would not match a Flex **HTx**) |
| `deploy/udev/99-minirew-minidsp.rules` | `/dev/hidraw*` for the Flex HT/HTx control interface, one group, `0660` |
| `deploy/container/Containerfile` | the OCI image (same settings, no systemd) |
| `deploy/container/Containerfile.dev` | the **development** image: the toolchain CI runs (uv, node, act, docker CLI, `libportaudio2`, ALSA utils, git, curl) - see §7.1 |
| `.devcontainer/devcontainer.json` | that image as a VS Code dev container: `make bootstrap` on open, the audio/docker mounts opt-in (§7.1) |
| `scripts/deploy/install.sh` | all of the below, idempotently, in one command |

The API contract itself is [api.md](api.md); the console's manual is
[web-ui.md](web-ui.md); the box's control path is
[ADR 0004](adr/0004-minidsp-transport.md).

---

## 1. The shape of it

```
  who                          transport                    the box
  ──────────────────────────   ──────────────────────────   ──────────────────────────────────
  browser, `minirew --remote`  TLS :443, bearer token  ─►   caddy / nginx   <- the open port
                                                            │ proxy_pass, loopback only
                                                            ▼
                                                            minirew.service  127.0.0.1:8080
                                                            User=minirew, in group audio
                                                            StateDirectory=/var/lib/minirew
                                                            (runs/ plans/ profiles/ history.db)
                                                            │                   │
                                              ALSA /dev/snd │                   │ unix socket
                                                            ▼                   ▼
                                                     Flex HT out +        minidspd ─► /dev/hidrawN
                                                     UMIK-2 in            (optional, ADR 0004)
                                                     (snd-usb-audio)
```

Three rules the whole document follows from:

* **one process, one port.** `minirew serve` is the API, the console and the SSE stream on one
  TCP port, and that port is always the one you configured (never ephemeral). Socket activation
  would be a lie here: uvicorn binds its own socket and does not read `LISTEN_FDS`, so there is
  deliberately no `minirew.socket` (the note at the bottom of the unit file).
* **the token is the whole access control**, so a bind that is not loopback without a token is
  refused before the socket opens (`ServerSettings.validate`, and the unit's `ExecStartPre`
  preflight is what turns that refusal into a failed start with a readable journal line).
* **the sound card is a device node, not a URL.** Anything that reaches `/dev/snd` can play a
  100 dB sweep, which is why the service gets its own user in the `audio` group rather than
  running as root, and why the hardening block in the unit is not decoration.

## 2. The short path

On a Debian/Ubuntu host with this checkout at `/usr/local/src/minirew`:

```bash
sudo apt-get install -y python3-venv python3-pip libportaudio2 alsa-utils
sudo python3 -m venv /opt/minirew && sudo /opt/minirew/bin/pip install /usr/local/src/minirew
sudo /usr/local/src/minirew/scripts/deploy/install.sh --gen-token
systemctl status minirew --no-pager && curl -s http://127.0.0.1:8080/api/health
```

`install.sh` creates `minirew` (in `audio`), `/etc/minirew/{minirew.toml,minirew.env}`,
the two udev rules and both units, reloads udev and systemd, and enables the service. It never
overwrites an existing `/etc/minirew` file. Read the rest of this page before you open the port
to the LAN - but the loopback default means running it is safe first and exciting later.

| flag | why it exists |
| --- | --- |
| `--token VALUE` | write the bearer token straight into the new `minirew.env` (otherwise the file is created with an empty token, which is only correct on loopback) |
| `--gen-token` | generate one with `openssl rand -hex 32` (falling back to `/dev/urandom`) instead of pasting it |
| `--venv DIR` | the venv `ExecStart` runs; default `/opt/minirew` |
| `--no-apply` | write the files, run no `udevadm`/`systemctl` and touch no user - the rehearsal |
| `--no-user` | leave `minirew` alone because you (or a package manager) manage it |
| `--no-minidspd` | skip the optional sidecar unit and the `minidsp` group (§5) |
| `--dest DIR` | install into another root, for packaging and for CI (`--dest /tmp/stage`) |
| `--dry-run` | print the actions, change nothing |

Everything it does is in §3 below, so a failure half-way through is recoverable by hand.

## 3. The long way, one step at a time

Everything `install.sh` does, spelled out, because you will have to do parts of it again when
something is wrong.

### 3.1 Host packages

```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip libportaudio2 alsa-utils
```

| package | why | what is missing without it |
| --- | --- | --- |
| `libportaudio2` | the PortAudio library `sounddevice` dlopens | the `alsa` backend cannot open anything (`sounddevice` import fails when the first stream is created) while the `fake` backend keeps working - which is exactly how a box ends up serving a healthy-looking UI that measures nothing. `minirew doctor`'s `audio` row is the import attempted out loud, with `sudo apt-get install -y libportaudio2 alsa-utils` next to it |
| `alsa-utils` | pulls `libasound2` (the ALSA library, i.e. `plughw`/`dmix`) and gives `arecord`, `aplay`, `amixer`, `alsactl` | the rig is invisible and you cannot tell whether ALSA sees it |
| `python3-venv` | the venv under `/opt/minirew` | system-wide pip into a Debian-managed interpreter, which is a `PEP 668` refusal these days |

The Python dependencies themselves (numpy, scipy, matplotlib, fastapi, uvicorn) come from
`pyproject.toml` and are all manylinux wheels; nothing needs a compiler, and nothing needs
FFTW - see §8's note on the container for why `libfftw3` is not on any of these lists.

The kernel side is `snd-usb-audio`, which both devices are. It is a module built into the
standard Debian/Ubuntu kernels and loaded on plug; check with
`lsmod | grep snd_usb_audio` after plugging both in. If it is not there you are on a
custom/minimised kernel (`modprobe snd-usb-audio`).

### 3.2 The code

```bash
sudo git clone https://github.com/minirew/minirew /usr/local/src/minirew   # or rsync a wheel over
sudo python3 -m venv /opt/minirew
sudo /opt/minirew/bin/pip install --no-cache-dir /usr/local/src/minirew
/opt/minirew/bin/minirew version
```

Installing a built wheel (`uv build` locally, then `pip install dist/*.whl`) is the same thing
with one less step on the box; the unit only cares that `/opt/minirew/bin/minirew` exists. If
your venv lives somewhere else, pass `--venv DIR` to `install.sh` (or edit `ExecStart`), because
systemd resolves nothing from `$PATH`.

### 3.3 The service user

```bash
sudo groupadd --system minirew
sudo useradd --system --gid minirew --home-dir /var/lib/minirew \
     --shell /usr/sbin/nologin --comment "minirew service user" minirew
sudo usermod -aG audio minirew        # -aG, never a bare -G: the bare form replaces the list
sudo install -d -m 0750 -o minirew -g minirew /var/lib/minirew /var/cache/minirew
id minirew                             # groups: minirew audio
```

*Why a user at all*: `ProtectSystem=strict` and the state directory need an owner, and
`journalctl`/audit lines that say `uid=975` are worth the one `useradd`.

*Why `audio`*: `/dev/snd/pcmC*D*` and `/dev/snd/controlC*` are `0660 root:audio`. A desktop
session gets the nodes anyway through logind's uaccess ACL - **that is the grant a system
service never gets**, which is the whole reason "it works as me and fails as a service" is the
most common first-deployment bug. A verification that costs two seconds:

```bash
sudo -u minirew -g audio python -c "import sounddevice as sd; print([d['name'] for d in sd.query_devices()])"
```

Empty list = the group did not take effect (the service must be restarted after a `usermod`; a
running process keeps the groups it started with).

### 3.4 udev: names and autosuspend

```bash
sudo install -m 0644 /usr/local/src/minirew/deploy/udev/99-minirew-audio.rules /etc/udev/rules.d/
sudo install -m 0644 /usr/local/src/minirew/deploy/udev/99-minirew-minidsp.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --action=add          # --action=add: these are ACTION=="add" rules
cat /proc/asound/cards
```

**Read the header of that file before trusting it**: the vendor/product pairs and the product
strings in it are candidates, and the check is

```bash
lsusb | grep -Ei 'umik|minidsp|04d8|2752'
udevadm info -q property -n /dev/snd/controlC1 | grep -Ei 'VENDOR|MODEL|PRODUCT'
```

Keep the rules whose id or product string you actually saw. A rule that matches nothing is not
an error, it is a silent no-op.

`minirew doctor` answers the two questions this section leaves open: whether the rule files in
`deploy/udev` are actually in `/etc/udev/rules.d` and still match their source (the `udev`
row, with the install command in its fix), and whether the daemon can see the box the rule is
supposed to hand over (the `minidsp` row - a miniDSP on the USB bus the daemon cannot open is
almost always this rule missing). `minirew doctor --only udev --only minidsp` is that pair
alone.

What each half buys:

* **card names** (`ATTR{id}="umik"`, `ATTR{id}="flexht"`): the ALSA card id is assigned in probe
  order, so `plughw:1,0` is not a stable thing to write in an `/etc/asound.conf` or in a
  loopback alias. After this, `arecord -D plughw:umik,0` and `amixer -c umik` mean the same
  device on every boot. It does **not** change what minirew matches on: the rig file's
  `input_device`/`output_device` are case-insensitive fragments of the **PortAudio** device name
  (`UMIK-2 (hw:1,0)`-ish, built from the USB product string plus the card *number*) - see
  §6.2.
* **`ATTR{power/control}="on"`**: USB autosuspend is a laptop feature that hurts a measurement.
  A suspended mic wakes mid-run, drops a few hundred ms of capture and changes the resampler's
  delay on the way back. If you would rather not use a rule, `usbcore.autosuspend=-1` on the
  kernel command line turns it off for everything.
* **`/dev/hidraw*` (`99-minirew-minidsp.rules`)**: only matters if you run `minidspd` (§7).
  Vendor-scoped (`2752`, plus legacy `04d8:003f`), `MODE=0660 GROUP=minidsp` - the decision is
  [ADR 0004 Decision 5](adr/0004-minidsp-transport.md) and the rule is that rule. For it to
  take effect the group has to exist first (`groupadd --system minidsp`), or udev logs a warning
  and leaves the node `root:root 0600`.

### 3.5 The config file

```bash
sudo install -d -m 0750 -o root -g minirew /etc/minirew
sudo install -m 0640 -o root -g minirew /usr/local/src/minirew/configs/minirew.example.toml \
     /etc/minirew/minirew.toml
sudo -e /etc/minirew/minirew.toml
```

The three sections that matter on a real box (`docs/cli.md` and the example file's own comments
cover the rest):

```toml
[audio]
backend = "alsa"           # "fake" is the CI default: a service on fake happily serves a UI and
                           # measures nothing
input_device = "UMIK-2"    # a fragment of the PortAudio name, or the device index (a UMIK-1 is
                           # usually "UMIK1"; `minirew audio list` prints the exact string)
output_device = "Flex HT"
samplerate = 48000         # §6.1: the rate both cards are *opened* at; a card's own default is irrelevant
blocksize = 256            # 5.33 ms per callback at 48k; see §6.3
input_latency_correction_s = 0.0   # `minirew smoke` prints the number to put here

[api]
bind = "127.0.0.1"         # the environment file can override this; the file is the place a
port = 8080                # deployment is *meant* to be readable without a shell
# token = "..."            # prefer the EnvironmentFile: this file is not secret-by-default
```

`minirew -c /etc/minirew/minirew.toml config` prints what the file resolves to, and
`minirew serve --print-config` (next section) prints what the *server* resolved - the difference
is the environment variables, which is exactly what you want to see once systemd is involved.

Relative paths in the file (`runs_root = "runs"`) are resolved against the process's working
directory; the unit sets `WorkingDirectory=/var/lib/minirew`, and the unit's
`MINIREW_DATA_DIR` beats the file, so the store does not wander.

### 3.6 The token (the `EnvironmentFile`)

```bash
printf 'MINIREW_API_TOKEN=%s\n' "$(openssl rand -hex 32)"      # copy the output
sudo install -m 0640 -o root -g minirew \
     /usr/local/src/minirew/deploy/systemd/minirew.env.example /etc/minirew/minirew.env
sudo -e /etc/minirew/minirew.env       # paste the token onto the MINIREW_API_TOKEN line
```

`/etc/minirew/minirew.env` is a systemd **`EnvironmentFile`, not a shell script**: one
`KEY=value` per line, no `export`, no `$(...)`, no backticks, no quoting around values with
spaces (systemd keeps the quotes as part of the value, and a token with two quote characters in
it fails as a 401 that looks like a typo). The file's own header lists every variable `serve`
reads, with the precedence.

Loopback does not need a token. As soon as you bind a LAN address, one stops being optional:

```console
$ minirew serve --bind 0.0.0.0 --port 8080
ConfigError: refusing to serve on 0.0.0.0:8080 without a bearer token: pass --token (or set
$MINIREW_API_TOKEN / [api] token), or --allow-unauthenticated if this really is a trusted network
```

### 3.7 The unit

```bash
sudo install -m 0644 /usr/local/src/minirew/deploy/systemd/minirew.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl edit minirew        # for your own overrides - do not edit the installed file
```

The interesting lines, and why:

| directive | reason |
| --- | --- |
| `Type=exec` | the unit goes red on a bad `ExecStart` path instead of reporting "active" while dead |
| `User=minirew` + `SupplementaryGroups=audio` | §3.3: `audio` is what opens `/dev/snd`; keeping it supplementary leaves the state dir owned by the service alone |
| `EnvironmentFile=-/etc/minirew/minirew.env` | `-` = optional, so a box that is not configured yet fails on the token policy (a message you can read) not on a missing file |
| `Environment=MINIREW_DATA_DIR=/var/lib/minirew` | with no `--root`, the runs land at `<data>/runs`, so one directory is the whole store |
| `StateDirectory=` / `CacheDirectory=` | systemd creates and chowns them, so there is no `ExecStartPre=mkdir` and no first-start race |
| `ExecStartPre=… serve --print-config` | the preflight: resolves flags + environment + `[api]`, runs the same `validate()` the real start runs, exits without binding |
| `KillSignal=SIGTERM`, `KillMode=mixed`, `TimeoutStopSec=60` | uvicorn shuts down gracefully, so a stop mid-run leaves a resumable run directory (§9) |
| `ProtectSystem=strict`, `ProtectHome`, `NoNewPrivileges`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, `CapabilityBoundingSet=` | the handler writes files and drives amplifiers; the blast radius is declared here. Run `systemd-analyze security minirew` and be able to explain the red rows |
| `PrivateDevices=no` (explicit) | `PrivateDevices=yes` masks `/dev` and hides the sound card. Same story for `PrivateTmp` on the **minidspd** unit, whose socket lives in `/tmp` - see its own file |

### 3.8 Start it, and check the five things

```bash
sudo systemctl enable --now minirew
systemctl status minirew --no-pager            # active (running), not in a restart loop
journalctl -u minirew -n 30 --no-pager
curl -s http://127.0.0.1:8080/api/health
TOKEN=$(sh -c 'set -a; . /etc/minirew/minirew.env; set +a; echo "$MINIREW_API_TOKEN"')
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/devices
minirew --backend alsa smoke --input UMIK-2 --output "Flex HT"
```

| what you look at | the good answer |
| --- | --- |
| `journalctl` first lines | the banner: `minirew 0.1.0 control API on http://... (console at /ui, docs at /docs)`, `auth: bearer token required`, the run store and history paths, `backend: alsa` |
| `/api/health` | `{"status":"ok", "auth":true, "backend":"alsa", "active_session":null, ...}` - and note it answers **without** a token on purpose, which is what makes it usable as a healthcheck |
| `/api/devices` | your UMIK and your Flex HT with their channel counts - this is the call that proves the group membership and the backend at the same time |
| `minirew smoke` | every check `ok`: backend, devices, mic noise floor, active capsule, round-trip latency, per-output SNR, sample rate. Fix everything red before you trust a measurement |
| the UI | <http://127.0.0.1:8080/ui> - the token goes in the lock form once and lives in `localStorage` |

## 4. Reaching it from the LAN

The default bind is loopback, i.e. nobody but the box can start a sweep. Opening it is one
variable; the four things to decide before you set it are how the token travels (§4.1), TLS
(§4.2), the firewall (§4.3), and whether you need an open port at all (§4.4). §4.5 is the list of
ways to get this wrong.

```bash
sudo -e /etc/minirew/minirew.env      # MINIREW_API_BIND=0.0.0.0  (or one LAN address)
sudo systemctl restart minirew
```

### 4.1 The token goes in a header - and the two exceptions

Everything under `/api` takes `Authorization: Bearer <token>`:

```bash
minirew --remote http://box:8080 --token "$TOKEN" sessions            # the CLI
curl -H "Authorization: Bearer $TOKEN" http://box:8080/api/sessions   # anything else
```

Four things do not, and two of them are exceptions worth knowing:

* `/api/health` is unauthenticated on purpose (a healthcheck should not need the secret), and
  `/docs`, `/redoc`, `/openapi.json` and the static console at `/ui` are public like a manual
  is. The *data* is all behind the token - but "the page is public" still means the port tells
  anyone who knocks what it is, which is an argument for §4.2 and against §4.5.
* **`GET /api/sessions/{id}/events` also accepts `?access_token=`**, because a browser's
  `EventSource` cannot set headers. That is the one place a token lands in a query string, and
  therefore in a proxy's access log (§4.2's log rule) - nowhere else accepts it, precisely so
  that stays true.
* The console accepts `#token=…` in the **URL fragment** to hand the token to a phone without
  typing on it. Fragments are not sent to the server and not logged; the page strips it from the
  address bar on load. `http://box:8080/ui#token=…` is the fastest way to get a phone onto the
  console.

The token in the console is kept in `localStorage`, which is per-origin and unencrypted: over
plain HTTP on a LAN, anyone who can see the traffic sees the header and the stored token is
there for the taking. Which is the argument for §4.2 - not for `--allow-unauthenticated`.

### 4.2 TLS: put a proxy in front

`minirew serve` has no TLS option, and the design answer is a TLS-terminating reverse proxy that
binds the routable interface while the server stays on loopback:

```
minirew (127.0.0.1:8080)  ◄──  caddy/nginx (0.0.0.0:443, TLS, the only open port)
```

The API helps here: **every link it returns is a path, not an absolute URL** (`cancel_url`,
`"ui":"/ui"`, the artefact links), so no proxy-header munging is needed and `--proxy-headers`
would change nothing. Two things do need care: **SSE** (streaming, long-lived, `Accept:
text/event-stream`) and the **access log**.

Caddy (`apt install caddy`, or its own repo) - automatic HTTPS, including the ACME dance, or
`tls internal` for a LAN-only CA:

```caddyfile
# /etc/caddy/Caddyfile
audio.home.arpa {
    tls internal                 # a LAN name with no DNS-01 challenge: Caddy's own CA
    reverse_proxy 127.0.0.1:8080 # streams by default; SSE needs no special setting
}
```

nginx - where you must turn buffering off yourself, or the progress stream arrives in one lump
when the run is over:

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name audio.home.arpa;
    ssl_certificate     /etc/ssl/audio/home.arpa/fullchain.pem;
    ssl_certificate_key /etc/ssl/audio/home.arpa/privkey.pem;
    # nginx honours the server's own `X-Accel-Buffering: no` per response, but the SSE route is
    # the one place a buffered stream is a broken UI, so say it out loud:
    location /api/ {
        proxy_pass http://127.0.0.1:8080;
        proxy_buffering off;
        proxy_read_timeout 1h;         # a long sweep sequence is quiet between jobs
        proxy_set_header Authorization $http_authorization;
    }
    location / {
        proxy_pass http://127.0.0.1:8080;
        # the access log rule: a token that arrives as ?access_token= must not be recorded
        access_log off;                # or: map $arg_access_token + `log_format` that drops it
    }
}
```

Then bind the server to loopback only (`MINIREW_API_BIND=127.0.0.1`) and open the proxy's port
instead. Clients get `https://audio.home.arpa`, the console's origin is `https://`, and the
token is inside TLS.

A browser will not offer to store/autofill a password field on an insecure origin, and
`localStorage` on `http://192.168.1.20:8080` is a bearer token in clear text on every machine
that ever opens the console - self-signed TLS with a private CA beats no TLS even for one room.

### 4.3 Firewall

The rule to write down is *who* may reach the box, not just *what port*.

```bash
# ufw: the LAN subnet only, and the proxy's 443 rather than 8080
sudo ufw allow from 192.168.1.0/24 to any port 443 proto tcp
sudo ufw deny 8080/tcp            # belt and braces: if something rebinds, 8080 is still shut
sudo ufw status verbose

# nftables, same idea
table inet minirew {
  chain input {
    type filter hook input priority 0
    iifname "br-lan" tcp dport { 443 } ct state new,established,related accept
  }
}
```

Two notes that save an afternoon: Docker publishes container ports with its own `DOCKER-USER`
nftables/iptables chain, which is evaluated **before** `ufw` and can hand your LAN a port that
`ufw status` says is closed; and if the box is a Wi-Fi client, "the LAN" is whatever the access
point's subnet is, including its guest network.

### 4.4 The zero-open-port option: an SSH tunnel

For one operator on a laptop, nothing needs to be opened at all:

```bash
ssh -N -L 8443:127.0.0.1:8080 box.local      # then open http://127.0.0.1:8443/ui
minirew --remote http://127.0.0.1:8443 --token "$TOKEN" sessions
```

Loopback bind, no token policy fight, no certificate, and the SSH transport is the TLS. This is
the right answer for "I calibrate one room from one laptop"; §4.2 is the answer for a phone and
a second person.

### 4.5 What not to do

| tempting | why not |
| --- | --- |
| `--allow-unauthenticated` on a routable bind | it exists for an isolated lab VLAN; it hands anyone who can route to you a rig that plays 100 dB sweeps and a filesystem to write plans into |
| `minidspd`'s TCP "compat" server (ADR 0004 E10, port 5333) | raw unauthenticated USB HID frames: a LAN-wide "anybody may rewrite the DSP" grant. Keep the unix socket |
| publishing 8080 through the router | the API is unauthenticated-by-design in three places (`/docs`, `/ui`, `/api/health`) and the token is a single shared secret with no rate limit behind it |
| `MINIREW_API_TOKEN` in the shell history of every client and in a committed `minirew.toml` | the EnvironmentFile exists so there is one copy, one owner, one mode |

## 5. The optional miniDSP sidecar (`minidspd`)

`minirew` itself never touches a device node (ADR 0004 Decision 2: no `hidapi` import in the
tree) - it is an HTTP client of the minidsp-rs daemon, over a unix socket. Everything that talks
to the box needs this sidecar: `minirew device probe|push`, the live controls (`device
status|preset|source|master|label`), and the console's "the box" fieldset - which is why that
fieldset says "no daemon" rather than guessing. Install it:

```bash
sudo groupadd --system minidsp
sudo useradd --system --gid minidsp --shell /usr/sbin/nologin --comment "minidsp-rs daemon" minidsp
# the rules are already installed (§3.4); now the unit - edit ExecStart to where minidspd is
sudo install -m 0644 .../deploy/systemd/minidspd.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now minidspd
minirew device probe          # then `minirew device push --plan plan.json --dry-run`
```

Three things to keep true, all of them ADR 0004 Decision 5: the daemon runs as its own user in
the `minidsp` group (not root, as upstream's packaged unit does); it stays on the unix socket
`/tmp/minidsp.sock` and never on a LAN address; and `minirew` reaches it through
`$MINIREW_MINIDSP_URL` (default `unix:///tmp/minidsp.sock`) with no capabilities of its own.
If you set `PrivateTmp=yes` on `minidspd`, the socket becomes invisible to `minirew` and the
symptom is "the daemon is running and nothing can reach it" - the unit says so in a comment.
Nothing about the Flex HT *audio* interface needs this sidecar: that is §3.4 and §6.

## 6. USB capture on Linux: the gotchas that cost a day

Everything in this section is what `minirew smoke` (a.k.a. `minirew audio probe`,
`src/minirew/hardware_smoke.py`) checks for, because prose rots and a check does not. Run it on
the box after every kernel or firmware update, and put its round-trip number in the config file.

### 6.1 Sample rate: what a card's "default" rate does and does not mean

The rig's `samplerate` is asked of **both** devices when the stream opens (`sd.Stream(device=(in,
out), samplerate=…)`), so whatever a card's advertised default is, the measurement runs at the rig
rate - *if* the card will open at it. A default is only what the last program left behind, which is
why two cards with different defaults (a UMIK-1 at 48 kHz next to a box the console left at
44.1 kHz) is a perfectly healthy state: **no value of `samplerate` matches both defaults**, and
minirew therefore does not treat that as a fault. It asks the harder question - can each card be
*opened* at the rig rate (`check_input`/`check_output`), which is what ALSA is about to do.

Does that mean the sample rate enters the *calibration*? No - and it is worth being exact, because
the wrong intuition sends people hunting for a resampler. A UMIK calibration file is
`Sens Factor`/`AGain`, a decibel scale with no rate in it, so measuring at 44.1 kHz does not move
the SPL calibration by a hundredth of a dB. What a rate does move is (a) the top of the band, 22.05
kHz instead of 24 kHz, and (b) anything *addressed* in the box's own samples: its peq coefficients
and delay slots are declared at the Flex's 48 kHz DSP rate, which is why `samplerate = 48000` is
the value to fight for rather than to concede.

What is genuinely fatal:

* a card that refuses the rig's rate. `minirew audio probe` names it (`… will not open at 48000 Hz`)
  and tells you to pick a rate both open at. Find the refusals yourself with
  `aplay -D hw:<card>,0 -f S16_LE -r 48000 -c 2 -d 1 /dev/zero` - and note that a refusal can also
  mean *busy* (§6.2), so make sure nothing owns the PCM before believing it. A UMIK-1 opens at
  anything from 44.1 to 192 kHz, so the limit is nearly always the minidsp box: use 48 kHz unless
  it refuses, in which case say `samplerate = 44100` in the rig and mean it.
* a capture that really does run at a different rate than the code assumes: reading 44.1 kHz data
  as 48 kHz shifts every measured delay by 48/44.1 ≈ **8.8 %** and stretches the whole frequency
  axis - a 1 kHz null lands at 918 Hz. That is not a wrong default, it is a resampler doing it
  behind your back.
* the ALSA **plug** layer (`plughw:`, `dmix`, `pulse`, PipeWire) *resamples for you*, so the
  measurement "works" while an unknown, drifting delay is being inserted in the middle of it. Only
  this path can turn a disagreeing default into the 8.8 % disaster above, because it is the one path
  that never refuses. The `resampling-plugin` check names such a device and says to use the hardware
  one instead (it reports a skip with a hint rather than a failure, because a plugin is a choice,
  not a fault).

So: use the hardware device, `samplerate = 48000` in the rig file, and let the smoke check be your
referee. PortAudio has a `PA_ALSA_PLUGHW=1` switch that makes it open `plughw:` instead of `hw:`;
minirew does not set it, and setting it makes a real refusal *invisible* rather than fixed, which is
the opposite of what a measurement wants.

### 6.2 PipeWire/Pulse vs the ALSA hardware device, and the two naming layers

A desktop with PipeWire gives `sounddevice` two host APIs, and the console/`audio list` shows
both. They are not interchangeable:

| path | what it is | latency | verdict for measuring |
| --- | --- | --- | --- |
| ALSA `hw:<card>,<dev>` | the raw USB frame, exclusive | the card's own period + USB transfer | **use this** - honest timing, rate must match exactly |
| ALSA `plughw:` / `dmix` | the plug layer: resamples and software-mixes | an unreported resampler delay | debugging and sharing only |
| PulseAudio / PipeWire | the sound server, its own quantum and buffer | a quantised, drifting buffer delay | not for measurements at all |

So on the box: no desktop, no display manager, and (if one is installed) no session manager
holding the card - otherwise the service gets `-EBUSY` on open and the journal says the device
is busy. `sudo fuser -v /dev/snd/*` names whoever has it;
`systemctl --user mask pipewire pipewire-pulse wireplumber` (for that user) or simply not
installing a desktop is the cure. A headless box is quieter *and* more honest about time.

There are **two device-name layers** and mixing them up is a whole afternoon of its own:

| layer | spelling | what names it | what minirew uses it for |
| --- | --- | --- | --- |
| ALSA | `hw:1,0`, `plughw:umik,0`, `controlC1`, `/proc/asound/cards` | the card **id**, assigned in probe order - hence the `ATTR{id}` udev rules in §3.4 | not used directly; this is what `arecord -l`, `amixer -c umik` and an `/etc/asound.conf` speak |
| PortAudio | `UMIK-2 (hw:1,0)`, `Flex HT (hw:2,0)` | the USB product string + the card *number* | **this is what `audio.input_device` / `output_device` are matched against**: a case-insensitive fragment (`"UMIK-2"`) or the numeric index, `src/minirew/audio_io.py::resolve_device` |

Practical consequences: prefer a name fragment to an index in the rig file (the index moves with
probe order, and a PortAudio index is not the ALSA card number); run `minirew --backend alsa
audio list` after any replug and read the names you actually have; and note that a fragment is not a
name - `output_device = "Flex HT"` matches a Flex **HTx** as happily as a Flex HT, which is usually
what you want and is never a way to tell them apart. `minirew device probe` is (`hw_id 32` is an
HTx, `31` an HT, and the difference is what `--force-kind` means for: see
[ADR 0004](adr/0004-minidsp-transport.md) Decision 4); and if you want a stable ALSA
name for a loopback alias or an `arecord` one-liner, that is the udev rule's job, not the rig
file's.

### 6.3 Latency, block size and the round-trip number

* `audio.blocksize = 256` is 256/48000 = **5.33 ms** per callback. Bigger blocks are more robust
  against scheduler noise, smaller ones measure the arrival time a little tighter; the
  capture and playback streams open with the same rate and block size, so the *difference*
  between them is what matters, not the absolute number.
* **The playback→capture round trip is a fixed offset, and the rig file carries it**:
  `minirew smoke` plays a click and measures how long the return takes, then tells you the
  number for `audio.input_latency_correction_s`. That is the value the ticket's "40 ms sound
  card looping back with a mystery delay" is worth writing down once instead of finding in
  every set of delays.
* If the smoke run reports XRUNs or the journal fills with "ALSA underrun", the box is being
  preempted: close the browser, raise `blocksize`, and (last) consider the module option
  `options snd-usb-audio nrpacks=1` in `/etc/modprobe.d/minirew.conf` - one USB packet per
  period, which shaves a few ms off some interfaces at the cost of more interrupts. `minirew`
  needs none of this to pass its own checks, so treat it as tuning, not as a fix.
* Nothing in this design wants real-time scheduling, which is why the unit sets
  `RestrictRealtime=yes`. If you later hang the rig off JACK, that line is the one to revisit.

## 7. The container (optional)

`deploy/container/Containerfile` builds an OCI image that runs the same server with the same
settings, minus systemd:

```bash
docker build -f deploy/container/Containerfile -t minirew:local .
docker run -d --name minirew \
    -e MINIREW_API_TOKEN="$(openssl rand -hex 32)" \
    -p 127.0.0.1:8080:8080 -v minirew-data:/var/lib/minirew minirew:local
```

That command gives you an API-only box on the fake backend - a fine host for `--remote`
workflows, plan generation and the console. To measure, the container needs the card:

```bash
docker run -d --name minirew \
    -e MINIREW_API_TOKEN=... -e MINIREW_API_BIND=0.0.0.0 \
    --device /dev/snd --group-add "$(getent group audio | cut -d: -f3)" \
    -v minirew-data:/var/lib/minirew -p 127.0.0.1:8080:8080 minirew:local
```

| note | detail |
| --- | --- |
| `--device /dev/snd` | a container shares the host kernel and the host's device nodes; nothing is hot-plugged inside it, so the devices present at `docker run` are the devices you get |
| `--group-add <gid>` | the group must be the **host's** `audio` gid (29 on Debian/Ubuntu), not the one the image created - otherwise PortAudio enumerates an empty list |
| `libportaudio2` + `alsa-utils` | the two runtime packages in the image, for the reason in §3.1 |
| **no `libfftw3`** | the ticket asked for it "if pyminidsp is used". Nothing here uses it: no `pyfftw` or `pyminidsp` import exists in `src/` (a test asserts that, so adding one forces the Containerfile to grow the package in the same commit), numpy/scipy ship their own FFT, and the Flex HT path is an XML file plus a unix socket. If you add `pyfftw`, add `libfftw3-single3 libfftw3-double3` and delete this row |
| the volume | `/var/lib/minirew` is the whole store (§9). SQLite on a network filesystem is a locking invite; a local volume or bind mount is fine |
| no systemd inside | the unit files are the bare-metal path; the image's `HEALTHCHECK` is the same `GET /api/health` the acceptance criterion uses |
| `MINIREW_API_BIND=0.0.0.0` is the image default | loopback inside a network namespace is unreachable, so the image binds everything - and the token policy then *refuses to start* without a token. That refusal is the safety: an unauthenticated container never comes up |

The image build is not part of CI (no container engine on the runner);
`scripts/ci/deploy_check.sh --container` runs the build when `podman` or `docker` is present.

### 7.1 The dev container, for a box that has to run the jobs

The image above is a server: no tests, no toolchain. `deploy/container/Containerfile.dev` is the
other half - the box a developer (or a runner) measures *from*: the 3.12 of `.python-version`,
uv at the pinned version, node 20 for the console's jsdom render check, `act` plus the `docker`
client for `make ci`, and the same `libportaudio2` + `alsa-utils` pair as §3.1. It is the option
for a machine where you cannot install those - and, unlike a laptop you installed things on, one
whose answer is the same as CI's.

```bash
docker build -f deploy/container/Containerfile.dev -t minirew:dev .   # build it
docker run --rm -it minirew:dev bash                                  # a shell in it
make devcontainer-check                                               # ... or all of it, checked
```

`make devcontainer-check` (`scripts/ci/dev_container_check.sh`) is the acceptance check: build,
then run `make bootstrap`, `make lint` and `make quick` **inside** the image, against a copy of
the checkout, with your host's `.venv` and caches excluded by `.dockerignore` - so nothing a
host happens to have can be what made it pass. No engine on the box means an announced skip,
not a quiet pass.

| note | detail |
| --- | --- |
| the versions are cross-checked, not duplicated | `tests/test_dev_container.py` reads `.python-version`, the `ci.yml` matrix and `setup-node` version, `[tool.uv] required-version`, `scripts/setup/bootstrap.sh`'s uv pin and `package.json`'s `engines` floor, and refuses a dev container that pins something else - or whose `devcontainer.json` and Containerfile disagree with each other |
| no sudo, no `.venv` in the image | the image is the privilege boundary: a package you want is a line in the Containerfile, so the next box gets it too. `.venv` belongs to the checkout and `make bootstrap` builds it (docs/quickstart.md 1) |
| `--device /dev/snd --group-add $(getent group audio \| cut -d: -f3)` | opt-in, and the same two flags as §7: without them there is no capture and no playback, and every hardware check says `skip` - which is what CI does, and is enough for `make test` |
| `-v /var/run/docker.sock:/var/run/docker.sock --group-add $(getent group docker \| cut -d: -f3)` | opt-in, and what makes `make ci` under act possible: the daemon is the host's, so the act caveats apply in full - the host's docker gid, the workspace at the same absolute path on the host, `runs-on: [self-hosted, hardware]` still skipped. Without the socket `scripts/ci/run_all.sh --list` says so and `--runner local` is the fallback |
| the CI environment comes from the image | `PYTHONUNBUFFERED`, `PIPELINE_LOG_LEVEL`, `UV_PYTHON_DOWNLOADS=never`, so a container run sees what a job sees (`.github/workflows/ci.yml`'s `env:` block) |

`.devcontainer/devcontainer.json` builds that same image, opens the checkout at
`/workspaces/minirew` as the `dev` user (in the `audio` and `docker` groups), runs
`make bootstrap` as its `postCreateCommand`, and carries the two mounts above as commented
`runArgs` with their caveats next to them rather than in a footnote. **[docs/ci.md §3.1](ci.md#31-the-dev-container-a-box-that-already-has-what-the-jobs-need)**
is the longer version, including what act still cannot do in there.

## 8. Day-2 operations

```bash
journalctl -u minirew -f                       # the log is the journal: no file, no rotation
sudo systemctl restart minirew                 # config changes are always a restart (no SIGHUP)
sudo systemctl edit minirew                    # your overrides, in a drop-in, not in the file
```

**Upgrading** is `pip install` + `daemon-reload` + `restart`:

```bash
sudo /opt/minirew/bin/pip install --no-cache-dir --upgrade /usr/local/src/minirew
sudo systemctl restart minirew && systemctl is-active minirew
curl -s http://127.0.0.1:8080/api/health        # "version" is the server's own answer
```

Nothing needs migrating: the store under `/var/lib/minirew` is files plus a SQLite index that is
rebuilt from them (`minirew history stats` prints `schema_version` and where the store lives),
and `docs/data-store.md` is its manual.

**Backup / move the box** is one directory:

```bash
sudo systemctl stop minirew                     # so the index is not mid-write
sudo tar czf minirew-store-$(date +%F).tgz -C /var/lib minirew
```

**Disk** is measured in impulse responses: prune with the retention policy rather than `rm`
(`minirew history prune` previews, `minirew history prune --apply` runs it, and the API route
`POST /api/history/prune` is the same thing), because a session a plan cites is refused with
`409` and an `rm` breaks that link silently.

**One measurement at a time** is a deployment property, not a bug: the hub holds a single-session
lock on the sound card, and a second `POST /api/sessions` gets `409 device_busy` with the
`cancel_url` to use first. Two operators on one box means one of them waits; that is the sound
card, not the HTTP server.

**Stopping mid-run**: uvicorn shuts down gracefully, the run directory keeps its journal and the
resume path works from either side - the CLI prints `resume with: minirew measure --resume
<run-id>` and `POST /api/sessions` takes `{"resume": "<run-id>"}`. `TimeoutStopSec=60` is the
budget for that.

**Reboot test**: after any of the above, `sudo reboot` and then `systemctl is-active minirew`
plus `cat /proc/asound/cards`. Card *numbers* change when a cable is moved; the udev names and
the name fragments in the rig file are what make the reboot boring.

## 9. When it does not work

| what you see | what it is | do this |
| --- | --- | --- |
| `refusing to serve on 0.0.0.0:8080 without a bearer token` | the token policy working | set `MINIREW_API_TOKEN`, or bind loopback and use §4.4 |
| unit fails in `ExecStartPre`, journal says `ConfigError` | the preflight caught the real bug (bad token policy, typo in `[api]`, unreadable config) | `sudo -u minirew sh -c 'set -a; . /etc/minirew/minirew.env; set +a; exec /opt/minirew/bin/minirew -c /etc/minirew/minirew.toml serve --print-config'` |
| `status=203/EXEC` | the `ExecStart` path does not exist (venv elsewhere) | `--venv DIR`, or a drop-in with the right path |
| `audio list` empty as a service, full as you | the `audio` group did not apply | `id minirew`, then `systemctl restart minirew` (a running process keeps its old groups) |
| `device or resource busy` at session start | something else has the card (a desktop session, another service) | `sudo fuser -v /dev/snd/*`, then stop that (§6.2) |
| health says `"backend":"fake"` but you meant `alsa` | `[audio] backend` in the config file, or the environment, is not what you think | `minirew -c /etc/minirew/minirew.toml serve --print-config` and read `backend` |
| a run that is mostly zeros, or a delay that moved | autosuspend mid-run, or a resampler in the path | §6.1/§6.3; read `cat /sys/bus/usb/devices/*/power/control` (all four devices should say `on`, not `auto`) and the smoke check's `resampling-plugin` row |
| 401 on everything from the browser | a token that contains quotes (the EnvironmentFile is not a shell), or a different origin so a different `localStorage` | `curl` with the token from the file; check for `"` characters in the value |
| SSE never arrives through nginx | buffering | `proxy_buffering off` + `proxy_read_timeout` (§4.2) |
| `ufw` says closed but the port answers | Docker's `DOCKER-USER` chain bypasses `ufw` | §4.3; publish on `127.0.0.1:` or stop publishing |
| `/tmp/minidsp.sock` bind keeps failing, unit restarts | stale socket after an unclean stop | `sudo rm -f /tmp/minidsp.sock && systemctl restart minidspd` |
| a plan/measure route 500s and the journal shows a read-only filesystem | `ProtectSystem=strict` and a path outside `/var/lib/minirew` | put the store in the state dir, or add `ReadWritePaths=` in a drop-in |

## 10. What this ticket covers, and what it deliberately does not

Covered: the unit, the user and its group, the `EnvironmentFile` and the token policy, the udev
rules for both USB devices, LAN access (header, TLS proxy, tunnel, firewall), the sample-rate and
latency notes from the smoke checks, the optional OCI image and the optional minidspd sidecar -
plus `scripts/deploy/install.sh` and `scripts/ci/deploy_check.sh`, which
[tests/test_deploy_artifacts.py](../tests/test_deploy_artifacts.py) holds to this document.

Not covered, each for a stated reason:

* **TLS in the server.** No `--tls`/`--ssl-*` flag: a second way to configure what a proxy already
  does, with a certificate-renewal job nobody wants. §4.2.
* **Socket activation.** uvicorn does not read `LISTEN_FDS`, so a `.socket` unit would advertise a
  port before the service has it. The note in the unit file.
* **`libfftw3`/`pyminidsp` in the image.** Nothing imports them (§7's table); the assertion is a
  test, not a comment.
* **Writing to the Flex HT.** `minirew device push` still refuses: `WRITES_ENABLED` is `False`
  until ADR 0004's hardware checklist has been run on a real box. Deploying the service does not
  change that gate.
* **Auto-discovery / mDNS, multiple boxes, per-user auth.** One box, one shared bearer token, one
  sound card. The scope sentence is
  [ADR 0003](adr/0003-scope-and-settings-budget.md), and adding a user model would be a new
  settings surface, which is exactly what that ADR is there to make expensive.
