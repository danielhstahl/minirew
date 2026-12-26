# Remote control: the whole calibration over one port

This is the map for the `mini-pep` epic. The epic exists because REW cannot be remotely
controlled: it is a desktop program with a sound card in front of it. The deliverable is one
sentence - *an operator with a laptop anywhere on the LAN, and no GUI on the box that owns the
audio, can arm a measurement mic, run a sweep on every output, watch it happen, read the
plots, decide whether a sweep was garbage, download the Flex HT preset and check what the
plan actually did* - and this page is the claim that the sentence is true, ticket by ticket,
with the file that demonstrates each part.

Every row is enforced. `tests/test_remote_control_acceptance.py` runs the sentence end to
end against a live `minirew serve` on a real socket with a simulated room, and its guard
class re-measures every number and every citation on this page. A count here that has drifted
fails CI, which is the point of writing the numbers down at all.

**Where to start as an operator**: [quickstart.md](quickstart.md) is the runbook on a fresh
box; [deployment.md](deployment.md) makes the box a service; [web-ui.md](web-ui.md) is what
the console shows and what it refuses to show; [cli.md](cli.md) is the same commands from a
shell; [data-store.md](data-store.md) is where the history lives. The contract itself -
every route, event and error code - is [api.md](api.md).

## The surface, measured

