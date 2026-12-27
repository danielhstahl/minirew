# The control API (`minirew serve`)

The HTTP face of minirew: start a measurement, watch it over a progress stream, download
what it produced, and hand the run to the optimiser. It exists so a web front end can drive
one box - a UMIK-2 on a tripod and a miniDSP Flex HT - without shelling out to the CLI.

Everything here runs against the **fake backend** by default, so the API (and its tests) need
no sound card and no hardware. `docs/fake-audio-backend.md` explains what the simulator
does; this document is the wire contract.

```bash
minirew serve --root runs --port 8033 --token "$(cat /etc/minirew/token)"
# minirew 0.1.0 control API on http://127.0.0.1:8033 (docs at /docs)
#   auth: bearer token required
#   run store: runs  backend: fake
```

`/docs`, `/redoc` and `/openapi.json` are on by default - a bearer token makes the API
un-indexed, not secret. `minirew serve --print-config` prints the resolved settings as JSON
and exits without binding, which is what a deployment smoke test wants.

## Configuration

`minirew serve` resolves everything in one order - **flag, then environment, then the config
file's `[api]` section, then the built-in default** - and prints the result before it binds:

| setting | flag | environment | config | default |
| --- | --- | --- | --- | --- |
| store root | `--root` | `MINIREW_API_ROOT` | `[api] root`, else `runs_root` | `runs` |
| history store | `--data-dir` | `MINIREW_DATA_DIR` | `[api] data_dir` | `~/.local/share/minirew` |
| bind address | `--bind` | `MINIREW_API_BIND` | `[api] bind` | `127.0.0.1` |
| port | `--port` | `MINIREW_API_PORT` | `[api] port` | `8080` |
| bearer token | `--token` | `MINIREW_API_TOKEN` | `[api] token` | none |
| events kept per session | - | `MINIREW_API_MAX_EVENTS` | `[api] max_events` | `512` |
| request log line | - | - | `[api] log_requests` | on |

The store root holds one directory per session (the same layout `minirew summary --run-id`
reads) plus `profiles/` and `plans/` beside them. The **history store** holds the SQLite index
over everything, the mic calibrations, the target curves and the preset versions; setting
`--data-dir` without `--root` also moves the run directories under it (`<data>/runs`), and an
unwritable data dir falls back to `<runs>/.history` with one warning rather than a refusal.
`docs/data-store.md` is its manual.

**A bind that is not loopback without a token is refused before the socket opens** - the
server would otherwise hand anyone on the network a rig that plays 100 dB sweeps through
whatever is on the outputs. `--allow-unauthenticated` is the deliberate opt-out. There is no
`--tls` option: put the server behind a TLS-terminating proxy (`caddy reverse_proxy
--to localhost:8033`) and keep it off the routable interface. [deployment.md](deployment.md) is
that page in full - the Caddy and nginx configurations (including what SSE needs), the firewall
rule, the SSH-tunnel alternative, and the systemd unit that runs the whole thing.

`sessions.py` and friends are also importable, so an embedder can skip uvicorn entirely:

```python
from minirew.server import ServerSettings, create_app

app = create_app(ServerSettings.resolve(root="srv", token="..."))
```

`create_app` takes a `backend_factory(rig, context)` for tests and for a future Flex HT
configuration path; `minirew.server.asgi:app` is the module-level app uvicorn reloads with
`minirew serve --dev`.

## Authentication

One bearer token, compared in constant time, on every route but `/api/health` and `/docs`:

```console
$ curl -s -H "Authorization: Bearer $MINIREW_API_TOKEN" http://localhost:8033/api/devices
```

A missing or wrong token is `401` with `WWW-Authenticate: Bearer realm="minirew",
error="invalid_token"`. `/api/health` answers without a token so a systemd or Docker
healthcheck does not need the secret; it reports `active_session`, which is the one number
an operator wants from a liveness probe.

`GET /api/sessions/{id}/events` additionally accepts `?access_token=` because a browser's
`EventSource` cannot set request headers. Nowhere else - a query string ends up in access
logs, and every other call can carry a header.

## The error envelope

Every failure - a route's own refusal, a pydantic validation error, a library exception from
`minirew.*`, or a crash - is one JSON shape, never an HTML traceback:

