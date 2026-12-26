# The web console (`minirew serve` → http://127.0.0.1:8033/ui)

Scope: the single-page console that ships inside the wheel - rig/profile editing,
measurement runs, live SSE progress, QC verdicts and inline plots. Ticket `mini-pep.2`.
For the API it drives, see [api.md](api.md) - in particular its
[quality-check section](api.md#quality-checks-and-the-plot-data), which is where the verdict
rules are written down.  The console deliberately grows no settings of its own: it is a form
over the rig document and the plan document, and the rule that keeps it that way is
[ADR 0003](adr/0003-scope-and-settings-budget.md).

---

## 1. Open it

```bash
export MINIREW_SERVER_TOKEN=$(openssl rand -hex 32)   # or --token on the CLI
minirew serve --root ./runs --backend fake
```

Then <**http://127.0.0.1:8033/ui**> in a browser on the same machine. The document is also
at `/`, and `--no-ui` (or `[server] ui = false`) drops the routes entirely - an operator who
wants only the API gets only the API.

The token goes in the lock form the first time; the browser remembers it in
`localStorage` - per origin, and in clear text - so later visits boot straight into the
console. That is a fine arrangement on `http://127.0.0.1` and a poor one on a LAN address over
plain HTTP, where anyone who can see the traffic reads the bearer token and the stored copy
with it: serve it over TLS, or reach it through an SSH tunnel
([deployment.md](deployment.md#4-reaching-it-from-the-lan) has both, and the firewall rule).
`#token=…` in the address is the way to hand the console to a phone without typing on it - a
fragment is never sent to the server, never logged, and the page strips it out on load.
The settings behind all of this (root, bind, port, token, `ui`) are in
[api.md](api.md#configuration).

## 2. The tabs

| Tab | What it is for | Keys |
| --- | --- | --- |
| **Rig** | Edit the profile: outputs, crossovers, target, sweep ranges, log ranges, level safety, QC limits, and the mic positions the Measure tab offers | `g` then `r` |
| **Measure** | Pick positions and start runs; watch sweeps arrive live; read the results | `a` all, `1`..`7` one output, `p` mlp, `s` subs, `g` then `m` |
| **Help** | The reference for the QC verdicts, without leaving the page | - |
| **Optimise** | Fit the finished run, choose the constraints, download the plan / reports / preset / REW texts, and verify the result against the room | `5` with `Shift` |
| **History** | Everything the store holds (sessions, plans, presets, calibrations, target curves, profiles): read a row, annotate it, compare two of them, prune what is stale | `6` with `Shift` |

`Esc` closes the toast tray. The shortcuts deliberately do nothing while a field has focus -
`1` has to be able to type a `1`.

## 3. Editing a profile

One row per physical output (seven on the Flex HT default), each with a kind
(speaker/sub/active), a DSP route, polarity, a delay budget, and the crossover the driver
gets. Below that: the target curve and smoothing, the channel sweep range, the log-sweep
ranges, the level-safety block (target/input peak, sweep duration/level, polarity flips,
averages) and the **quality-check limits** (`min_snr_db`, `level_tolerance_db`,
`level_floor_dbfs`, `level_ceiling_dbfs`, `no_signal_dbfs`, `clip_retry_step_db`,
`max_clip_retries`) which the server applies to every sweep - see
[api.md](api.md#quality-checks-and-the-plot-data).

Buttons, top to bottom:

* **load** pick a saved profile (they live in `<root>/profiles/*.json`, and
  `GET/POST/DELETE /api/profiles` is the whole store);
* **new** / **save** / **save as** / **delete** - **saving is a `PUT` of the whole rig**, so a
  half-filled form really can break a profile; the panel says so, and a failed save leaves
  the form alone;
* **probe** reads `/api/devices` and puts the interface names in the output dropdowns;
* **defaults** refills the form from `reference.json` (or the operator config, if it
  declares outputs) - it does not touch the server;
* **measure** posts a session from the profile as it is on screen, unsaved edits included.

The rig fields are generated from the server's own JSON Schema
(`/openapi.json#/components/schemas/Rig`), so a field the API does not know is a field the
form cannot show. `tests/test_server_web.py` checks both directions of that claim.

## 4. Measuring, and what the verdicts mean

Pick positions (mlp is the default; the rig's own list comes from the profile), then
**Measure all outputs** or one row's button. The server returns a session id
immediately and the console opens `GET /api/sessions/{id}/events`.

Each live row carries a **QC verdict** as its sweep finishes - `ok`, `off-level`, `low-snr`,
`no-signal`, `clipped`, `failed`, each with the server's suggestion next to it
("trim this channel at the Flex HT (+3.2 dB) and re-measure", "connect the measurement
input"). The same verdicts appear in
the `qc` table of the session resource, in the CSV export, and in `verdicts.json`, so the
console is never the only place to see them - and
[api.md](api.md#quality-checks-and-the-plot-data) says where each number comes from.

Finished measurements are listed with the numbers that produced the verdict (`spl_db`
against `target_db`, `peak_dbfs`, `snr_db`, `arrival_ms`, `noise_floor_dbfs`, clip retries)
and two inline plots - the smoothed magnitude curve, and the impulse-response envelope -
fetched from `GET /api/sessions/{id}/plots/{job}?smoothing=1/6&points=800` and drawn by
`plot.js`. Decimation happens server-side; the browser is not asked to draw 96 000 points.

A run is not done when the bar fills: it is done when a terminal event arrives
(`session_completed`, `session_failed`, `session_cancelled`, `session_interrupted`) or, if
the stream died first, when the session resource says it is terminal. That is also why the
reconnect counter is visible - a dropped socket should look like a dropped socket, not like
a finished run.

## 5. Optimising, and what to do with the plan

Pick the measured run, set the constraints - filter budget per output, cut-only, the
frequency band, whether a sub pair shares one PEQ - and press **Run optimiser**. The
request is `POST /api/optimize`; the answer is a plan and the files it wrote, and the panel
fills in from the plan document, not from anything the browser remembered.

What the screen has to show, and what it refuses to guess about:

* **the constraints that actually ran** are echoed as chips (`4/output`, `cut-only yes`,
  `band 25-6k Hz`, `sub pair one PEQ`), read back out of the plan rather than out of the
  input boxes, so the numbers on the screen are the numbers the fitter saw;
* **what the plan costs**: total cut, total boost, how much of the gain cap that is, and the
  worst post-EQ RMS. A boost in a cut-only plan is shown as a boost - the row says which
  kind each filter is, because "-5.02 dB at 273 Hz" and "+2.5 dB at 44 Hz" are different
  decisions;
* **one card per channel**: trim, delay, RMS before and after, the channel's own band, the
  PEQ table, the plan's notes, and an inline plot of measured / target / predicted post-EQ;
* **the downloads** - `plan.json`, the markdown and HTML reports, the Flex HT preset, and one
  REW-format text per channel. Each button says what the file is (`Flex HT .xml`, `REW L`),
  and its tooltip carries the content-addressed name, the size and the digest
  (`flex-ht-settings-8149115b0379.xml`); clicking it hands the browser that URL and the
  server answers with `Content-Disposition: attachment`. Nothing is pasted into a textarea:
  a preset that has to be copy-pasted is a preset that will get truncated.

Then the honest part: load the preset, measure the same seats again, and press **Verify** on
that new session. The panel re-measures *against the plan* - measured, predicted, measured
post-EQ and the deltas - and gives each channel a verdict (`as-planned`, `better`, `worse`,
`no-fit`), which is folded into the same plot as a fourth curve. A plan is a promise about a
room; this is the console showing whether the room agreed.

The arithmetic (what a totals row means, which artefacts count as downloads, what a verdict
word maps to) is in `planview.js`, which touches no DOM so `scripts/dev/web_js_checks.js`
can assert it against the real JSON the server writes.

## 6. History: comparing this month with last month

The History panel is the store's face: one table of everything (`GET /api/history`), filtered
by kind, by date and by free text, each row carrying the timestamp, the size, the **inputs hash**
and the **note**. Per row: **open** reads the entry with its detail (a session's journal and QC
table, a plan's metadata and verifications, a preset's whole version list), **delete** removes
the artefact and its index row, and the note field writes the sentence only you know -
"moved the sub forward 10 cm", which is the difference between a stack of timestamps and a
maintenance log.

**Compare** takes two sessions (or two plans, and the dropdowns only offer the pairing that
matches the kind you are listing - a session with a session, a plan with a plan) and renders
the diff per job: level, arrival and response deltas with a `same` / `drift` / `changed` badge
and the reasons in words - `arrival +0.72 ms (+25 cm of path)` is a speaker that has been
nudged, `level -2.7 dB` with a response that dropped at the top end is a driver on its way out.
Every row stays on the table, including the ones that say `same`, because "nothing moved in the
three months since" is the answer you wanted. The same numbers are in `minirew history diff` and
in `GET /api/history/diff`, so the page, the CLI and a script agree.

**The store** fieldset is retention: the keep-last / keep-days policy, and two buttons - *prune
(dry run)* lists what would go and what is protected (noted, referenced by a plan, unfinished),
*apply it* deletes that list. Dry run first is not decoration: the entries it names are the
measurements behind a preset somebody may flash.

The panel adds no settings of its own; the policy fields are the two numbers of the documented
retention policy (§ [data-store.md](data-store.md#retention)).

## 7. The box: what the minidsp says about itself

The History tab carries a second fieldset, above the store listing, for the **device**: master
gain and mute, the preset slot that is live, which input is selected, and the stored preset's
input and output names. It is there rather than in its own tab because it answers the same question
the tab answers - *what do we know right now* - with the box added to the store.

Unlike every other panel it reads nothing until you ask: the first call is a live daemon call, so
the fieldset says *"Nothing read yet"* until you press **read the box**. What comes back is
`GET /api/device` whole - identity and verdict, master state, whether the box reports levels at
all, the book's preset of record and that preset's outputs and labels - and the panel adds no
opinions to it. Which slots exist, which inputs a box can be switched between, and whether a write
is allowed at all are the server's answers (and, behind it, upstream's tables); the browser holds
no list of source names, because a browser that guessed is how a control ends up writing a silent
zero.

Four writes, and they are deliberately uneven:

| control | endpoint | does it reach the box? |
| --- | --- | --- |
| **set gain** / **mute** / **unmute** | `PATCH /api/device/master` | yes, when the gate is open |
| **recall** a slot | `PATCH /api/device/presets` | yes, when the gate is open |
| **select** a source | `PATCH /api/device/sources` | only on a box with a source table - the select is *disabled* on a Flex HT, with upstream's reason beside it |
| **save as a new version** (labels) | `PATCH /api/device/labels` | never: a rename writes the store, the daemon has no label field |

Three of the four are refused while [ADR 0004](adr/0004-minidsp-transport.md) Decision 5's gate is
shut, and the refusal is shown as the server wrote it - the sentence, and the `minidsp ...` command
that names what would have been sent - not as a toast that says *failed*. That is the point of the
panel while the hardware checklist is unrun: it is a review of the write, not the write.

The input-source select is the control to read first on a Flex HT. It is empty and greyed, and the
sentence next to it explains that upstream has no source table for that box and that a switch would
silently select `NotInstalled`; the ticket that changes it is #664, and this page changes the day
it lands.

## 8. Files, and why there is no build step

```
src/minirew/server/web.py        routes: /ui, /ui/, /ui/{name}, and / → /ui (302)
src/minirew/server/plots.py      GET /api/sessions/{id}/plots/{job}
src/minirew/server/plans.py      POST /api/optimize, the plans and their downloads, verify
src/minirew/server/history.py    /api/history: the store's list/get/diff/prune + asset uploads
src/minirew/server/quality.py    the QC verdict rules (shared with the CLI)
src/minirew/server/static/index.html   the document: rig editor, measure and optimise panels
                              api.js      token, JSON envelope, SSE client
                              rigform.js  the editor, built from the schema
                              plot.js     canvas magnitude + impulse + comparison plots
                              planview.js what a plan means (totals, filters, downloads,
                                            verdicts) - arithmetic only, no DOM
                              session.js  the live view (the SSE reducer)
                              ui.js       tabs, shortcuts, wiring
```

No framework, no bundler, nothing fetched from the internet at runtime - the console has to
work on a lab machine with no route outside, and it has to be debuggable with the browser's
own view-source. `tests/test_server_web.py` asserts the document references only assets that
ship beside it and contains no external URL.

## 9. Checking it in CI

```bash
make web-check                       # what the CI test job runs
scripts/ci/web_check.sh --no-render  # skip the jsdom half
```

Three layers, in `scripts/ci/`:

| Script | What it proves |
| --- | --- |
| `web_ui_smoke.py` | boots a real `minirew serve --backend fake` on a real socket, PUTs a seven-output profile, reads it back, starts a session, follows the SSE stream to the terminal event, reads the plot data, then plans that run: every artefact downloads with a matching SHA-256, the Flex HT preset is handed to `minidsp.config_io.loads` and the inspector (a preset that does not parse is a preset that does not flash), a stale `?sha=` is refused, and a second measurement verifies the plan (65 checks) |
| `web_render_check.js` | runs the served page in jsdom against the payloads the smoke recorded: the editor renders all seven outputs, saving posts the rig, `a` starts a run, every frame reaches the live table, both plots get stroked, and the optimise panel renders its cards, its curve plots, its download row and a verification |
| `tests/test_web_js.py` / `scripts/dev/web_js_checks.js` | the scripts parse (`node --check`), the SSE reducer handles every event type the server sends, `rigform.js` reads the real rig JSON, and `planview.js` reads the real plan JSON (totals, cut-vs-boost rows, download rows, verdicts, the four-curve series) |

jsdom is optional (`scripts/ci/jsdom_install.sh`, best effort): with it the render check
runs, without it the check reports SKIP. A runner with no network must not turn red over an
npm install.

## 10. Gotchas

* **The token query parameter on the stream is not sloppiness.** `EventSource` cannot send
  headers, so `/events` accepts `?access_token=` and `auth_scheme = "query-token"`
  records that. The alternative - polling - throws away the live view.
* **The progress bar can legitimately stall.** Progress percentages come from the job
  journal, so a job that is between sweeps shows the last honest number, not a smoothed
  lie. If the stream drops, the console says so and keeps polling the resource.
* **A profile is the whole rig, every time.** There is no patch endpoint; the editor sends
  the complete document. Half-typed numbers are sent half-typed.
* **The plot endpoint is per job**, so a 402-job house plan is 402 requests if you open
  every card. That is deliberate: one payload per plot keeps each response small and
  cacheable, and the results panel only fetches what it renders.
* **`/events` is a long-lived connection.** If a proxy in front of the server buffers
  responses, the live view will look frozen while the run is fine - check the proxy's
  buffering setting before blaming the console.
* **No TLS here.** Bind loopback and use an SSH tunnel, or terminate TLS in a reverse proxy;
  the console will happily talk to either as long as it is same-origin.
