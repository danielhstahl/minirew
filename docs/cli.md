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
| `devices` | the audio devices the backend sees (index, name, inputs, outputs, rate, UMIK flag) | yes - the **server's** devices, same JSON |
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
| `delays` | REW time alignment: arrivals, direct-path distance, per-output delays | no - analyse a fetched run |
| `merge` | merge or average a run's positions, with coherence | no - analyse a fetched run |
| `identify` | which output drives which speaker | no |
| `smoke` | the hardware smoke test (UMIK-2 + Flex HT) | no - it is the local hardware test |
| `rig show/save/validate` | show, write or validate a rig definition | no |
| `config show/save` | the resolved configuration | no |
| `xml write/inspect/diff/validate` | the Flex HT preset codec (§ [docs/minidsp-xml.md](minidsp-xml.md)) | no - it is a file tool |
| `optimize` | a session in, a plan out: `plan.json`, report, REW text, preset | yes (`--remote-session ID`) |
| `report` | re-render a stored plan, `--check` a directory of artefacts | yes (`--list`, `--plan-id`) |
| `verify` | did the plan survive being loaded and re-measured | yes (`--plan-id`, `--session`) |
| `serve` | host the control API (§ [docs/api.md](api.md)) | it *is* the server |

The `no` rows are a rule, not a gap: a command that never touches a sound card has no reason
to be near the sound card. Asking for one is a refusal that says what to do instead:

```console
$ minirew --remote http://measurement-box:8033 --token "$TOKEN" delays --run-id run-20261225-175921-cab
minirew: ConfigError: `minirew delays` has no --remote equivalent: same as trims: `minirew fetch --session ID` then `minirew delays --run-id ID`
```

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
