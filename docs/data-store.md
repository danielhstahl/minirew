# The store: history, presets and retention (`minirew history`)

Everything minirew makes is kept, and everything it keeps can be listed, annotated, compared
and eventually thrown away. That is the whole page. The rest of the docs describe a
measurement or a plan; this one describes where they live and how a month of them stays
navigable, because the interesting question about a rig is almost never *this* measurement -
it is **this measurement next to the one from last month**.

```
<data>/                                  --data-dir, default ~/.local/share/minirew
├── manifest.json                        schema version, what wrote it (the migration anchor)
├── index.sqlite3                        one row per artefact: id, time, inputs hash, note
├── calibrations/<id>.txt                mic calibrations (UMIK .txt / REW .cal), validated on upload
├── targets/<id>.txt                     target curves a plan may be fitted to
└── presets/<name>/                      Flex HT presets, one directory per name
    ├── meta.json                        the version list: file, sha256, when, note, provenance
    ├── 0001-1a2b3c4d5e6f.xml            every version kept, named after what it contains
    └── 0002-9f8e7d6c5b4a.xml

<runs>/                                  --root, default `runs` (or <data>/runs, see below)
├── <run-id>/                            a measurement session - the CLI's run directory, unchanged
│   ├── manifest.json, state.json, summary.csv, levels.csv, verdicts.json
│   ├── api.json                         what the API started it with (profile, kinds, request)
│   └── L@mlp/ir.npz, fr.csv, fr_1-6.csv, meta.json
├── profiles/<name>.json                 rig profiles
└── plans/<plan-id>/                     plan.json, report.md/.html, peq/, plots/, meta.json,
                                         verification.json, flex-ht-settings.xml
```

Two defaults worth knowing before the first `serve`:

* **`--data-dir`** (or `$MINIREW_DATA_DIR`, or `[api] data_dir`) defaults to
  `$XDG_DATA_HOME/minirew`, else `~/.local/share/minirew`, else `/var/lib/minirew` for a
  service account with no `$HOME`. Point it at a directory *and say nothing about `--root`*
  and the run store moves under it too (`<data>/runs`), which is what a single-directory
  installation wants.
* **If the data dir is not writable**, the store falls back to `<runs>/.history` and says so
  once in the log. A tool whose job is to keep measuring does not stop because a desktop
  login's `$HOME` is read-only; the dot-directory is invisible to the run scanners and to
  the CLI (`.` is not a legal first character of a run id).

## What an index row holds

Six kinds of artefact, one row each: `profile`, `calibration`, `target`, `preset`, `session`,
`plan`. Every row carries the same four things, and each exists because of a specific failure:

| column | why it is there |
| --- | --- |
| `id` | what you type to get it back (a run id, a plan id, a file name) |
| `created_at` | "last month's" is a query, not a directory listing |
| `inputs_hash` | *the same thing measured twice* has the same hash - if it does not, something upstream changed |
| `notes` | the sentence only you know: "moved the sub 10 cm forward", "this is the one with the buzzing woofer" |

Plus `path`, `size_bytes`, `updated_at` and a `meta` block (a session's status and job count, a
plan's totals and verification count, a preset's version list).

The index is an **index**, not a second copy: it points at the files the CLI already reads.
Every listing reconciles it with the filesystem, so `minirew measure` on the box, a run copied
in from a laptop, and `POST /api/sessions` all end up in the same table - and `DELETE` removes
the artefact *and* the row, so a deleted run cannot linger as a phantom.

The inputs hash is deliberately cheap: a session's hash covers its manifest, the API record
and each job's `meta.json`, and skips the bulk audio (`.npz`, files over 1 MiB). Hashing every
`ir.npz` on every listing would make the history slower than the measurement, and "same rig,
same seats, same settings" is a question about the description. A plan's inputs hash is
stronger, because `plan.json` already carries the digest of the measurements it was fitted to.

### Schema version and migrations