| what | size |
| --- | --- |
| REST operations advertised by the running server (`GET /openapi.json`) | 47 |
| API paths advertised by the running server | 39 |
| on-device calls (`src/minirew/server/device.py::route_inventory`) | 9 |
| device paths they sit on | 6 |
| remote CLI commands (`--remote`, `minirew.cli.REMOTE_COMMANDS`) | 14 |
| SSE event types (`minirew.server.progress.EVENT_TYPES`) | 14 |
| outputs in one session (the reference rig's seven Flex HT outputs) | 7 |
| tickets mapped on this page | 7 |

Nothing here is a third-party service: the console's HTML, its scripts and its API answers
all come from the same origin, and the console's own scripts name no external host
- `tests/test_remote_control_acceptance.py::TestOnePortOneToken::test_the_console_names_no_third_party_origin`
checks the scripts, and `tests/test_server_web.py` checks the page that loads them.

## The tickets

| ticket | the clause of the sentence it serves | what demonstrates it |
| --- | --- | --- |
| `mini-pep.1` - FastAPI service: REST API + SSE progress, bearer-token auth | "over one port", "watch it happen", "decide whether a sweep was garbage" | `tests/test_server_api.py`, `tests/test_server_routes.py`, `tests/test_server_sse.py`, `tests/test_server_sessions.py`, `tests/test_server_quality.py`; the contract is [api.md](api.md) |
| `mini-pep.2` - web UI: rig setup and one-click measurement with live progress | "arm a measurement mic", "read the plots", the QC readout | `tests/test_server_web.py`, `tests/test_web_js.py`, `scripts/dev/web_js_checks.js`; [web-ui.md](web-ui.md) |
| `mini-pep.3` - web UI: optimizer view and artefact download, including the Flex HT XML | "download the Flex HT preset" | `tests/test_server_plans.py::TestConstraints`, `tests/test_server_plans.py::TestContentAddressedArtefacts::test_every_artefact_row_carries_a_digest_of_its_own_bytes`, `tests/test_server_plans.py::TestFlexPresetDownload::test_the_xml_download_parses_with_the_reader_and_carries_the_plans_filters`, `scripts/dev/web_js_checks.js` (the plan arithmetic against real plan JSON) |
| `mini-pep.4` - profile, preset and artefact store with measurement history | the part of "check what the plan did" that outlives the browser tab | `tests/test_server_history.py`, `tests/test_history_store.py`, `tests/test_cli_history.py`; [data-store.md](data-store.md) |
| `mini-pep.5` - deploy as a Linux service, with udev rules and LAN access docs | "the box that owns the audio" is a headless box: `deploy/systemd/minirew.service`, `deploy/systemd/minirew.env.example`, `deploy/udev/99-minirew-audio.rules`, `deploy/udev/99-minirew-minidsp.rules` | `tests/test_deploy_artifacts.py`, `scripts/deploy/install.sh`; [deployment.md](deployment.md) |
| `mini-pep.6` - headless CLI parity for every remote operation | the same sentence from a shell, so CI can loop it: `--remote` plus `--json` plus exit codes | `tests/test_cli_remote.py`, `tests/test_cli_headless.py`, `tests/test_cli_docs.py`, `src/minirew/remote.py`; [cli.md](cli.md) |
| `mini-pep.7` - on-device preset and input-source management | the box itself: preset of record, active preset, input source, master gain, output labels | `tests/test_server_device.py`, `tests/test_cli_device.py`, `tests/test_device_transport.py`, `tests/test_minidsp_transport_evidence.py`; [adr/0004-minidsp-transport.md](adr/0004-minidsp-transport.md) |
| this epic's own acceptance | the sentence in one run | `tests/test_remote_control_acceptance.py` |
| the guards that name a ticket because a scope decision hangs on it | the epic may not quietly widen what the tool does, what a measurement word means, or where a setting may live | `tests/test_settings_budget.py`, `tests/test_kinds.py`, `tests/test_ci_contract.py`, `tests/test_cli_scaffold.py` |

## The flow, clause by clause

The acceptance module is laid out in the order an operator meets it, and each class is one
clause of the sentence. A `minirew serve` on `127.0.0.1` with one bearer token, a simulated
room (`--backend fake`), and the reference rig's seven outputs and geometry
(`rigs/ht52.toml`) with the API fixtures' short sweeps:

| clause | what the code has to do | class in `tests/test_remote_control_acceptance.py` |
| --- | --- | --- |
| one port, one token | `GET /health` without the secret; everything else `401` with the envelope; `/openapi.json` as the contract a client can generate from; the console at `/` served from the same origin it calls | `TestOnePortOneToken` |
| arm the mic | the capture and playback devices named over HTTP, the seven-output profile round-tripped through the port, and a rig the server cannot measure refused before anything runs | `TestArmTheMicRemotely` |
| run a sweep on every output | `202` and a name; seven jobs `done`; one QC verdict per job; the run is still there when asked again | `TestMeasureSevenOutputs` |
| watch it happen | the SSE stream in the documented order, one terminal event, ids as a sequence, a `Last-Event-ID` resume that does not re-deliver | `TestWatchItHappen` |
| read the plots | decimated magnitude and IR per job (`GET /api/sessions/{id}/plots/{job}`), the verdict beside them, no full 96 000-point curve handed to a browser | `TestViewThePlots` |
| download the preset | `POST /api/optimize` with editable constraints, content-addressed artefacts, the Flex HT `.xml` re-read by `minirew.minidsp.config_io`, a stale `?sha=` refused | `TestOptimizeAndDownloadThePreset` |
| check what the plan did | a second measurement scored against the plan's own prediction (`POST /api/plans/{id}/verify`), and the record still there afterwards | `TestTheVerificationClosesTheLoop` |
| the same sentence from a shell | `ping`, `summary`, `quality-checks` (its exit code *is* the gate), `fetch` into a local run store, `report`, `history` | `TestTheSameStoryFromAShell` |
| the store remembers it | both sessions and both plans listed, a note written and read back, two plans diffed, a dry-run prune that deletes nothing | `TestTheStoreRemembersIt` |
| the box itself | every on-device call behind the token, and a box that is not there answered honestly: `503 device_unreachable` from the read that needs it, `403 device_write_gated` from a write that ADR 0004 refuses | `TestTheBoxIsReachable` |
| the service | the unit, the token file and the udev rules this repo ships are the ones the flow needs | `TestTheDeployedServiceServesThisApp` |
| these documents | every route the docs name is advertised by the running server; every field name in this page is in the OpenAPI document; every citation resolves | `TestTheDocumentsSayWhatTheCodeDoes`, `TestTheAcceptanceMapIsHonest`, `TestTheDocPointersResolve` |

The last three classes exist because the epic's own documentation drifted while it was being
written and nothing caught it: `TestTheDocumentsSayWhatTheCodeDoes` (a route or field the
prose names has to be one the running server sends), `TestTheAcceptanceMapIsHonest` (this
page's own citations, counts and class names) and `TestTheDocPointersResolve` (the references
the *source* makes at these documents). `TestOnePortOneToken` covers the console and its
assets, since the page and its data are the same origin.

## Nomenclature

The rig document and the HTTP payloads do not use the same words, because they are answering
different questions. This is the whole table; the code is the authority and the two files
named under each row are where the mapping happens.

| the rig says | the API says | why |
| --- | --- | --- |
| `channel` (an output: `L`, `SubFront`) | `channel`, and `output` for its number | a channel is named, an output is numbered; the journal carries both |
| `position` | `position` | the mic position, one job per channel-position pair |
| `spl_target_db` | `target_db` on the level and QC rows | `target` alone would collide with the plan's target curve |
| `kind` (`satellite`, `sub`, `lfe`) | `kind` for the channel class, `kind` for the measurement (`level`/`sweep`/`ir`) | the second one is [kinds.py](../src/minirew/kinds.py) and is session-wide; a run journal records which it ran |
| (nothing) | `spl_db`, `peak_dbfs`, `snr_db`, `arrival_ms` | what was measured, as opposed to what was aimed at |
| `output.gain_db` (a trim) | `gain_db` in a write plan, `suggested_level_dbfs` in a QC row | the plan's trim and QC's advice are different numbers for different ears |
| `min_snr_db`, `level_tolerance_db`, `no_signal_dbfs` and friends | `thresholds` in `verdicts.json`, the same names on `QcThresholds` | a room's limits travel with its rig (§ [api.md](api.md#quality-checks-and-the-plot-data)) |
| (nothing) | `run_id` = `session_id`, and `run_dir` where a path is meant | one measurement session, one run directory, one name; the CLI accepts either flag for that reason |
| `fstart`, `fend`, `duration_s`, `level_dbfs` | `sweep` on the job and the plot payload | the sweep a job actually played, echoed back so a plot can be read without the rig open |

Where a document and a payload disagree, the payload is the contract and the document is the
bug: that is the rule `TestTheDocumentsSayWhatTheCodeDoes` enforces.

## Running it yourself

```bash
minirew serve --backend fake --root /tmp/runs --port 8080 --token "$(cat /etc/minirew/token)"
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/vocabulary   # what the server accepts
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/profiles     # what it will measure
```

...and the same flow as a shell script, which is what a CI loop looks like:

```bash
minirew --remote http://box:8080 --token "$TOKEN" --json ping
minirew --remote http://box:8080 --token "$TOKEN" --json sessions --start --rig rigs/ht52.toml
minirew --remote http://box:8080 --token "$TOKEN" --json summary --session ht52-today
minirew --remote http://box:8080 --token "$TOKEN" --json quality-checks --session ht52-today || exit 1
minirew --remote http://box:8080 --token "$TOKEN" --json fetch --session ht52-today --root /tmp/runs
minirew trims --root /tmp/runs --run-id ht52-today --json     # local: no server, no token
```

`minirew quality-checks` exits non-zero on a non-`ok` verdict, so the loop above stops on a
garbage sweep instead of planning it - the clause the epic exists to make possible.
