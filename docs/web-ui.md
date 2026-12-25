# The web console (`minirew serve` → http://127.0.0.1:8033/ui)

Scope: the single-page console that ships inside the wheel - rig/profile editing,
measurement runs, live SSE progress, QC verdicts and inline plots. Ticket `mini-pep.2`.
For the API it drives, see [api.md](api.md) - in particular its
[quality-check section](api.md#quality-checks-and-the-plot-data), which is where the verdict
rules are written down.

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
`localStorage`, so later visits boot straight into the console. Only
`http://127.0.0.1` and `https://` origins get the "fill from the probe" button, because that
button reads `/api/devices` and a token over plain HTTP on a laptop hotspot is not a token.
The settings behind all of this (root, bind, port, token, `ui`) are in
[api.md](api.md#configuration).

## 2. The tabs

| Tab | What it is for | Keys |
| --- | --- | --- |
| **Rig** | Edit the profile: outputs, crossovers, target, sweep ranges, log ranges, level safety, QC limits, and the mic positions the Measure tab offers | `g` then `r` |
| **Measure** | Pick positions and start runs; watch sweeps arrive live; read the results | `a` all, `1`..`7` one output, `p` mlp, `s` subs, `g` then `m` |
| **Help** | The reference for the QC verdicts, without leaving the page | - |

`Esc` closes the toast tray. The shortcuts deliberately do nothing while a field has focus -
`1` has to be able to type a `1`.

## 3. Editing a profile

One row per physical output (seven on the Flex HT default), each with a kind
(speaker/sub/active), a DSP route, polarity, a delay budget, and the crossover the driver
gets. Below that: the target curve and smoothing, the channel sweep range, the log-sweep
ranges, the level-safety block (target/input peak, sweep duration/level, polarity flips,
averages) and the **quality-check limits** (peak floor, SNR floor, level tolerance, CLNR
floor, max taps, minimum fmax) which the server applies to every sweep - see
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
`no-signal`, `clipped`, `no-input`, each with the server's suggestion next to it
("lower input gain ~5 dB", "connect the measurement input"). The same verdicts appear in
the `qc` table of the session resource, in the CSV export, and in `verdicts.json`, so the
console is never the only place to see them - and
[api.md](api.md#quality-checks-and-the-plot-data) says where each number comes from.

Finished measurements are listed with the numbers that produced the verdict (peak, SNR,
fmax, taps, latency, CLNR, target error) and two inline plots - magnitude with the target
curve, and the impulse response - fetched from
`GET /api/sessions/{id}/plots/{job}?smoothing=1/6&points=800` and drawn by
`plot.js`. Decimation happens server-side; the browser is not asked to draw 96 000 points.

A run is not done when the bar fills: it is done when a terminal event arrives
(`session_completed`, `session_failed`, `session_cancelled`, `session_interrupted`) or, if
the stream died first, when the session resource says it is terminal. That is also why the
reconnect counter is visible - a dropped socket should look like a dropped socket, not like
a finished run.

## 5. Files, and why there is no build step

```
src/minirew/server/web.py        routes: /ui, /ui/, /ui/{name}, and / → /ui (302)
src/minirew/server/plots.py      GET /api/sessions/{id}/plots/{job}
src/minirew/server/quality.py    the QC verdict rules (shared with the CLI)
src/minirew/server/static/index.html   the document: rig editor + measure panels
                              api.js      token, JSON envelope, SSE client
                              rigform.js  the editor, built from the schema
                              plot.js     canvas magnitude + impulse plots
                              session.js  the live view (the SSE reducer)
                              ui.js       tabs, shortcuts, wiring
```

No framework, no bundler, nothing fetched from the internet at runtime - the console has to
work on a lab machine with no route outside, and it has to be debuggable with the browser's
own view-source. `tests/test_server_web.py` asserts the document references only assets that
ship beside it and contains no external URL.

## 6. Checking it in CI

```bash
make web-check                       # what the CI test job runs
scripts/ci/web_check.sh --no-render  # skip the jsdom half
```

Three layers, in `scripts/ci/`:

| Script | What it proves |
| --- | --- |
| `web_ui_smoke.py` | boots a real `minirew serve --backend fake` on a real socket, PUTs a seven-output profile, reads it back, starts a session, follows the SSE stream to the terminal event, and reads the plot data (44 checks) |
| `web_render_check.js` | runs the served page in jsdom against the payloads the smoke recorded: the editor renders all seven outputs, saving posts the rig, `a` starts a run, every frame reaches the live table, and both plots get stroked |
| `tests/test_web_js.js` / `scripts/dev/web_js_checks.js` | the scripts parse (`node --check`), the SSE reducer handles every event type the server sends, and `rigform.js` reads the real rig JSON |

jsdom is optional (`scripts/ci/jsdom_install.sh`, best effort): with it the render check
runs, without it the check reports SKIP. A runner with no network must not turn red over an
npm install.

## 7. Gotchas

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