`<data>/manifest.json` records `schema_version` and which minirew wrote it, mirrored by SQLite's
`user_version`. `minirew.history.MIGRATIONS` maps a version to the DDL that reaches it, applied
in order on first open:

* a **older store** is migrated forward, and the migration is recorded in the `migrations` table;
* a **newer store** (`schema_version` ahead of this build) is refused with `store_unavailable`
  rather than half-read - the message says to upgrade minirew, not to delete anything.

## Listing it: `minirew history`

```console
$ minirew history list --kind session --since 2026-11-01
kind     id                          created                    size   inputs        note
-------  --------------------------  -------------------------  -----  ------------  -------------------------
session  run-2026-12-25-175921-cab   2026-12-25T17:59:21+00:00  667k   3f9b1506ab12
session  run-2026-11-02-091433-7f1   2026-11-02T09:14:33+00:00  671k   8641a42a0c9e  moved the sub forward 10cm
```

`--kind` (repeatable in `prune`, comma-separated in `list`), `--since`, `--until`, `--search`
(id, title, note or inputs hash) and `--limit` are the whole filter surface, and they mean the
same thing over `--remote`. `--root` and `--data-dir` say which store to read.

```console
$ minirew history stats
data dir /home/looprs/.local/share/minirew  (schema v1, 41 entries, 412.6 MiB)
runs     /home/looprs/.local/share/minirew/runs
kind         count  size     first                        last
-----------  -----  -------  -------------------------  -------------------------
session      28     401251k  2026-09-14T10:02:11+00:00  2026-12-25T17:59:21+00:00
plan         9      10432k   2026-09-14T10:31:02+00:00  2026-12-25T18:20:44+00:00
preset       2      8732k    2026-11-01T12:00:00+00:00  2026-12-25T18:22:03+00:00
```

`show`, `note`, `diff` and `prune` take the kind and the id:

```console
$ minirew history note session run-2026-11-02-091433-7f1 --note "moved the sub forward 10cm"
$ minirew history show plan plan-20261225-182041-3b1
$ minirew history prune --keep-days 90 --keep-last 10          # a dry run: it only reports
$ minirew history prune --keep-days 90 --keep-last 10 --apply
```

## Diffing: last month against today

```console
$ minirew history diff run-2026-11-02-091433-7f1 run-2026-12-25-175921-cab
session run-2026-11-02-091433-7f1 -> run-2026-12-25-175921-cab: changed (changed=1, same=5)
job     level dB  arrival ms  response dB  verdict  why
------  --------  ----------  -----------  -------  -------------------------------------------------
L@mlp      -2.7       +0.72        +6.1    changed  level -2.7 dB; arrival +0.72 ms (+25 cm of path)
C@mlp      -0.3       +0.01        +0.4    same
Sub@mlp    +0.1       +0.02        +1.2    same
```

Three numbers per job, never one blended score, because the three failures are three different
visits to the rig:

| number | read from | a big value means |
| --- | --- | --- |
| `level dB` | `spl.spl_db` in the job's `meta.json` | the amp trim moved, the mic distance changed, or a driver is losing output |
| `arrival ms` | the impulse's flight time, also printed as centimetres of path | **the speaker moved** (1 ms is 34 cm) |
| `response dB` | RMS of `right − left` on the smoothed curves, over the frequencies both cover | the room or the driver changed shape; the peak's frequency says where |

A row is `same` under the tolerances (1 dB, 0.5 ms, 3 dB rms by default, all three
overridable), `drift` past them, `changed` past the break thresholds (4 dB, 2 ms, 8 dB).
`--kind plan` diffs two plans instead - which filters moved, appeared or vanished, and how
`filters / total_cut_db / worst_rms_after_db` moved - and a filter within 5 % of its own
frequency counts as *the same filter that moved*, which is the difference between a real
change of plan and a re-fit that rounded differently.

`--fail-on-change` makes the diff an exit code (`1` when it is not all `same`), so a nightly
check can catch the sub that drifted while nobody was listening.

The same thing is a JSON payload (`--json`, or `GET /api/history/diff?kind=session&left=&right=`)
with one row per job plus a summary, and it is what the console's **History** panel renders.

