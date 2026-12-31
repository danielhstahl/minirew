# Quickstart: a LAN-calibrated 5.2 rig, from laptop to Flex HT preset

One happy path, numbered, start to finish: a UMIK-2 and a miniDSP Flex HT on a Linux box,
five satellites and two subwoofers, and a measured-and-corrected preset in the box at the end.
It assumes you have done this in REW before, so it names the physical things (mic placement,
sweep level, one output at a time, sub order) at the step where they happen rather than in a
separate manual.

```
  you ──► minirew ──► Flex HT outputs 1-7 ──► L R C SL SR + 2 subs      (playback)
          UMIK-2 ◄────────── the room ──────────┘                       (capture)
                     │
                     ├─ runs/<id>/            the measurements
                     ├─ plan-out/             plan.json, report, peq/, flex-ht-settings.xml
                     └─ verify-out/           did the room agree with the plan
```

Eleven steps on the machine the rig is attached to (§1–§11), the same steps driven over the LAN
from a laptop that has no sound card in it (§12), then the failure list (§13) and the honest
note about how this page was tested (§14).

Every transcript below was captured on the simulated rig (`--backend fake`) inside a
container, because no run of this page has had hardware in front of it (§14). The columns, the
verdicts and the refusals are what you will see; the numbers are not.

Reference pages, when a step wants more: [docs/cli.md](cli.md) (every command, flag, exit
code), [docs/api.md](api.md) (the control API), [docs/deployment.md](deployment.md) (the box
as a service, USB gotchas, LAN/TLS), [docs/parity.md](parity.md) (REW/MSO parity and
migrating), and the engine contracts `docs/optimizer-*.md`, [docs/delay-alignment.md](delay-alignment.md),
[docs/bass-management.md](bass-management.md), [docs/minidsp-xml.md](minidsp-xml.md).

**No hardware in front of you?** Every command here runs against the simulated rig.
`make quickstart-check` replays the whole page that way (§14), and `--backend fake` is the
default, so you can rehearse the pipeline before you trust it with the room.

---

## What you need

| thing | notes |
| --- | --- |
| miniDSP Flex HTx | 5.2 on outputs 1–7: 1 L, 2 R, 3 C, 4 SL, 5 SR, 6 SubFront, 7 SubBack. Other numbers are fine - they go in the rig file. A Flex **HT** works through this page too, with one extra flag on the `minidsp` commands; §5 says what to type and `minirew device probe` says which box you have. |
| UMIK-2 (or UMIK-1) on USB | plus the calibration `.txt` file that came with it (`7103798.txt` style). REW's auto-generated 90-degree file works too and is what §4 tells you to use. |
| one Linux box | Debian/Ubuntu is what [docs/deployment.md](deployment.md) is written against. It needs `libportaudio2` and `alsa-utils`, and no desktop session holding the card. |
| a tape measure, a mic stand | the mic goes at the main listening position, at ear height. |
| 20 minutes | the fake rig takes about 30 s; a real 5.2 with 8 s sweeps and three seats takes an evening of patience or a morning of it. |

Two conventions this page keeps to, both inherited from REW:

