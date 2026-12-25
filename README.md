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

The environment is managed by **uv**; `pyproject.toml` is the single source of truth and
`uv.lock` is committed, so a fresh clone is one command:

```bash
uv sync                                   # package + dev tools (pytest, ruff, mypy, ...)
uv run minirew --help                     # the console script, straight from the lock
pip install -e '.[dev]'                   # the same tool set without uv
apt install libportaudio2                 # only for real audio I/O (ALSA)
```

Python >= 3.11. Runtime deps: numpy, scipy, sounddevice (ALSA/PortAudio), pydantic and
PyYAML (the config file), fastapi/uvicorn/click (the control API `minirew serve` will
host). `sounddevice` is imported lazily, so nothing needs a sound card to import.

## Quick start

```bash
# No hardware needed - runs the whole pipeline against the simulated rig
minirew measure --backend fake --run-id demo

# What the pipeline produced
minirew summary --run-id demo
minirew trims --run-id demo            # SPL-matching gain trims from the run

# Real hardware
minirew devices
minirew smoke                          # UMIK-2 + Flex HT loopback self-test
minirew measure --rig rigs/ht52.toml --backend alsa --channels L,R,C --resume demo
```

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
| `[target]` | target curve source (`flat`, `harman`, inline `points`, or a `file`) plus shelf/tilt shaping |
| `[optimizer]` | biquad limits: frequency, gain, Q, filters per output, target tolerance |
| `[logging]` | log level, `text` or `json` format, optional log file |

A bad key or value is one line on stderr naming the config path that broke
(`audio.backend: audio.backend must be one of (...)`), never a traceback.

### Command surface and exit codes

| command | status |
| --- | --- |
| `devices`, `measure`, `summary`, `trims`, `merge`, `identify`, `smoke`, `rig`, `config`, `version` | implemented |
| `xml write` | implemented: a template preset + a TOML plan in, a complete Flex HT preset out (§ [docs/minidsp-xml.md §14](docs/minidsp-xml.md)) |
| `serve`, `optimize`, `report` | scaffolded stubs: they parse their final option set, print a `not_implemented` JSON error and exit **4** |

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

```console
$ minirew optimize --run-id demo
{
  "error": "not_implemented",
  "command": "minirew optimize",
  "message": "minirew optimize is scaffolded but not implemented yet: it will generate the Flex HT biquads for a run against the target curve",
  "exit_code": 4,
  "options": { "root": "runs", "run_id": "demo" }
}
```

Exit codes: `0` ok, `1` a measurement or check failed, `2` bad config / bad input (the
message is on stderr), `4` subcommand not implemented yet.  Logs go to stderr - never
to stdout - so `--json` output always parses; `--log-level INFO` (or `-v`) turns them
on, `--log-format json` makes them machine-readable.

## Layout

