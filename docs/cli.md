# The `minirew` command line

Every command works two ways: against the rig plugged into this machine, and against a
machine that has the rig - `--remote http://host:port`, the control API underneath
([docs/api.md](api.md)), no second implementation. `minirew <command> --help` is the
authoritative flag list; this page is the reference for what the commands mean, what they
print, and what their exit codes say.

```console
$ minirew --help                 # the command list
$ minirew measure --help         # one command's flags
$ minirew version                # 0.1.0
```

## Conventions

| flag | meaning |
| --- | --- |
| `--remote URL` | act as a client of the control API at `URL` instead of touching local audio (env `MINIREW_REMOTE`) |
| `--token TOKEN` | bearer token for `--remote` (env `MINIREW_API_TOKEN`, alias `MINIREW_SERVER_TOKEN`); never read from a URL |
| `--timeout SECONDS` | per-request timeout for `--remote` (default 120) |
| `--json` | one machine-readable document on stdout |
| `-q`, `--quiet` | no progress on stderr |
| `-v`, `--log-level`, `--log-format` | logging: level, and `text` or one JSON object per line |
| `-c`, `--config` | the operator config file (target curves, optimiser limits, QC thresholds) |
| `--root`, `--run-id` | where runs live and which one: `--root runs --run-id ID` is the same address as `--session ID` over `--remote` |

**Global flags may go before or after the subcommand**: `minirew --json devices` and
`minirew devices --json` are the same command, because a person typing it and a script
generating it disagree about where the flags belong.

**stdout is the data, stderr is everything else.** Progress, log lines and the server's
warnings never share stdout with a JSON document, so `minirew --json measure ... > run.json`
is always one parseable document while a person watching the terminal still sees the sweeps
going by.

Exit codes are the contract a shell loop branches on:

| code | meaning |
| --- | --- |
| `0` | it worked, and every QC verdict is `ok` (or you allowed the ones that are not) |
| `1` | it ran and the answer was no: a job failed, a QC verdict is not `ok`, a check (`report --check`, `audio probe`, `verify`, `xml diff --strict`) said so |
| `2` | usage or configuration: bad flag, unknown profile or session, unreachable server, wrong token, no remote spelling - one line on stderr, no traceback |
| `4` | a subcommand that is not implemented yet (there are none) |

## Command reference