* **levels**: sweeps play at **-20 dBFS**, and every output is level-matched to **75 dB SPL**
  at the listening position (C-weighted, slow). Satellites sweep 100 Hz – 20 kHz, subwoofers
  10 – 150 Hz. Those are the defaults in the rig file the tool writes for you, so you do not
  have to remember them; you only have to set the amp gains so the mic sees about 75 dB. Both of
  those numbers are a convention with a rival, and
  [§5.1](#51-which-knob-gain-staging-and-what-a-badly-staged-rig-costs) is which knob to turn, what
  skipping it costs, and when to move the probe instead of the amp.
* **one output at a time**: always. `minirew measure` schedules one output per job and plays
  its sweep alone, which is the REW "wait for the right speaker" step done by the scheduler.

---

## 1. Install

On the box that the UMIK-2 and the Flex HT are plugged into, this is one command:

```bash
git clone <this repo> minirew && cd minirew
make bootstrap                # prereqs -> uv -> .venv -> git hook -> doctor -> make quick
```

`make bootstrap` is `scripts/setup/bootstrap.sh`, i.e. the four steps below written down once:
it prints the plan before running it, reports what is missing without ever running `sudo` (a box
with no `libportaudio2` gets the exact `apt` line and keeps going, because the fake backend
needs no sound card), installs uv at a pinned, checksum-verified version when there is no uv,
builds `.venv`, installs the post-commit hook, runs `minirew doctor` and finishes with
`make quick`. `make bootstrap BOOTSTRAP_ARGS=--dry-run` prints that plan and changes nothing;
`BOOTSTRAP_ARGS=--offline` refuses every step that needs the network.

The same steps by hand, if you would rather pace yourself (from inside the clone):

```bash
sudo apt-get install -y libportaudio2 alsa-utils   # only for real audio I/O (ALSA)
uv sync                        # package + dev tools, from uv.lock
uv run minirew version         # -> minirew 0.1.0
```

`pip install -e '.[dev]'` works instead of `uv sync` if you would rather not install uv.
Python ≥ 3.11. The rest of this page assumes `minirew` is on `PATH` (`uv run minirew` is the
same commands with three words in front, and `source .venv/bin/activate` fixes it once).

Then ask the box, before plugging anything in:

```console
$ minirew doctor --only package --only audio --only store
minirew 0.1.0 doctor - backend fake, rig from the built-in reference 5.2 rig (no config file, no --rig)

status  check    detail                                                                                          fix
------  -------  ------------------------------------------------------------------------------------------------  ------------------------------------------------
ok      package  minirew 0.1.0 (editable) from /srv/minirew/src/minirew; python 3.12.8 at /srv/minirew/.venv/bin/python
warn    audio    sounddevice does not import - OSError: PortAudio library not found (the fake backend needs none of this)  sudo apt-get install -y libportaudio2 alsa-utils; docs/deployment.md 3.1
ok      store    /srv/minirew/runs exists and is writable, 41.2 GiB free of 228.3 GiB

doctor (fake): 2 ok, 1 warn, 0 failed, 0 skipped - this box is ready to measure
        1 warning(s) did not stop the run; --strict makes them stop it
```

`minirew doctor` is every "did I install the thing" question in this page answered at once,
with the fix on the same line as the reason; §13 is the same list in prose. On a box with no
card and no Flex HT it exits `0` and skips what it could not look at, so it is the first
command to run on a machine you have never seen - and the one the test job runs for that
reason. `minirew doctor --list-checks` says what each row asks.

That `uv sync` is pinned, in three ways, so that what you install is what CI runs:

* **the interpreter is 3.12**, named by `.python-version` (the version the non-matrix CI jobs
  install), and uv may not download one (`UV_PYTHON_DOWNLOADS=never`, set by
  `scripts/ci/uv_env.sh`). No 3.12 on this box yet? `uv python install 3.12` - said once,
  on purpose, instead of a silent guess that the tests were never written for.
* **uv itself** has to be `>=0.5` (`[tool.uv] required-version`), or it says so.
* **`uv.lock` has to match `pyproject.toml`** - CI's `Lock file is current` step checks it, and
  `make lock-check` does it here. If it is red, `uv lock` and commit both files.

Rehearse the pipeline with no hardware at all before touching the room - the default backend is
the simulated rig, so this needs no sound card:

```console
$ minirew measure --run-id rehearsal --channel L
run rehearsal: done=3 in 0.2s via fake

channel   group  position  spl  target  err dB   peak  arrival ms   snr  clip  retry  notes
--------  -----  --------  ----  ------  ------  -----  ----------  ----  ----  -----  -----
L         mains  mlp       73.7    75.0    -1.3  -11.7     +19.368  57.0
L         mains  left      73.7    75.0    -1.3  -12.0     +18.640  57.7
L         mains  right     73.3    75.0    -1.7  -15.7     +20.319  56.7
```

Then write the one config file and point it at the real card:

```bash
cp configs/minirew.example.toml minirew.toml
$EDITOR minirew.toml       # [audio] backend = "alsa" and the two device names
minirew config | head -20  # what the tool actually resolved (add --out to write the file)
```

`minirew.toml` in the working directory is picked up automatically (so is
`$MINIREW_CONFIG`); `--backend` on the command line beats it for a one-off. Two sections
matter here: `[audio]` (backend and device names) and `[optimizer]`/`[target]`, which decide
what a plan is allowed to do (§8).

**Two files, because they answer different questions - and you only edit one of them twice.**

| file | whose question it answers | read by |
| --- | --- | --- |
| `minirew.toml` (`--config`) | *this machine*: which backend, which card, which mic, the room's one layout, plus the target curve and the limits a plan may cross | `minirew config`, `minirew serve`, the plan/verify commands in §8 - **and every command you do not give a rig file** |
| `rigs/myroom.toml` (`--rig`, `--profile`) | *this room*: devices, mic and calibration, seats, and one row per output with its target and band | `measure`, `identify`, `audio probe`, `trims` - name it and it replaces the config's rig outright (only the backend still comes from the config, §2) |

So the resolution order for a measurement is: `--profile`, then `--rig`, then the rig your config
describes, then the built-in 5.2 reference. §3 writes the rig *from* the config rather than from
the built-in rig, which is why the device names below are already yours; after that the rig file is
the file you maintain per room, and the config keeps driving the plan and the server.
[§14](#14-how-this-page-was-tested-and-every-deviation-found-while-writing-it) records the asymmetry
this replaces, and the one thing that still differs between the two paths.

---

## 2. Probe the audio path (pick the UMIK-2 and the Flex HT output)

Plug both in, then ask what the machine actually enumerated:

```console
$ minirew audio list
backend: fake (2 device(s))

idx       name       in  out  rate   umik
---  --------------  --  ---  -----  -----
0    Flex HT (fake)  0     8  48000
1    UMIK-2 (fake)   1     0  48000  umik2
```

That first line is the whole point of the command: it names the backend the listing came from.
Two `(fake)` devices on a box with a UMIK in your hand is not a wiring fault, it is the command
answering a question about the simulated rig, and the answer is chosen in this order -
`--backend` on the command line, then `[audio] backend` in the config file `minirew config` prints,
then `fake`. Nothing reaches for hardware unless you or your config file asked for it, which is why
the default is `fake` and why `minirew config` alone used to be able to disagree with what
`audio list` did.

On the box itself the same table names each card by its USB product string plus its ALSA card
and device - `Flex HT (hw:2,0)`, `UMIK-2 (hw:1,0)` - and either spelling is what the rig file's
`input_device` / `output_device` are matched against, as a case-insensitive fragment
(`"UMIK-2"`) or as the index. Prefer the fragment: the index moves with probe order. This is
PortAudio's naming, not ALSA's (`arecord -l` speaks the other layer, and mixing the two up is
[its own afternoon](deployment.md#62-pipewirepulse-vs-the-alsa-hardware-device-and-the-two-naming-layers)).

If a card you can hear is missing from that table, know what the table *is*: it prints what
PortAudio enumerated and nothing else - no filtering, no preference between cards. A card can be
bound in the kernel, be in `/proc/asound/cards`, even be named by `aplay -l`, and still be absent,
because PortAudio silently declines any PCM it cannot open. Two things cause that: another process
owns the PCM - and if `sudo fuser -v /dev/snd/*` names a process running as *you*, that is
PipeWire/WirePlumber, which takes cards exclusively - or the user cannot open `/dev/snd/*` at all.
The cure for a measurement box is [docs/deployment.md §6.2](deployment.md#62-pipewirepulse-vs-the-alsa-hardware-device-and-the-two-naming-layers):
`systemctl --user mask pipewire pipewire-pulse wireplumber` for the measuring user, then replug.

`minirew audio list` now ends with a `note:` line naming the cards the kernel bound that the
backend declined, so the gap has a name instead of looking like a dead box.

That note is the whole difference between "the box is dead" and "something else is holding the
box", and it is why `minirew audio probe` reads the same kernel list rather than asking anything
with a stake in the answer - the minidsp daemon is a *control*-plane thing (it is how PEQ gets
written, see §9), and the audio path has no business depending on it.

Now the smoke test, which is the honest answer to "is this rig wired and quiet enough to
measure". This capture is the simulated rig - `minirew audio probe --self-test`, which is what
CI runs - because no run of this page has had hardware; the check list, the verdict line and
the number you have to write down are the same on the box:

```console
$ minirew audio probe --self-test
smoke (fake): 14 ok, 3 skipped, 0 failed

 status               detail
------  -------------------------------------------------------------
ok      backend-available                fake backend ready
ok      enumerate-devices                1 capture / 1 playback device(s)
ok      capture-device                   1: UMIK-2 (fake) (1 ch)
skip    mic-model                        simulated capture device; the rig describes a umik2
ok      playback-device                  0: Flex HT (fake) (7 ch)
ok      sample-rate                      capture and playback default to 48000 Hz
skip    audio-permissions                no /dev/snd nodes visible (container or software device)
ok      mic-noise-floor                  capsule noise floor -92.5 dBFS
skip    mic-capsule                      mono capture device
ok      loopback-latency                 playback->capture round trip 19.44 ms via L, minus the
                                         predicted 8.77 ms flight time = 10.67 ms device delay
ok      sweep[L]                         capture peak -28.1 dBFS, level -34.3 dBFS, noise
                                         -91.9 dBFS; IR 250 ms, arrival +19.312 ms, SNR 57.6 dB
   …    sweep[R], sweep[C], sweep[SL], sweep[SR], sweep[SubFront], sweep[SubBack]

round trip 10.67 ms; rig file entry: input_latency_correction_s = 0.010666

PASS: audio probe on fake
```

Dropped `--self-test` and run on the box, the same seventeen checks fill in the skips:
`audio-permissions` names the `/dev/snd` nodes (and tells you to join the `audio` group if it
cannot), `mic-capsule` reports which capsule of a stereo UMIK-2 is measuring - which is
the value for the rig's `mic_capsule` key, and skips on a mono mic - and `mic-model` compares
the UMIK the operating system says is attached against the rig's `mic_model`, and **fails** if
they disagree. Why that one is a failure and not a note: `mic_model` is not a label, it is the
nominal dBV/Pa that every dB SPL number is built from, and a mismatch is a constant error that
nothing downstream can see ([§4](#4-load-the-microphone-calibration)). The device rows, the noise
floor, the round-trip number and the per-output SNR become yours; the `hint` column tells you what
to do when one of them fails.

**If your microphone is a UMIK-1** - mono, one capsule - two lines of the rig file change, and the
capture above is the simulated *stereo* mic, so read it with that in mind:

* `mic_model = "umik1"` (§3: the tool writes `umik2`, and getting it wrong is a 12 dB level error,
  not a cosmetic one); and
* `input_device` set to whatever `minirew audio list` prints - `UMIK1 (1 input)` on most boxes.
  The probe's fallback searches for the model in the rig, so a stale `UMIK-2` here now tells you
  `no UMIK-1 capture device found` instead of blaming a mic you do not own.

`mic_capsule = "left"` then does nothing at all, and `mic-capsule` skips the way it does in the
capture above.

Three numbers to keep from that run:

1. **`input_latency_correction_s = 0.010666`** - the fixed playback→capture delay. Write it
   into the rig file (§3). It is why the delays in §7 are absolute rather than "all of them
   plus 40 ms".
2. **the sample rate**. The rig's `samplerate` is asked of both cards when the stream opens, so a
   card's own default rate - the UMIK-1 happily sits at whatever the last program left it at, and a
   minidsp box at whatever the console used - is not a limit, and two cards with *different*
   defaults is a state no rig value can match. What matters is whether each card will **open** at the
   rig rate, and `sample-rate` now asks exactly that: it fails only a card that refuses (`will not
   open at 48000 Hz`), reports a harmless leftover default as `ok`, and reports a **skip** when it
   cannot ask (a busy PCM, or a PortAudio with no rate check) because an unverified rate is not a
   wrong one. What it is
   really guarding against is a `plug`/Pulse path that resamples without telling you, because a 44.1
   kHz capture read as 48 kHz stretches the whole frequency axis (a 1 kHz null lands at 918 Hz) and
   every delay by 8.8 %. The cure is the hardware device, never a resampler
   ([docs/deployment.md §6.1](deployment.md#61-sample-rate-what-a-cards-default-rate-does-and-does-not-mean)).
3. **the noise floor and the per-output SNR**. A sub that never shows up in `sweep[SubFront]`
   is an amp that is off, not a measurement.

If `mic-noise-floor` fails, find the fridge; if a `sweep[…]` row fails with a clipped capture,
turn the amp down and pass a quieter play level (`--level -26`). If the box reports the device
busy, something else owns it: `sudo fuser -v /dev/snd/*`, then mask PipeWire for that user
([docs/deployment.md §6.2](deployment.md#62-pipewirepulse-vs-the-alsa-hardware-device-and-the-two-naming-layers)).

---

## 3. Write the rig file (the map of the room)

Start from what you already told the tool, rather than from a blank file - with `minirew.toml` in
the working directory, this writes the rig your *config* describes, so the `[audio]`/`[mic]`/
`[layout]` answers from §2 are already filled in:

```console
$ minirew rig --out rigs/myroom.toml
wrote rigs/myroom.toml (seeded from minirew.toml)
edit this file from here: a named rig file is what a local measure reads for the devices, the mic and the layout
```

With no config file in sight it says `seeded from the built-in reference rig` instead, which is a
5.2 box named `ht52` and not yours.

Then edit it. The keys that matter, and their REW equivalents:

```toml
name = "myroom"
output_device = "Flex HT"          # the string from `minirew audio list`
input_device = "UMIK-2"
input_channels = 1                 # 2 only if you wired an electrical loopback
mic_capsule = "left"               # which capsule of a stereo UMIK-2 does the measuring
mic_model = "umik2"                # umik1 | umik2 - this is the dB SPL scale, not a label (§4)
calibration_file = "cal/7103798_90deg.txt"   # §4
spl_weighting = "c"                # C-weighted,
spl_time_weight = "slow"           # slow: REW's SPL-meter convention
input_latency_correction_s = 0.010666        # §2

[[positions]]                      # one per seat you will average over
name = "mlp"
xyz_m = [0.0, 0.0, 1.1]            # origin at the MLP: +x right, +y front wall, +z up

[[channels]]
name = "L"
output = 1                         # 1-based playback slot: ALSA/speaker-test channel + 1, see below
kind = "satellite"                 # satellite | sub - it decides the sweep band
spl_target_db = 75.0               # what the SPL step aims at
position_m = [-1.5, 2.6, 0.9]      # tape-measured, from the MLP
# sweep = { level_dbfs = -30 }     # optional: edits this kind's sweep (§5.1's quieter probe)
```

Two index spaces are in play in that file and `output` belongs to only one of them: it is the
**playback slot in the stream minirew writes**, 1-based, and no channel map is consulted on the way -
the sweep for `output = 3` goes to ALSA channel 2, period. So `speaker-test`'s channel number is
always `output - 1`. What `speaker-test` *calls* that channel is a separate question and not a fact
about your wiring: it names channel *k* out of ALSA's position map for the channel count you asked
for, so `speaker-test -c 6` calls channel 4 "center" (ALSA's 5.1 map is `FL FR RL RR FC LFE`) where
a WaveSpeak ordering would call channel 2 that. The Flex HT adds a third layer of its own: which output a USB
slot actually drives is the box's mixer matrices, which minirew neither reads nor changes here. So
translate between `speaker-test` and the rig file by the **number**, never by the name, and confirm
by ear - which is what the last command below is for.

Read it back - a bad file is one line on stderr naming the key, and that *is* the validator:

```console
$ minirew rig --rig rigs/myroom.toml
rig myroom: 5 satellite(s) + 2 sub(s) @ 48000 Hz, 3 mic position(s), mic UMIK-2 (1 ch, left capsule)
```

Store it as a profile so every later command (and the server, and the browser console) can
say `--profile myroom` instead of a path:

```console
$ minirew profiles save rigs/myroom.toml --name myroom --root runs
saved profile myroom to runs/profiles/myroom.json
```

Finally, prove the wiring matches the map. `identify` plays a probe out of each output and
works out which speaker answered, by arrival time and level:

```console
$ minirew identify --rig rigs/myroom.toml
identification: 7 outputs agree with the rig file

output  speaker   as-rig  confidence  margin  kind  notes
------  --------  ------  ----------  ------  ----  -----
1          L      yes     medium        1.3   sat
2          R      yes     medium        1.3   sat
3          C      yes     medium        3.2   sat
4         SL      yes     medium        1.3   sat
5         SR      yes     medium        1.3   sat
6     SubFront    yes     high          9.1   sub
7     SubBack     yes     high          9.1   sub
```

A row that disagrees is a speaker cable in the wrong output. Fix it with `--confirm
4=SL --write-rig rigs/myroom.toml` (which accepts the reviewed mapping and saves the file)
or go and move the cable.

---

## 4. Load the microphone calibration

There is no "load calibration" dialog: the file named in the rig is read when the session
opens, and recorded in the run manifest so every later artefact says which microphone made it.

**Which file.** An UMIK ships with two curves, on-axis (0°) and 90°. Do what REW users do:
put the mic **at the MLP, at ear height (≈1.1 m), pointed at the ceiling**, and use the
**90-degree** file - that is the incidence the file describes and the diffuse-field reading
your level targets are quoted in.

```toml
calibration_file = "cal/7103798_90deg.txt"
```

Keep the mic in that orientation and position for the whole run, including the sweeps. (If you
prefer the mic on-axis at the screen, use the 0° file; what must not happen is measuring at
90° with the 0° curve.)

**That it loaded.** A missing or unreadable file stops the run before it plays anything:

```console
$ minirew measure spl --rig rigs/myroom.toml --run-id level
minirew: CalibrationError: calibration file not found: cal/does-not-exist.txt
$ echo $?
2
```

And after a run, the manifest answers "which mic, which file, which serial" - absolute SPL
without it is a guess:

```console
$ python3 -c 'import json;m=json.load(open("runs/level/manifest.json"));print(json.dumps(m["spl_calibration"]["mic"],indent=1))'
{
 "kind": "umik",
 "path": "cal/7103798_90deg.txt",
 "serial": "7103798",
 "points": 615,
 "band_hz": [10.054, 20016.816],
 "sensitivity_factor_db": -0.421,
 "analog_gain_db": 18.0
}
```

`[mic] calibration_path` in `minirew.toml` is the same file for whatever the *server* builds its
own rig from; for the commands you type, the rig file is the source of truth
([§14, deviation 3](#14-how-this-page-was-tested-and-every-deviation-found-while-writing-it)).

**The model is the scale; the file is the trim on top of it.** The manifest answers "which file, which
serial" but never says which `mic_model` was believed - and the two fields that would tell on it,
`spl_calibration.full_scale_spl_db` and `source`, are the ones nobody reads. On the box `source` reads
`nominal umik1 sensitivity`; on the simulated rig it says `simulated mic`, which is also why CI can
never catch a wrong model. That is easy to miss, because the model, not the file, is what the
dBFS→pascal conversion is built from - UMIK-1 is −45 dBV/Pa with 18 dB of internal gain, UMIK-2 is
−33 dBV/Pa at 0 dB - while the file's `Sens Factor` (here `−0.421 dB`) corrects the *individual*
microphone against that nominal, and its `AGain` overrides the model's gain when it names one. A
wrong `mic_model` is therefore a flat, permanent offset on every level you measure:

| rig says | with your file (`AGain = 18dB`) | what §5's solve does |
| --- | --- | --- |
| `umik1` (correct) | 0 dBFS = 120.98 dB SPL | trims come out where the amp staging put them (§5.1) |
| `umik2` | 0 dBFS = 108.98 dB SPL | every reading is 12 dB low, so it **boosts every output by 12 dB** |
| `umik2`, a file with no `AGain` | 0 dBFS = 126.98 dB SPL | every reading is 6 dB high, so it attenuates by 6 dB |

Nothing downstream can see this: §5's gate, §6's QC and §11's verification all share the same wrong
scale and agree with each other perfectly, which is why a trim column that is one sign and large has
two candidate causes - the amp (§5.1) and the mic label - and why `minirew audio probe` fails the
`mic-model` check rather than mentioning it politely. A typo is also refused at load rather than
surfacing mid-measurement - put `umik3` in the rig file and the very first read of it is:

```console
$ minirew rig --rig rigs/myroom.toml
minirew: ConfigError: mic_model must be one of ['umik1', 'umik2'], got 'umik3'
$ echo $?
2
```

---

## 5. SPL-level the seven outputs

This is REW's level-matching step: play a reference signal out of one output at a time, read
dB SPL at the MLP, and move the gain until it is 75 dB.

```console
$ minirew measure spl --rig rigs/myroom.toml --root runs --run-id level
run level: done=21 in 0.2s via fake

channel   group     position  spl  target  err dB   peak  arrival ms   snr  clip  retry  notes
--------  --------  --------  ----  ------  ------  -----  ----------  ----  ----  -----  -----
L         mains     mlp       73.7    75.0    -1.3  -11.7     +19.368  57.0
R         mains     mlp       73.7    75.0    -1.3  -11.7     +19.368  57.5
C         center    mlp       73.5    75.0    -1.5  -12.6     +18.490  56.9
SL        surround  mlp       73.6    75.0    -1.4  -12.4     +19.766  56.8
SR        surround  mlp       73.6    75.0    -1.4  -12.3     +19.766  57.5
SubFront  subs      mlp       74.8    75.0    -0.2  -49.9     +22.021  62.2
SubBack   subs      mlp       74.7    75.0    -0.3  -49.9     +21.688  61.6
   …    (three seats × seven outputs = 21 jobs; the mlp rows are shown)

quality: ok (ok=21)
```

`spl` is a level reading: a short probe sweep per output, no deconvolution, and it is the only
kind `trims` needs. Next, solve the trims:

```console
$ minirew trims --root runs --run-id level
7 channel trims, spread 1.1 dB, all reachable

channel   meas  target  want  trim  clipped  resid  note
--------  ----  ------  ----  ----  -------  -----  ----
C         73.6    75.0  +1.4  +1.5           -0.08
L         73.6    75.0  +1.4  +1.5           -0.07
R         73.6    75.0  +1.4  +1.5           -0.07
SL        73.5    75.0  +1.5  +1.5           -0.00
SR        73.5    75.0  +1.5  +1.5           -0.01
SubBack   74.6    75.0  +0.4  +0.5           -0.10
SubFront  74.6    75.0  +0.4  +0.5           -0.09
```

`trim` is what the output is short by, in dB, rounded to the device's 0.5 dB step; `resid` is
what is left after the step; `clipped` says when an output cannot be brought up without
clipping. Apply them on the box, then re-run the same two commands to confirm.

**Applying a trim** - two ways, pick one:

* the miniDSP console: output gain, per channel; or
* [minidsp-rs](https://minidsp-rs.pages.dev/) from a shell, remembering that it numbers
  outputs from **0** while the rig file numbers them from **1** (output 1 = `output 0`):

  ```bash
  minidsp --url http://127.0.0.1:5380 output 0 gain 1.5
  ```

  On a Flex **HTx** that is the whole command - `minirew device probe` reading
  `hw_id 32, dsp_version 115` is the pair upstream's own table calls `FlexHtx`, so
  `minidspd` needs no `--force-kind` and gains, delays and PEQs all work. A Flex **HT**
  (`hw_id 31, dsp_version 113`) is the box that needs
  `minidsp --url … --force-kind flexhtx …`, and even forced it cannot change input source,
  write the input PEQ bank or report meters
  ([ADR 0004](adr/0004-minidsp-transport.md) Decision 4). `probe` is one command and it is
  the only way to know which of the two you are standing in front of; a preset's
  `<dspversion>` does not tell you.

`minirew device push --dry-run` prints exactly those commands for a plan, and `--apply`
refuses: a live write to the box is gated until ADR 0004's hardware checklist has been run, so
for now a human types the number.

**The order REW users expect.** Satellites first (L, R, C, SL, SR at 75 dB C-slow), subs
last. Two reasons, both real: the sub level is what the satellites' low end will *join* to, and
the pair is not one sub yet - the plan consolidates SubFront and SubBack into one entity in §8
(relative gain, relative delay, one joint PEQ set), so trimming the pair to a level you got by
ear double-counts. Keep both subs at the same `spl_target_db = 75.0` in the rig and let the
consolidation do the arithmetic
([docs/optimizer-multisub.md](optimizer-multisub.md)). If you deliberately want the subs
hotter, say so per channel: `minirew trims --root runs --run-id level --target SubFront=78`.

**The gate.** A channel that is not near its target is an `off-level` verdict, and the gate is
an exit code so a script can watch it:

```console
$ minirew measure spl --rig rigs/myroom.toml --root runs --run-id level --level -45 --fail-on-qc
quality: FAILED (off-level=7)
  L@mlp off-level: trim this channel at the Flex HT (+26.3 dB) and re-measure
  R@mlp off-level: trim this channel at the Flex HT (+26.3 dB) and re-measure
  …
$ echo $?
1
```

That `--level -45` is deliberate (a play level 25 dB low, and it overwrites the `level` run -
use a different `--run-id` to keep it); the same refusal is what tells you your amp is off,
your sub is muted, or your play level is wrong for the reference level. Once every row is
within about a dB, go again with §6.

### 5.1 Which knob: gain staging, and what a badly staged rig costs

Everything above assumes the amp was already close. That assumption is §1's promise ("set the amp
gains so the mic sees about 75 dB") and it is the one step in this page with no button, so here is
what it costs when it is skipped - because a rig that runs 10 dB hot produces no complaint from
anything in this pipeline.

**Stage analogue, correct digital.** Coarse gain is the amp's job - its gain control, or its
input-sensitivity switch if it has one - and the trims are the fine correction. Set the amp so each
output, with its trim at `0.0`, lands within a couple of dB of its `spl_target_db`; then let
`minirew trims` spend what is left. Aim for a trim column inside about ±3 dB of zero. The box will
happily write −10 dB on every output (the writer's window is **−40 … +15 dB in 0.5 dB steps**,
`minirew.spl.TrimLimits`), and the solve will call that *all reachable*:

```console
$ minirew measure spl --rig rigs/myroom.toml --root runs --run-id hot --positions mlp --level -8
run hot: done=7 in 0.2s via fake

channel   group     position   spl  target  err dB   peak  arrival ms   snr  clip  retry  notes
--------  --------  --------  ----  ------  ------  -----  ----------  ----  ----  -----  -----
L         mains     mlp       85.7    75.0   +10.7  -11.7     +19.368  69.0
R         mains     mlp       85.7    75.0   +10.7  -11.7     +19.368  69.5
…
quality: FAILED (off-level=7)
  L@mlp off-level: trim this channel at the Flex HT (-10.7 dB) and re-measure
  …
$ minirew trims --root runs --run-id hot
7 channel trims, spread 1.3 dB, all reachable

channel   meas  target  want   trim   clipped  resid  note
--------  ----  ------  -----  -----  -------  -----  ----
C         85.5    75.0  -10.5  -10.5           -0.01
L         85.7    75.0  -10.7  -10.5           -0.19
…
SubFront  86.8    75.0  -11.8  -12.0           +0.19
```

Both commands are satisfied. Nothing there says "your amp is 10 dB too hot", and three bills come
due later, none of them in that table:

1. **Every margin now lives in a number a preset switch can erase.** A rig held down by −10 dB of
   trim is 10 dB quieter than the same rig at 0 dB of trim, so the moment something defaults the
   trims to zero - another preset slot, a console reset, a preset re-imported without the trims that
   were typed by hand - sensitive satellites behind a high-power amp get the full 10 dB step,
   instantly, as a surprise. A rig staged at ±2 dB has nothing of that size to lose - and note that
   §8.1's factory-shaped starting point, whose trims are all `0.0`, is that step on a box that had
   been staged by ear. This is the argument for trims near zero even though the device allows far more.
2. **Head-room is the trim's, and the sub bus spends it first.** The writer's budget
   ([docs/optimizer.md § signal-path head-room](optimizer.md#headroom)) sums every leg that reaches a
   summing node *including* that output's trim, and in the reference fixture's own worked example the
   front sub already lands at **+2.74 dBFS** worst case and the rear at **+6.94** - past clip, which
   the default `[headroom] mode = "warn"` names and refuses nothing about. A **positive** trim walks
   that up until `mode = "refuse"` starts refusing the write; a **negative** one buys it back, and the
   budget offers the trim back in 0.1 dB steps precisely because that is how you pay for it. Buy the
   attenuation at the amp instead and the same measured level costs you no trim at all.
3. **The hiss moves closer.** A deep negative trim is a small signal on its way to a high-gain amp, so
   the amp's noise floor and the DAC's sit higher against the music. §2's `mic-noise-floor` check and
   §6's `snr` column are where you notice it first, and on sensitive satellites you will notice it.

**Use the page's probe, not your own noise source** - and not only because white noise disagrees with
a sweep by a dB or two once the mic's calibration and C-weighting get involved. The probe is the rig's
own sweep (`-20 dBFS` per §1, one output at a time, the C-slow reading §4 calibrated), so it *is* the
measurement §5's table, §6's QC and §11's verification are all built on. The arithmetic is the part
worth writing down: **a trim is `target − measured` at the play level of the measurement**, so the play
level is part of the reference and not a volume knob - `--level -14` earns +6 dB of trim, and every
number in §8's plan is then solved around the wrong reference. Pick the play level once, stage the amp
to it, and leave `--level` alone except for the deliberate `off-level` demo above.

**Why 75 dB at −20 dBFS - and the other convention.** Both halves of that pairing are chosen, not
measured: −20 dBFS is the digital-cinema reference (the optimizer's `program_dbfs`, §9) and 75 dB is
the level REW-style home calibration aims every channel at, which is a level you can sit in for an
hour. Together they imply **0 dBFS ≈ 95 dB SPL** at the seat, and the pairing is written into every
rig file the tool generates:

```toml
# Levels follow the workflow of record: -20 dBFS sweeps at 75 dB SPL, satellites
# 100 Hz - 20 kHz, subwoofers 10 - 150 Hz.
```

A second convention is just as standard, and it is the one a high-power amp is usually aligned to:
**−20 dBFS pink reads 85 dB SPL** per main channel (C-slow), which puts **0 dBFS at 105 dB SPL** and
leaves the LFE its usual 115 dB peak. That stage is exactly the hot rig above: minirew's −20 dBFS
probe walks in 10 dB over target and the solver answers −10 dB on every output. So if your master
sits at 0.0 for a reason, do not chase §5.1's advice by attenuating the amp 10 dB - **play the probe
10 dB quieter instead**, which gets the same near-zero trims with the amp left alone:

```console
$ minirew measure spl --rig rigs/myroom.toml --root runs --run-id level --level -30
```

| stage | probe | 0 dBFS at the seat | what the trims solve to | what it costs |
| --- | --- | --- | --- | --- |
| home convention (minirew's default) | −20 dBFS ⇒ 75 dB | ≈ 95 dB SPL | near 0 | the amp sits 10 dB below its reference position |
| cinema/pro convention | −30 dBFS ⇒ 75 dB | ≈ 105 dB SPL | near 0 | 10 dB of SNR at the mic |
| cinema stage, home probe | −20 dBFS ⇒ 85 dB | ≈ 105 dB SPL | −10 dB everywhere | the margin moves into the trims |

Make it permanent in the rig rather than in shell history, because §6, §7 and §11 have to measure at
**the level §5 solved at** - and a channel table naming only the level keeps that kind's band (10–150 Hz
for a sub, 100 Hz–20 kHz for a satellite):

```toml
[[channels]]
name = "SubFront"
output = 6
kind = "sub"
spl_target_db = 75.0
sweep = { level_dbfs = -30 }     # edits the kind's sweep; the band stays 10-150 Hz
```

The cost of the quieter probe is real and it is 1:1: 10 dB less drive is 10 dB less signal over the
same room noise, and the simulated rig says so - output 1's `snr` column goes **57.0 → 47.0 dB**
between −20 dBFS and −30 dBFS. Subwoofers feel it least (10–150 Hz is far from the mic's noise floor),
the rears feel it most. Note too that the simulated box is staged to the *home* convention, so the
−30 probe above reads about 11 dB cold on it and asks for +11.5 dB of trim; on a box aligned to the
cinema reference the same command is what lands you at 75 dB with nothing to trim.

**Two rig-shaped cautions.** (a) Do not ear-balance the two subs first: §8 consolidates them into one
entity (relative gain, relative delay, one joint PEQ set), so a hand-trimmed pair is paid for twice -
keep both at `spl_target_db = 75.0` with equal trims and let
[docs/optimizer-multisub.md](optimizer-multisub.md) do the arithmetic. (b) If MSO owns the sub
filters, its device gains are `sub_trim + 10 dB` by MSO's own rule, which is why the reference
preset's sub gains read `0.7` and `4.9` rather than `−9.3` and `−5.1`
([docs/optimizer.md](optimizer.md#headroom)); restage the master gain after an MSO pass and the subs
walk back in about 10 dB off, and §5's trims get blamed for MSO's bookkeeping.

**And the master, if the amp has no gain control.** Then the box's master gain is the coarse knob:
set it once, record the number in the run's note, and never move it again. `minirew device status`
reads it back, and minirew will not write it (ADR 0004's gate) - which means nothing in this
pipeline notices when it changes. Every trim, every `spl` row and every `off-level` verdict is
relative to where the master sat while §5 ran.

---

## 6. Measure every output (the sweeps)

The real measurement: a full log sweep per output per seat, deconvolved into an impulse
response and a transfer function. `ir` is the default kind and implies the level reading, so
there is no second pass to remember.

```console
$ minirew measure --rig rigs/myroom.toml --root runs --run-id pre
run pre: done=21 in 0.3s via fake

channel   group     position  spl  target  err dB   peak  arrival ms   snr  clip  retry  notes
--------  --------  --------  ----  ------  ------  -----  ----------  ----  ----  -----  -----
L         mains     mlp       74.6    75.0    -0.4  -11.7     +19.368  57.9
   …    (21 rows again: one per output per seat)
quality: ok (ok=21)
```

On the fake rig that is a third of a second; with the reference rig's 8-second sweeps and three
seats, budget a few minutes per output and leave the room while it runs.

What that left on disk, per job - the whole point of the run directory, and what every later
command reads:

```
runs/pre/
  manifest.json          the rig, the calibration file, the sweep, the window, the version
  state.json             per-job status (this is what a resumed run and the UI read)
  summary.json / .csv    the table above
  verdicts.json          the QC verdicts, after `minirew quality-checks`
  l-mlp/  fr.csv fr_1-12.csv fr_1-6.csv fr_1-3.csv  ir.npz  meta.json
  …                      one directory per channel@seat
```

Two habits worth keeping:

```bash
minirew quality-checks --root runs --run-id pre        # exit 1 unless every verdict is ok
minirew measure --rig rigs/myroom.toml --root runs --resume pre   # finish an interrupted run
```

`quality-checks` is the gate ([docs/cli.md § the QC gate](cli.md#the-qc-gate)): clipping, a
low SNR, a noise floor too high, an off-level output - each is a named verdict and a non-zero
exit. `--allow off-level` exempts a verdict you have decided to live with, which is what a
deliberately trim-limited sub is.

---

## 7. Average the seats, and time-align

REW users measure three seats and average. So does this - one merged curve per channel is what
the plan fits, and the coherence tells you whether the seats agreed:

```console
$ minirew merge --root runs --run-id pre --smoothing 1/6
channel   positions  coherence  spread dB  spl   notes
--------  ---------  ---------  ---------  ----  -----
L         3              0.610        1.2  74.5
R         3              0.609        1.1  74.5
C         3              0.813        0.7  74.5
SL        3              0.573        1.1  74.4
SR        3              0.571        1.1  74.4
SubFront  3              0.596        2.3  76.0
SubBack  3              0.583        2.5  76.0

L: 3 positions merged complex/arrival (coherence 0.610, spread 1.2 dB)
```

And REW's time-alignment table, which is the same arithmetic with the same 12 ms reserve on
the reference speaker:

```console
$ minirew delays --root runs --run-id pre
position mlp

7 channels aligned to 'C' with auto, offset 12.000 ms (headroom), spread 3.447 ms

channel   arrival/ms   rel/ms  delay/ms  how        path/m   peak  rms    +/-ms  clamp  note
--------  ----------  -------  --------  ---------  ------  -----  -----  -----  -----  ----
C         +18.4904    +0.0000   12.0000  reference    0.00  -12.6  -54.5  0.001
R         +19.3677    +0.8774   12.8774  reference    0.30  -11.7  -53.7  0.001
L         +19.3678    +0.8774   12.8774  reference    0.30  -11.7  -53.7  0.001
SL        +19.7656    +1.2752   13.2752  reference    0.44  -12.4  -54.3  0.001
SR        +19.7656    +1.2753   13.2753  reference    0.44  -12.3  -54.3  0.001
SubBack   +21.6667    +3.1763   15.1763  reference    1.09  -49.9  -70.6  3.571
SubFront  +21.9375    +3.4471   15.4471  reference    1.18  -50.2  -70.9  3.571
```

The `+/-ms` column is the honesty: a 10–150 Hz subwoofer impulse cannot be first-arrival-timed
to better than about 3.6 ms, which is why the sub pair is timed as one entity later rather
than arrival-by-arrival here
([docs/delay-alignment.md](delay-alignment.md)). `--reference L` names the reference speaker,
`--headroom-ms` moves the reserve, `--offset-mode tight` drops it. Nobody named a reference
speaker above, so the table is timed to whichever output arrived first - on this rig that is
the centre, not the left. If you are reproducing somebody's notes, name theirs: this rig's REW
notes aligned to the left channel.

You do not have to feed these numbers anywhere: `optimize` runs both steps itself, and it takes
the same two knobs under delay-qualified names - `--delay-reference L` and
`--delay-headroom-ms` - so the plan and the table can be given one convention instead of two.
`[delays]` in the config sets it once for every plan, including the ones made over the API, and
`plan.json`'s `timing` block records which convention a plan actually used. `delays` and
`merge` exist so you can look at the intermediate answer the way you would in REW.

---

## 8. Plan the correction

One command, four artefacts. `--template` is your **current preset**, exported from the miniDSP
console (File → Export Settings): the writer starts from your file, so the box's own labels,
input matrix and everything the plan does not touch survive byte-for-byte
([ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md)). It does not have to be a
*calibrated* preset - a settings file exported from a box that is still in its factory state is
a perfectly good template, and [§8.1](#81-starting-from-a-factory-fresh-box) is that case.

```console
$ minirew optimize --session runs/pre --out plan-out --template "runs/preset-before.xml"
out  channel   class      trim dB  delay ms  samples                                          crossover  PEQ  RMS before  RMS after
---  --------  ---------  -------  --------  -------  -------------------------------------------------  ---  ----------  ---------
1    L         satellite     +0.5    12.877      618  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  3    3.11             2.74
2    R         satellite     +0.5    12.877      618  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  3    3.05             2.66
3    C         satellite     +0.5    12.000      576   LRHPF_4/LRLPF_4 at 80 Hz, bass management -10 dB  2    2.76             2.28
4    SL        satellite     +0.5    13.275      637  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  5    4.47             3.79
5    SR        satellite     +0.5    13.275      637  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  5    4.44             3.74
6    SubFront  subwoofer     -1.0    13.115      630  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  1    0.79             0.60
7    SubBack   subwoofer     -1.0    15.447      741  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  1    0.79             0.60

7 channels, 20 filters, -97.95 dB of cut and +0.00 dB of boost in total, worst post-EQ RMS 3.79 dB, built in 2084 ms.

plan-out: plan.json, report.md, report.html, flex-ht XML
7 REW file(s), 7 plot(s)

warnings:
  - the plan crosses at 80 Hz, 100 Hz: redirected bass from those channels arrives up to 4.7 dB apart in the shared band
  - SubBack is the loudest measured sub, so it is the 0 dB / 0 ms reference; every other figure is relative to it
  - the next filter did not pay for itself (J 0.539 vs 0.459 dB²)
  - joint PEQ: 1 of 3 sections, -1.5 dB of cut against a 6 dB per-section cap
```

Read the warnings; they are the plan saying what it decided and what it cost. The crossover one
is the reason `[bass_management]` exists - mixed corners (80 Hz centre, 100 Hz satellites) are
allowed and warned about, not hidden. The trims in the table are the §5 trims again (the plan
re-solves them from the run's own SPL readings), the delays are §7's - timed to the first
arrival here, because that command named no reference speaker; add `--delay-reference L` and
every delay in the table moves with it, and `plan-out/plan.json`'s `timing` block says which of
the two you are looking at. The PEQ column is
the constrained fit under `[optimizer]`: cut-only, 10 slots per output, 18 dB of summed boost
head-room, no chasing a room null ([docs/optimizer-peq.md](optimizer-peq.md)).

The four artefacts in `plan-out/`:

| file | what it is for |
| --- | --- |
| `flex-ht-settings.xml` | the preset. This is the deliverable - §9 checks it, §10 loads it. |
| `plan.json` | the plan itself: per channel the trim, delay, filters, curves before/after, the sub consolidation, and the `write_plan` block the writer used. |
| `report.md` / `report.html` | the human report, plots inline (the HTML is self-contained; there is no PDF). |
| `peq/<channel>.rew.txt` | REW's own filter-format text, one file per output, `Output: N` header included - for REW itself, or for `minidsp … peq all import`. |

Knobs you may actually want: `--target harman` or `--target my-curve.txt`, `--max-filters 6`,
`--channel SubFront --channel SubBack` (subs only - trims and delays on the satellites, PEQ on
the pair, which is the reference rig's own choice), `--no-multisub`, `--no-plots`. Details in
[docs/optimizer-report.md](optimizer-report.md).

### 8.1 Starting from a factory-fresh box

Nothing before this step has talked to the box, and nothing here needs the box to have been
equalised before. `--template` asks for a settings *file*, not for a prior calibration: a plan
states absolute values - this trim, this delay, this crossover pair, these coefficients - so
whatever the template held is overwritten wherever the plan speaks, and stays exactly as it was
wherever it does not (a plan for six outputs leaves the seventh and eighth alone). What the
template supplies is the half the plan does not name, and the address map's write-policy column
says exactly which families those are
([`data/minidsp_addr_map.json`](../data/minidsp_addr_map.json)):

| a plan writes them (`rewrite`) | the template keeps them (`preserve`) |
| --- | --- |
| `DGain_*` (the trim), `Delay_*`, `PEQ_*`, `BPF_*`, `BM_BPF_*` (the crossover pair), `BM_DGain_*`, `COMP_*` | every `*_status` word, the input and output **labels**, the meters, the polarity cells, the `BM_Mixer_*`/`Out_Mixer_*` cells, the factory `BM_BPF_ALL_*` pair |

So the one-time File → Export Settings off a box nobody has configured is a good template - and
in one respect the *safest* one, because a borrowed preset carries somebody else's imported
filters. MSO's exports land as `adv` slots; a slot your plan does not name keeps its bytes, and
when your plan does name one the writer says so
(`PEQ_7_1: held imported coefficients (type=adv, doc §6.3); the plan replaces them with
designed ones`) - but the slots it never mentions ship as they were found. On a factory template
there is nothing to inherit: a slot your plan leaves alone is parked (bypassed) with whatever
sat there, and on a factory box that is nothing you can hear - so the §9 diff lists only your
own changes. Export once, and look at it before planning onto it
(`minirew` never reads the box, [ADR 0004](adr/0004-minidsp-transport.md), so this file is the
only way in):

```bash
minirew xml validate runs/preset-factory.xml    # would this file even load?
minirew xml inspect runs/preset-factory.xml     # zeros, 0/10 PEQ, factory labels = untouched box
minirew optimize --session runs/pre --out plan-out --template runs/preset-factory.xml
```

`inspect` is where you check you exported what you meant: an untouched box reads `0.0` in
`gain/dB`, `0.00` in `delay/ms`, `0/10` in PEQ, and the factory labels `Output 1` …
`Output 8` - which brings the two things a factory template does cost you, both of them named
by the tool rather than hidden:

1. **The head-room budget loses the sub bus, because it learns "this output is a sub" from the
   template's labels.** `SubFront` is a sub; `Output 7` is not. With factory labels the budget
   prints a note in place of the sub rows - *"8 output(s) hand bass to a bus and none is
   identified as a subwoofer, so the bus was not summed into anything"* - and the sub outputs'
   margin is then computed as if they were satellites. Nothing is wrong with the preset; the
   warning is what you lose. Rename the outputs in the miniDSP console before exporting, or use
   a preset whose labels you recognise, and the `bass bus: … land on output 6, 7` row comes
   back. The plan *does* know - `plan.json` states `bass_management.sub_outputs` in black and
   white - and `xml write` does not read it:
   [§14](#14-how-this-page-was-tested-and-every-deviation-found-while-writing-it) row 16.
2. **Bass-management routing is preserved, never written.** Every `BM_Mixer_*`/`Out_Mixer_*` cell
   is `preserve`, because the encoding of those cells is still an open question
   ([docs/minidsp-xml.md §10](minidsp-xml.md)), so a plan *declares* the routing and can *check*
   it - and a plan for the shipped 5.2 layout, checked against either vendored preset, says so:
   *"1 of 3 routing cells are not flagged in the template (Out_Mixer_2_5_status); the writer
   copies mixer cells through unchanged, so the preset will not fan the bass bus out that far
   until the template does it"*. A factory export flags only its straight-through default
   routing - the vendored one below has exactly 8 `BM_Mixer_*` and 8 `Out_Mixer_*` status cells
   set, and none of them fans a bass bus anywhere - so this is the one part of the job minirew
   cannot do for you: set the bass management up in the desktop console (which
   is where a Flex HT's routing is set anyway), export *that*, and plan onto it.

`plan.json`'s `bass_management.checks.routing` names the cells your plan needs, but the CLI does
not yet hand the template to that check
([§14](#14-how-this-page-was-tested-and-every-deviation-found-while-writing-it) row 17), so ask
the library yourself while both files are in front of you:

```bash
python3 - <<'PY'
import json
from minirew.bassmgmt import plan_from_rig
from minirew.minidsp.config_io import parse
from minirew.rig import Rig

rig = Rig.from_mapping(json.load(open("runs/pre/manifest.json"))["rig"])
plan = plan_from_rig(rig, template=parse("runs/preset-factory.xml"))
print("\n".join(plan.warnings) or "no routing complaints")
PY
```

**A factory export, vendored.**
[`data/upstream/factory-config.xml`](../data/upstream/factory-config.xml) *is* the file described
above - a Flex HTx exported in its factory state: `<setting version="1.2.5">` (which is the
Console's own version), `dspversion 115`, 770 named elements, every trim and delay `0`, every
crossover `bypass=1`, 160 identity PEQ slots and compressors at their factory -30 dBFS
([what was read out of it](../data/upstream/README.md)). It is the **newer settings generation of
the same box** whose 2024 exports are this repo's reference presets (`1.1.17` / `113` / 690
elements) - and it is still not something to pass as `--template`. The address map was derived
from the `1.1.17` generation, so the reader refuses it at the first name that generation never
had: `error [address-map] Meter_Comp_9 (line 1814): uses index values outside Meter_Comp_N: (9,)`,
and 199 more like it. The numbering moved as well as the count, which is worth knowing before
pointing anything at a newer export: outputs are written `9` … `16` (`DGain_9_0` is output 1, and
no `output = N` in a rig file or a plan means that), and `PEQ_1_1` is *input* 1's first slot where
the older file used it for output 1 - the same name, a different word.

That is a practical snag on a box at the new generation, not a footnote: if your Console writes
`1.2.5`, the export you can get off the box is a file minirew cannot read yet, so today the
preset path (§9 to §10) is untested ground there and the route below is the one that works. Both
halves of that - what a `1.2.5` console exports for such a box, and whether it will import a
preset minirew writes, which still carries the 690-element shape - are on the §14 list.

**Or leave the template out altogether.** `minirew optimize` without `--template` still writes
`plan.json`, the report, the plots and `peq/<channel>.rew.txt`, and those drive
[minidsp-rs](https://minidsp-rs.pages.dev/) directly - which is exactly what
`minirew device push --dry-run` prints (§10), and the only route to a configured box that never
opens a settings file.

---

## 9. Check the plan, then check the file

Four commands: does the plan agree with its own artefacts, does the preset load, what will the
box hold, and what does it change? The last one is the habit that catches a borrowed template:

```console
$ minirew report --check plan-out
plan-out: PASS
result  check        detail
------  -----------  ---------------------------------------------------------------------
PASS    plan.json    schema minirew-optimizer-plan/1, 7 channels, 131 input hashes
PASS    channels     every channel states its output and at least one decision
PASS    curves       7 fitted channel(s), all with curves
PASS    report.md    227 lines
PASS    report.html  362670 bytes, 7 inline <svg> for 7 plot file(s), 7 channel(s) plotted
PASS    plots        7 SVG file(s)
PASS    rew          7 file(s), all re-import to the plan's coefficients
PASS    write_plan   7 output table(s), no problems
PASS    flex-ht XML  96675 bytes, 0 error(s), 0 warning(s)

$ minirew xml validate plan-out/flex-ht-settings.xml
plan-out/flex-ht-settings.xml: PASS - clean (20 checks)
miniDSP Flex HT settings 1.1.17 defn 2.0 dspversion 113 - 690 elements / 1656 words

$ minirew xml inspect plan-out/flex-ht-settings.xml
out  label      gain/dB  delay/ms  BM/dB   PEQ  crossover (applied)
  1  Sat Left       0.5     12.88  -10.0  3/10  LRLPF_4@100 / LRHPF_4@100
  2  Sat Right      0.5     12.88  -10.0  3/10  LRLPF_4@100 / LRHPF_4@100
  3  Output 3       0.5     12.00  -10.0  2/10  LRLPF_4@80  / LRHPF_4@80
  …
```

`xml validate` is the device's own limits (word ranges, coefficient families, the head-room
budget), and a non-zero exit is a file that would not load. `xml inspect` is the desktop app
without the desktop app: the trims, delays, live PEQ slots and crossover per output -
**read it by output number, not by label**: the labels are the template's, so if the template
came from a different wiring the two will disagree while the numbers are right.

Then the diff, which is "what is this preset actually changing" in one table. Mind the exit
code: **`xml diff` exits 1 when any value differs**, so it doubles as a check - in a shell
script, read `1` as "the plan changed the preset", which here is the answer rather than a
failure.

```console
$ minirew xml diff runs/preset-before.xml plan-out/flex-ht-settings.xml
before  runs/preset-before.xml
after   plan-out/flex-ht-settings.xml
ignoring  timestamp, meters

out  element      addr  field            old                     new                     note
---  -----------  ----  --------------  ----------------------  ----------------------  ----------------
 3   BM_DGain_3   50    bm_gain_db      0                       -10
 3   DGain_3_0    1034  gain_db         0                       0.5
 3   Delay_3_0    1041  delay_samples   0 samples (0.00 ms)     576 samples (12.00 ms)
 3   PEQ_3_1      1046  boost_db        0                       -3.6
 3   PEQ_3_1      1046  freq_hz         20                      362.68
  …
verdict:  84 value changes; 14 text-only differences - same values, different bytes (see the table); 1 difference ignored (timestamp).
```

*(row set trimmed; the real table lists every word that moved, including the coefficient words,
and reports "same values, different rendering of them" for the ones that differ only in
formatting. `--strict` makes even those fail, and `--ignore gain` drops a class.)*

---

## 10. Load the preset into the Flex HT

The deliverable is `plan-out/flex-ht-settings.xml`. In the miniDSP console: **Import
Settings**, pick the file, wait for it to apply, then listen to something you know.

Then prove the box took it, with the tool rather than your ears:

```bash
# export the settings again from the console, then:
minirew xml diff runs/preset-before.xml runs/preset-after.xml
```

A diff of `preset-before` against `preset-after` that matches the diff in §9 is the box
agreeing with the plan, in words you can read. (This matters because minirew deliberately does
not write to USB: the box cannot be read back to confirm a write, so ADR 0004 gates live
writes and the file - plus this round trip through the console's own export - is the contract.
The alternative for the filters, if you would rather not use the desktop app at all, is
`minidsp --url … output 0 peq all import plan-out/peq/L.rew.txt` plus
one `gain` and one `delay` per output (a Flex **HT** needs `--force-kind flexhtx` on those
commands, an HTx does not - §5); `minirew device push --dry-run` prints the whole set,
and ADR 0004 Decision 6 explains the index arithmetic. What a preset does *not* carry is the
input side of the matrix - source selection, input PEQ, mixer cells.)

If you plan to run this often: the per-channel `minidsp` commands are exactly what
`minirew device push --dry-run` prints, and the write plan behind them is
`plan.json`'s `write_plan` block:

```bash
python3 -c 'import json;json.dump(json.load(open("plan-out/plan.json"))["write_plan"],
                                  open("plan-out/write-plan.json","w"),indent=1)'
minirew device push --template runs/preset-before.xml --plan plan-out/write-plan.json --dry-run
```

---

## 11. Verify with a re-measure

Measure the room again, with the preset in the box and nothing else changed - same rig, same
seats, same mic position - and score the plan against what came back:

```bash
minirew measure --rig rigs/myroom.toml --root runs --run-id post
minirew verify --session runs/pre --plan plan-out/plan.json \
               --post-session runs/post --out verify-out --max-passes 1
```

```console
closed loop: 1 pass(es) in 4.2 s - stopped at the pass limit with the room still off target
  re-measured by 1 session(s) measured after the plan was applied
  why: worst channel SL measures 4.84 dB RMS against target (tolerance 1.50 dB), mean across channels 3.33 dB; worst octave band bound 6.00 dB
  why: stopped at the pass limit (1 of 1 plans used); null-limited among them, i.e. non-minimum-phase dips no legal filter can fill: SL, SR
  pass 1: worst channel 4.84 dB RMS (mean 3.33), 20 filter(s) in the plan -> stop-pass-limit <- the plan written out

    channel       out  peq  before  predicted  measured  delta   gain  worst band  level  verdict
----------------  ---  ---  ------  ---------  --------  -----  -----  ----------  -----  ------------
       L            1    3    3.31       2.85      3.31  +0.46  +0.00        6.88  -0.49  residual
       R            2    3    3.24       2.73      3.24  +0.51  +0.00        7.23  -0.51  residual
       C            3    2    2.78       2.07      2.78  +0.71  +0.00        5.12  -0.46  residual
      SL            4    5    4.84       3.93      4.84  +0.91  +0.00       12.39  -0.62  null-limited
   SubFront+SubBack   6    1    1.01       0.55      1.01  +0.46  +0.00        1.79  +1.00  in-tolerance
```

*(table abridged to four rows; the columns and their meaning are
[docs/cli.md § verify](cli.md#verify-the-closed-loop)).*

How to read it, in the order that matters:

* **`delta`** is `measured − predicted`, i.e. the plan's optimism. A small delta everywhere says
  the model of your room is honest, which is the thing that makes the next plan trustworthy.
* **`in-tolerance`** says the leg came out as predicted. **`residual`** says it is still off,
  and the fit can keep going: fit another pass, i.e. plan again with the new measurement as
  its input. **`null-limited`** says the rest is a non-minimum-phase dip no legal filter can
  fill - reposition the speaker or the seat, do not burn filters on it.
* Pass one `--post-session` per pass you actually measured, and keep `--max-passes 1` unless
  you measured the second pass too: a loop that refines without a new measurement can only
  predict ([docs/cli.md § `verify`](cli.md#verify-the-closed-loop)). `verify` exits 0 unless
  `--strict` is set - a null-limited room is a fact about the room, not a failed command.

`verify-out/` now holds `verification.json` / `.md` / `.html` beside the plan (plus one plot
per unit, unless you passed `--no-plots`), and the same check as §9 closes the loop on paper:

```bash
minirew report --check verify-out    # fails if the plan and its verification disagree
```

That is the artefact worth archiving next to the preset, and the store is the place for the
sentence about it:

```console
$ minirew history note session post --note "first Flex HT preset after a full 5.2 measure; SL/SR null-limited at 62 Hz"
$ minirew history list
kind     id         created                    size    inputs        note
-------  ---------  -------------------------  ------  ------------  ----------------------------------------
session  post       2026-12-26T…               52009k  9bf0c6749121  first Flex HT preset after a full 5.2 measure…
session  pre        2026-12-26T…               52009k  e4f8db310bb6
profile  myroom     2026-12-26T…                   3k  88f57e6b0a91
```

---

## 12. …from a laptop, over the LAN

Nothing above changes except the address of the rig. On the box with the card, either the
service ([docs/deployment.md §2](deployment.md#2-the-short-path), which is the answer you want
if this is permanent) or one command:

```bash
minirew serve --backend alsa --bind 0.0.0.0 --port 8443 --token "$TOKEN" --root runs
```

That prints a banner naming the console path, the run store, the backend and the auth rule, and
it refuses a non-loopback bind with no token before the socket opens
([docs/api.md § authentication](api.md)). This is the same banner, as the replay captured it on
loopback with the simulated rig:

```console
$ minirew serve --backend fake --bind 127.0.0.1 --port 8477 --token "$TOKEN" --root runs
minirew 0.1.0 control API on http://127.0.0.1:8477 (console at /ui, docs at /docs)
  auth: bearer token required
  run store: /tmp/qs/remote  backend: fake
```

On the laptop - which needs no sound card, no `libportaudio2` and no miniDSP:

```bash
export MINIREW_REMOTE=http://measurement-box:8443
export MINIREW_API_TOKEN="$TOKEN"
minirew ping
minirew profiles save rigs/myroom.toml --name myroom      # §3, on the laptop
minirew audio list                                         # the SERVER's devices, same table
```

| step | becomes |
| --- | --- |
| §2 probe | `minirew audio probe` (the same smoke test, run on the box) |
| §4 §5 §6 measure | `minirew measure spl --profile myroom`, `minirew measure --profile myroom` - and `minirew quality-checks --session ID` |
| §5 trims, §7 merge / delays | `minirew fetch --session ID --root ~/runs` first, then the same three commands with `--root ~/runs --run-id ID` |
| §8 plan | `minirew optimize --remote-session ID --template runs/preset-before.xml --out plan-out` - plans on the box, **downloads the four artefacts to `--out`**, each checked against the SHA-256 the server listed. The `--template` is read from your laptop's disk: the server never sees it. |
| §11 verify | `minirew verify --plan-id ID --session ID`, both ids the server's |

```console
$ minirew --remote … optimize --remote-session run-20261226-030844-8be --template runs/preset-before.xml --out plan-out
…
file                              sha256
--------------------------------  ------------
plan-out/flex-ht-settings.xml     d539101ab9ca
plan-out/meta.json                84cb7122dec9
plan-out/peq/L.rew.txt            1bfc61899c66
plan-out/plan.json                5bc9ad09e04f
plan-out/report.html              60c1f8b85660
plan-out/report.md                7736d293b2f6
plan-out/template-source.xml      400ad5a367b2

$ minirew --remote … report --list
plan                      created              session                  channels  filters  verified
------------------------  -------------------  -----------------------  --------  -------  --------
plan-20261226-030754-682  2026-12-26T03:07:54  run-20261226-030736-8d5  L         1        0
```

Session and plan ids are generated by the server, and this page deliberately avoids `jq`:

```bash
SID=$(minirew --remote "$MINIREW_REMOTE" measure --profile myroom --json -q \
      | python3 -c 'import json,sys;print(json.load(sys.stdin)["session_id"])')
```

Three things to know about the remote path:

* **save your profile before measuring.** `--profile default` is the built-in rig, and it has
  **one** mic position - a remote `measure --profile default` is 7 jobs, not 21, and nothing
  warns you.
* The browser console is on the same port: `http://box:8443/ui`, and
  `http://box:8443/ui#token=…` hands the token to a phone without typing on it
  ([docs/web-ui.md](web-ui.md)). Opening the port at all is a decision with four parts
  (token, TLS, firewall, or the SSH tunnel with no open port) - read
  [docs/deployment.md §4](deployment.md#4-reaching-it-from-the-lan) first.
* `trims`, `delays`, `merge` and `xml` have no remote spelling **on purpose**: they never touch
  a sound card, so they run on whichever laptop you are on, on a `fetch`ed run. Asking for
  `--remote` is a refusal that says what to do instead.

---

## 13. When something is wrong

| symptom | first thing |
| --- | --- |
| which of these is my problem? | `minirew doctor` - one line per check (package, interpreter, config, rig, audio stack, devices, calibration, minidsp, udev, store, remote, hook), each with the command that fixes it (§1); `--json` for a script, `--strict` to make a warning a failure |
| `audio list` shows no UMIK / no Flex HT | `libportaudio2` and `alsa-utils` installed? `lsmod \| grep snd_usb_audio`? Is PipeWire holding it (`sudo fuser -v /dev/snd/*`)? |
| the card is in `/proc/asound/cards` (and maybe `aplay -l`) but not in `minirew audio list` | PortAudio drops ALSA devices it cannot open, quietly. `sudo fuser -v /dev/snd/*` for whoever owns it (PipeWire reserving the card is the usual), `ls -l /dev/snd` plus `id` for the group, then `minirew audio probe` - its `playback-device` row names the kernel card it could not reach. `audio list` prints the same thing as a `note:` |
| `cannot open device` / device busy | a desktop session has the card: mask PipeWire/WirePlumber for that user, or don't run a desktop ([docs/deployment.md §6.2](deployment.md#62-pipewirepulse-vs-the-alsa-hardware-device-and-the-two-naming-layers)) |
| `not in group audio` / permission denied on `/dev/snd` | `sudo usermod -aG audio $USER`, then log out and back in; the udev rules are [docs/deployment.md §3.4](deployment.md#34-udev-names-and-autosuspend) |
| every measurement is 8.8 % off in frequency, or the delays look wild | the capture really is running at 44.1 kHz while the rig says 48k, which only happens on a `plug`/Pulse device that resamples instead of refusing: use the hardware device (`resampling-plugin` in `minirew audio probe`) |
| the `sample-rate` row fails - and fails again whichever rate you put in the rig | two cards with different *defaults* (UMIK at 48k, the box left at 44.1k by the console) is normal, and no rig value matches both. The rate that matters is the one both cards *open* at: `minirew audio probe` names the one that refuses (`will not open at 48000 Hz`) or says `unverified` when the PCM is busy, and [docs/deployment.md §6.1](deployment.md#61-sample-rate-what-a-cards-default-rate-does-and-does-not-mean) shows how to confirm it with `aplay` (a refusal can also mean busy, so check `fuser` first) |
| `off-level` everywhere | play level vs amp gain (§5, and **§5.1** for which knob to turn: if the whole trim column is one sign, the amp is doing the wrong amount of the work). `--level -26` for a quieter sweep, `--target` for a different reference level |
| every SPL number is a constant out, and the trims are all one sign | `mic_model` names the wrong microphone (a UMIK-1 described as `umik2` is 12 dB out with an `AGain = 18dB` calibration file, 6 dB out without one) or `input_device` names a mic that is not attached. `minirew audio probe` fails `mic-model` and says by how much (§4); §4's handheld-meter check is the only thing that catches it if the *file* is for a different microphone |
| `clipping` on the subs | turn the amp down, or `-6` on the play level; clip-retry tries once and then tells you |
| a plan `report --check` fails on `flex-ht XML` | the template is the wrong shape or the plan asked for more than the device allows: read `minirew xml validate`'s per-finding lines |
| 401 over `--remote` | `MINIREW_API_TOKEN` (never a token in the URL), and `minirew ping` first - it needs no token |
| a refusal you cannot read | exit codes are the contract: `0` worked, `1` ran-and-the-answer-was-no, `2` usage/config ([docs/cli.md](cli.md#conventions)) |

---

## 14. How this page was tested, and every deviation found while writing it

**What was actually run.** Every `minirew` command on this page was executed on a fresh Linux
container (the same image CI uses), against the simulated rig (`--backend fake`), with the
vendored UMIK-1 calibration file `tests/fixtures/mic/7103798_90deg.txt` (its header is
`Sens Factor =-0.421dB, AGain =18dB, SERNO: 7103798`, which is why `mic_model` matters, §4) and the vendored Flex HT
preset `tests/fixtures/minidsp/Flex HTx-settings-2.xml` as the template. The replay is a
script, so this page is not a list of commands somebody hoped would work:

```console
$ make quickstart-check
== environment: reusing .venv (uv sync skipped; --install forces it) ==

== 01 §1 the no-hardware rehearsal, before any rig file exists ==
$ minirew measure --root runs --run-id rehearsal --channel L --quiet
run rehearsal: done=3 in 0.2s via fake
…
== 05 §4 the calibration file: a bad path refuses, a good one is recorded in the manifest ==
$ minirew measure spl --rig … --run-id badcal --positions mlp --quiet   (exit 2 expected)
minirew: CalibrationError: calibration file not found: cal/does-not-exist.txt
manifest records the mic: serial 7103798, 615 points, Sens Factor -0.421 dB, AGain 18.0 dB
…
== 07b §5.1 gain staging: a rig 10 dB hot, where every tool is satisfied and the rig is not ==
$ minirew measure spl --rig … --run-id hot --positions mlp --level -8 --quiet --fail-on-qc   (exit 1 expected)
run hot: done=7 in 0.2s via fake
hot rig solved to -12.0 … -10.5 dB of trim, feasible, inside -40…+15 dB - §5.1 holds
…
== 16 §12 the same page from a laptop: a real control API on a real socket ==
$ minirew ping --remote http://127.0.0.1:41851
ok minirew 0.1.0 at http://127.0.0.1:41851 (api minirew-api/1, backend fake, auth required)
$ minirew --remote … verify --plan-id plan-20261226-032614-b9b --session run-20261226-032609-2c2
channel  verdict     pre  predicted  measured  delta
-------  ----------  ---  ---------  --------  -----
L        as-planned  1.9  1.6        1.9       +0.3

== 18 hardware-only steps: not replayed, no Flex HT attached ==
The checks below need a real UMIK-2, a real Flex HT and a real room, and this script cannot
pretend otherwise. docs/quickstart.md §14 keeps this list next to the commands:

  §2  the device strings, the measured round-trip delay, the noise floor, the udev/audio group
  …

quickstart: PASS - 18 documented steps replayed on the fake backend, 1 hardware-only step left
```

`scripts/ci/quickstart_check.sh` is that script (`--keep DIR` leaves the runs and the plan
behind, `--verbose` keeps every command's own output), and it is a step in the CI test job, so
the runbook breaks the build when it rots. `tests/test_quickstart_docs.py` additionally refuses
any command or flag in this page that the parser does not accept, and any relative link here
that does not resolve.

**What could not be tested here, and is therefore not claimed.** These steps need a real Flex
HTx, a real UMIK-2 and a real room, and no run of this page has had them yet:

| step | what a hardware run must check |
| --- | --- |
| §2 | the device strings, the measured round-trip delay, the noise floor, the `audio-permissions` check (skipped in a container), and the `mic-model` check: this box has a **UMIK-1** (mono) while every capture above was made with the simulated stereo mic |
| §4 | that C-weighted slow at 90° incidence with the 90° file reproduces the SPL you get with a handheld meter |
| §5 §5.1 | the real `off-level` arithmetic against an actual amp gain, and typing the trims into the box. `minirew device probe` on the rig reports `hw_id 32, dsp_version 115` - a Flex **HTx**, which upstream supports natively - so the `--force-kind` half of §5 was written for the other box and has not been exercised here at all. §5.1's staging pass is the one check that no simulated run can make: the fake rig is staged by construction, so "the amp is 10 dB hot and every tool says ok" is an argument on this page, not a measurement |
| §6 | real sweep length and clip retries (the fake room never clips) |
| §8 §9 | a template exported from the box you own, and `xml diff` against a re-export |
| §8.1 | a File → Export Settings from a box in its factory state (the replay stands in with the vendored preset that has no trims, no delays and no PEQ in it), and the bass-management routing the desktop console has to be left to set, because it is a mixer cell and mixer cells are preserved. What that export actually looks like is no longer a guess - [`data/upstream/factory-config.xml`](../data/upstream/README.md) is one, from this box at Console 1.2.5 - but it is a settings generation `minirew` cannot read yet, and whether that console will *import* a preset `minirew` writes (still the 690-element, `1.1.17`-era shape) is untested |
| §10 | the desktop console's Import Settings, and whether a preset survives a power cycle (ADR 0004's open question, and the reason writes are gated) |
| §11 | the one thing that matters: does the re-measured room match the prediction |
| §12 | the LAN path on a real network with TLS and a firewall |

So: **the runbook is complete and machine-verified on the simulated rig, and unverified on
hardware.** Whoever runs it with the real box should file every surprise here, in this
section, as the rows above become facts.

**Deviations found while writing it.** All of these were found by running the page and are
fixed or documented in the same change:

1. **`docs/cli.md` documented `minirew rig show|save|validate` and `minirew config show|save`,
   which do not exist.** Both commands take no subcommand: `minirew rig --rig FILE
   [--out PATH]` and `minirew config [--format toml|yaml|json] [--out PATH]`. Fixed there.
2. **`docs/acquisition.md` did not exist**, although `rigs/ht52.toml` and
   `src/minirew/signals.py` both cited it for the levels of record. Both now cite this page,
   under [What you need](#what-you-need), where those levels are stated.
3. **The config used to be a rig for the server and not for the CLI**, so `[mic] calibration_path`
   drove `minirew serve` while a local `measure` answered with the built-in reference microphone and
   no calibration at all - two tools, one box, different microphones. That asymmetry is now closed:
   a command with no `--rig`/`--profile` measures the rig the config describes, `minirew rig --out`
   seeds from it, and a named rig file still replaces the config's rig outright (§2). What still differs, and honestly
   so: the bridged rig has one seat (`mlp`), where the built-in reference has three, so a bare
   local run and a bare remote run agree only once you have a config or a profile - see item 4.
4. **`minirew measure` with neither `--rig` nor `--profile` uses the built-in rig, which has
   three seats locally and one seat as the API's `default` profile** - so a remote run can
   measure one seat where the same words locally measured three. §12 tells you to save a
   profile; the two defaults disagreeing is the real bug.
5. **`minirew verify --plan P --post-session R` without `--max-passes 1`** fits a second pass
   it has no measurement for, and the headline then reads "not verified: nothing was
   re-measured" *two lines after* saying it re-measured your session. The per-pass table is
   right; the headline describes pass 2. §11 keeps `--max-passes 1`, and the papercut is
   filed.
6. **`optimize` writes `plan.json`, but `xml write` and `device push` want the `write_plan`
   block** lifted out of it, with no command to do the lifting. §10 carries the
   `python3 -c` one-liner.
7. **`minirew sessions --root runs` lists `.history` as a run** (a row with an empty backend
   and zero jobs). Cosmetic; ignore that row.
8. **`minirew serve` prints `the data dir is not writable, falling back beside the run store`**
   when `~/.local/share/minirew` is not writable (a container, or a service user with no
   home). It carries on correctly; `--data-dir DIR` is the explicit answer.
9. **Ports disagree across the existing docs** - `[api] port` defaults to 8080 while
   `docs/api.md` and `docs/web-ui.md` show examples on 8033. This page passes `--port`
   explicitly rather than picking a winner.
10. **`jq` appears in [docs/cli.md](cli.md)'s example loop** and is not installed by default
    anywhere. Nothing here needs it: `--json` plus `python3 -c` is enough, and `--run-id`
    naming avoids the parsing altogether on the local path.
11. **`xml inspect` prints the template's output labels** (`Sat Left`, `Output 3`, …) while the
    plan addresses outputs by number, so a borrowed template's labels read as a wiring
    mistake. §9 says to read the numbers.
12. **`minirew xml diff` exits 1 when a value differs**, while [docs/cli.md](cli.md)'s
    exit-code table names `xml diff --strict` as the check. Both are true - plain `diff` is
    already a verdict - but a runbook that says "look at the diff" and leaves a `1` behind will
    look broken to the next person, so §9 says so where the command appears.
13. **No PNG screenshots.** The repo keeps no image binaries, and every screen this page would
    photograph is a text table: the transcripts above are real captures, which are greppable,
    diffable and - unlike a screenshot - checked by `tests/test_quickstart_docs.py`. The
    browser console is documented separately in [docs/web-ui.md](web-ui.md), with the one
    line that tells you where to look.
14. **Two transcripts here are fake-backend captures in prose as well as in numbers**: §2's
    probe table (which is `--self-test`, with the two checks a real box fills in described in
    the paragraph under it) and §12's `serve` banner (loopback, `backend: fake`). Every other
    transcript is a verbatim capture of the command printed above it, with row sets trimmed and
    the trim marked. That is stated rather than smoothed over because the alternative - a
    plausible-looking alsa transcript - is the kind of thing a runbook is not allowed to be.
15. **[ADR 0003](adr/0003-scope-and-settings-budget.md) linked to `parity.md` and
    `../docs/cli.md`**, i.e. to paths that do not exist from inside `docs/adr/`. Fixed, and
    `tests/test_quickstart_docs.py` now walks every relative link in `docs/` and the README so
    that class of dead end cannot come back.
16. **`xml write`'s head-room budget does not read the plan's `sub_outputs`.** It learns which
    output is a subwoofer from the *template's labels* instead
    (`minidsp/headroom.py`, `role_of`), so a factory-labelled template - `Output 1` …
    `Output 8`, which is what a box in its factory state exports - loses the sub bus and prints
    "none is identified as a subwoofer" even though `plan.json` says `sub_outputs = [6, 7]` in
    black and white. The preset is unaffected (the budget is a check, not a write), so §8.1
    documents the workaround (label the outputs) and files the code fix: keep the plan's
    `sub_outputs` when `WritePlan.from_mapping` expands the bass-management block, and pass it
    from `signal_path_budget`. Replayed as step 12b of `scripts/ci/quickstart_check.sh`.
17. **`optimize --template` does not hand the template to the bass-management routing check.**
    `plan_from_config`/`plan_from_rig` take `template=` and will name every `BM_Mixer_*` /
    `Out_Mixer_*` cell the plan needs that the preset does not flag
    ("*1 of 3 routing cells are not flagged in the template (Out_Mixer_2_5_status)*"), but no
    CLI path passes one, so `plan.json`'s `checks.routing` runs blind and prints the note telling
    you to "pass `--template` to check a preset actually routes them" while `--template` was in
    fact passed. §8.1 quotes both the note and the library's answer, and the fix is to thread the
    already-loaded template through `plan_from_session` into the check.
18. **A rig that measures at anything other than 48 kHz fits at one rate and verifies at another.**
    Nothing in a UMIK calibration file depends on the rate - it is `Sens Factor`/`AGain`, a decibel
    scale - so measuring at 44.1 kHz is not a calibration error. But the peq fit designs its biquads
    at `PeqLimits.sample_rate_hz` (48 kHz, the box's own DSP rate, because that is what the XML means
    by a coefficient) while `verify`'s `sample_rate_hz` comes from `rig.samplerate`
    ([`src/minirew/verify.py`](../src/minirew/verify.py)), so a 44.1 kHz rig checks a 48 kHz design
    as if it were 44.1 kHz: an 8.8 % frequency skew between the plan and its own verification. The
    practical rule for this box is `samplerate = 48000` (§3), and `minirew audio probe` says all of
    this in its `sample-rate` hint when the rig is not at 48 kHz; the real fix is to thread the
    device rate, not the capture rate, through verification.