| path | what it holds |
| --- | --- |
| `src/minirew/signals.py` | log sweep, tones, pink/band-limited noise, level + headroom control |
| `src/minirew/audio_io.py` | ALSA/PortAudio backend, UMIK-2 capsule handling, `FakeBackend` room simulator |
| `src/minirew/calibration.py` | UMIK calibration parsing, A/B/C/Z weightings, electrical -> acoustic calibration |
| `src/minirew/impulse.py` | clip check, sweep alignment, deconvolution, IR windowing |
| `src/minirew/transfer.py` | transfer function, fractional-octave smoothing, minimum phase, REW text export |
| `src/minirew/spl.py` | SPL meter (Leq / fast / slow) and the channel gain-trim solver |
| `src/minirew/session.py` | measurement session: scheduling, clip retries, resume, run store |
| `src/minirew/merge.py` | multi-position merging, averaging and coherence |
| `src/minirew/identify.py` | which output drives which speaker |
| `src/minirew/rig.py` | rig model: outputs, speakers, mic positions, targets (TOML/JSON) |
| `src/minirew/config.py` | the operator config file: pydantic models, TOML/YAML/JSON loading, target curve and optimiser limits |
| `src/minirew/minidsp/config_io.py` | the Flex HT settings XML: `parse` a preset into a `DeviceConfig`, keep every element verbatim, `serialize` it back byte-for-byte |
| `src/minirew/minidsp/biquads.py` | the biquad + float32 coefficient codec behind a `<filter>` slot: RBJ peaking, Linkwitz-Riley/Butterworth LPF+HPF of order 2 and 4, the dec/hex text both ways, and the inverses back to (freq, Q, gain) |
| `src/minirew/minidsp/config_write.py` | the writer: a plan (TOML: per-output trim, delay, PEQ list, crossover) applied to a template preset, with the clamps, the refusals and the loadable check behind `minirew xml write` |
| `src/minirew/logging.py` | process logging: one handler, level from CLI/env, `text` or one-JSON-object-per-line |
| `src/minirew/cli.py` | the `minirew` console script, including the `serve`/`optimize`/`report` stubs and `xml write` |
| `configs/minirew.example.toml` | the documented config file (kept in sync by a test) |
| `rigs/ht52.toml` | the reference rig (measurement-side only: devices, geometry, sweeps) |
| `scripts/hw_smoke.py` | hardware smoke test for the UMIK-2 + Flex HT path (thin wrapper) |
| `src/minirew/hardware_smoke.py` | the smoke checks themselves, so they are unit-tested |
| `scripts/ci/`, `scripts/benchmark/` | CI entry points (lint, coverage + its floor guard, benchmarks + its gate) |
| `scripts/ci/run_all.sh` | runs both workflows after a commit through act-mcp (`act`/local fallbacks) |
| `scripts/dev/` | the post-commit hook source + its installer (`make hooks`), the fixture manifest tool and its fetcher, the Flex HT XML spike (`minidsp_spike.py`) and its address-map generator (`minidsp_addrmap.py`) |
| `tests/fixtures/` | vendored reference data from a real 5.2 Flex HT rig (presets, UMIK calibration, MSO exports) + `expected.json`, the known-good outcomes transcribed from it |
| `tests/golden/` | this repo's own expected output - a write plan and the preset it generates - byte-compared by the tests, and deliberately outside `tests/fixtures/` so the manifest keeps claiming only upstream data |
| `docs/ci.md` | local CI: act-mcp usage, what act needs, running one workflow only |
| `docs/minidsp-xml.md` | the reverse-engineered Flex HT settings-XML contract: word address map, float32/delay encodings, `<bypass>` polarity, biquad conventions, and (§14) the writer that implements it |
| `docs/adr/` | architecture decision records; 0001 records how the Flex HT XML was interpreted, 0002 how a plan becomes a preset (clamps, refusals, timestamps) |
| `data/minidsp_addr_map.json` | the generated Flex HT word map: 29 name families, address formulas, units, write policies and the evidence line for each |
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
make lint                 # ruff check + ruff format --check + mypy src
make test                 # what the test job runs: pytest + coverage floor + smoke run
make cov                  # same, with COV_FAIL_UNDER as the floor (default 85), writes coverage.xml
make quick                # pytest without coverage and without the slow-marked numerics
make floor                # print every declared coverage floor and whether the guard accepts it
make bench                # benchmarks, failing on a >20% regression vs benchmarks/baseline.json
make bench-update         # re-record the baseline on this machine, then commit the diff
make ci                   # both workflows, locally, via act-mcp (act -> local fallback)
make hooks                # post-commit hook that runs `make ci` after every commit
make fixtures             # verify the vendored reference fixtures against their manifest
make fixtures-refresh     # re-record that manifest after a deliberate fixture change
make fixtures-fetch       # re-pull the fixtures from the pinned upstream commit
make addrmap              # regenerate data/minidsp_addr_map.json from the Flex HT presets
make spike                # re-derive every numeric claim in docs/minidsp-xml.md
make install / make sync  # pip -e '.[dev]' / uv sync
```

Equivalents without make:

```bash
scripts/ci/test.sh              # uv sync if needed, ruff+mypy, pytest at >=85%, smoke run
scripts/ci/test.sh --no-lint    # ditto without the lint step (this is what the CI test job runs)
scripts/ci/test.sh --no-cov --quick   # the fastest local loop; no coverage.xml, no gate
scripts/ci/lint.sh              # ruff check + format check + mypy
scripts/ci/check_coverage_floor.py    # the coverage floor guard, one verdict line
scripts/ci/bench.sh --compare    # benchmarks against the committed benchmarks/baseline.json
scripts/ci/bench.sh --update     # re-record the baseline on this machine
scripts/ci/run_all.sh            # both workflows, after a commit, through act-mcp (--list, --dryrun)
scripts/dev/install-hooks.sh     # install the post-commit hook that runs the line above
scripts/dev/fixtures.py --check  # verify tests/fixtures/ against tests/fixtures/expected.json
scripts/dev/fetch_fixtures.sh    # re-pull tests/fixtures/ from the pinned upstream commit
scripts/dev/minidsp_spike.py     # recompute every numeric claim in docs/minidsp-xml.md
scripts/dev/minidsp_addrmap.py --check  # data/minidsp_addr_map.json is still what the fixtures say
scripts/benchmark/run_benchmarks.py --list    # the case ids and what each one measures
```

### Reference fixtures (`tests/fixtures/`)

The assertions that need real data - a Flex HT settings file, an UMIK calibration, MSO's
exported biquads, a Harman target curve - use **vendored user measurements**, not invented
numbers: the presets and calibration of one real 5.2 rig, from
`danielhstahl/minidsp_configurations` pinned to one commit.  `tests/fixtures/README.md`
carries the provenance, the attribution/licence note and the channel-by-channel table of
delays, level trims, MSO sub trims and crossover; `tests/fixtures/expected.json` is the
machine-readable manifest (sha256, size, derived shape and the expected outcomes) that
`tests/test_fixtures.py` re-derives on every run, so a fixture cannot drift and a
transcription typo cannot survive.  `make help` lists the three `fixtures` targets.

### Running the workflows locally (act-mcp)

Because there is an MCP action runner configured (`.pi/mcp.json` -> `act-mcp`), the coverage
and benchmark workflows are meant to run after **every** commit, not only on the hosted
runners: `make ci` runs both locally (`scripts/ci/run_all.sh`, per-job pass/fail, logs and
`summary.json` under the gitignored `.ci/`), and `make hooks` installs a post-commit hook
that runs it for you. Runner precedence is act-mcp (CLI, then the MCP endpoint) -> `act` ->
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

`.github/workflows/` runs those entry points on **every commit** (`push` to any
branch, plus `pull_request` and `workflow_dispatch`), and contains no logic of its own -
every step is one call into `scripts/ci`. `ci.yml` holds **lint and types** and
**tests and coverage** on 3.11-3.13 (`scripts/ci/test.sh --no-lint`, artifact
`coverage-py<version>/coverage.xml`, plus a Codecov upload when the `CODECOV_TOKEN` secret
is set); `benchmark.yml` holds the **benchmark** job (see below), so a timing regression is
its own red X. Every job installs with `uv sync --frozen` from the committed lock file, via
`actions/checkout@v4` + `actions/setup-python@v5` + `astral-sh/setup-uv@v5` - no ad-hoc
system Python. No job needs audio hardware - `--backend fake` builds a room from the rig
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
`.github/workflows/benchmark.yml` runs both through `scripts/ci/bench.sh --compare` on
every commit and uploads `benchmarks/last.json` as an artifact; `tests/test_benchmarks.py`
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

