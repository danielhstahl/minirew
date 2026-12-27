# ADR 0004 — the control path: the preset file is the contract, the minidsp-rs daemon is the transport

Date: 2026-12-25
Deciders: mini-yyl.6 (decision)
Evidence: `data/upstream/minidsp-rs-flexhtx-codegen-config.xml` (vendored, [provenance](../../data/upstream/README.md)),
`tests/fixtures/minidsp/Flex HTx-settings-2.xml`, `data/minidsp_addr_map.json`,
[mrene/minidsp-rs](https://github.com/mrene/minidsp-rs) `dev` @ `8e987f9d16c580482eda1b52692b3238c18d7ab8`
(`protocol/src/device/probe.rs`, `protocol/src/device/flexhtx.rs`, `protocol/src/commands.rs`,
`protocol/Cargo.toml`, `minidsp/Cargo.toml`, `minidsp/src/bin/minidsp/main.rs`,
`minidsp/src/formats/xml_config.rs`, `daemon/src/main.rs`, `docs/src/devices.md`,
`docs/src/daemon/{index,tcp,http}.md`, `docs/src/cli/index.md`, `docs/src/cli/output/peq.md`,
`debian/{minidsp.udev,minidsp.service}`, issues [#664](https://github.com/mrene/minidsp-rs/pull/664)
and [#698](https://github.com/mrene/minidsp-rs/issues/698)),
`src/minirew/minidsp/{config_write,biquads}.py`, `src/minirew/verify.py` (the `--preset-loaded` gate),
[`docs/minidsp-xml.md`](../minidsp-xml.md), ADRs
[0001](0001-flex-ht-settings-xml-schema.md) and [0002](0002-the-writer-turns-a-plan-into-a-preset.md)
Relates to: `mini-yyl.6` (this decision), `mini-yyl` (the XML epic), `mini-lu3.8` (the closed loop
that asks the operator to promise the preset went in), `mini-pep.7` (on-device preset and
input-source management - blocked on this ticket), `mini-pep.5` (the udev rule and the service
install, which this ADR feeds)

> Naming note: the ticket asked for `docs/adr/0002-minidsp-transport.md`. 0001–0003 were taken
> (XML spike, writer, scope budget) before this ticket ran, so the transport decision is 0004.
> Everything the ticket asked for - the three options, the recommendation, the udev/permission
> story and the upgrade path - is here under those names.

---

## Context

Three questions were on the table, and they are not the same question:

1. **Should `minirew` write to the device at all**, or stop at producing the XML the desktop app
   imports? The pull is the closed loop: `minirew verify` can plan, and then it has to ask the
   operator to *promise* the preset went into the box (`--preset-loaded`, `mini-lu3.8`), because
   nothing in this repo can put it there or check that it is. A remote session therefore stops
   half a metre short of finishing.
2. **If it writes, over what?** (a) the minidsp-rs daemon, (b) our own USB HID driver, (c) nothing -
   XML only.
3. **What does the answer cost the operator in permissions**, and what does it lock us into later?

Two things about this device shape the whole decision before any code is written.

**Writing is the only act in the pipeline that can damage the rig.** A preset file is inert: it is
checked by `xml validate`, reviewed, and the desktop app refuses it if it will not load, and the
room is as it was until the operator loads it. A live write goes into a signal path with an
amplifier on the other end, and ADR 0002's reason for refusing rather than clamping - "a room that
sounds wrong for a month, with nobody's fingerprint on it" - is a *weaker* version of the objection
to a write that lands before anybody read it.

**The device cannot tell us what it is running.** Upstream's own documentation is blunt
(`docs/src/cli/index.md`): changes made outside the official app "will not be visible from the
minidsp app, as it cannot read the settings back from the device", and the list of things that
*are* visible after a change is master gain, mute, active preset, source and Dirac status. So a
push cannot be confirmed by reading the box; it can only be confirmed acoustically, which is
exactly what `minirew verify` does. That asymmetry - irreversible action, no authoritative
readback - is the reason this ticket's answer is a ladder and not a switch.

The three options were then evaluated against the actual state of upstream, recorded below.

## Evidence

Everything in this section was checked at commit `8e987f9d` on 2026-12-25, and the two rows that
are recomputable from this repository are recomputed by
`tests/test_minidsp_transport_evidence.py` rather than asserted from memory.

| # | finding | where |
| --- | --- | --- |
| E1 | The published device matrix has "miniDSP Flex" at full support and **no Flex HT or Flex HTx at any tier**. | `docs/src/devices.md`, `README.md` |
| E2 | A `FlexHtx` device *definition* exists and is compiled into the shipped binaries: `device_flexhtx` is in `all_devices`, which is in `protocol`'s `default`, which `minidsp`'s `default = ["hid","devices","mock"]` pulls in; the release workflow builds `minidsp` + `minidspd` (and `.deb`s) for armhf, x86_64/aarch64 Linux, macOS and Windows. | `protocol/Cargo.toml`, `minidsp/Cargo.toml`, `.github/workflows/release-build.yml` |
| E3 | The probe table keys `(32, 115) => FlexHtx` with the source comment `//get from minidsp probe`; everything unmapped is `Generic`. The same line read `(32, 113)` until commit `5c5d91be` (2026-04-15, "Fix Flex HTx Input PEQ mapping and device detection") moved it to 115. *Amended 2026-12-27: this row was written as "does not match our box" on the assumption that our rig was the `31 / 113` box below. A probe says it does match - see the amendment at the end of this ADR.* | `protocol/src/device/probe.rs::probe_kind` |
| E4 | Somebody with a Flex HT confirmed the consequence: it reports `hw_id: 31, dsp_version: 113` (USB `2752:004b`) and is found as **Generic** - "Basic control (config, volume) works ok as generic, but it is impossible to change source and no input or output levels are reported." *This row was written as "somebody with our hardware", which is how a `113` stamp got mistaken for a product; the rig is `32 / 115`. See the amendment at the end of this ADR.* | issue #698 (2025-01-30) |
| E5 | The same issue records the workaround working for DSP data: `minidsp --force-kind flexhtx` on a Flex HT - "Source is always listed `NotInstalled` and can't be changed. I also can't adjust the input bank of PEQ filters, only the output bank. Other than that, it seems to work ok." | issue #698, comment 2025-09-30 |
| E6 | **Our address map and upstream's agree, completely.** Against the vendored HTx codegen config: 490 of the 690 named elements of our preset have the same name *and* the same word address, and the remaining 200 line up under one rule - the HTx names an output's controls with index `n + 8` (`DGain_1_0` ↔ `DGain_9_0` = 826, `COMP_1_0_ratio` ↔ `COMP_9_0_ratio` = 829, `Delay_1_0` ↔ `Delay_9_0` = 833, `Meter_Out_1` ↔ `Meter_Out_9` = 816, `PEQ_1_1` ↔ `PEQ_9_1` = 838). Zero elements fail to line up. The bass-management block (`BM_DGain_*`, `BM_Mixer_*_*`, `BM_BPF_*`), the output mixers and the input meters are named identically at identical addresses, which independently confirms ADR 0001's word space and ADR 0002's `_1`/`_5` LR4 pair convention. | this table's two files |
| E7 | What upstream has that our preset does not: the **input PEQ bank**, `PEQ_1_1 … PEQ_8_10` at word 1656…2055, i.e. entirely outside our preset's word space (0…1655). That is the region E5 could not write on a Flex HT, and it is the one region a `flexhtx`-forced writer must never touch. | E6 file, `data/minidsp_addr_map.json` (`word_space`) |
| E8 | The HTx dialect is `AddrLen3` + `Float32LE`, i.e. 3-byte addresses and little-endian float32 **on the wire**, while ADR 0001 Decision 2 established that the *file's* `hex` text is big-endian binary32. Upstream also has an XML reader for exactly this format whose `to_restore_blob()` writes the `hex` words verbatim at 4 × addr while its comment calls the memory little-endian - and no command appears to call it. Somebody has resolved that byte-order question on real hardware; it is not documented, and it is not a question we want to own. | `protocol/src/device/flexhtx.rs`, `minidsp/src/formats/xml_config.rs`, ADR 0001 D2 |
| E9 | The HTTP surface a client needs is three endpoints: `GET /devices` (`product_name`, `url`, `version{hw_id, dsp_version, serial}`), `GET /devices/{i}` (status + levels) and `POST /devices/{i}/config` with `{master_status, inputs[], outputs[]}`; an `Output` carries `index` (0-based), `gain`, `mute`, `invert`, `delay` (a `Duration`), `peq[{index, coeff{b0,b1,b2,a1,a2}, bypass}]` and `crossover[]`. It is served on the unix socket `/tmp/minidsp.sock` and, only if configured, a TCP bind - with **"currently no authentication mechanisms in place"**. | `docs/src/daemon/http.md`, `docs/static/openapi.json` |
| E10 | The daemon's other server is a *compatibility* one: `[[tcp_server]]` forwards raw USB HID frames over TCP :5333 so the official apps can reach a USB-attached box over the LAN, with optional advertisement. No authentication either. | `docs/src/daemon/tcp.md`, `daemon/src/main.rs` |
| E11 | The CLI already speaks `--force-kind`, `--url`/`$MINIDSP_URL`, an auto-detected `/tmp/minidsp.sock`, `-o json`, `-f <command list>`, and `minidsp output N peq all import <REW text>` - which clears the leftover slots and unbypasses what it imports. | `minidsp/src/bin/minidsp/main.rs`, `docs/src/cli/output/peq.md` |
| E12 | The frames a direct driver would speak: 64-byte HID reports; `0x31` hardware id, `0x05` read memory (≤61 B), `0x14` read floats (≤14), `0x02`/`0x13` read/write DSP word, `0x30` write biquad (5 words), `0x19` bypass toggle (whose value rides in an *extra bit of the address*). Vendor id `0x2752` plus the legacy `04d8:003f`. | `protocol/src/commands.rs`, `minidsp/src/transport/hid/mod.rs` |
| E13 | The shipped permission artefacts: `debian/minidsp.udev` = `ATTR{idVendor}=="2752", MODE="660", GROUP="plugdev"` (plus the legacy `04d8:003f`), and `debian/minidsp.service`, which runs `minidspd` **as root** with no `User=`. | `debian/minidsp.udev`, `debian/minidsp.service` |
| E14 | Upstream's own XML→device path exists but is unused, and the Flex HT has been an open request since 2025-01-30 with no merged definition; a third party's AI-generated fork is offered in the issue as "works perfectly for me … entirely AI-generated". Demand exists; a definition does not. | issue #698 timeline |

One number from E6 deserves to be stated as the headline it is: **our reverse-engineered map and
upstream's independently generated one agree on every one of the 690 elements of a real Flex HT
preset.** Whatever this ticket decides about transports, the map in `data/minidsp_addr_map.json`
just acquired a second witness.

## Decision 1 — the preset file stays the contract; a live path is additive and never authoritative

`minirew xml write` keeps producing the deliverable. A push to the box is a *copy* of what the file
already says, and every write path must be able to produce the file first:

* the file is where the ADR 0002 refusals live (head-room budget, slot count, out-of-range
  frequency/Q/gain, the `--dry-run` report). A live write that skipped the writer would be a plan
  that nobody validated;
* the file is the rollback. `--dry-run` prints the template the operator can reload in the desktop
  app if a push does something surprising. There is no other undo, because of the no-readback rule;
* the file is what CI can test. A hardware write path is not testable here beyond a fake daemon;
* the file is what makes the write *optional*: an operator who prefers the desktop app loses nothing.

So: `minirew optimize` and `minirew xml write` stay the product; `minirew device` (new,
`src/minirew/device.py`) is the adapter that optionally carries a plan that has already been
through the writer's checks.

## Decision 2 — the transport is the minidsp-rs daemon over HTTP/JSON; a direct HID driver is refused

**(a) minidsp-rs daemon: adopted.** The daemon owns the parts of this that are firmware-specific
and unverifiable from here - the `AddrLen3`/`Float32LE` dialect (E8), the biquad and bypass
commands (E12), the meter reads, the frame codec - and it is a *pre-existing, separately
versioned* thing we can pin and cite. The client side is three endpoints over JSON (E9), which
`urllib` can speak with no new dependency, over a unix socket by default. PEQ coefficients travel as
`{b0,b1,b2,a1,a2}` numbers, and our stored coefficient order (ADR 0001 Decision 6) is the same one
REW/MSO export text uses - so the words we would write into a `<hex>` element are the numbers we
send, which `tests/test_device_payload.py` asserts by building a preset and a payload from one plan
and comparing them coefficient for coefficient.

**(b) direct USB HID: refused, and refused for cost, not for principle.** The honest cost, from
E8/E12: reimplement 64-byte framing, the escape/CRC handling, `AddrLen3`, little-endian float32,
`0x30`/`0x19`/`0x13`/`0x14` with their limits (≤14 floats per read, ≤61 bytes per memory read), the
byte-order question upstream has not documented an answer to (E8), the 8 outputs × 10 slots × 5 words
of a PEQ sweep, the HID single-writer rule (the desktop app, `minidspd` and our process cannot all
own `/dev/hidraw0`), plus `hidapi` as a build/runtime dependency on a headless box - to duplicate,
less well and with no hardware to test on, a thing upstream has had for years and will change without
telling us. Option (b) buys nothing (a) does not, except independence from a Rust binary on PATH -
and (a) does not need it on PATH either, since the daemon is a socket.

**(c) XML-only: adopted as the shipped behaviour, refused as the whole answer.** v1 of the *product*
is (c): nothing in this repo writes to USB today, and `docs/parity.md` says so. What (c) alone cannot
do is the last clause of the scope sentence - verify the result by re-measuring, unattended - so the
adapter exists, is honest about what it does, and its write half is gated shut (Decision 3).

**The thinnest viable bridge is not code at all, and is documented instead.** `minirew optimize`
already emits per-output REW PEQ text with an `Output: N` header
(:func:`~minirew.report.rew_peq_text`), which `minidsp output N peq all import FILE` reads directly
(E11). `minirew device push --dry-run` prints those commands next to the JSON payload it would send,
so an operator with a working `minidsp` install has a one-line-per-output path today, and the adapter
is an optimisation of a path that already exists.

## Decision 3 — what ships now: probe and payload; live writes are gated shut

`minirew device` has two subcommands, and neither touches the device's signal path:

| command | what it does | writes |
| --- | --- | --- |
| `minirew device probe [--url …]` | `GET /devices`, classify each device against the Flex HT identity, print the verdict and what to do about it | nothing, ever - it is a read |
| `minirew device push --plan P [--url …] [--dry-run]` | run the plan through the *writer's own* validation, then print the exact `POST /devices/{i}/config` bodies and the equivalent `minidsp` CLI commands, and write them to a file with `--out` | `--dry-run` (the default) writes nothing; `--apply` is refused with exit 2 and a pointer to this ADR |

`--dry-run` is accepted on `probe` as well, where it restates what `probe` always does, so a script
can pass one flag to both subcommands and never accidentally be less careful than it meant to be.

Writes are gated by a single constant, `WRITES_ENABLED = False` in `src/minirew/device.py`, and the
gate is the subject of the checklist at the end of this ADR: it exists so that "enable device writes"
is one line changed by somebody who has a Flex HT in front of them and has run the checklist, rather
than a behaviour a user can talk themselves into. A refused `--apply` is a clean `DeviceWriteGated`
message on stderr and exit 2 - the same shape every other refusal in this CLI has.

`--apply` is in the parser on purpose. A flag that exists and refuses, with a reason and a checklist
reference, is honest; a hidden env var that works is not.

## Decision 4 — device identity is checked, not assumed, and the limits of `force-kind` are named

`minirew device probe` refuses to be vague about identity:

| `hw_id` / `dsp_version` | what it is | verdict |
| --- | --- | --- |
| 32 / 115 | **Flex HTx** - the rig this repo is built around (identity read off the box by `minirew device probe`; see the amendment at the end of this ADR). Its 2024 preset exports stamp `113`; the current firmware stamps `115`. | `flex_htx` (E2/E3) - upstream's matrix matches the box, so `minidspd` needs no `--force-kind`, and the three limits below do not apply to it |
| 32 / 113 | **Flex HTx on the pre-`5c5d91be` firmware** - the same hardware as above, and the stamp every preset under `tests/fixtures/minidsp/` carries | `flex_htx_legacy_firmware`: today's table keys only `(32, 115)`, so a pre-update unit is `Generic` and needs `--force-kind flexhtx`; upstream's source table is keyed on `hw_id 32`, so input source works either way |
| 31 / 113 | **Flex HT** - the box minidsp-rs issue #698 reports, a different product that shares the `113` stamp. Not this repo's rig. | `flex_ht_needs_force_kind`: upstream maps it to `Generic`, so PEQ/delay/gain writes need `minidspd` started against the device with `--force-kind flexhtx`; the adapter states that, states the three things that then do not work, and still refuses to write (Decision 3) |
| anything else | some other miniDSP product | `not_a_flex_htx` - the Flex HT word map is not portable (ADR 0003, non-goals: "a second device … and an ADR of its own") |

The four verdict strings are `minirew.device`'s `VERDICT_*` constants, and
`tests/test_minidsp_transport_evidence.py::TestWhichBoxTheRigIs` checks that this table and
`docs/cli.md` both still carry every one of them - a verdict a doc invents and the code does not
return is the same class of drift this ADR's amendment exists to record.

The three limits of `--force-kind flexhtx` on a Flex HT - a `31 / 113` box, not this repo's rig,
which is a `32 / 115` HTx and needs no force at all - from E5/E7 and stated in every report the
adapter prints:

1. **input source** is reported `NotInstalled` and cannot be changed - which is a direct answer to
   `mini-pep.7`: *preset* recall works on a `Generic` Flex HT already (E4: "Basic control (config,
   volume) works ok"), so the on-device preset half of that ticket has a transport today;
   input-**source** management does not, and should stay out of the UI until issue #698 has a real
   Flex HT definition upstream;
2. **the input PEQ bank must never be written** - it lives at words 1656…2055 in the HTx map, which
   is outside a Flex HT preset's whole address space (E7). `minirew.device` builds payloads from
   `outputs[]` only; there is no code path in it that emits an `inputs[]` entry, and the payload
   builder's test asserts that;
3. **the level meters** do not come back on a `Generic` Flex HT (E4). The adapter therefore does not
   read levels at all, and says so in its notes, rather than presenting silence as a measurement.

Because the HTx map is applied to a device it does not officially know (E3), the identity gate also
prints the +8 index rule (E6) as the reason the mapping is trusted at all, and the payload builder
uses the daemon's 0-based output index, which is the HTx array index - i.e. Flex HT output 1 is
daemon index 0, because `DGain_9_0` *is* `DGain_1_0` at word 826 (E6).

## Decision 5 — permissions: the udev rule, the daemon's user, and where the daemon may be reachable

`mini-pep.5` owns shipping this; the decision it ships is (now shipped as
`deploy/udev/99-minirew-minidsp.rules` and `deploy/systemd/minidspd.service`, with the
installer and the runbook in [../deployment.md](../deployment.md) - a test keeps the shipped
rule from drifting from this block):

```udev
# /etc/udev/rules.d/99-minirew-minidsp.rules
# the vendor rule minidsp-rs ships, narrowed to hidraw and to a group we create
KERNEL=="hidraw*", ATTRS{idVendor}=="2752", MODE="0660", GROUP="minidsp"
# the legacy miniDSP vendor id still used by older units
KERNEL=="hidraw*", ATTRS{idVendor}=="04d8", ATTRS{idProduct}=="003f", MODE="0660", GROUP="minidsp"
```

and one systemd unit for `minidspd` with `User=minidsp` in that group. Rationale, each part for a
different reason:

* **the rule matches the vendor, not one product** (`2752`, plus legacy `04d8:003f`), which is what
  upstream ships (E13) and what makes it survive a Flex HT (`2752:004b`) next to a Flex next to a
  WI-DG. A per-PID rule is one firmware update away from a box that only root can talk to.
* **`MODE=0660`, one group, not `0666`.** `/dev/hidraw*` is a whole-device handle: write access is
  "reconfigure the DSP that speakers are hanging off", so it is a group membership and not a
  world-writable node. `plugdev` (upstream's choice, E13) is a desktop-console group on the distros
  we care about; a dedicated `minidsp` group is one `groupadd` and does not quietly grant every
  console user.
* **`minidspd` runs as that user, not as root.** The packaged unit runs it as root (E13). Fine for a
  toy, not fine next to an amplifier and a LAN port: the daemon has *no authentication* (E9/E10), so
  its socket file mode and its bind address *are* its access control. The recommended unit keeps the
  unix socket and sets `NoNewPrivileges=`/`ProtectSystem=strict`.
* **loopback only.** Nothing in the minirew design needs `minidspd` on the network: `minirew serve`
  is the thing that is remote, and it has a bearer token. So: keep the HTTP server on
  `/tmp/minidsp.sock` (or `bind_address = "127.0.0.1:5380"`), and **do not configure the compat TCP
  server or `advertise`** - E10's :5333 forwards unauthenticated raw HID frames from anyone who can
  route to you, which is a LAN-wide "anybody may rewrite the DSP" grant.
* **`minirew` itself asks for nothing.** The adapter is an HTTP client: no capabilities, no device
  node, no group of its own. If it cannot reach the socket it says so and exits 2, naming the URL it
  tried and the flag that changes it (`--url`, `$MINIREW_MINIDSP_URL`). That is deliberate: minirew's
  own security boundary is the bearer token on `minirew serve`, and a second unauthenticated surface
  must stay a local one.

## Decision 6 — the upgrade path, in the order the evidence supports

| step | what an operator does | what it costs | unlocked by this ticket? |
| --- | --- | --- | --- |
| 0 | `minirew xml write` → load the preset in the desktop app | manual, one box, one laptop | already shipped |
| 1 | `minirew optimize`, then the `minidsp output N peq all import peq/<ch>.rew.txt` lines `device push --dry-run` prints (plus `output N gain/delay`) | upstream CLI on PATH, `--force-kind flexhtx` on a Flex HT; PEQ only - gains/delays need the extra commands, and the desktop app will not show any of it (no-readback rule) | yes, documented here and printed by the CLI |
| 2 | `minirew device push --plan … --dry-run` → reviewable JSON payload + the same commands as step 1 | this ticket; nothing is written | yes |
| 3 | `minirew device push --apply` | the gate at the bottom of this ADR, run on a real Flex HT, and the checklist results pasted into issue-tracked notes | **no** - deliberately |
| 4 | `minirew verify` drops `--preset-loaded` when a push confirmed the write, i.e. the closed loop closes itself | step 3, plus one honest answer to "is this volatile?" (checklist 1) | no, and this is the point |
| 5 | the on-device controls in the CLI and the console: `device status/preset/source/master/label`, `/api/device/*`, the "the box" fieldset (`mini-pep.7`) | preset recall and master gain/mute are step-2 payloads with a front end on them; source switching on a Flex HT still waits on issue #698, and the control says so there - on this repo's HTx rig upstream has the row, so it is a live control | yes, gated - and the label half needed no gate at all (see the amendment below) |

And the way this stops being somebody else's gap: the *Flex HT* owner's gap, that is - this repo's own
HTx rig is already in upstream's matrix, so what follows is for the other box and for the limits in
Decision 4 that are its story rather than ours. Our vendored preset **is** the file format
`devtools/src/codegen/flexht/` would consume - the same schema, the same `addr` space, one of the
two inputs E6 lined up element for element. Contributing a `flexht` device definition upstream is
therefore a concrete, small follow-up (a codegen config from `tests/fixtures/minidsp/`, the
`(31, 113)` probe row, a `Source` table read off the device), and it retires `--force-kind`, the
input-PEQ hazard and the AI-generated fork in issue #698 in one commit. That is the recommended
next act for this ticket's subject matter, and it belongs upstream rather than in this repo, because
the device matrix is the part we do not want to maintain.

## Amendments (`mini-pep.7`): what shipped, and three things the ticket had wrong

The on-device control surface landed: `minirew device status|preset|source|master|label`, seven
routes under `/api/device`, and the "the box" fieldset in the console's History tab. It is steps
0-2 of the table above applied to master gain, mute, the active preset and the input source, which
means it is a *review* of a write rather than a write until the gate at the bottom of this ADR is
lifted, and that is what makes it safe to ship now. Three things turned out differently from the
ticket's text, and each is recorded here rather than silently fixed, because two of them are claims
about upstream that a reader would otherwise repeat.

**One: "minidsp-rs' label semantics: renaming an output creates a new version" - there are no such
semantics upstream.** The daemon's `DeviceConfig` (and `master_status`, and every schema in the
`/openapi.json` an unrecognised device serves) has no label field at all: a Flex HT's input and
output names exist only in the preset XML, which the *desktop app* reads when it exports and
imports a file. minidsp-rs is given the file and never sees the names. So the versioning is
minirew's own, in the place minirew already versions this exact file: renaming a port appends a
**version** to the stored preset (`minirew.history.PresetStore.set_labels`) with a note naming
every rename, keeps the previous version, and never sends a byte to the box. That is a better
outcome than the ticket's phrasing, not a worse one - a label edit needs no daemon, no gate and no
permission, and it lands in the same versioned, noted, diffable store as everything else - but the
route says `PATCH /api/device/labels` while the thing it patches is the store, and `docs/api.md`
says so plainly.

**Two: the ticket's identity note ("`hw_id` 8 is a Flex HT") is wrong, and Decision 4 was already
right.** `hw_id` 8 is the 2x4HD (`4x4 HD` family in the same table). The Flex HT is `(31, 113)`
and the Flex HTx `(32, 115)`; every source/slot decision on this surface keys on those numbers, and
`data/upstream/minidsp-rs-source-mapping.rs` is vendored so a test can re-parse upstream's table
instead of trusting this sentence.

**Three: an input source on a Flex HT has no transport, so the control says so instead of existing.**
Upstream's `Source::mapping(device_info)` has no row for `hw_id` 31 - everything unmapped falls
through to `&[(NotInstalled, 0)]`, and `to_id` answers an unknown name with `0` - which is the
mechanical form of what upstream itself reports about a Flex HT ("source is always listed
`NotInstalled` and can't be changed", issue #698). A UI that offered Analog/Toslink/Spdif/Usb for
a Flex HT would therefore not be a control that fails loudly; it would be a control that *succeeds*
and selects nothing. So `/api/device/sources` answers `readable: false, changeable: false` with
the reason, `PATCH` is refused with `device_unsupported` even with the gate open, and the browser's
select is disabled with that sentence beside it. A Flex HTx gets a working select (Analog, Toslink,
Spdif, Usb, Hdmi, sent as the serde enum names `Usb`/`Hdmi`) - that is the row upstream actually
has, and `tests/test_minidsp_transport_evidence.py` re-derives it from the vendored file, so the
day upstream grows a `flexht` definition the test says so.

**And the budget footnote `mini-pep.7` owes Decision 3:** the four new web-console controls are
amended in [ADR 0003](0003-scope-and-settings-budget.md) (43 -> 47), and the CLI's flag count did
not move - not because the CLI grew nothing, but because `cli_flags()` counts long flags per
*top-level* subcommand and `minirew device` grew sub-subcommands under a command that already
existed. A gate that cannot see a change says nothing about it either way, so the sentence is here
instead of being quietly absent.

## Amendment (2026-12-27): the rig is a Flex HTx, `hw_id 32 / dsp_version 115`

Decision 4 called `(31, 113)` "the rig this repo is built around", and E3 said upstream's table
"does not match our box". Both were an inference from a file stamp: every preset under
`tests/fixtures/minidsp/` carries `<dspversion>113</dspversion>`, issue #698's box was `31 / 113`,
and the two were assumed to be the same product. `minirew device probe` on the box has now been run,
and it reports:

| reading | value |
| --- | --- |
| `hw_id` | **32** |
| `dsp_version` | **115** |
| firmware | MCU 1.91, DSP 1.14 (updated shortly before the probe) |
| MiniDSP console | 1.2.5, whose factory-state export (`data/upstream/factory-config.xml`) stamps `<dspversion>115</dspversion>` |

So the rig is the Flex **HTx** row, upstream's matrix matches it, and `(31, 113)` is somebody
else's box - the Flex HT of issue #698. E3's own note was the evidence that had been sitting
against the claim: upstream keyed `(32, 113)` until `5c5d91be`, so a `113` export could always have
come from an HTx on the older firmware. The file names said it too - the reference presets are
`tests/fixtures/minidsp/Flex HTx-settings-2.xml`, named by the console that wrote them, while this
repo's prose called the same box a Flex HT. **A preset's `<dspversion>` does not identify a
product**; a probe does, which is Decision 4's whole point and this repo failed to apply to itself.

What changes, and what does not:

* **Decision 4's table** is rewritten above: `32 / 115` is this rig and needs no `--force-kind`; a
  new `flex_htx_legacy_firmware` verdict covers this hardware on the pre-`5c5d91be` firmware (the
  state the fixtures came from), where today's table leaves it `Generic` and the force is needed;
  `31 / 113` stays documented as the Flex HT, because upstream's limits on it are still the reason
  the source and input-PEQ rules in this module exist.
* **The three limits of `--force-kind flexhtx` are about the Flex HT, not this rig.** Upstream's
  `Source::mapping` has a row for `hw_id 32` (Analog, Toslink, Spdif, Usb, Hdmi), so source control
  is live here; meters report when the device is recognised, and it is; and the input PEQ bank at
  words 1656..2055 is not "outside this box's address space" after all - the current console's
  export of this very box contains that bank (`PEQ_1_1 … PEQ_8_10`), which E7 had already spotted
  as the only region upstream has that our presets do not.
* **The gate below retargets to `32 / 115`.** That makes it easier to read, not easier to pass: the
  questions are about persistence, where coefficients land, the output index on the wire and the
  JSON spelling of a delay, and on a box upstream natively supports none of them come with the
  "driven as something it is not" caveat. The gate stays shut until they are answered.
* **Nothing about the preset-format work changes.** The vendored `1.1.17` / `113`-generation files
  remain the evidence `data/minidsp_addr_map.json` was derived from, and every address, budget and
  round-trip claim built on it still holds for files of that generation. The new `1.2.5` / `115`
  generation - 770 elements instead of 690, output indices `9..16` as well as `1..8`, both PEQ
  banks - is a format gap this repo has *not* closed, and `minirew xml validate` still refuses that
  export as `unknown name`. "Upstream supports the box" and "minirew can read the box's current
  export" are two different claims; the rig now proves the first and disproves the second.

Two things the correction had to reach outside this ADR, both fixed with it: `deploy/udev/99-minirew-audio.rules`
matched `ATTRS{product}=="Flex HT"` exactly, which on an HTx silently switched the USB-autosuspend
pin off (the vendor-wide rule still named the card, so nothing looked broken), and ADR 0003's non-goal
row about "a second device" named the wrong second device. What it deliberately did *not* reach: the
`Flex HT` wording in this document's and its neighbours' titles, in ADR 0001's filename and in the
`flex_ht_*` helper names - a format's name is not a product's name, and `docs/minidsp-xml.md` §0 says
so where a reader will meet it first.

## Consequences

* **What got cheaper:** the closed loop has a named, tested path from plan to box (steps 1–2), with
  the payload it *would* send reviewable as a file; the address map has a second witness (E6) and
  now a test that fails if either file changes under us; the permission question is answered in
  advance for `mini-pep.5`.
* **What got dearer:** one more module (`src/minirew/device.py`), one more top-level command
  (`device`: 22 → 23), one more environment variable (`MINIREW_MINIDSP_URL`: 10 → 11) - the ADR
  0003 amendment for those two numbers is in the same commit as the code - plus a fake daemon in
  the test suite and a vendored 114 KB upstream file in `data/upstream/`.
* **What did not change:** nothing writes to hardware. `docs/parity.md`'s "apply the preset over
  USB" row stays `open`; the honest word for this commit is that there is now a *reviewed plan* to
  send, and a refusal that says what would make it sendable.
* **The readback hole stays open, and is now documented as upstream's, not ours**: no transport in
  any of the three options lets us confirm a PEQ write by reading the device. Verification stays
  acoustic (`minirew verify`), which is the right answer for room correction anyway.
* **A live write, when it is enabled, inherits every refusal of ADR 0002** because it is built from
  the same `WritePlan` and the same `WriteLimits` from the config: a plan that `xml write` would
  refuse is a plan `device push` refuses. The head-room budget is not a file-format concern.
* **Two unauthenticated surfaces now exist in the ecosystem this repo touches** (the daemon socket
  and the :5333 frame forwarder). The rule for anyone wiring them up is in Decision 5, and it is a
  rule about loopback and groups, not about code.

## The gate: what must be true before `WRITES_ENABLED` flips

Run on the real box - a Flex **HTx** at `hw_id` 32, `dsp_version` 115 (see the amendment below; this
line used to say `hw_id` 31 / `dsp_version` 113, which is a different product), with the amp at a
sensible level and the template preset to hand. Each item is one command and one observation; paste
the observations into the ticket that flips the flag.

1. **Is a write volatile?** Push one 100 Hz −3 dB peaking filter on one output, confirm it acoustically
   (`minirew verify`, or an SPL sweep), power-cycle the box, measure again. If it is gone at boot,
   a live push is a *session* tool and the XML/preset path stays mandatory for anything permanent -
   and step 4 of the ladder changes meaning.
2. **Do the words land where ADR 0001 says?** Push one filter, then read the box back through the
   daemon (`minidsp -vv … output N peq all` or `read_floats` at the slot's address) and compare the
   five coefficients with the `<hex>` words `xml write` puts in the same slot. This is also the
   experiment that settles E8's byte-order question.
3. **Is the output index really `n` and not `n + 8` on the wire** (Decision 4)? Push a gain change on
   daemon index 0 and confirm *which* output of the Flex HT moved.
4. **What does the `delay` field accept?** The OpenAPI spec says `Duration`; the two JSON spellings
   Rust will accept are `{"secs":0,"nanos":25000000}` and `"25ms"`. `device push` prints the first;
   if the daemon wants the second, that is a one-line change and it must be made from evidence.
5. **Do `mute`/`invert` behave as the schema claims** (they are per-output on this device, and the
   bypass polarity is inverted - ADR 0001 Decision 5 - so `bypass: false` must mean "applied").
6. **Meters with `--force-kind flexhtx`** (`GET /devices/{i}`): eight output levels, and they respond
   to signal. Without them, `verify` cannot use the daemon for level checks.
7. **Source switching on a forced box**: expected to be broken (E5). If it works, `mini-pep.7`'s
   source half gets unblocked and this line is the evidence.

Until 1–4 are answered on hardware, `--apply` refuses. That is the whole gate.

## What would reopen this

* A merged `flexht` definition upstream (issue #698) - removes `--force-kind`, removes the input-PEQ
  hazard, and makes step 4 of the ladder ordinary. Then re-run the checklist and flip the gate.
* A device that *can* read back, or a documented flash-write command: it would let a push be
  confirmed by the box rather than by the room, and it would move the persistence answer out of the
  checklist and into the protocol.
* A second device model (ADR 0003's non-goal row says: a vendored preset set and an ADR of its own).