| command | what it does | `--remote` |
| --- | --- | --- |
| `devices` | the audio devices the backend sees (index, name, inputs, outputs, rate, UMIK flag), under a `backend: <name>` line saying which world that listing came from | yes - the **server's** devices, same JSON |
| `ping` | is a control API there, and what is it | only there |
| `version` | this build's version; with `--remote`, the server's, plus the kind and verdict vocabularies it speaks | yes |
| `audio list` | the device table again, from the audio subcommand group | yes |
| `audio probe` | open the backend, play the loopback, report latency and per-channel level; exit code is its own verdict | yes |
| `measure [spl\|sweep\|ir]` | run a measurement session: `spl` is a level reading (a short probe sweep), `sweep` the full curve, `ir` the whole chain (the default) | yes - `POST /api/sessions` then the SSE stream |
| `sessions` | every run in the store; `--cancel --session ID` stops a live one | yes |
| `summary` | what a run contains: jobs, statuses, levels, QC | yes (`--session ID`) |
| `quality-checks` | the QC gate: exit `1` unless every verdict is `ok` (§ below) | yes |
| `profiles list/show/save/delete` | the rig profiles; `save` reads a local rig file and can POST it | yes |
| `fetch` | download a finished session's artefacts into a local run directory | only there |
| `trims` | solve the output gain trims from a run's SPL readings | no - analyse a fetched run |
| `delays` | REW time alignment: arrivals, direct-path distance, per-output delays. `--reference`/`--headroom-ms` here have twins on `optimize --delay-reference`/`--delay-headroom-ms`, so a delay table and a plan can be given one convention | no - analyse a fetched run |
| `merge` | merge or average a run's positions, with coherence; `--rew-out DIR` writes the merged curves back as REW measurement exports | no - analyse a fetched run |
| `identify` | which output drives which speaker | no |
| `smoke` | the hardware smoke test (UMIK + Flex HT) | no - it is the local hardware test |
| `rig` | show the rig definition (`--rig FILE`), or write one (`--out PATH`; with no `--rig` that is the built-in 5.2 rig, which is how you start a rig file). Loading a file *is* the validation: a bad key or a bad coordinate is one line on stderr. | no |
| `config` | the resolved configuration, TOML on stdout (`--format`, `--out` to write it) | no |
| `doctor` | is this box ready to measure: one line per check - package, interpreter, config, rig, audio, devices, calibration, minidsp, udev, store, remote, hook - each with the command that fixes it (§ [`doctor`](#doctor-is-this-box-ready-to-measure)) | no - it audits the box it was typed on; `--remote URL` adds a row *about* that API |
| `xml write/inspect/diff/validate` | the Flex HT preset codec (§ [docs/minidsp-xml.md](minidsp-xml.md)) | no - it is a file tool |
| `device probe/push` | the box itself, through the minidsp-rs daemon: what is attached and what a plan would send (nothing is written; § [below](#talking-to-the-box)) | no - it talks to USB, not to the control API |
| `optimize` | a session in, a plan out: `plan.json`, report, REW text, preset - or a folder of REW exports with `--from-rew DIR` (§ [importing a REW measurement](#importing-a-rew-measurement)). Its `--delay-reference`/`--delay-headroom-ms` are `delays`' `--reference`/`--headroom-ms`; both commands also read `[delays]` from the config, and the plan publishes which convention it used in its `timing` block | yes (`--remote-session ID`) |
| `report` | re-render a stored plan, `--check` a directory of artefacts | yes (`--list`, `--plan-id`) |
| `verify` | the closed loop: apply the plan, re-measure, score it, refine until the gains plateau (§ below) | yes (`--plan-id`, `--session`) - and locally without `--remote` |
| `history list/show/note/diff/prune/stats` | the store: every session, plan, preset, calibration, target curve and profile, with notes, a two-session diff and the retention policy (§ [docs/data-store.md](data-store.md)) | yes |
| `serve` | host the control API (§ [docs/api.md](api.md)) | it *is* the server |

The `no` rows are a rule, not a gap: a command that never touches a sound card has no reason
to be near the sound card. Asking for one is a refusal that says what to do instead:

```console
$ minirew --remote http://measurement-box:8033 --token "$TOKEN" delays --run-id run-20261225-175921-cab
minirew: ConfigError: `minirew delays` has no --remote equivalent: same as trims: `minirew fetch --session ID` then `minirew delays --run-id ID`
```

## `doctor`: is this box ready to measure {#doctor-is-this-box-ready-to-measure}

Before `doctor` existed the answer was [docs/quickstart.md](quickstart.md) plus a failure:
`sweep` dying on `PortAudio library not found`, a rig file naming a microphone that is not
plugged in, a calibration path pointing at a file on another machine, a Flex HT the daemon
cannot open because the udev rule never got installed. `doctor` is those failures turned into
one command, one line each, each with the fix next to it:

```console
$ minirew doctor
minirew 0.1.0 doctor - backend alsa, rig from the rig [audio]/[mic]/[layout] describe in /srv/minirew/minirew.toml

status  check        detail                                                                                                     fix
------  -----------  ---------------------------------------------------------------------------------------------------------  --------------------------------------------------------------------------------
ok      package      minirew 0.1.0 (editable) from /srv/minirew/src/minirew; python 3.12.8 at /srv/minirew/.venv/bin/python
ok      interpreter  python 3.12.8 at /srv/minirew/.venv/bin/python; .python-version pins 3.12
ok      config       --config /srv/minirew/minirew.toml: backend=alsa, samplerate=48000, 7 enabled outputs, input='UMIK-2', output='Flex HT'
ok      rig          the rig [audio]/[mic]/[layout] describe in /srv/minirew/minirew.toml: 7 enabled output(s) of 7, 3 position(s), mic_model=umik2
ok      audio        sounddevice 0.5.6, PortAudio up (1 host API(s)), libportaudio.so.2, 4 device(s) enumerated
fail    devices      input device 'UMIK-2' is not attached                                                                  [audio] input_device='UMIK-2' matches nothing; nearest here: 'UMIK-1 (hw:1,0)'
fail    calibration  /data/cal/7103798.txt ([mic] calibration_path) does not exist                                          point [mic] calibration_path at the UMIK's calibration file and re-run
fail    minidsp      a miniDSP is on the USB tree (2-1:2752:2bca) but the daemon at unix:/tmp/minidsp.sock says DeviceTransportError: cannot reach  start it, and install the rule: sudo install -m 0644 deploy/udev/99-minirew-minidsp.rules /etc/udev/rules.d/ && ...
warn    udev         99-minirew-minidsp.rules not in /etc/udev/rules.d, though the hardware is attached                     sudo install -m 0644 deploy/udev/99-minirew-minidsp.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && ...
ok      store        /srv/minirew/runs exists and is writable, 41.2 GiB free of 228.3 GiB
skip    remote       no control API named (--remote unset, $MINIREW_REMOTE unset)                                            this box can host one: `minirew serve`
ok      hook         install-hooks: installed and current (/srv/minirew/.git/hooks/post-commit)

doctor (alsa): 7 ok, 1 warn, 3 failed, 1 skipped - NOT ready to measure - devices, calibration, minidsp
```

Four statuses, and the difference between the last two is the whole design:

| status | meaning | exit |
| --- | --- | --- |
| `ok` | looked, and it is right | - |
| `warn` | looked, and it is wrong in a way that still lets a measurement run (or only matters once the hardware is in front of it) | `0`, or `1` with `--strict` |
| `fail` | this is why a sweep would fail or lie | `1` |
| `skip` | nothing to check here - no config file, no calibration configured, no hardware attached, the fake backend | - |

**`skip` is why this command is safe to put in front of anything.** A check that has no
hardware to ask reports `skip` and says what would have made it run, and nothing else. So on
the fake backend - a container, a laptop, the CI box - `minirew doctor` names all twelve
checks, skips the ones that need a sound card or a Flex HT, and exits `0`. That is also what
makes it the first thing to run in a job that has never seen this machine before; `make test`
and the CI test job run it for exactly that reason.

| flag | what it does |
| --- | --- |
| `--strict` | a warning exits `1` too - the spelling for "ready" as a gate, not as advice |
| `--json` | the same rows as one document: `counts`, `checks[]` with `name`/`status`/`detail`/`hint`, `failed`, `skipped`, `exit_code` |
| `--only NAME` | run one check (repeatable); an unknown name is a refusal listing the real ones |
| `--list-checks` | the check names and what each one asks, without probing anything |
| `--rig` / `--profile` / `--root` | check the rig and the store a real command would use, not the defaults |

`--remote URL` does **not** turn this into a client of that server: "is this box ready" is a
question about the box it was typed on. With `--remote` set (or `$MINIREW_REMOTE`) the
`remote` row asks that API `GET /api/health` - up, version, and whether the token works -
and everything else still describes the local machine. To audit the server, run `doctor`
there.

The checks, in the order they print (all twelve are named in `--list-checks`):

| check | what it asks, and the fix it names |
| --- | --- |
| `package` | the version, whether this is an editable install or a wheel, and where it came from |
| `interpreter` | whether this process is on the interpreter `.python-version` pins (`mini-hv3.1`): another one is a `warn` with the `uv python install` that fixes it, and a `skip` on the CI matrix legs, which name their own interpreter through `$UV_PYTHON` |
| `config` | which file resolved (`-c`, then `$MINIREW_CONFIG`, then `./minirew.toml`/`.yaml`/`.json`), and whether it validates; nothing found is a `skip` with the `minirew config --out` to write one |
| `rig` | the rig a run would use - `--profile`, `--rig`, the config's rig, or the built-in 5.2 - and which of those four it was |
| `audio` | `sounddevice` imports and PortAudio initialises: the `pip install` that worked while the import fails, fixed by `sudo apt-get install -y libportaudio2 alsa-utils` |
| `devices` | the configured input and output exist and open at the configured rate; a name that misses prints the nearest names this box actually has |
| `calibration` | the configured UMIK calibration file exists and parses, and what band it covers; unconfigured is a `skip` that says levels are dBFS, not dB SPL |
| `minidsp` | the minidsp-rs daemon answers and lists a Flex-HT-family box; a device on the USB bus the daemon cannot see is a `fail` with the udev command |
| `udev` | `deploy/udev/*.rules` are in `/etc/udev/rules.d` and current; missing ones come with `sudo install … && sudo udevadm control --reload-rules` |
| `store` | the run store exists, takes a write, and has room in it (`minirew history prune` when it is getting tight) |
| `remote` | the named control API answers and the token works (`MINIREW_API_TOKEN` when it does not) |
| `hook` | the after-commit act-mcp CI check: hook installed and current, the runner `run_all.sh` resolves to, and whether HEAD has a run recorded in `.ci/last-run.json` - delegated to `scripts/ci/hook_status.sh --json` (`make hooks`, `make ci-status`) |

## Pointing the CLI at a server

```console
$ export MINIREW_REMOTE=http://measurement-box:8033
$ export MINIREW_API_TOKEN="$TOKEN"          # the same variable the server reads
$ minirew ping
ok minirew 0.1.0 at http://measurement-box:8033 (api minirew-api/1, backend fake, auth required)
```

`--remote URL` and `--token TOKEN` are the flag spellings of those two variables and may go
before the subcommand, like every other global flag, or after it. The token is only ever
read from a flag or the environment - never from a URL - so it does not land in shell history
or a proxy log. `--remote` with no address and no `$MINIREW_REMOTE` is a refusal, never a
silent local fallback: a run against the wrong machine is worse than no run.

Nothing here is a second implementation. `minirew measure spl --profile ht --channel L` and
`POST /api/sessions {kinds:["level"]}` share the rig validation, the session journal, the QC
rules (§ [docs/api.md § quality checks](api.md)) and the plan writer, so a run started from a
shell and a run started from the browser leave the same files under the same id.

## Measure, and what it prints

```console
$ minirew --remote ... measure spl --profile ht --channel L
session run-20261225-175650-13f: completed

channel  position  verdict   spl  target   err   peak   snr  noise  note
-------  --------  -------  ----  ------  ----  -----  ----  -----  ----
L        mlp       ok       72.6    75.0  -2.4  -22.8  56.6  -92.5

quality: ok (ok=1)
... L@mlp spl 72.64 dB
session_completed (completed)
```

The positional kinds are the API's kinds with the operator's word added: `spl` is a level
reading (`level`) and plays a short probe sweep instead of the rig's eight-second one,
`sweep` keeps the full sweep as a curve, and `ir` - the default - runs the whole chain and
implies the other two because that is what the measurement produces anyway. `level`,
`sweep` and `ir` are also accepted here, and `all` is every kind; a kind that does not exist
is a refusal naming the ones that do.

`--channel`/`--channels` and `--position`/`--positions` narrow the job list (an unknown name
is refused by the server, listing what exists), `--dry-run` prints the job list without
starting anything, and `--no-follow` starts the run and returns at once. The progress lines -
`... L@mlp spl 72.64 dB`, `session_completed (completed)` - are the SSE stream on stderr;
`-q` drops them.

The same command with no `--remote` needs no server and no profile store: `--rig FILE` (or
the config's rig) is enough, and `--run-id` names the directory. It writes the journal the
API writes - `manifest.json`, `state.json`, `summary.json`/`.csv`, `levels.csv`,
`verdicts.json` and each job's `fr.csv`, `ir.npz`, `meta.json` - which is what makes the next
three sections work identically either way.

## `--json` is the script interface

Every command answers with one JSON document on stdout, before or after the subcommand.
Over `--remote` the shapes are the API's shapes verbatim (a session resource, a plan
document, a device list), so a script written against the local output keeps working
remotely:

```console
$ minirew --remote ... --json measure --profile ht --channel L
{
  "session_id": "run-20261225-175650-3b2",
  "status": "completed",
  "kinds": ["ir"],
  "counts": {"done": 1, ...},
  "jobs": [{"id": "L@mlp", "status": "done", "artifacts": ["ir.npz", "fr.csv", ...]}],
  "levels": [{"job": "L@mlp", "spl_db": 72.64, "target_db": 75.0, ...}],
  "qc": [{"job": "L@mlp", "verdict": "ok", "snr_db": 56.33, ...}]
}
```

## The QC gate

`quality-checks` is the command a calibration loop watches. It reads the same verdicts the
web console shows - one per job, from each job's `meta.json`, falling back to `levels.csv`
and the journal so a run that died half-way still reads back - writes them to
`<run>/verdicts.json` beside `summary.json`, and exits non-zero unless every verdict is
`ok`:

```console
$ minirew --remote ... quality-checks --session run-20261225-175837-cc7
channel  position  verdict   spl  target   err   peak   snr  noise  note
-------  --------  -------  ----  ------  ----  -----  ----  -----  ----
L        mlp       ok       72.6    75.0  -2.4  -22.8  56.3  -92.2

quality: ok (ok=1)
```

`--allow off-level,low-snr` exempts verdicts you have decided to live with (a sub that is
trim-limited by design is `off-level` for a reason), `--only-bad` prints just the failures,
`--no-write` skips `verdicts.json`. `measure --fail-on-qc --allow off-level` applies the same
gate to the run you just started, so one command is the whole loop:

```bash
minirew measure spl --profile ht || { echo "measurement not usable"; exit 1; }
```

`summary --fail-on-qc` gates an existing run the same way, and
`minirew version --json` lists the verdict vocabulary a given server speaks. The verdicts
and their thresholds are [docs/api.md § quality checks](api.md): the gate is one function
(`qc_summary`) shared by the CLI, the API and the console, so the three cannot disagree about
what "passed" means.

## Importing a REW measurement {#importing-a-rew-measurement}

You do not have to measure with minirew to plan with it. REW writes a measurement out as text
(*File → Export... → Measurement data*), and `minirew.parsers.importers` reads that format -
the `* Measurement data measured by REW V5.31.1` header block, then `freq SPL phase` rows -
straight into a :class:`~minirew.transfer.TransferFunction`:

```bash
minirew optimize --from-rew path/to/rew-exports --out plan-out
minirew report --check plan-out
```

A folder of exports is treated as one session: files are grouped by the channel their
`Measurement:` name (or the filename, when REW was not given one) refers to, and merged across
the seats named in them. For the names REW/MSO itself writes, `SL MLP-SubFront Jun 13.txt` is
the front sub - driven from the `SL` output - at the main listening position, so the two subs
and three seats of a real MSO project arrive as two channels at three seats. The rules are in
the module's own docstrings:

* **channel** - the longest rig-channel name mentioned wins (MSO writes the routing first:
  `SL MLP-SubFront`, and the sub is the thing that was measured); a `rew-map.json` beside the
  files maps names by glob when a folder's names mean something only to its author;
* **seat** - a token naming one of the rig's mic positions wins, with `Pos`/`Seat` prefixes
  stripped (`PosLeft` → `left`); otherwise the token beside the channel name is the seat, and
  the default when the name says nothing is `mlp`. The date REW appends is never a seat;
* **what is skipped** - a file that is not a REW measurement export, or that names no rig
  channel, is reported as skipped with its reason and the plan carries on; a folder where
  nothing mapped is a refusal.

The exports are the sub set of the vendored reference rig, so CI plans a real room:

```console
$ minirew optimize --from-rew tests/fixtures/rew --out plan-out --no-plots --stamp 2026-12-25T10:00:00+00:00
out  channel   class      trim dB  delay ms  samples                                          crossover  PEQ  RMS before  RMS after
6    SubFront  subwoofer      n/a       n/a        -  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  1    3.83        3.39
7    SubBack   subwoofer      n/a       n/a        -  LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB  1    3.83        3.39

2 channels, 2 filters, -12.00 dB of cut and +0.00 dB of boost in total, worst post-EQ RMS 3.39 dB
plan built from 6 REW export(s) over 2 channel(s) at 3 seat(s), smoothing 1/6, from REW V5.31.1
```

**What an import cannot decide**, and the plan says so in the plan: a REW text export is a
frequency response, so there is no SPL reading (no output trims - `metrics.trim_hint_db` is
where the level offset shows up instead) and no impulse response (no delays - the pair solve's
relative delay is published in `sub_consolidation` and in the channel notes, and deliberately
not written as a device delay). Everything else runs: the crossover, the sub-pair
consolidation, the PEQ fits, the four artefacts. `optimize` also takes `--rig` (whose channel
and mic-position names the REW names map onto) and `--rew-align arrival|none` - REW's timing
note is only comparable between files measured against the same acoustic reference - besides
the usual `--smoothing`/`--channel` flags. Smoothing defaults to `1/6`; a folder REW exported
*already smoothed* is fitted as it stands, because smoothing twice softens the peaks the fit is
chasing, and the plan notes say which of the two happened.

The same codec writes the format back, so a minirew measurement can go to REW or MSO instead
of being re-measured:

```bash
minirew merge --run-id run-20261225-175921-cab --smoothing 1/6 --rew-out for-mso/
```

```python
from minirew.parsers import read_rew_export, write_rew_export

measurement = read_rew_export("SL MLP-SubFront Jun 13.txt", channels=["SubFront"])
measurement.transfer.magnitude_db          # the SPL column, verbatim
measurement.delay_ms                       # REW's own timing note
measurement.measurement                    # the same file in the merge engine's input shape
write_rew_export("copy.txt", measurement.transfer, header=measurement.header)
```

Round-tripping a REW export through minirew and back is byte-exact - the header block, the
line ending and the column widths are the file's own - which is what `tests/test_parsers_rew.py`
holds it to against the vendored exports.

## A whole calibration loop, headless

```bash
export MINIREW_REMOTE=http://measurement-box:8033 MINIREW_API_TOKEN=...

minirew profiles save rigs/living-room.json --name living-room
minirew measure --profile living-room --json > pre.json          # before
minirew optimize --remote-session "$(jq -r .session_id pre.json)" \
                 --template "Flex HTx-settings-2.xml" --out plan-out
minirew report --list                                            # what is on the server
# ...import plan-out/flex-ht-settings.xml into the device, then:
minirew measure --profile living-room --json > post.json
minirew verify --plan-id "$(jq -r .plan_id plan-out/meta.json)" \
               --session "$(jq -r .session_id post.json)"
minirew fetch --session "$(jq -r .session_id post.json)" --root ~/runs
minirew trims --root ~/runs --run-id "$(jq -r .session_id post.json)"   # local, no server
```

`fetch` is the seam that makes the last two lines work: it downloads every artefact the
server publishes - `manifest.json`, `state.json`, `summary.json`/`.csv`, `levels.csv`,
`verdicts.json`, `api.json` and each job's `fr.csv`, `fr_1-6.csv`, `ir.npz`, `meta.json` -
and lays them out exactly as the local journal does, so `trims`, `delays`, `merge` and
`optimize` cannot tell a fetched run from a local one:

```console
$ minirew --remote ... fetch --session run-20261225-175921-cab --root fetched4
14 file(s), 1333 KiB into fetched4/run-20261225-175921-cab

path                     bytes
-----------------------  ------
manifest.json            2508
state.json               950
...
subfront-mlp/meta.json   2176

$ minirew trims --root fetched4 --run-id run-20261225-175921-cab
2 channel trims, spread 0.2 dB, all reachable

channel   meas  target  want  trim  clipped  resid  note
--------  ----  ------  ----  ----  -------  -----  ----
L         72.6    75.0  +2.4  +2.5           -0.14
SubFront  75.8    78.0  +2.2  +2.0           +0.17
```

Each download is checked against the SHA-256 the server listed, and a plan's artefacts come
back under their content-addressed names (`plan-39f7f007b9c4.json` style URLs, the plain name
on disk); a digest that does not match stops the fetch rather than writing a file you would
later trust. `optimize --out` prints what it wrote with its digest, so the artefacts can be
archived next to the plan id.

## `verify`: the closed loop

`optimize` answers "what should the room play". `verify` answers the question after it - **did it
work?** - by putting the plan in the path, measuring again, scoring what came back against what
the plan predicted, and deciding whether to call it done or fit another pass. It is the last clause
of the scope sentence in [ADR 0003](adr/0003-scope-and-settings-budget.md), and it is the command
that turns "a plan" into "a verified plan".

```bash
minirew verify --session runs/pre --out plan-out          # fit, re-measure, score, refine
minirew verify --session runs/pre --post-session runs/post   # the operator already measured it
minirew verify --session runs/pre --plan plan-out/plan.json  # verify a plan in hand
```

Four situations, and the command works out which one it is in:

| what you have | what you say | what happens |
| --- | --- | --- |
| a second run, measured after the preset went in | `--post-session DIR` (repeatable, one per pass) | scored against your runs, nothing simulated; this is the real-hardware path |
| no box at all (CI, a laptop, this file's examples) | the default backend (`fake`, unless the config file's `[audio] backend` names another) | the plan is applied to the fake world the rig implies and re-measured there: the loop, the verdicts and the artefacts are real, the room is not, and every artefact says so (`re-measured by the fake world the rig implies (a simulation, not a room)`) |
| a real backend, plan already loaded | `--preset-loaded` | the command runs the sweep set again itself, on your word that the plan is in the box |
| none of the above | - | the plan and its artefacts are written, the report prints the import-and-measure steps, and the verdict is **not verified**: a prediction that never met a measurement is not a verification |

### What a pass is scored on

Every number is measured-minus-target, read at 1/6-octave smoothing, over the unit's own band:

| column | what it is | what it is for |
| --- | --- | --- |
| `before` | the pre-EQ curve's 1/6-oct **in-band RMS with its mean removed** | the starting point, so `improvement` is a measurement, not a claim |
| `predicted` | the same score applied to what the plan said the room would do | the plan's own promise |
| `measured` | the same score on the re-measurement | what happened |
| `delta` | `measured - predicted`, dB | the plan's optimism, which is what the whole command exists to make visible |
| `gain` | the trims' delivered level error, dB SPL | the trims live in the SPL frame, so they are measured next to the SPL target rather than smuggled into a shape score |
| `worst band` | the largest deviation in any 1/1-octave band | an RMS can hide one 9 dB band; this one cannot |
| `verdict` | `in-tolerance`, `residual`, `null-limited`, `rolled-back`, `not measured` | what the residual is made of, which is what decides whether another pass would help |

A residual that is mostly a **null** - a dip wider than a third of an octave, or deeper than the
policy can boost, or above `null_max_hz` - is a different animal from a residual that is modes:
no legal filter set removes it, so the loop stops and says *non-minimum-phase* instead of burning
filters on a notch. The rule is the one the plan was already fitted under (`[optimizer] null_max_hz`,
`null_max_depth_db`, `cut_only`), and each row's audit lists the dips it found and what each is worth.

### Why it stops

| decision | meaning |
| --- | --- |
| `accept` | every unit inside tolerance, the octave-band bound and the level bound |
| `refine` | still behind, still improvable, slots left: fit another pass on the *measured* residual (filters compose, the trim moves by the measured level error) |
| `stop-nulls` | what is left is non-minimum-phase: said out loud, with the dips and their widths |
| `stop-plateau` | the largest gain since the last pass was under `--min-gain-db` |
| `stop-rolled-back` | a later pass measured worse than an earlier one, so the better plan is the one written out |
| `stop-no-slots` | the channels still behind have no PEQ slots left inside the device's limits |
| `stop-pass-limit` | `--max-passes` plans, room still off target |
| `stop-budget` | `--budget-seconds` of wall clock went by, room still off target |
| `stop-not-measured` | nothing was re-measured, so this is a prediction and says so |

```console
$ minirew verify --session /tmp/docdemo/pre --out plan-out --no-plots --tolerance-db 2.5
closed loop: 2 pass(es) in 19.8 s - stopped at the gains plateau: another pass would cost filters and buy nothing
  re-measured by the fake world the rig implies (a simulation, not a room)
  why: worst channel SL measures 4.10 dB RMS against target (tolerance 2.50 dB), mean across channels 2.75 dB; worst octave band bound 10.00 dB
  why: stopped: the last pass bought less than the plateau threshold, so another would buy less still (the most any channel still behind moved was +0.24 dB); null-limited among them, i.e. non-minimum-phase dips no legal filter can fill: SL, SR
  pass 1: worst channel 4.10 dB RMS (mean 2.80), 20 filter(s) in the plan -> refine
  pass 2: worst channel 4.10 dB RMS (mean 2.75), 26 filter(s) in the plan, mean +0.05 dB -> stop-plateau <- the plan written out

    channel       out  peq  before  predicted  measured  delta   gain  worst band  level  verdict
       L            1    6    3.31       2.66      2.89  +0.23  +0.42        7.72  -0.43  residual
  SubFront+SubBack    6    1    1.01       0.55      0.63  +0.08  +0.38        1.62  -0.27  in-tolerance
```

Exit code is `0` unless `--strict` is set and the verdict is not `accept` - a room that is
null-limited is a fact about the room, not a failed command.

### What it writes

Into `--out`, next to the plan: `plan.json` (the plan the loop *recommends*, which after a
rollback is not the last one), `report.md`/`report.html` (the plan's own report, as `optimize`
writes it), `verification.json`, `verification.md`, `verification.html`, and one plot per unit
with the before/after/predicted curves in it (`--no-plots` skips them). `verification.json` is
the machine-readable one: `schema` `minirew-plan-verification/1`, the options it was judged
against, `re_measured_by`, and per pass the decision, its reasons, its session directory and one
row per unit with its `before`/`predicted`/`after` scores, its per-octave-band table and its null
audit. `minirew report --check DIR` reads it too: a directory whose plan and verification disagree -
a different decision, an empty pass list, a foreign schema - fails the check.

### Over the API

`minirew verify --remote URL --plan-id ID --session ID` asks a server for the same verdict about a
stored plan (see [docs/api.md](api.md)); `--verify-id` asks for a particular verification, and
`--strict` makes a channel the plan never fitted (no-fit) fail the exit code. The remote half
scores a plan the server has; the local half is the loop.

## Talking to the box {#talking-to-the-box}

Until today the deliverable was a file: `minirew xml write` produced a preset and the desktop app
loaded it. `minirew device` is the beginning of the other half - the part where a remote session
finishes by itself - taken exactly as far as
[ADR 0004](adr/0004-minidsp-transport.md) says it can go: **look, and review; do not write.**

It talks to [minidsp-rs' daemon](https://minidsp-rs.pages.dev/), not to USB, because the daemon owns
the frame format, the device dialect and the byte order, and it is on the box already if you
installed the `.deb`. The socket is the whole security boundary of that daemon (it has no
authentication), so the default is the unix socket `/tmp/minidsp.sock` if it exists, else
`http://127.0.0.1:5380`; `--url` or `$MINIREW_MINIDSP_URL` override either, and a `tcp://` address
- the raw-HID frame forwarder - is refused rather than tried. The adapter keeps no connection open
between calls, so a daemon restart is not an event to handle. `--timeout` on these two commands is
the *daemon* timeout and defaults to 3 s, not the 120 s `--remote` client uses.

Two transcripts, because the repo has evidence for two boxes and only one of them is the rig. The
first is what the box this repo is built around answers today (a Flex **HTx**, firmware MCU 1.91 /
DSP 1.14; the serial and USB path are elided here and it is the shape, not the serial, that matters):

```console
$ minirew device probe
minidsp-rs daemon  unix:///tmp/minidsp.sock
live writes        disabled (ADR 0004 gate)

[0] FlexHtx at …
     hw_id 32, dsp_version 115, serial …  ->  flex_htx
     - upstream's device matrix matches this box: minidspd needs no --force-kind for it
```

No force, no caveats: upstream keys `(32, 115)` to its `FlexHtx` definition, so the source table,
the meters and the whole writable word space are the real ones. Note that the *preset files* in
this repo came off that same box on older firmware and stamp `<dspversion>113</dspversion>` - the
file stamp does not identify a product, which is exactly why `probe` exists.

The second is the Flex **HT** of minidsp-rs issue #698 (`31 / 113`), a different product; this is
what the fake daemon answers with, and it is the case all the `--force-kind` prose in this repo is
about:

```console
$ minirew device probe
minidsp-rs daemon  unix:///tmp/minidsp.sock
live writes        disabled (ADR 0004 gate)

[0] Generic at usb:3-1%3A1.3?vid=2752&pid=004b
     hw_id 31, dsp_version 113, serial 901173  ->  flex_ht_needs_force_kind
     - upstream's probe table maps (31, 113) to Generic, which can change master gain, mute and
       the active preset but nothing else: PEQ, delay and trim writes need the daemon started with
       --force-kind flexhtx
     - the two maps agree element for element (490 names at identical word addresses, 200 more
       under the output index +8 rule), which is what makes that force defensible - see ADR 0004
     - source selection reports NotInstalled and cannot be changed, so an input-source control has
       no transport here (mini-pep.7 stays preset-only until upstream has a flexht definition)
     - the input PEQ bank is not writable - upstream puts it at words 1656..2055, outside a Flex HT
       preset's whole word space (0..1655) - so a payload carries outputs only, never inputs
     - level meters come back only when the device is recognised; a Generic Flex HT reports none,
       and minirew does not read levels at all rather than reporting silence as zero
```

Five notes, and they are the ticket's findings in the order the argument runs: the identity gap,
why closing it is defensible, and the three things that still do not work afterwards (ADR 0004
Decision 4). `--json` gives the same as data, with `verdict` as one of `flex_htx`,
`flex_htx_legacy_firmware` (an HTx on the firmware from before upstream's `5c5d91be`, which today's
table leaves `Generic`), `flex_ht_forced_as_flexhtx`, `flex_ht_needs_force_kind`, `not_a_flex_htx`,
and exit codes `0` found / `1` not reachable or nothing usable.

That verdict is the useful part. miniDSP's Flex HT - issue #698's box, and the reason this repo
learned the difference the hard way - is **not** in minidsp-rs' device matrix: it probes as
`Generic`, which can change master gain, mute and the active preset and nothing else. Driving its
PEQs, delays
and trims needs `--force-kind flexhtx`, and that in turn is only defensible because the Flex HTx
memory map and this repo's reverse-engineered Flex HT map turned out to be the same map for all 690
named elements of a real preset (490 at the same name and word address, 200 more under one
index-offset rule). `tests/test_minidsp_transport_evidence.py` recomputes that sentence from the
two files, so it stays true.

`device push` is the reviewable half of a write: the same `--template`/`--plan` pair `xml write`
takes, run through the same clamps and refusals, rendered as the `POST /devices/{i}/config` bodies
that would carry it - plus the upstream `minidsp` commands that express the same intent, for anyone
who would rather run those:

```console
$ minirew device push --template "tests/fixtures/minidsp/Flex HTx-settings-2.xml" \
      --plan tests/golden/minidsp/plan.toml
minidsp-rs daemon  http://127.0.0.1:5380
would POST         8 body(s) to /devices/0/config
live writes        disabled (ADR 0004 gate)

output 1 (index 0): gain +0.4 dB, delay 12 ms (576 samples), PEQ 2 applied, 8 parked, 10 slots owned
    slot 0: bypass=false b0=0.98531431 b1=-1.95252514 b2=0.967628479 a1=1.95252514 a2=-0.952942789
    slot 1: bypass=false b0=1.00069714 b1=-1.87193644 b2=0.878900826 a1=1.87193644 a2=-0.879597902
    slot 2: bypass=True
    … 8 more parked slots
output 2 (index 1): gain +2.2 dB, delay 12.29 ms (590 samples)
output 3 (index 2): gain +0 dB
output 4 (index 3): gain -2.2 dB, delay 11.35 ms (545 samples)
…
  wrote  PEQ_1_1: PK 158 Hz Q 0.7 -8.5 dB applied
  wrote  PEQ_1_2: PK 690 Hz Q 0.7 +0.1 dB applied
  wrote  DGain_2_0: output trim 2.2 dB

the same intent with the upstream CLI (ADR 0004 Decision 6, step 1):
    minidsp --url http://127.0.0.1:5380 --force-kind flexhtx output 0 peq all import peq/<channel>.rew.txt
    minidsp --url http://127.0.0.1:5380 --force-kind flexhtx output 0 gain 0.4
    minidsp --url http://127.0.0.1:5380 --force-kind flexhtx output 0 delay 12
    minidsp --url http://127.0.0.1:5380 --force-kind flexhtx output 1 gain 2.2
    minidsp --url http://127.0.0.1:5380 --force-kind flexhtx output 1 delay 12.29
    …
```

Two decisions are visible in that output and both are deliberate. **The coefficients are the
preset's**: the five numbers a slot sends are the five words `xml write` would have put in its
`<hex>` element, so the wire cannot disagree with the file (a test writes both and compares them),
and a plan that `xml write` would refuse never becomes a payload at all. **A PEQ block is owned
whole**: two filters means ten slots, eight of them parked, because a three-filter plan that sent
three filters would leave whatever the box was already holding in slots 4..10 sounding like the
plan.

And nothing is sent. `--apply` exits `2` with a pointer to the ADR: a write is the one act in this
pipeline that can be heard, the device cannot be read back to confirm one, and four questions
(whether a write survives a power cycle, where the words really land, the output index on the wire,
the JSON spelling of a delay) need a real Flex HT in front of somebody. The gate is one constant,
`WRITES_ENABLED` in `src/minirew/device.py`, and the checklist that would justify flipping it is at
the end of that ADR. A plan that also asks for bass management or a crossover says so too - those
live on the input side of the matrix, which a forced HTx definition must not write - and would be
refused as a partial write even after the gate opens.


### The five live controls

`probe` and `push` are about a plan. These five are about the box as it stands right now, and they
are the same five the web console's "the box" panel offers ([ADR 0004](adr/0004-minidsp-transport.md)
Decision 6 asked for the two surfaces to be mirrors of one set of decisions, so they are):

| command | what it does | writes to the box |
| --- | --- | --- |
| `device status` | what the box says about itself: master gain and mute, the active preset slot, the active input, whether it reports levels at all, and what it is (identity, verdict, notes) | never |
| `device preset` | list the slots with minirew's names for them; `device preset 3` recalls slot 3; `--name` records what to call a slot; `--preset-of-record NAME` says which stored preset stands for this box | recall **yes** (gated); naming no |
| `device source` | which input is live, which inputs this box can be switched between, and `device source usb` to switch | only where upstream has a source table - a Flex HT has none |
| `device master` | `--gain=-20`, `--mute`, `--unmute` | **yes** (gated) |
| `device label` | the preset's eight input and eight output names; `--set Output1=L-Front --set Input3=LFE` renames them into a new **version** of the stored preset | never: it writes the store, not the box |

Each takes `--url`/`--device-index` in the same spellings `probe` accepts (see above), and each
refuses loudly rather than quietly:

```console
$ minirew device master --gain=-20
refused: writing to the device is switched off in this build: WRITES_ENABLED is False ...
would POST POST /devices/0/config  {"master_status": {"volume": -20.0}}
  minidsp --url ... gain -- -20
$ echo $?
2
```

Exit `2` is a refusal of any kind - a bad option, an unreachable daemon, or the write gate - and
the line after it is the payload and the upstream command that would have been sent, on stderr.
`--gain=-20` needs the equals sign because argparse reads a bare `-20` as a flag, which is an
argparse rule rather than a minirew one. `device label` never touches the box at all: a Flex HT's
port names live in the XML file the desktop app exports, so renaming one is a store write
(`minirew history`, `--keep` and all) that works with the gate shut, no daemon running and no
permission nobody gave. That is also why the preset of record matters: the box cannot report its
own per-output gains, mutes or delays over this transport, so the numbers a panel shows beside a
label are the stored file's, and `device status` says so in its notes rather than implying they
were read from the hardware.

The same intent, with no minirew involvement at all, is documented in the ADR and printed by
`--dry-run`: `minidsp output N peq all import peq/<channel>.rew.txt` for the filters (minirew's
REW text export is that format, `Output: N` header and all), `minidsp output N gain -- -2.2` and
`minidsp output N delay 11.35` for the rest. Who may run those - the udev rule, the group, why the
daemon stays on loopback - is ADR 0004 Decision 5, and the service install is `mini-pep.5`.

## Errors

The server's error envelope is one line on stderr, with the server's request id so a report
can be matched to a log line:

```console
$ minirew --remote ... --token wrong devices
minirew: 401 unauthorized: invalid bearer token [request 062c2c15]

$ minirew --remote ... sessions --cancel --session run-20261225-175921-cab
minirew: 409 session_not_running: session run-20261225-175921-cab is completed; only a queued or running session can be cancelled [request 8176a0d3]

$ minirew --remote http://127.0.0.1:59999 ping
minirew: cannot reach http://127.0.0.1:59999/api/health: [Errno 111] Connection refused
```

Exit `2` in all three cases: the loop can branch on it, and nothing on stdout was polluted by
a traceback.

## How this is tested

`tests/test_cli_remote.py` starts a real control API on a real socket in the test process
(fake backend, bearer token on) and drives it through `minirew --remote ...`: the JSON
contracts above, the gate's exit codes, `fetch` handed to `trims`, plan download and
re-hash, and the refusal paths. `tests/test_cli_headless.py` drives the same commands with
the rig plugged in locally and pins that the QC rules import without FastAPI - the
dependency that lets a measurement-only laptop run the client at all.
`tests/test_cli_docs.py` fails if a command appears in the parser or disappears from this
page. `make headless-check` (§ [docs/ci.md](ci.md)) runs the pair plus a separate
`minirew serve` driven by the installed console script, the way CI does.