```json
{
  "error": {
    "code": "device_busy",
    "message": "the audio device is in use by session run-20260310-091500-a1b2c3 (running); one measurement runs at a time",
    "status": 409,
    "details": {"active_session": "run-20260310-091500-a1b2c3", "cancel_url": "/api/sessions/run-20260310-091500-a1b2c3/cancel"},
    "request_id": "7f3c1b"
  }
}
```

Switch on `code`, not on the message; `code` is stable, the sentence is for humans.
`details` carries what the client needs to act (the offending field and why, the busy
session, the valid vocabulary) and `request_id` matches the structured log line.

| status | code | when |
| --- | --- | --- |
| 400 | `invalid_request` | unknown channel/position/kind, a `run_id` that is not a filename |
| 401 | `unauthorized` | no token, or the wrong one |
| 404 | `not_found` | unknown session, profile, plan, job or artefact path |
| 409 | `conflict` | `device_busy` (one run at a time), `run_exists`, `profile_exists`, cancelling a finished run |
| 422 | `invalid_request` | body failed schema validation (`details.fields` lists each problem) |
| 503 | `backend_unavailable` | the sound card or the device could not be opened |
| 500 | `internal_error` | anything else; the log has the traceback, the client has the `request_id` |

The names are the ones in the OpenAPI document - the profiles, sessions and plans routes each
document 400/401/404/409 with an example of the envelope, and the library-exception mapping
lives in
`minirew.server.errors.ERROR_MAP` - a `HeadroomExceededError` is `422 headroom_exceeded`, a
`DeviceNotFoundError` is `503 device_not_found`, and so on.

## Starting a measurement

`POST /api/sessions` answers `202` immediately with the session resource; the measurement
happens on a worker thread. One measurement at a time - the rig has one input, and two
sessions sweeping at once produces two sets of numbers that are both wrong.

```console
$ curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
    -d '{"channels":["L","R"],"positions":["mlp"]}' http://localhost:8033/api/sessions
{
  "session_id": "run-20260310-091500-a1b2c3",
  "run_id": "run-20260310-091500-a1b2c3",
  "status": "queued",
  "percent": 0,
  "jobs_total": 2,
  "counts": {"pending": 2},
  "events_url": "/api/sessions/run-20260310-091500-a1b2c3/events",
  "artifacts_url": "/api/sessions/run-20260310-091500-a1b2c3/artifacts",
  ...
}
$ curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8033/api/sessions/run-20260310-091500-a1b2c3
{
  "status": "completed",
  "counts": {"done": 2},
  "jobs": [
    {"id": "L@mlp", "channel": "L", "position": "mlp", "status": "done", "spl": 75.1, "retries": 0},
    {"id": "R@mlp", "channel": "R", "position": "mlp", "status": "done", "spl": 75.0, "retries": 0}
  ],
  "levels": [...],
  ...
}
```

The body (all optional):

| field | meaning |
| --- | --- |
| `profile` | a stored profile name; `default` is the built-in rig |
| `rig` | or the rig document itself, validated exactly like a profile |
| `channels`, `positions` | subset of the profile (default: every enabled channel, every position) |
| `kinds` | any of `level`, `sweep`, `ir` (default `["ir"]`; `ir` includes the other two) |
| `level_dbfs` | sweep play level override, -60..0 dBFS |
| `run_id` | ask for a specific id - a UI that wants its own naming; must be unused |
| `resume` | `true` re-runs only what has not been measured yet in that same run id |

`GET /api/sessions` lists every session the server knows, live or on disk. `GET
/api/sessions/{id}` adds the journal (`jobs`: `id`, `channel`, `position`, `kind`, `status`,
`attempts`, `play_level_dbfs`, `warnings`, `error` and the file names that job wrote under
`artifacts`) and the input-meter rows (`levels`: `spl_db`, `target_db`, `error_db`,
`peak_dbfs`, `arrival_ms`, `snr_db`, `clipped`, `clip_retries` per job). What a job measured
lives in `levels` and in `qc` below, not in the journal: the journal is what happened, the
other two are what it was worth.

Statuses are `queued`, `running`, `completed`, `completed_with_errors`, `failed`,
`cancelling`, `cancelled`. A session that finished is `on_disk`: a restarted server reads the
run directories back, so a crash costs the progress stream, not the measurements.

`POST /api/sessions/{id}/cancel` stops between jobs and leaves the journal resumable - the
job that was mid-sweep goes back to `pending`, so `{"run_id": "...", "resume": true}`
measures exactly what never ran. Cancelling a finished run is `409`.

