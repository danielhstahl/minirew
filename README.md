# minirew

A small, Linux-native, remotely controllable replacement for the **REW + MSO** half
of a home-theatre room-correction workflow: a UMIK-2 measuring a 5.2 rig through a
miniDSP Flex HT.

The acquisition side is implemented here:

```
minirew measure --rig rigs/ht52.toml --backend fake
```

plays an exponential log sweep out of one Flex HT output at a time, captures the
UMIK-2, checks the capture for clipping, aligns the sweep, deconvolves it into an
impulse response, derives a transfer function with 1/12, 1/6 and 1/3-octave
smoothed versions, and reports the absolute SPL level - for every one of the seven
outputs and every microphone position, with the whole path exercised in CI through
the `FakeAudioBackend`.

## Install

One command, from a bare clone to a tree whose tests have just been run:

```bash
git clone <this repo> minirew && cd minirew
make bootstrap        # prereqs -> uv -> .venv -> git hook -> doctor -> make quick
```

`make bootstrap` is `scripts/setup/bootstrap.sh`, and it is the four manual steps this page
used to list, in the order that works: it prints the plan before running it, checks the
prerequisites and prints the exact `apt`/`dnf` line for anything only you can install (it never
runs `sudo`, and a missing `libportaudio2` is a warning because the test suite needs no sound
card), installs uv at a pinned version behind a pinned sha256 when uv is missing, builds `.venv`
with `uv sync --frozen`, installs the act-mcp post-commit hook, runs `minirew doctor`, and ends
with `make quick` plus one verdict line - READY or NOT READY, then what needs your password,
what needs the rig attached, and what to run next. `--dry-run` prints that plan and changes
nothing, `--offline` refuses every step that needs the network, `--yes` is the unattended form,
and a second run changes nothing. [docs/ci.md](docs/ci.md) §4.1 says which parts of CI that
covers.

The environment itself is managed by **uv**; `pyproject.toml` is the single source of truth and
`uv.lock` is committed, so the same install by hand is still one command:

```bash
uv sync                                   # package + dev tools (pytest, ruff, mypy, ...)
uv run minirew --help                     # the console script, straight from the lock
pip install -e '.[dev]'                   # the same tool set without uv
apt install libportaudio2                 # only for real audio I/O (ALSA)
```

Three rules make that one command mean the same thing on every box and on CI:

* **the interpreter is 3.12**, named by `.python-version` at the repo root - the version the
  non-matrix CI jobs install, so `uv sync` on a bare clone picks what CI picks instead of
  whatever `python3` happens to be on `PATH`. `scripts/ci/uv_env.sh` also sets
  `UV_PYTHON_DOWNLOADS=never`, so uv may use an interpreter already installed but will not
  fetch one behind your back; on a box with no 3.12 that is one named command -
  `uv python install 3.12` - rather than a silent upgrade of the thing the tests run on.
* **uv itself is pinned** by `[tool.uv] required-version = ">=0.5"`, so an ancient uv says so
  out loud instead of resolving `uv.lock` a different way and rewriting it.
* **`uv.lock` is gated**, because every install above is `uv sync --frozen`, which reads the
  lock and never the manifest: `uv lock --check` runs as the `Lock file is current` step of
  the lint job (`scripts/ci/lock_check.sh`, `make lock-check`) and is red when the lock no
  longer matches `pyproject.toml`. The fix is `uv lock`, committing both files together.