## Retention

`prune` answers one question per entry: does anything protect it?

* `--keep-last N` (default 10) - the newest N of every kind are always kept, however old;
* `--keep-days D` - anything younger than D days is kept; older entries go;
* **noted** - an entry with a note is kept (`--no-protect-noted` says otherwise);
* **referenced** - a session a stored plan was fitted to is kept, because deleting it deletes
  the evidence behind a preset somebody is about to flash (`--no-protect-referenced`);
* **unfinished** - a run whose journal still has pending jobs is a resume, not history.

Without `--apply` nothing is deleted, and the output is the plan: what would go, what is
staying and why. `--force` overrides the protections in both halves (the plan and the delete).
`DELETE /api/history/{kind}/{id}` refuses a protected session for the same reason and says the
same thing; `?force=true` is the override.

A prune of a server that is measuring right now never touches the session holding the device -
the server knows that from memory, not from the journal.

## Presets, calibrations and target curves

Three artefact kinds arrive from outside and used to have nowhere to live but a path on
somebody's laptop:

* **mic calibrations** - uploaded (or `POST /api/history/calibration`) and validated by the
  same parser the measurement path uses. A session can then be started with
  `"calibration": "umik-lab"` instead of a file path, and the run's `manifest.json` records the
  file that turned a reading into an SPL figure.
* **target curves** - the file flavour of `target: "flat" | "harman"`, parsed and fingerprinted
  on upload, downloadable by name.
* **Flex HT presets** - a name with a version list. Each save keeps its own file, named after
  its own digest (`0002-9f8e7d6c5b4a.xml`), so a download cannot be confused with the version
  that replaced it. `POST /api/optimize` accepts `template_preset` (and optional
  `template_version`), which is how "plan onto the preset the box is actually running" is said
  without pasting a megabyte of XML - and the plan keeps a copy of the template it used beside
  itself (`template-source.xml`), so a preset can be re-stored from the plan that consumed it
  (`from_plan`).

Uploads are for those three kinds only, and the API says so: a profile is a rig
(`POST /api/profiles`), a session is something you measure, a plan something you optimise.

## Over HTTP

Everything above is also the API, which is what the console's **History** panel drives:

| route | what it does |
| --- | --- |
| `GET /api/history?kind=&since=&until=&search=&limit=` | the listing, newest first |
| `GET /api/history/stats` | counts, sizes, the schema version, where the store lives |
| `GET /api/history/{kind}/{id}` | one entry, plus a `detail` block its kind can supply |
| `PUT /api/history/{kind}/{id}/notes` | set or clear the note |
| `DELETE /api/history/{kind}/{id}` | artefact and row; `?force=true` overrides the protections |
| `GET /api/history/diff?kind=&left=&right=` | the comparison (`&table=true` adds the text table) |
| `POST /api/history/prune` | the retention policy; `dry_run` defaults to `true` |
| `POST /api/history/{calibration\|target\|preset}` | store an upload (`xml`/`text`/`from_plan`) |
| `GET /api/history/{kind}/{id}/file` | the stored file, content-addressed name, `?sha=` checked |
| `DELETE /api/history/{kind}/{entry_id}/versions/{version}` | drop one preset version |

`GET /api/version` advertises `history.entry_kinds`, the schema version and the data dir, so a
client can check what it is talking to before it relies on the shapes.

## How this is tested

`tests/test_history_store.py` (the store: data-dir defaults and the fallback, index
migrations and refusal of a newer schema, scanners, retention, preset versions),
`tests/test_compare.py` (the diff maths: level, arrival, spectral deviation, plan filter
matching), `tests/test_server_history.py` (the acceptance shape: two sessions and their plans
listed, diffed, annotated, deleted; state surviving a restart; prune over HTTP), and
`tests/test_cli_history.py` (every subcommand against local directories and against a live
server). The console's panel is exercised by the render check with the rest of the page
(§ [docs/web-ui.md](web-ui.md)).