## The progress stream

```console
$ curl -sN -H "Authorization: Bearer $TOKEN" http://localhost:8033/api/sessions/ID/events
retry: 1000

id: 1
event: session_started
data: {"session_id":"ID","jobs":["L@mlp","R@mlp"],"jobs_total":2,"kinds":["ir"],"backend":"fake","profile":"default"}

id: 2
event: job_started
data: {"job":"L@mlp","channel":"L","position":"mlp","kinds":["ir"],"index":1,"jobs_total":2}

id: 3
event: job_done
data: {"job":"L@mlp","status":"done","spl":75.1,"peak":-18.0,"retries":1,"error":null}

id: 4
event: progress
data: {"done":1,"jobs_total":2,"percent":50}

id: 5
event: session_completed
data: {"status":"completed","counts":{"done":2},"duration_s":2.31,"ok":true,"warnings":[]}
```

* `id:` is the per-session sequence number, `1..`. Nothing is ever renumbered or reused.
* `Last-Event-ID` - the header a browser's `EventSource` sends on its own when it reconnects -
  resumes after that id; a client that is further behind than the ring holds gets exactly one
  `stream_truncated` frame and is expected to re-GET the session resource.
* a `: keepalive` comment goes out whenever a slice (`1 s`) passes with nothing to say, so an
  idle proxy will not drop the connection.
* the stream ends by itself after the terminal event - `session_completed`,
  `session_completed_with_errors`, `session_failed` or `session_cancelled` - which always
  carries the same `counts` as the session resource.
* if the process restarted, the first frame is a synthesised terminal event with
  `"replayed": true`, because the ring died with the old process but the journal did not.

The order is the contract: `session_started`, then per job `job_started` / `job_done` (or
`job_failed` / `job_skipped`) / `progress`, then exactly one terminal event. A job that
clips is retried inside the session (the retry count arrives in `job_done.retries`); a job
that still clips, or whose capture fails, is `job_failed` and the session ends
`completed_with_errors` if anything else got measured.

## Profiles, devices, plans

`GET /api/profiles` lists the stored rigs (`default` is the built-in reference rig and is
never on disk). `POST /api/profiles` takes `{"name": ..., "rig": {...}}` or the rig document
with a `name` at the top level; a channel or position named as a bare string is taken from
the reference rig, so `{"name": "home", "channels": ["L", "R"], "positions": ["mlp"]}` is a
complete profile. `replace: false` makes an existing name a `409` instead of an overwrite,
and `DELETE /api/profiles/{name}` removes one.

`GET /api/devices` opens the backend, lists what it sees, and closes it again: with
`--backend fake` that is the simulated UMIK-2 and Flex HT, with `--backend alsa` it is
`sounddevice.query_devices()` - which is how an operator finds the device names to put in a
profile. It never takes the device, so a front end may poll it while a run is in flight.

## Optimising, and reading the plan back

`POST /api/optimize` fits the measured sweeps of a finished session and writes a **plan**.
Its body is flat and every field but the session is optional: `session_id` (or `run_id`),
`smoothing`, `position`, `channels`, `target`, and the constraints - `max_filters` per
output, `cut_only`, `min_frequency_hz` / `max_frequency_hz`, `with_multisub` - plus the two
time-alignment fields (`delay_reference`, `delay_headroom_ms`: which output the delays are
measured from and the reserve on it, the same convention as
`minirew delays --reference`/`--headroom-ms` and `[delays]` in the config) plus `plots`
and the template: the current preset export inline as `template_xml` (what the console
sends), as a `template` path the server can already see, or as `template_preset` naming a
version in the preset store (`template_version` picks which one, default newest) so a plan can
say "preserve what is in the box now" without anybody pasting XML. A `target` may also name a
stored curve: anything the server can read as a curve file, including
`GET /api/history/target`'s ids. Everything left out comes from the server's own config, and
the constraints that actually ran come back in the answer, so a re-plan can be reproduced from
the plan itself.

It answers `201` with the plan document and the list of artefacts it wrote: `plan.json`,
`report.md`, `report.html`, the Flex HT preset, one REW-format text per channel, the
comparison plots, and the plan's own `meta.json`. The plan refuses to be written for a
channel it cannot fit, so the failure mode is an error envelope, never a half-applied
preset.