Python >= 3.11 (the floor the matrix's lowest row tests). Runtime deps: numpy, scipy,
sounddevice (ALSA/PortAudio), pydantic and
PyYAML (the config file), fastapi/uvicorn (the control API `minirew serve` hosts).
`sounddevice` is imported lazily, so nothing needs a sound card to import.

**A box where you cannot install those two things** - no root, no `apt`, a laptop you would
rather not change - does not have to: `deploy/container/Containerfile.dev` builds a
development image with the interpreter, uv, node, `act`, the `docker` client, `libportaudio2`
and the ALSA utils already in it, and `.devcontainer/devcontainer.json` opens that image as a VS
Code dev container whose `postCreateCommand` is `make bootstrap`:

```bash
docker build -f deploy/container/Containerfile.dev -t minirew:dev .
docker run --rm -it minirew:dev bash     # then: git clone, make bootstrap, make quick
make devcontainer-check                  # or skip the shell: build it and prove bootstrap/lint/quick pass in it
```

Same pins, checked against the CI files by `tests/test_dev_container.py`; the sound card and the
docker socket are opt-in mounts, so `make ci` there is as honest as it is on a hosted runner.
[docs/ci.md §3.1](docs/ci.md#31-the-dev-container-a-box-that-already-has-what-the-jobs-need).

## Quick start

```bash
# No hardware needed - runs the whole pipeline against the simulated rig
minirew doctor                         # is this box ready to measure? (one line per check, with the fix)
minirew measure --backend fake --run-id demo

# What the pipeline produced
minirew summary --run-id demo
minirew trims --run-id demo            # SPL-matching gain trims from the run
minirew delays --run-id demo           # REW time alignment -> per-output delays

# Real hardware
minirew devices
minirew smoke                          # UMIK-2 + Flex HT loopback self-test
minirew measure --rig rigs/ht52.toml --backend alsa --channels L,R,C --resume demo
```

That is the shape of the pipeline. The **runbook for a room** - probe the rig, load the UMIK
calibration, SPL-level the seven outputs, sweep each of them, plan, load the preset into the
Flex HT, and verify it by re-measuring, with the REW-sized physical notes (mic at ear height
pointed at the ceiling, -20 dBFS at 75 dB SPL, one output at a time, subs after the satellites)
is [`docs/quickstart.md`](docs/quickstart.md); `make quickstart-check` replays it on the
simulated rig.

## Configuration

`minirew` reads one config file - TOML, YAML or JSON - for everything that is not a
single-run switch:

```bash
minirew config                         # print the resolved config (TOML)
minirew --json config                  # ... as JSON
minirew -c configs/minirew.example.toml measure --backend fake
MINIREW_CONFIG=~/rigs/studio.toml minirew config   # or point at it once
```

Resolution order is `-c/--config`, then `$MINIREW_CONFIG`, then `minirew.toml` /
`minirew.yaml` / `minirew.json` in the working directory, then the built-in defaults -
which are the reference 5.2 rig on the fake backend.  [`configs/minirew.example.toml`](configs/minirew.example.toml)
is that file with every key and its meaning spelled out, and `tests/test_config.py`
fails if it drifts from the code.  Sections:

| section | what it holds |
| --- | --- |
| `[audio]` | backend, input/output device names, sample rate, block size, loopback reference |
| `[mic]` | UMIK calibration file path, capsule, SPL weighting and time weight |
| `[layout]` | the speakers - the shipped default is **5 satellites + 2 subs**, and the layout name is checked against the entries |
| `[target]` | target curve source (`flat`, `harman`, inline `points`, or a `file`) plus shelf/tilt shaping - see [Target curves](#target-curves) |
| `[optimizer]` | biquad limits: frequency, gain, Q, filters per output, target tolerance, the cut-only policy and the 18 dB head-room budget |
| `[bass_management]` | crossover corners per class and per channel (100 Hz satellites / 80 Hz centre), LR/BW and order, the -10 dB bass-management gain and the LFE +10 dB policy - see [Bass management](#bass-management) |
| `[headroom]` | the signal-path level budget (`mini-lu3.10`): warn or refuse, the margin in dB, which summing model decides, and the program level the same budget is also scored at |
| `[logging]` | log level, `text` or `json` format, optional log file |
| `[api]` | `minirew serve`: bind, port, bearer token, run root, SSE event buffer - see [docs/api.md](docs/api.md) |

A bad key or value is one line on stderr naming the config path that broke
(`audio.backend: audio.backend must be one of (...)`), never a traceback.

### Scope, non-goals and the settings budget

v1 does one job: measure a 5.2 miniDSP Flex HT rig with a UMIK, level-match it, time-align it,
merge positions, design LR4 bass management and biquad correction against a target curve inside
the device's own limits (with the sub pair consolidated the way MSO does it), write the preset and
verify it by re-measuring. What that sentence does not cover is **out of scope by decision**, with
a reason and a reopening trigger for each item - live RTA, waterfall/spectrogram/CSD plots,
distortion measurement, a filter-editing GUI, FIR, sample rates other than 48 kHz, mixer/phase
authoring on the box, non-miniDSP targets. And the surface is budgeted: **a new user-facing
setting has to replace or default an existing one, not join them**, at the lowest surface that can
carry it (better default → rig key → config key → flag → API field → UI control).

[`docs/adr/0003-scope-and-settings-budget.md`](docs/adr/0003-scope-and-settings-budget.md) is the
full decision: the one-sentence scope, the non-goals table, the settings rule with its current
budget (**85 config keys, 9 serve settings, 29 rig keys, 25 commands,
269 flags, 12 environment variables, 47 web-console controls**), **the defaults table** with
where each number comes from in the recorded
reference rig, the five places our default deliberately differs from that rig, and the power-user
escape hatch (profile JSON, plan TOML, config file, API - no new knobs). The numbers and the
defaults are re-derived from the code and from `tests/fixtures/expected.json` by
`tests/test_settings_budget.py`, so neither the budget nor the table can rot silently.

### Target curves

The curve the optimiser aims at is a library of its own -
[`src/minirew/target.py`](src/minirew/target.py), documented in
[`docs/target-curves.md`](docs/target-curves.md) - because "hit the target" means four
different things depending on who is asking:

```python
from minirew.target import TargetSet, load_target_curve

curve = load_target_curve("tests/fixtures/target/harman_target_curve.txt")   # +5.99 dB @ 20 Hz
curve = curve.extended_to(20.0, 20_000.0)          # the file stops at 400 Hz: hold it flat
curve = curve.smoothed("1/6")
targets = TargetSet(curve=curve)                   # crossover 100 Hz, the vendored rig's

sat = targets.assignment("L", "satellite")         # aims above the crossover: no bass lift
sub = targets.assignment("SubFront", "sub")        # aims below it: the bass lift is its job
sub.error_db(measured_db, freqs)                   # measured minus target, zero off-band
trim = sub.offset_by_reference_level(measured_spl_db, freqs)   # measured dB SPL - target dB SPL
sub.write_json("runs/.../target-SubFront.json")    # what the run was optimized against
```

* **Load** the REW/MSO format (`Freq(Hz) Magnitude(dB) [Phase(degrees)]`), refusing a file
  whose columns are not those and naming them in the error.  The phase column is dropped:
  the optimiser is magnitude-only.
* **Shape** it parametrically - bass shelf level/corner/skirt, presence bump, wideband tilt -
  with the shipped default being the user's own note: a Harman house curve with **+6 dB of
  bass lift**, fitted so `harman_target()` tracks the vendored MSO file within 0.05 dB.
* **Split per channel class**: a satellite is aimed above the crossover (its bass is the
  sub's), a sub below it, and an LFE-carrying channel records the +10 dB LFE level
  separately instead of handing it to the PEQ fitter as a slope.
* **Normalize** a measurement to the target before fitting: `measured dB SPL - target dB SPL`
  averaged over the band is the trim, and the residual is what the filters get.

Everything is serializable and fingerprinted, so a run directory records the exact target it
optimized against; `[target]` in the config file reaches the same objects through
`AppConfig().target.resolve()` and `AppConfig().target.target_set(layout)`.

### Bass management

Above the crossover the PEQ fitter works; below it, bass has to go somewhere. That is
[`src/minirew/bassmgmt.py`](src/minirew/bassmgmt.py), documented in
[`docs/bass-management.md`](docs/bass-management.md): it derives the crossover plan - an LR4
high-pass on every satellite at its configured corner (100 Hz for L/R/SL/SR, 80 Hz for the
centre, every channel overridable), the complementary low-pass that feeds the sub bus, the
-10 dB `BM_DGain` on every managed output, the routing that sends one input to both sub
outputs, and the LFE's +10 dB against that -10 dB - and then proves it before handing it over.

```python
from minirew import plan_from_config

plan = plan_from_config(AppConfig())      # or plan_bass_management(rig / layout / channel dicts)
print(plan.summary())                     # corners, bus, sums, verdict
plan.to_mapping()                         # the plan `minirew xml write` reads
plan.to_document()                        # + routing, LFE accounting, every check
plan.apply_to("template.xml", "out.xml")  # straight to a preset
```

The sums are the device's own crossover model, not a textbook curve: an LR4 pair sums to
unity within `1e-11` dB with both legs at -6.02 dB on the corner it was asked for, inverting
one leg turns that flat sum into a -260 dB hole (the classic wiring mistake, and a check),
and half a wavelength at the corner - 1.72 m at 100 Hz - is how much sub-versus-satellite
path error the flat sum survives before the delays have to fix it.  Mixer cells are declared
and checked against the template, never invented: every `BM_Mixer_*`/`Out_Mixer_*` value word
is `00000000` in every preset anyone has read, so the writer preserves them.

### Command surface and exit codes

The reference for every command, its flags, its `--json` shape and its exit codes is
[docs/cli.md](docs/cli.md); this section is the map of what exists.

| command | status |
| --- | --- |
| `devices`, `measure`, `summary`, `trims`, `delays`, `merge`, `identify`, `smoke`, `rig`, `config`, `version` | implemented |
| `doctor` | implemented: twelve checks - `package`, `interpreter`, `config`, `rig`, `audio`, `devices`, `calibration`, `minidsp`, `udev`, `store`, `remote`, `hook` (the names `--list-checks` prints) - each with a status and the command that fixes it, exit `1` on any failure (`--strict` counts warnings too). Checks that have no hardware to ask report `skip` instead of crashing, so it is CI-safe and the first thing to run on an unknown box; the `interpreter` row is the one that reads `.python-version`, so a box on an interpreter CI never runs is told rather than called ready (§ [docs/cli.md § doctor](docs/cli.md#doctor-is-this-box-ready-to-measure); `make doctor`) |
| `xml write` | implemented: a template preset + a TOML plan in, a complete Flex HT preset out (§ [docs/minidsp-xml.md §14](docs/minidsp-xml.md)) |
| `xml inspect`, `xml diff`, `xml validate` | implemented: read a preset as a table, diff two of them, check one against the format and the device limits (§ [docs/minidsp-xml.md §15](docs/minidsp-xml.md)) |
| `device probe`, `device push` | implemented for the parts that are safe without hardware: classify what the minidsp-rs daemon has attached, and render a plan as the daemon payloads it would receive. **Nothing is written to the box** - `--apply` refuses until ADR 0004's hardware checklist is run (§ [docs/cli.md § talking to the box](docs/cli.md#talking-to-the-box)) |
| `optimize` | implemented: a measurement session in, `plan.json` + `report.md`/`report.html` + REW PEQ text + (with `--template`) the Flex HT preset out, headless; `--from-rew DIR` plans a folder of **REW-exported measurements** instead (PEQ only - an export has no SPL reading and no impulse response); `make optimize-check` runs it end to end (§ [docs/optimizer-report.md](docs/optimizer-report.md), [docs/cli.md § importing a REW measurement](docs/cli.md#importing-a-rew-measurement)) |
| `report` | implemented: re-render a stored plan's report (`--plan`), or validate a directory of artefacts with `--check DIR` and a non-zero exit (§ [docs/optimizer-report.md](docs/optimizer-report.md) §6) |
| `serve` | implemented: the REST + SSE control API over the run store - start a session, watch it, download it, plan it (§ [docs/api.md](docs/api.md)) |
| `measure`, `summary`, `quality-checks`, `sessions`, `devices`, `audio list|probe`, `profiles list|save|show|delete`, `fetch`, `optimize`, `report`, `verify`, `ping`, `version` | implemented **twice over**: against the rig plugged into this machine, and against a machine that has the rig with `--remote URL --token` - same flags, same `--json`, same exit codes (§ [docs/cli.md](docs/cli.md)) |

Which test proves which half of the Flex HT codec - read three presets, model them, write one back that
the desktop app and minidsp-rs will both take - is mapped clause by clause in
[docs/minidsp-xml.md §17](docs/minidsp-xml.md), and
[`tests/test_minidsp_xml_acceptance.py`](tests/test_minidsp_xml_acceptance.py) fails if that map ever
cites a test that no longer exists.

```console
$ minirew xml write --template "tests/fixtures/minidsp/Flex HTx-settings-2.xml" \
      --plan tests/golden/minidsp/plan.toml --dry-run
690 elements, 24 written from tests/golden/minidsp/plan.toml onto tests/fixtures/minidsp/Flex HTx-settings-2.xml
  PEQ_1_1: PK 158 Hz Q 0.7 -8.5 dB applied
  PEQ_1_2: PK 690 Hz Q 0.7 +0.1 dB applied
  BM_BPF_1_1: LRLPF_4 100 Hz crossover applied
  ...
  PEQ_8_3: bypassed (bypass=1), coefficients kept
  stamped lastsaved 2024-06-15T09:00:00+00:00
  5 warning(s):
  - PEQ_7_1: held imported coefficients (type=adv, doc §6.3); the plan replaces them with designed ones
95095 bytes rendered, no file written
```

Nothing is written until the plan has no problems, the clamps are all accepted and the rendered
bytes read back through the strict reader; a refusal exits **2** and names the config key that owns
the bound:

```console
$ minirew xml write --template … --plan loud.toml --out /tmp/loud.xml
minirew: HeadroomExceededError: loud.toml: refused, the summed PEQ boost breaks the headroom budget
  - output 7: PEQ boosts sum to 28.0 dB, over the 18.0 dB headroom budget (config: optimizer.max_total_gain_db). Cut 10.0 dB of boost, or raise the budget if the amp really has the headroom.
```

The other three `xml` subcommands are the ones you use to look at a preset instead of writing one.
`inspect` is the desktop app without the desktop app - gains, delays, the PEQ slots that are really
in the signal path and the crossovers, and `--json` for scripts:

```console
$ minirew xml inspect "tests/fixtures/minidsp/Flex HTx-settings-2.xml"
miniDSP Flex HT settings 1.1.17 defn 2.0 dspversion 113
source    tests/fixtures/minidsp/Flex HTx-settings-2.xml
saved     2024-06-14T14:30:24.701000+00:00 (epoch ms 1718375424701), device timestamp 3522065641
geometry  690 elements / 1656 words, 48000 Hz implied by Delay_*

out  label      gain/dB  delay/ms  BM/dB   PEQ  crossover (applied)
  1  Sat Left       0.4     12.00  -10.0  0/10  LRLPF_4@100 / LRHPF_4@100
  2  Sat Right      1.2     12.29  -10.0  0/10  LRLPF_4@100 / LRHPF_4@100
  …
  7  SubFront       0.7      1.33  -10.0  3/10  LRLPF_4@100 / LRHPF_4@100

PEQ slots in the signal path (applied and not a pass-through)
out  slot  type  freq/Hz       Q  gain/dB  sect  note
  7     1  adv    122.75   14.31    -6.00     1  imported (coefficients authoritative)
```

The `freq`/`Q`/`gain` of those six `adv` slots are read **out of the coefficients**
([docs/minidsp-xml.md §6.3](docs/minidsp-xml.md)): their `<freq>`/`<q>`/`<boost>` are the factory
ladder whatever imported them left behind, so printing the metadata would print a lie.

`diff` compares presets by value, not by bytes, which is the only reading that works on this
format: the desktop app writes `-0.0` and `+0.0` interchangeably into the unused words of a
fourth-order slot (§3), so a byte diff sees three changes in a file where one gain moved.

```console
$ minirew xml diff "tests/fixtures/minidsp/Flex HTx-settings-2.xml" \
      "tests/fixtures/minidsp/Flex HTx-settings-2-extradbbumpright.xml"
out  element     addr  field    old                          new
 3   BM_BPF_3_1  352   padding  -0, -0, -0, -0 @w13,14,18,19  0, 0, 0, 0 @w13,14,18,19
 …
 2   DGain_2_0   930   gain_db  1.2                          2.2

verdict:  1 value change; 3 text-only differences - same values, different bytes (…);
          2 differences ignored (timestamp).
```

`<timestamp>`/`<lastsaved>` and the meter words are ignored by default (they move when nothing
changed, and a saved preset's meters are always 0); `--ignore` adds to that list or replaces it
with `none`, and takes a class (`meters`, `status`, `mixer`, `encoding`), an element glob
(`BM_BPF_*`) or a word-address range (`784-823`).  Like `diff(1)`, it exits **1** when a value
moved and **0** when they match - text-only differences do not count unless you ask for
`--strict`.

`validate` is the one to run over a folder of old presets: schema plus device limits, one finding
per problem with the element name, its `addr` and its line, and a non-zero exit:

```console
$ minirew xml validate ~/presets/hand-measured.xml
/home/me/presets/hand-measured.xml: FAIL - 2 errors, 1 warning

  error [dec/hex] DGain_2_0 (addr 930, line 1942): <dec>1.3 quantises to <hex>3fa66666, the file says <hex>3f99999a
  error [gain] DGain_1_0 (addr 826, line 1886): trims to 55 dB, outside -40..15 dB
  warning [meters] Meter_1_0 (addr 834, line 1918): 1 element with a non-zero cell, …

check            items  flagged
structure        2            0
dec/hex          690          2
gain             16           1
…
$ echo $?
1
```

Errors are things the device will not accept or a human was lied to about (`dec` not a rendering of
`hex`, a trim outside the range, a delay outside the word, a non-finite coefficient, an applied PEQ
outside the band, a slot with the wrong geometry); warnings are things the fixtures cannot settle
(an unknown `dspversion`, a status word outside the observed `1/2/3`, a non-zero meter or mixer
cell, PEQ boost over the headroom budget) and only fail with `--strict`.  A file that is not a
preset at all - truncated XML, a `<bypass>` of `7`, a name outside the word map - is one finding
with a line in it, not a traceback.  Pass the global `-c config.toml` to also check the preset
against your own `[optimizer]` ranges, the same bounds `xml write` refuses a plan with.

```console
$ minirew -c configs/minirew.example.toml xml validate preset.xml --json | jq '.findings[0]'
```

```console
$ minirew optimize --session runs/demo --template "Flex HTx-settings-2.xml" --out plan-demo
 out  channel   class      trim dB  delay ms  samples    crossover              PEQ  RMS bef  RMS aft
  1   L         satellite     +2.0    12.000      576    LRHPF_4/LRLPF_4 100 Hz   3    4.32    3.90
  6   SubFront  subwoofer     +2.0    14.583      700    LRHPF_4/LRLPF_4 100 Hz   1    1.55    1.27
  7   SubBack   subwoofer     +2.0    17.290      830    LRHPF_4/LRLPF_4 100 Hz   1    1.55    1.27

plan-demo: plan.json, report.md, report.html, flex-ht XML
3 REW file(s), 3 plot(s)
```

```console
$ minirew report --check plan-demo            # what CI runs: exit 1 with a named failure
plan-demo: PASS
result  check        detail
PASS    plan.json    schema minirew-optimizer-plan/1, 3 channels, 28 input hashes
...
```

The control API, for a web front end that drives one rig (one measurement at a time, bearer
token, SSE progress):

```console
$ minirew serve --root runs --port 8033 --token "$TOKEN"
minirew 0.1.0 control API on http://127.0.0.1:8033 (docs at /docs)
  auth: bearer token required
  run store: runs  backend: fake
```

```console
$ curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
       -d '{"channels":["L","R"],"positions":["mlp"]}' localhost:8033/api/sessions
{"session_id": "run-20260310-091500-a1b2c3", "status": "queued", "jobs_total": 2, ...}

$ curl -sN -H "Authorization: Bearer $TOKEN" localhost:8033/api/sessions/run-20260310-091500-a1b2c3/events
id: 1
event: session_started
data: {"session_id": "run-20260310-091500-a1b2c3", "jobs": ["L@mlp", "R@mlp"], "kinds": ["ir"]}

id: 2
event: job_started
data: {"job": "L@mlp", "channel": "L", "position": "mlp", "index": 1, "jobs_total": 2}
...
id: 7
event: session_completed
data: {"status": "completed", "counts": {"done": 2}, "duration_s": 2.31, "ok": true}
```

A session id is a run id: the same directory `minirew summary --run-id` reads, so a run
started in the browser is archived by the CLI unchanged. `minirew serve --print-config` prints
the resolved settings and exits without binding, for deployment smoke tests. The contract -
auth, the error envelope, every endpoint and event type - is [docs/api.md](docs/api.md).

The same API is also the CLI's remote mode, which is how you calibrate a machine that has the
sound card while you sit somewhere else. Point the client at a server and the commands you
already know run over there - measure, watch, gate on QC, plan:

```console
$ export MINIREW_REMOTE=http://measurement-box:8033 MINIREW_API_TOKEN="$TOKEN"
$ minirew measure spl --profile ht --channel L          # the API's "level" kind
session run-20261225-175650-13f: completed

channel  position  verdict   spl  target   err   peak   snr  noise  note
-------  --------  -------  ----  ------  ----  -----  ----  -----  ----
L        mlp       ok       72.6    75.0  -2.4  -22.8  56.6  -92.5

quality: ok (ok=1)
```

Anything that analyses rather than measures - `trims`, `delays`, `merge`, `identify`, `xml` -
stays local on purpose, and `minirew fetch --session ID` copies a finished session into a
local run directory for exactly that: `fetch` once, then analyse with no server in sight.
The two halves, the JSON contracts, the exit codes and the refusal messages are
[docs/cli.md](docs/cli.md); `make headless-check` runs the whole loop against a real server
with no sound card.

Exit codes: `0` ok, `1` a measurement or check failed (including the QC gate:
`quality-checks` exits `1` while a verdict is not `ok`, and `0` once `--allow` says that
verdict is fine), `2` bad config / bad input (the message is on stderr), `4` subcommand not
implemented yet.  Logs go to stderr - never to stdout - so `--json` output always parses;
`--log-level INFO` (or `-v`) turns them on, `--log-format json` makes them machine-readable.

`delays` is the REW time-alignment panel over a run's impulse responses: where each IR
starts (REW's threshold rule, a max-energy variant, the timing-reference arrival the
acquisition stage measured, or the raw peak), the direct-path distance that implies, and the
positive per-output delay a Flex HT can actually store - one mic position per plan:

```console
$ minirew delays --root /tmp/runs --run-id demo --reference L
position mlp

7 channels aligned to 'L' with auto, offset 12.000 ms (headroom), spread 3.530 ms

channel   arrival/ms   rel/ms  delay/ms  how        path/m   peak  rms    +/-ms  clamp  note
--------  ----------  -------  --------  ---------  ------  -----  -----  -----  -----  ----
C         +18.4905    -0.8773   11.1227  reference    0.00  -12.5  -53.2  0.001
L         +19.3678    +0.0000   12.0000  reference    0.30  -11.7  -52.5  0.001
R         +19.3678    +0.0000   12.0000  reference    0.30  -11.7  -52.5  0.001
SL        +19.7656    +0.3978   12.3978  reference    0.44  -12.4  -53.1  0.001
SR        +19.7658    +0.3980   12.3980  reference    0.44  -12.3  -53.1  0.001
SubBack   +21.6667    +2.2989   14.2989  reference    1.09  -50.2  -69.6  3.571
SubFront  +22.0208    +2.6531   14.6531  reference    1.21  -49.9  -69.3  3.571
```

Note the `+/-ms` column: a 10-150 Hz subwoofer IR cannot be first-arrival-timed to better
than ~3.6 ms, so the plan says so instead of printing a confident number. The delays are the
same ones `minirew xml write` writes into the device's unsigned, whole-sample delay word, and
the recorded rig's delays are reproduced to 0.1 ms by the tests
([docs/delay-alignment.md](docs/delay-alignment.md)).

### Getting the preset into the box

The deliverable is the file, and that is a decision rather than a gap:
[ADR 0004](docs/adr/0004-minidsp-transport.md) is the control-path decision - the preset stays the
contract, the minidsp-rs daemon (not raw USB HID) is the transport if there is one, and a live write
is the only act in the pipeline that can be heard, so it is gated.

What landed with the decision is the half that needs no hardware:

```console
$ minirew device probe                     # what is attached, and what it can be driven as
$ minirew device push --template A.xml --plan plan.toml --dry-run
```

`probe` matters because the two Flex boxes miniDSP sells are not the same amount of use to this
repo. The rig every fixture here came from is a **Flex HTx** - `minirew device probe` reads it as
`hw_id 32`, `dsp_version 115` - and that pair *is* in minidsp-rs' device matrix, so nothing needs
forcing and the source table, the meters and the whole word space are the real ones. A **Flex HT**
(`hw_id 31`, `dsp_version 113`) is not: it probes as `Generic`, which can change master gain, mute
and the active preset and nothing else. Driving its PEQs and delays means `--force-kind flexhtx`,
and `probe` is the command that tells you which box you are holding - plus, on the HT, the three
things that then still do not work. That forcing is only defensible because upstream's Flex HTx map
and this repo's reverse-engineered map proved to be the same map for all 690 elements of a real
preset - a comparison kept honest by `tests/test_minidsp_transport_evidence.py` against the vendored
upstream file in `data/upstream/`.
`push --dry-run` then prints the exact `POST /devices/{i}/config` bodies (the same five coefficients
the preset's `<hex>` words hold, every PEQ slot owned so no stale filter survives) and the
`minidsp output N peq all import …` commands that say the same thing without minirew. `--apply`
exists and refuses; the gate is `WRITES_ENABLED` in `src/minirew/device.py`, and the checklist for
lifting it is the last section of ADR 0004.

## Layout

| path | what it holds |
| --- | --- |
| `src/minirew/signals.py` | log sweep, tones, pink/band-limited noise, level + headroom control |
| `src/minirew/audio_io.py` | ALSA/PortAudio backend, UMIK-2 capsule handling, `FakeBackend` room simulator |
| `src/minirew/calibration.py` | UMIK calibration parsing, A/B/C/Z weightings, electrical -> acoustic calibration |
| `src/minirew/impulse.py` | clip check, sweep alignment, deconvolution, IR windowing |
| `src/minirew/delay.py` | time alignment: IR start (REW threshold / max-energy / timing-reference / peak), direct-path distance, relative → positive device delays with the 12 ms headroom, merged-sub pair rule, IR peak/RMS levels for the gain cross-check |
| `src/minirew/transfer.py` | transfer function, fractional-octave smoothing, minimum phase, REW text export |
| `src/minirew/spl.py` | SPL meter (Leq / fast / slow) and the channel gain-trim solver |
| `src/minirew/target.py` | the target-curve library: Harman/MSO curve loading, parametric shaping (bass lift, presence bump, tilt), per-channel-class bands with LFE roles, offset-by-reference-level normalization, serializable + fingerprinted targets |
| `src/minirew/bassmgmt.py` | bass management: the LR4 crossover plan (corners per class and per channel, the complementary low-pass to the sub bus, the -10 dB `BM_DGain`), the bass-bus routing to both sub outputs, the LFE +10 dB accounting, and the sum/polarity/summing checks that prove it |
| `src/minirew/session.py` | measurement session: scheduling, clip retries, resume, run store |
| `src/minirew/merge.py` | multi-position merging, averaging and coherence |
| `src/minirew/identify.py` | which output drives which speaker |
| `src/minirew/rig.py` | rig model: outputs, speakers, mic positions, targets (TOML/JSON) |
| `src/minirew/config.py` | the operator config file: pydantic models, TOML/YAML/JSON loading, target curve and optimiser limits |
| `src/minirew/minidsp/config_io.py` | the Flex HT settings XML: `parse` a preset into a `DeviceConfig`, keep every element verbatim, `serialize` it back byte-for-byte |
| `src/minirew/minidsp/biquads.py` | the biquad + float32 coefficient codec behind a `<filter>` slot: RBJ peaking, Linkwitz-Riley/Butterworth LPF+HPF of order 2 and 4, the dec/hex text both ways, and the inverses back to (freq, Q, gain) |
| `src/minirew/minidsp/config_write.py` | the writer: a plan (TOML: per-output trim, delay, PEQ list, crossover) applied to a template preset, with the clamps, the refusals and the loadable check behind `minirew xml write` |
| `src/minirew/minidsp/inspection.py` | the reader's three everyday faces: `inspect` (gains, delays, live PEQs, crossovers), `diff` (per-output delta by value, not bytes) and `validate` (schema + device limits with a name/addr/line per finding) |
| `src/minirew/device.py` | the live control path (ADR 0004): a client for the minidsp-rs daemon over HTTP or its unix socket, the Flex HT / Flex HTx identity verdict upstream does not have, the payload builder behind `minirew device probe\|push`, and the `WRITES_ENABLED` gate that keeps a live write off the table |
| `src/minirew/logging.py` | process logging: one handler, level from CLI/env, `text` or one-JSON-object-per-line |
| `src/minirew/cli.py` | the `minirew` console script, including the `serve` stub and `xml write|inspect|diff|validate` |
| `src/minirew/remote.py` | the CLI's side of `--remote`: one small HTTP client (bearer header, SSE follow, verified artefact downloads) so every remote command is the command it mirrors, and no client needs FastAPI |
| `src/minirew/kinds.py` | the one measurement-kind vocabulary (`level`/`sweep`/`ir`, and the CLI's `spl`), what a rig does when a session only wants levels, and what a run journal records it ran |
| `src/minirew/report.py`, `src/minirew/plots.py` | the optimiser's output: `plan.json`, the markdown/HTML report, the REW PEQ text codec, the figures and `report --check` (§ [docs/optimizer-report.md](docs/optimizer-report.md)) |
| `src/minirew/server/` | the one-port service `minirew serve` hosts: `app.py` (the routes, the error envelope, the same-origin console), `sessions.py`/`runner.py` (the session resource and its worker), `progress.py` (the SSE event journal), `quality.py` (the QC verdict every sweep gets and the thresholds it is judged on), `plans.py` (optimise, artefacts, verification), `history.py` (the store's list/annotate/diff/prune face), `plots.py` (decimated curves), `device.py` (the nine on-device calls, ADR 0004's gate), `profiles.py`, `settings.py`, `store.py`, `auth.py`, `errors.py`, `web.py` and `static/` (the console the same port serves) - § [docs/api.md](docs/api.md), [docs/web-ui.md](docs/web-ui.md) and [docs/remote-control.md](docs/remote-control.md) |
| `src/minirew/verify.py` | the closed loop after the plan: score it against the re-measurement (1/6-oct RMS, worst octave band, delivered level), the null audit, the accept/refine/stop decision and `verification.json`/`.md` (§ [docs/cli.md](docs/cli.md#verify-the-closed-loop)) |
| `configs/minirew.example.toml` | the documented config file (kept in sync by a test) |
| `rigs/ht52.toml` | the reference rig (measurement-side only: devices, geometry, sweeps) |
| `scripts/hw_smoke.py` | hardware smoke test for the UMIK-2 + Flex HT path (thin wrapper) |
| `src/minirew/hardware_smoke.py` | the smoke checks themselves, so they are unit-tested |
| `scripts/ci/`, `scripts/benchmark/` | CI entry points (lint, coverage + its floor guard, benchmarks + its gate, the release gate `release_check.sh` / `release_mode.sh` / `release_build.sh`) |
| `scripts/setup/bootstrap.sh` | `make bootstrap`: one command from a bare clone to a green test run - prerequisites, pinned + checksummed uv, `.venv`, the hook, `doctor`, `make quick` (`--dry-run`, `--offline`, `--yes`) |
| `deploy/container/Containerfile.dev`, `.devcontainer/devcontainer.json` | the **development** image (uv, node, act, docker CLI, `libportaudio2`, ALSA utils, git, curl) and the dev container that builds it and runs `make bootstrap` on open; `make devcontainer-check` (`scripts/ci/dev_container_check.sh`) builds it and proves `make bootstrap`, `make lint` and `make quick` pass inside (§ [docs/ci.md §3.1](docs/ci.md#31-the-dev-container-a-box-that-already-has-what-the-jobs-need)) |
| `scripts/deploy/install.sh` | the Linux service install, idempotently: user, directories, config, token file, udev rules, units (`--dry-run`, `--dest`, `--no-apply`) |
| `scripts/ci/run_all.sh` | runs both workflows after a commit through act-mcp (`act`/local fallbacks) |
| `scripts/dev/` | the post-commit hook source + its installer (`make hooks`), the fixture manifest tool and its fetcher, the Flex HT XML spike (`minidsp_spike.py`), its address-map generator (`minidsp_addrmap.py`) and the xml CLI snapshot recorder (`minidsp_snapshots.py`) |
| `tests/fixtures/` | vendored reference data from a real 5.2 Flex HT rig (presets, UMIK calibration, MSO exports) + `expected.json`, the known-good outcomes transcribed from it |
| `tests/golden/` | this repo's own expected output - a write plan and the preset it generates - byte-compared by the tests, and deliberately outside `tests/fixtures/` so the manifest keeps claiming only upstream data |
| `tests/validation/` | the optimiser validation corpus (`mini-lu3.7`): five seeded synthetic rooms, the measurement path, the quality floors (improvement, prediction honesty, runtime), the end-to-end preset check and the closed-loop acceptance runs (`mini-lu3.8`) - the same corpus the `optimiser_validation_corpus` benchmark case fits (§ [tests/validation/README.md](tests/validation/README.md)) |
| `docs/quickstart.md` | the runbook: a fresh Linux box with a UMIK-2 and a Flex HT to a verified preset - one numbered path, replayed by `make quickstart-check` |
| `docs/ci.md` | local CI: act-mcp usage, what act needs, running one workflow only, the dev container (§3.1), and (§5) the release procedure - version, changelog, tag, publish |
| `docs/CHANGELOG.md` | one section per release (`## [X.Y.Z] - date`, with Added/Fixed/Breaking), written by the release commit and published as the GitHub Release body |
| `docs/api.md` | the control API contract: settings and their precedence, bearer auth, the error envelope and its codes, the session lifecycle, the SSE event stream, profiles, devices and plans |
| `docs/remote-control.md` | the `mini-pep` acceptance map: the whole calibration over one port, clause by clause, with the file that proves each clause and the surface counts recomputed |
| `docs/deployment.md` | the box as a service: systemd unit, dedicated user in `audio`, `EnvironmentFile` + token policy, udev rules for the UMIK-2 and the Flex HT, LAN access (bearer header, TLS proxy, tunnel, firewall), the USB sample-rate/latency gotchas, the OCI image, and (§7.1) the dev container |
| `deploy/` | the shipped deployment artefacts: `systemd/minirew.service`, `systemd/minirew.env.example`, `systemd/minidspd.service`, `udev/99-minirew-audio.rules`, `udev/99-minirew-minidsp.rules`, `container/Containerfile` (§ [docs/deployment.md](docs/deployment.md)) |
| `docs/minidsp-xml.md` | the reverse-engineered Flex HT settings-XML contract: word address map, float32/delay encodings, `<bypass>` polarity, biquad conventions, and (§14) the writer that implements it |
| `docs/target-curves.md` | the target-curve contract: the file format and its refusals, the shaping formulas, the per-class/LFE bands, the reference-level normalization and the stored-target schema |
| `docs/delay-alignment.md` | the time-alignment contract: which IR-start rule each mode implements and how biased it is, why the reference speaker keeps 12 ms of headroom, the merged-subwoofer rule, and how the recorded rig's delays are reproduced to 0.1 ms |
| `docs/bass-management.md` | the bass-management contract: where each corner comes from, the LR4 complementary-sum maths, the bass bus and its mixer cells, the LFE against the BM gain, the bus level bounds, and what each check verdict costs |
| `docs/optimizer.md` | the optimizer index: which engine decides what, and the short form of the multi-sub objective, bounds, runtime and head-room rule (with the `#multi-sub` anchor) |
| `docs/optimizer-multisub.md` | the dual-sub consolidation contract (MSO-lite): what "behaves as one sub" is scored as, the three objective terms and their weights, the +/-20 ms / +/-12 dB bounds and what the search costs, the head-room rule the joint PEQ fits under, and the recorded rig's 11.78 ms / 4.21 dB reproduced from a fixture |
| `docs/optimizer.md § signal-path head-room` | what a plan does to the *level* on every output: the two summing models, the ladder of adjustments that buys margin back, and the worked example on the vendored rig (the `#headroom` anchor) |
| `docs/optimizer-report.md` | what a plan is: `plan.json` block by block, the four artefacts and the REW text, how a stamped plan is byte-reproducible, what the goldens pin and with what tolerance, and the `report --check` contract CI runs |
| `docs/optimizer-peq.md` | the PEQ-fitter contract: the response model (the device's own), the objective and its weights, the limits and the null rule, the search and its fallbacks, and the headroom accounting |
| `docs/parity.md` | the REW/MSO parity matrix - every capability graded `implemented` / `partial` / `deliberately not` / `open`, each row linked to its ticket - and the migration guide keyed to the reference repo's own folders, including re-creating its calibrated preset from scratch |
| `docs/adr/` | architecture decision records; 0001 records how the Flex HT XML was interpreted, 0002 how a plan becomes a preset (clamps, refusals, timestamps), 0003 the scope boundaries, the non-goals list and the settings budget (enforced by `tests/test_settings_budget.py`) |
| `data/minidsp_addr_map.json` | the generated Flex HT word map: 29 name families, address formulas, units, write policies and the evidence line for each |
| `data/upstream/` | vendored third-party reference data, with provenance: minidsp-rs' Flex HTx device map (the second witness on the address map, § [ADR 0004](docs/adr/0004-minidsp-transport.md)), their input-source table, and a Flex HTx settings export in its factory state ([quickstart §8.1](docs/quickstart.md#81-starting-from-a-factory-fresh-box)) |
| `benchmarks/baseline.json` | the committed benchmark baseline (ns/op per case) that the benchmark job gates on |
| `Makefile` | `lint` / `test` / `cov` / `bench` / `floor` / `ci` / `hooks`, one line each around `scripts/ci/` |

Each module's docstrings carry the measurement math and its REW-parity notes (see
`impulse.py` for arrival/deconvolution conventions and `calibration.py` for the
weighting and SPL scale); the ticket history in beads records the remaining
decisions.

## Development

`make help` lists the targets; each one is a thin wrapper around `scripts/ci/*.sh`, so
the CI job and your shell run the same code.

```bash
make bootstrap            # bare clone -> green tests: prereqs, uv, .venv, hook, doctor, quick
make lint                 # ruff check + ruff format --check + mypy src
make test                 # what the test job runs: pytest + coverage floor + smoke run
make cov                  # ditto, then the coverage block: floor, top uncovered, diff coverage
make quick                # pytest without coverage and without the slow-marked numerics
make floor                # print every declared coverage floor and whether the guard accepts it
make bench                # the >20% gate, then the trend block (warning band + history)
make bench-update         # re-record the baseline on this machine, then commit the diff
make bench-report         # the trend block on its own, from the last benchmarks/last.json
make audit                # uv.lock against the published advisories (exceptions: .ci/audit-ignore.toml)
make ci                   # every workflow, locally, via act-mcp (act -> local fallback)
make hooks                # post-commit hook that runs `make ci` after every commit
make fixtures             # verify the vendored reference fixtures against their manifest
make fixtures-refresh     # re-record that manifest after a deliberate fixture change
make fixtures-fetch       # re-pull the fixtures from the pinned upstream commit
make addrmap              # regenerate data/minidsp_addr_map.json from the Flex HT presets
make spike                # re-derive every numeric claim in docs/minidsp-xml.md
make snapshots            # re-record the three `xml inspect|diff|validate` tables
make quickstart-check     # replay docs/quickstart.md - the whole runbook - on the fake backend
make devcontainer-check   # build the dev container and run bootstrap/lint/quick inside it
make install / make sync  # pip -e '.[dev]' / uv sync
```

Equivalents without make:

```bash
scripts/setup/bootstrap.sh --dry-run   # the plan for this box: read-only checks, nothing written
scripts/setup/bootstrap.sh --yes       # what `make bootstrap` runs, for a rebuilt box
scripts/ci/test.sh              # uv sync if needed, ruff+mypy, pytest at >=85%, smoke run
scripts/ci/test.sh --no-lint    # ditto without the lint step (this is what the CI test job runs)
scripts/ci/test.sh --no-cov --quick   # the fastest local loop; no coverage.xml, no gate
scripts/ci/lint.sh              # ruff check + format check + mypy
scripts/ci/check_coverage_floor.py    # the coverage floor guard, one verdict line
scripts/ci/bench.sh --compare    # benchmarks against the committed benchmarks/baseline.json
scripts/ci/bench.sh --update     # re-record the baseline on this machine
scripts/ci/coverage_report.sh    # the coverage block: floor, top uncovered, diff coverage vs the base ref
scripts/ci/bench_report.sh       # the benchmark trend block: 10-20% warnings, benchmarks/history.json
scripts/ci/audit.sh              # the locked dependency set against the published advisories
scripts/ci/lock_check.sh         # does uv.lock still match pyproject.toml (the lint job's first step)
scripts/ci/run_all.sh            # every workflow, after a commit, through act-mcp (--list, --dryrun)
scripts/ci/dev_container_check.sh --fast  # build the dev image and check its pins (no engine: an announced skip)
scripts/dev/install-hooks.sh     # install the post-commit hook that runs the line above
scripts/dev/fixtures.py --check  # verify tests/fixtures/ against tests/fixtures/expected.json
scripts/dev/fetch_fixtures.sh    # re-pull tests/fixtures/ from the pinned upstream commit
scripts/dev/minidsp_spike.py     # recompute every numeric claim in docs/minidsp-xml.md
scripts/dev/minidsp_addrmap.py --check  # data/minidsp_addr_map.json is still what the fixtures say
scripts/dev/minidsp_snapshots.py  # re-record tests/golden/minidsp/*.txt (the xml CLI tables)
scripts/benchmark/run_benchmarks.py --list    # the case ids and what each one measures
```

### Reference fixtures (`tests/fixtures/`)

The assertions that need real data - a Flex HT settings file, an UMIK calibration, MSO's
exported biquads, a Harman target curve, REW's own measurement exports - use **vendored user
measurements**, not invented numbers: the presets, calibration and subwoofer measurements of
one real 5.2 rig, from `danielhstahl/minidsp_configurations` pinned to one commit.
`tests/fixtures/README.md`
carries the provenance, the attribution/licence note and the channel-by-channel table of
delays, level trims, MSO sub trims and crossover; `tests/fixtures/expected.json` is the
machine-readable manifest (sha256, size, derived shape and the expected outcomes) that
`tests/test_fixtures.py` re-derives on every run, so a fixture cannot drift and a
transcription typo cannot survive.  `make help` lists the three `fixtures` targets.

The six files under `tests/fixtures/rew/` are the exports MSO itself was fed - the two
subwoofers at three listening seats - so the optimizer is graded on a room somebody sits in:
`minirew optimize --from-rew tests/fixtures/rew` fits PEQ from them, the round trip of each
file through the importer and back is byte-exact, and the sub-pair solve lands near the
11.78 ms delay MSO recorded for the same pair
(§ [docs/cli.md § importing a REW measurement](docs/cli.md#importing-a-rew-measurement)).

Two tickets assert against that rig's numbers rather than inventing their own:
`tests/test_fixtures.py` checks the manifest against the Flex HT presets themselves, and
`tests/test_delay.py::TestRecordedTimeAlignment` rebuilds the rig as impulse responses from
the recorded time-alignment offsets and reproduces all seven device delays - L 12.0,
R 12.3, C 11.3525, SL 9.6032, SR 10.0665, SubFront 1.3387, SubBack 13.1187 ms - to 0.1 ms,
including the 12 ms headroom and MSO's 11.78 ms sub-to-sub delay
([docs/delay-alignment.md](docs/delay-alignment.md)).

### Running the workflows locally (act-mcp)

Because there is an MCP action runner configured (`.pi/mcp.json` -> `act-mcp`), the coverage,
benchmark and audit workflows are meant to run after **every** commit, not only on the hosted
runners: `make ci` runs every workflow locally (`scripts/ci/run_all.sh`, per-job pass/fail,
logs and `summary.json` under the gitignored `.ci/`), and `make hooks` installs a post-commit
hook that runs it for you - `make bootstrap` installs it too, so a fresh clone is hooked before
its first commit. Every run leaves a heartbeat in `.ci/last-run.json` (commit, runner, verdicts,
timestamps), and `make ci-status` (`scripts/ci/hook_status.sh`) answers "was this commit
actually checked, on which runner, with what result?" - non-zero when it was not. Runner
precedence is act-mcp (CLI, then the MCP endpoint) -> `act` ->
plain local steps, and each fallback is announced rather than silent. **[docs/ci.md](docs/ci.md)
cover the details** - what act needs (docker, an image, `--dryrun`, why the udev/USB-labelled
jobs are skipped), how to run one workflow only (`--workflow benchmark`), and the exit codes.

`scripts/ci/test.sh` is the whole test job in one file and always ends with exactly one
machine-readable line, `COVERAGE: <pct>%` (it also exports `coverage`, `coverage_floor`
and `smoke_ok` to `$GITHUB_OUTPUT`); a coverage total under the floor is a non-zero exit
like any other failure. The floor itself
is `COV_FAIL_UNDER="${COV_FAIL_UNDER:-85}"` in that script - nowhere else - and
`scripts/ci/check_coverage_floor.py` (run as a step by `test.sh`, and again by
`tests/test_ci_contract.py`) fails the build if it is lowered below 85 without a
`# coverage-floor-justify: <reason>` comment in the same file.

Tools are configured in `pyproject.toml` and nowhere else: ruff (lint **and**
`ruff format` - there is no black), mypy (`mypy src` must be clean; deliberately not
`--strict`, with `scipy`/`sounddevice` stub gaps ignored) and pytest/coverage
(markers, `asyncio` mode, coverage source).

**Releases** are the same trick applied to shipping ([docs/ci.md §5](docs/ci.md#5-releases-versioning-the-changelog-and-the-tag)).
`[project] version` in `pyproject.toml` is the only place a version is written down -
`minirew version` and `minirew.__version__` read it back through `importlib.metadata`, so
there is one line to bump and no second copy to forget. `docs/CHANGELOG.md` carries one
`## [X.Y.Z] - date` section per release with `Added`/`Fixed`/`Breaking`, and
`scripts/ci/release_check.sh` fails the build unless the commits since the last tag contain
both that bump and that entry (`ci.yml` runs its always-true subset on every commit, so a
broken changelog is caught before the release commit). Pushing `v1.2.0` then runs
`.github/workflows/release.yml`: the gate, `uv build` for the sdist and wheel, proof that both
artefacts carry the declared version, and a GitHub Release with them attached and this
version's changelog section as its body. `v1.2.0-rc1` is a pre-release, `v1.2.0-dryrun`
rehearses the whole pipeline and publishes nothing, and PyPI is reached only by a final tag in a
repository that set `PYPI_PUBLISH=true` and has a `pypi` environment. Locally: `make
release-check`, `make release-mode`, `make release-build`, `make release-notes`.

`.github/workflows/` runs those entry points on **every commit** (`push` to any
branch, plus `pull_request` and `workflow_dispatch`), and contains no logic of its own -
every step is one call into `scripts/ci`. `ci.yml` holds **lint and types** and
**tests and coverage** on 3.11-3.13 (`scripts/ci/test.sh --no-lint`, artifact
`coverage-py<version>/coverage.xml`, plus a Codecov upload when the `CODECOV_TOKEN` secret
is set); `benchmark.yml` holds the **benchmark** job (see below), so a timing regression is
its own red X, and `security.yml` holds the **dependency audit** (`make audit`, one call into
`scripts/ci/audit.sh`) on every commit plus a weekly schedule, because the advisory against a
pinned version is usually published after the commit that pinned it (§4.5). Every job installs with `uv sync --frozen` from the committed lock file, via
`actions/checkout` + `actions/setup-python` + `astral-sh/setup-uv` - each pinned to a full commit
SHA with its version in a comment, so no upstream retag can change what runs without a diff - and
no ad-hoc system Python (`docs/ci.md` §4.2). Every job also declares `timeout-minutes`, and the
install retries itself, so neither a hang nor one dropped download is a mystery red X (§4.3,
§4.4). No job needs audio hardware - `--backend fake` builds a room from the rig
file itself, and `tests/conftest.py` hands every test the same fake:

| fixture | what a test gets |
| --- | --- |
| `FakeAudioBackend` | the `minirew.audio_io.FakeBackend` class, to build a bespoke world |
| `fake_audio_backend` | a fresh seeded backend with an **electrical loopback**: capture channel 2 is a delay-known copy of output 1 (the card's round trip, nothing else), so timing assertions are exact |
| `loopback_rig`, `sim_backend`, `sim_backend_full` | the rigs those backends were built from |
| `reference_config` | the built-in `AppConfig` (5.2, fake backend, house target curve) |
| `temp_workspace` | an empty scratch directory |

### What the benchmark job measures

`scripts/benchmark/run_benchmarks.py` times the DSP hot paths on fixed-seed synthetic
workloads - a 48 kHz / 256k-sample capture built from a log sweep, five fixed reflections
and a seeded noise floor - so two runs differ by timing noise and nothing else. It is the
same code the CLI runs; nothing is mocked. The one input that is not synthesised is the
Flex HT settings file the two XML cases parse: a vendor structure no stand-in would
reproduce, read once from a hash-pinned preset and therefore a constant, with the write
plan's stamp pinned so nothing in the run depends on the clock.

| case id | one operation is |
| --- | --- |
| `sweep_generate_48k_256k` | render the 5 s log sweep (256,800 samples) |
| `fft_deconvolve_48k_256k` | the rfft-domain deconvolution of a 262,144-sample capture |
| `ir_measure_48k_256k` | clip check + alignment + deconvolution + window |
| `delay_align_7_channels` | one REW time-alignment pass over a 7-channel run: IR starts, distances, levels, merged-sub rule |
| `transfer_function_48k_256k` | IR -> magnitude/phase grid |
| `smooth_sixth_octave`, `smooth_third_octave` | one 1/6- and 1/3-octave smoothing pass |
| `spl_c_weighting_48k_256k`, `spl_reading_48k_256k` | the C-weighting FIR, one full SPL reading |
| `merge_4_positions` | align + complex-average four responses |
| `measure_channel_end_to_end` | play, capture, IR, transfer, SPL for one channel (fake backend) |
| `peq_optimiser_iteration` | reserved: `skipped` until the PEQ optimiser (mini-lu3.3) lands |
| `flex_xml_parse_write_per_config` | read a real 690-element Flex HT preset and write it back byte for byte (~12 ms) |
| `flex_xml_plan_write` | parse it again, apply the golden write plan - ten filters designed, 24 elements written - and re-serialise (~16 ms) |

Every case reports **ns/op** (the median of `--reps`, after one untimed warm-up) and
**MB/s** under a **stable case id**, which is what keeps a baseline recorded today
comparable next month on a different machine. A reserved case is recorded as `skipped`
with the ticket that fills it in, so the id and the slot in the baseline exist before the
code does.

`scripts/benchmark/compare.py` is the gate: it diffs a report against the committed
`benchmarks/baseline.json`, prints the per-case table (and appends it to
`$GITHUB_STEP_SUMMARY` under Actions), exits **1** on any case more than **20 %** slower
than the baseline and **2** when the harness and the baseline disagree about which cases
exist. It rewrites the baseline only when told to (`--update`, i.e. `make bench-update`),
so benchmarks get re-baselined explicitly and the diff shows a human did it.

`scripts/ci/bench_report.py` is the half that is not a gate (`make bench` runs both, the
benchmark job runs both): cases between **10 % and the 20 % gate** are printed as a WARNING on
a green job - slower is slower, even under a gate - and each run's per-case medians are appended
to the committed `benchmarks/history.json` (last 30 runs), so the block can say which case is
slower *again* rather than just slower. It never fails a job; compare.py above is the only thing
that decides.
`.github/workflows/benchmark.yml` runs both through `scripts/ci/bench.sh --compare` and
`scripts/ci/bench_report.sh` on every commit, posts both blocks on the pull request when the job
has a token that may, and uploads the reports as artifacts; `tests/test_benchmarks.py`
pins the case ids, the 20 % gate and the existence of the committed baseline.

### What `minirew smoke` checks

`minirew smoke --self-test` (step 5 of the coverage job, and `make smoke`) runs the same code as on real gear, against
the simulated rig. On hardware it answers "is my audio path sane?" in one command:
device enumeration and resolution (with a UMIK search fallback), the capsule that is
actually live, sample-rate gotchas (a UMIK stuck at 44.1 kHz while the rig asks for
48 kHz, PipeWire/ALSA plug-in resampling), `audio` group / `/dev/snd` permissions,
capsule noise floor, the measured playback-to-capture round trip minus the geometry's
flight time (printed as the `input_latency_correction_s` to paste into the rig file),
and per output: capture peak, clipping, noise floor, SNR verdict and the deconvolved
IR. Failures print the single most likely fix first and the process exits non-zero.

```bash
scripts/hw_smoke.py --self-test                      # CI path (fake backend)
scripts/hw_smoke.py --input UMIK-2 --output "Flex HT" --json > smoke.json
```