Read it back with `GET /api/plans` (newest first, with the constraint summary from
`meta.json`), `GET /api/plans/{plan_id}` (the stored `plan.json` plus its artefact rows),
and `GET /api/plans/{plan_id}/artifacts`.

**Every artefact row is content-addressed.** Each carries `sha256`, its 12-hex `digest`, and
a `download_name` with that digest in it (`flex-ht-settings-8149115b0379.xml`), so a preset
flashed last week is provably the preset this plan wrote. The bytes are served by
`GET /api/plans/{plan_id}/files/{path}` with `Content-Disposition: attachment` and a
`immutable` cache directive, and the artifact routes take an optional `?sha=`: give it the
digest you read earlier and a plan that has since been re-planned answers
`409 artefact_changed` instead of quietly serving different bytes.

**Verification closes the loop.** After loading the preset, measure the same seats again and
`POST /api/plans/{plan_id}/verify` with `{"session_id": ..., "channels": [...],
"tolerance_db": ...}`. Each row gets the measured RMS, the RMS the plan predicted, the RMS
measured after the preset, their deltas, and a `verdict` - `as-planned`, `better`, `worse`,
`no-fit`, `unverified` - where `tolerance_db` (the plan's own, or the request's) decides how
far measured-post-EQ may sit from predicted-post-EQ and still count as delivered. The record
is written to the plan directory and read back with
`GET /api/plans/{plan_id}/verification`, whose `latest` is what the console folds into the
plan's plot: measured, target, predicted post-EQ, and now *measured post-EQ* on one set of
axes.

## Quality checks, and the plot data

Every finished job carries a **QC verdict**, computed once in `src/minirew/server/quality.py`
and published in three places so a front end, a file and a script all agree:

* on the session resource as `qc` - one row per job with `status`, `verdict`, `note`,
  `suggested_level_dbfs`, `spl_db`, `target_db`, `error_db`, `peak_dbfs`, `snr_db`,
  `arrival_ms`, `noise_floor_dbfs`, `clipped`, `clip_retries`, `play_level_dbfs`, `warnings`
  and `error`, beside its `job`, `channel`, `position`, `kind` and `artifacts`; a channel
  that was planned but never measured still gets a row,
* on each `job_done` / `job_failed` event as `qc`, so a live table can update the row the
  moment its sweep ends rather than waiting for the session,
* on disk as `<run>/verdicts.json`, the whole table beside `summary.json`, `summary.csv`
  and `levels.csv` (published as session artefacts, so `minirew fetch` brings them with the
  run), while each job's own `meta.json` carries the same numbers next to the measurement.

The verdicts are `pending`, `running`, `ok`, `clipped`, `low-snr`, `no-signal`, `off-level`,
`failed` and `skipped` (`QC_VERDICTS`); every one that is not `ok` carries a `note` naming the
thing to do next ("trim this channel at the Flex HT (+3.2 dB) and re-measure", "connect the
measurement input"), which is what the console prints beside the verdict. The thresholds a
verdict is judged against are exactly the fields of `QcThresholds` - `min_snr_db`,
`level_tolerance_db`, `level_floor_dbfs`, `level_ceiling_dbfs`, `no_signal_dbfs`,
`clip_retry_step_db`, `max_clip_retries` - and each of them is a field of the rig document
itself (`min_snr_db`, `clip_retry_step_db` and `max_clip_retries` are already in
`rigs/ht52.toml`), so a room's limits travel with its rig.

`GET /api/quality-checks?session_id=ID` is the same rules as a standalone endpoint, for a
session that is already on disk and nobody is watching: `{session_id, count, checks, counts,
ok, failed, allowed}`, where `ok` is the verdict `minirew quality-checks` exits on
(`0`/`1`) and `failed` names the jobs and the notes. `--allow` on the CLI is the caller's
exemption list, applied to the same rows. The remote spelling of that command is this route
(§ [docs/cli.md](cli.md)).

`GET /api/sessions/{id}/plots/{job}?smoothing=1/6&points=800` returns the decimated curves
for one finished job: `magnitude` (`freqs`, `db`, `band_hz`, `points`) and `ir` (`t_ms`,
`db`, `peak_dbfs`, `arrival_ms`, `onset_ms`, `noise_floor_dbfs`, `samples`, `length_ms` - an
envelope in dB relative to the peak), that job's `qc` row, the `smoothing` actually applied
named among the `smoothis` the run stores, and the `sweep`, `kind`, `group`, `samplerate`,
`play_level_dbfs` and `warnings` behind them. Decimation (min/max per bucket, so peaks
survive) happens server-side: the browser is never asked to draw 96 000 points.

The target curve is **not** in this payload, and that is a decision rather than an omission:
the Measure tab draws what was measured, and what a room was aimed at belongs to a plan
(§ [Optimising, and reading the plan back](#optimising-and-reading-the-plan-back)), where the
target travels with a fingerprint of its own. A measured curve and a target curve drawn
together, with no plan between them, is how a target gets mistaken for a result.

Two files carry that table into the run directory, and both are session artefacts, so
`GET /api/sessions/{id}/artifacts/{path}` serves them and `minirew fetch` downloads them with
the run: `verdicts.json` is the whole QC table - the `qc` rows above, under `checks`, with
the `thresholds` that produced them and the same `counts`/`ok`/`failed` verdict the route
gives - and `summary.csv` is the level view an operator greps - `channel`, `position`, `spl_db`, `peak_dbfs`, `arrival_ms`, `snr_db`,
`clipped`, `clip_retries`, `warnings`. There is no separate CSV export route: the run
directory is the export.

## The store: history, notes, diffs and retention

Six kinds of artefact - `profile`, `calibration`, `target`, `preset`, `session`, `plan` - are
indexed in one SQLite file under the data dir (`--data-dir`, default `~/.local/share/minirew`;
§ [docs/data-store.md](data-store.md) for the layout and the migration rules), each row with an
id, a timestamp, an inputs hash and a note. The index is an index: the run and plan directories
stay where the CLI puts them, and `sync` reconciles the two, so a run made by `minirew measure`
on the box shows up in the same listing as one made over HTTP.

| route | what it does |
| --- | --- |
| `GET /api/history?kind=&since=&until=&search=&limit=` | every artefact, newest first |
| `GET /api/history/{kind}` | one kind (a console dropdown) |
| `POST /api/history/{calibration\|target\|preset}` | store an upload: `text`, `xml`, or `from_plan` |
| `GET /api/history/{kind}/{id}?detail=` | one entry plus what its kind can say (journal + QC for a session, meta + verifications for a plan, the whole version list for a preset) |
| `PUT /api/history/{kind}/{id}/notes` | set the note (`{"note": ""}` clears it) |
| `DELETE /api/history/{kind}/{id}?force=` | artefact and row; `409` for the active session, `409` for a session a plan cites |
| `GET /api/history/diff?kind=session\|plan&left=&right=` | the comparison; `&table=true` adds the text table |
| `POST /api/history/prune` | the retention policy, `dry_run: true` by default |
| `GET /api/history/{kind}/{id}/file` | a stored file, content-addressed name, `?sha=` honoured |
| `GET /api/history/stats` | counts, sizes, `schema_version`, where the store lives |

A `DELETE` of a session also drops it from the session hub's memory, so a deleted run answers
`404` on `/api/sessions/{id}` rather than serving a stale record. A session that holds the
device is refused with `409 session_running` and the `cancel_url` to use first.

The diff is the reason the panel exists: per job it reports level, arrival and spectral
deviation between the two sessions (a moved speaker shows in arrival - 1 ms is 34 cm of path -
a dying driver in level and response), and per channel for two plans which filters moved,
appeared or vanished. `POST /api/sessions` also grew `calibration`, the id of a stored mic
calibration to measure through instead of the one the profile names; the run's manifest records
the file, so an SPL figure says which mic file produced it.

## The box: device controls

Nine calls over six paths talk to the minidsp itself through a running **minidsp-rs daemon**
(`$MINIREW_MINIDSP_URL`: the daemon's unix socket `/tmp/minidsp.sock` when that file exists, else
`http://127.0.0.1:5380`), the local service that owns the USB stick - not to the sound card,
which is what `/api/devices` is about ([ADR 0004](adr/0004-minidsp-transport.md) Decision 1). They
are what the console's "the box" panel drives, and they are the same five decisions
`minirew device status|preset|source|master|label` makes from a shell; the page says which is which.

| route | what it does |
| --- | --- |
| `GET /api/device?device_index=&preset=` | everything in one call: identity and verdict, master gain/mute/preset/source, whether the box reports levels, which inputs it can be switched between, the book's preset of record, and that preset's outputs and labels |
| `GET /api/device/presets` | the slots the box reports, minirew's name for each, and which stored presets exist |
| `PATCH /api/device/presets` | `{"active": 2}` recalls a slot (**gated**); `{"names": {"3": "Night"}}` records names - minirew's own, the box has numbers only |
| `GET /api/device/sources` | the active input plus the selectable list, with `readable`/`changeable` and the reason when they are false |
| `PATCH /api/device/sources` | `{"source": "Usb"}` - enum name as serde writes it; refused on a box with no source table |
| `PATCH /api/device/master` | `{"gain_db": -20, "mute": true}`; the pair is a **single** `master_status` body |
| `GET /api/device/labels` / `PATCH /api/device/labels` | the preset's eight input and eight output names, and a rename that lands as a new **version** of the stored preset |
| `PUT /api/device/preset-of-record` | `{"preset": "den"}` - the pointer the labels and the output table are read from |

Every one of them requires the bearer token; there is no weaker "device" auth and no unauthenticated
status route. Three of the four writes are **gated** while [ADR 0004](adr/0004-minidsp-transport.md)
Decision 5's hardware checklist is unrun, and a refusal is a `403 device_write_gated` that shows its
work rather than a bare no:

```console
$ curl -s -X PATCH -H "Authorization: Bearer $MINIREW_API_TOKEN" \
       -H 'content-type: application/json' -d '{"gain_db": -20}' \
       http://localhost:8033/api/device/master
{"error":{"code":"device_write_gated","message":"writing to the device is switched off in this build:
 WRITES_ENABLED is False ...","status":403,"details":{"writes_enabled":false,
 "would_post":{"master_status":{"volume":-20.0}},
 "endpoint":"POST /devices/0/config",
 "cli_commands":["minidsp --url unix:///tmp/minidsp.sock gain -- -20"]}}}
```

`would_post` is the exact body the daemon would have received and `cli_commands` the same act in
`minidsp-rs`' own CLI, so a refusal is reviewable. `active_session` in the status payload is
non-null while a measurement is running, and a device write then is the same `409 device_busy`
the audio lock already returns - a sweep in flight and a gain change from the browser are not a
combination anyone should get to try.

What the box cannot report is answered as *unreported*, never as a zero: per-output gain, mute and
delay are not in the daemon's device list at all, so they come from the preset of record and are
labelled as the file's numbers (`read_from: "preset"`), and a box that reports no level meters
says `meters_reported: false` instead of showing silence. An input source on a Flex HT is the
honest no of the whole surface: upstream has no `Source::mapping` row for `hw_id` 31, so a write
would select `NotInstalled` silently rather than fail, and the API says so (`sources.reason`)
instead of offering the control. A Flex HTx (`hw_id` 32, which is what `minirew device probe` reports
for this repo's rig) *does* have that row - Analog, Toslink, Spdif, Usb, Hdmi - and gets a live
control, at either firmware.

`tests/test_server_device.py` runs all of this against a fake daemon that answers with
minidsp-rs' own JSON bodies, including the gate open, a Flex HTx with a real source table, and a
live session holding the box.

## The console

`GET /ui` serves a build-free single page out of the package - the profile editor, the run
panel with live SSE progress and QC verdicts, and the inline plots - and `/` redirects to
it. It is public like `/docs` is and can be turned off with `--no-ui` (or `[api] ui = false`).
`docs/web-ui.md` is its manual, including how CI checks it.

## Testing it

`tests/test_server_api.py` (auth, envelope, logging, system routes),
`tests/test_server_history.py` (the store over HTTP: two sessions and their plans listed,
diffed, annotated and deleted; state surviving a restart; presets, calibrations and prune),
`tests/test_server_sessions.py` (the lifecycle against a gated fake backend, so "live" means
live), `tests/test_server_sse.py` (event order and the ring), `tests/test_server_quality.py`
(the verdict rules and the `qc` table), `tests/test_server_plots.py` (decimation and the plot
payload), `tests/test_server_web.py` (the console is served, is self-contained and matches
the API) and `tests/test_server_routes.py` (devices, profiles, OpenAPI, the `serve` command)
all run in `scripts/ci/test.sh` - the same command CI runs, coverage gate included.
The console also gets a live smoke and a jsdom render check in `scripts/ci/web_check.sh`
(`make web-check`).
