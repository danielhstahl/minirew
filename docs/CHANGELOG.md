# Changelog

All notable changes to `minirew` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). One deliberate deviation:
**every release section carries at least one of `### Added`, `### Fixed` or `### Breaking`**,
because a release that cannot say what it added, fixed or broke is not ready to tag. That rule
- plus the version bump, the `X.Y.Z` form and the tag - is enforced by
[`scripts/ci/release_check.sh`](../scripts/ci/release_check.sh) and by
[`tests/test_release_flow.py`](../tests/test_release_flow.py).

Two rules that are easy to get wrong and are checked, not assumed:

* **The version has one source**: `[project] version` in
  [`pyproject.toml`](../pyproject.toml). `minirew.__version__` reads it back through
  `importlib.metadata`, so a literal `__version__ = "…"` anywhere under `src/` fails the gate.
* **A tag is `v` + that version.** `v1.2.0` is a release, `v1.2.0-rc1` is a pre-release
  (GitHub pre-release, never PyPI), `v1.2.0-dryrun` rehearses the release and publishes
  nothing. The whole procedure - branch, bump, changelog, tag, publish - is
  [docs/ci.md §5](ci.md#5-releases-versioning-the-changelog-and-the-tag).

New work goes under `[Unreleased]`; the release commit turns that heading into
`## [X.Y.Z] - YYYY-MM-DD` and bumps `pyproject.toml` in the same commit, so the changelog
entry and the version bump are the two things the gate looks for in the commits since the last
tag.

## [Unreleased]

### Added
* **Doctor checks the pin, and the epic is proved in one place (`mini-hv3`, the epic close).**
  Nine children delivered the pieces of a robust setup - the pins, `minirew doctor`,
  `make bootstrap`, the workflow hygiene, the audit, the self-installing after-commit run, the
  dev container - and the seams between them were still open. The one that mattered:
  `mini-hv3.1` pinned `.python-version` and `scripts/setup/bootstrap.sh` warns when `.venv` is
  built on something else, but `minirew doctor` - the command every runbook points at for "is
  this box ready" - printed the running interpreter as a detail and called the row `ok` either
  way, so a box on 3.14, which no CI job has ever run, said *ready to measure*. Doctor now has a
  twelfth check, **`interpreter`**, that compares the running interpreter with `.python-version`
  and `warn`s with the `uv python install` that fixes it; it is `skip` on the CI matrix legs,
  which name their own interpreter through `$UV_PYTHON` on purpose, and it never fails a run,
  because an off-pin interpreter is a box to fix today, not a sweep that will lie. The second
  half is [`tests/test_setup_epic_acceptance.py`](../tests/test_setup_epic_acceptance.py), which
  walks the epic's five numbered problems and its four constraints in one place - the pin read
  by doctor as well as by CI, bootstrap delegating to the doctor and the hook installer and never
  running `sudo`, the heartbeat naming HEAD, both measurement workflows triggering on every
  commit and pull request and staying reproducible through `make ci`/`cov`/`bench`, and every
  gate of the epic having both a test and a line in [docs/ci.md](ci.md). Counted prose about
  doctor's checks is now checked too (`docs/cli.md`, `README.md`), so the list cannot drift from
  the registry.
* **Diff coverage and benchmark deltas, on the pull request (`mini-hv3.9`).** Both measurement
  jobs gated and said nothing: the coverage job failed the package below 85 % and the benchmark
  job failed a case more than 20 % slower, and every number a reviewer would have wanted - does
  this patch test its own code, which case got slower, has it been getting slower - was in an
  artifact or in a log nobody reopens. `scripts/ci/coverage_report.py` (== the step
  `scripts/ci/coverage_report.sh`, and `make cov`) reads `coverage.xml` plus the diff against
  the base ref and prints one block: the package total against the floor, the files with the
  most uncovered lines, and **diff coverage** - of the lines this patch adds that coverage could
  measure, how many ran, naming the ones that never did. The floor is *reported* there, not
  re-gated (test.sh still owns it), and `--fail-under-diff <pct>` is the one thing it can fail
  on - an opt-in patch gate a branch can adopt without touching the 85 % package floor.
  `scripts/ci/bench_report.py` adds the two things a pass/fail gate cannot say: the cases between
  10 % and the 20 % gate, printed as a WARNING on a green job, and a trend, from each run's
  per-case medians appended to the committed `benchmarks/history.json` (last 30 runs, refreshed
  by `make bench`, uploaded by the job). It never fails a job - `compare.py` remains the only
  gate, and its 20 % is unchanged. Both blocks go to stdout, are *appended* to
  `$GITHUB_STEP_SUMMARY` (one file, every step), and are posted as one PR comment each - found by
  marker and edited in place, so forty pushes make one comment. Least privilege:
  `pull-requests: write` is set on exactly those two jobs and nowhere else, and with no token
  (which is what a fork gets) `scripts/ci/pr_comment.py` prints which condition was missing and
  leaves the block in the summary; both steps run `if: always()`, so the red run - the one
  somebody needs the number on - still carries the block. The `local` runner in
  `scripts/ci/run_all.sh` now follows that rule too (it used to stop at the first failing step),
  and starts each job's `.ci/logs/<job>.summary` empty so a rerun prints this run, so `make ci`
  shows locally what the job would have published. `tests/test_ci_reports.py` renders both from
  committed fixtures and a throwaway git repo, no network and no GitHub. And `tests/conftest.py`
  now scrubs `$GITHUB_STEP_SUMMARY` for the whole suite: half of `test_ci_contract.py` runs
  `scripts/ci/*.sh` for real, and a suite started from inside a job was appending its planted
  audit fixtures - including a `**FAIL**` advisory table - to that job's own run summary.
  **[docs/ci.md §4.8](../docs/ci.md#48-what-the-jobs-tell-you-on-the-pull-request-diff-coverage-and-the-benchmark-trend)**.

* **A dev container that matches CI (`mini-hv3.8`).** A laptop, the measurement box and a
  GitHub runner differed in exactly the ways that make a failure hard to reproduce - the
  PortAudio/ALSA libraries, node + jsdom for the console render check, uv itself, and whether an
  act/act-mcp runner can reach docker or `/dev/snd` at all - and `deploy/container/Containerfile`
  built the runtime image and nothing else. `deploy/container/Containerfile.dev` is the
  development half: the `.python-version` interpreter, uv at bootstrap's pin (same installer
  sha256), node 20, `act` + the `docker` client, git/curl/make, `libportaudio2` and the ALSA
  utils, with the CI `env:` block baked in and both lock files warmed at build time; no sudo and
  no `.venv`, so nothing can be installed into the box that CI would not have. `.devcontainer/devcontainer.json`
  builds it, opens the checkout as `dev` (in `audio` and `docker`) and runs `make bootstrap` on
  create, with the `/dev/snd` and docker-socket mounts kept opt-in and their act caveats written
  next to them. The versions are cross-checked, not duplicated:
  `tests/test_dev_container.py` reads `.python-version`, the `ci.yml` matrix and `setup-node`
  version, `[tool.uv] required-version`, bootstrap's uv pin and `package.json`'s `engines` floor
  and refuses a container that pins anything else - or whose two copies of a version disagree.
  `make devcontainer-check` (`scripts/ci/dev_container_check.sh`) builds the image and proves
  `make bootstrap`, `make lint` and `make quick` pass inside it against a copy of the checkout
  (your host `.venv` cannot be what passed, thanks to the new `.dockerignore`), and skips out loud
  where there is no container engine. And `scripts/ci/run_all.sh --list` now says so when an
  `act` runner has no engine to run jobs on, instead of letting act discover it later.
  **[docs/ci.md §3.1](../docs/ci.md#31-the-dev-container-a-box-that-already-has-what-the-jobs-need)**,
  [docs/deployment.md §7.1](deployment.md).

* **The dependency audit, and a pinned jsdom for the render check (`mini-hv3.4`).** Nothing in
  this repository looked at the dependency tree for known vulnerabilities, and the one
  network-dependent step of the test job installed an unpinned `jsdom` - so the check that proves
  the console still paints could change behaviour between two identical commits.
  `scripts/ci/audit.sh` (== `make audit`) exports the locked set with
  `uv export --frozen`, runs it through pip-audit, looks each advisory up at osv.dev for the
  severity pip-audit does not report, prints a per-advisory table to the log and
  `$GITHUB_STEP_SUMMARY`, uploads the raw report and the verdict as artifacts, and exits non-zero
  on an unexpired high or critical advisory - an advisory whose rating could not be read fails
  too, because "the service was busy" is not a clean bill of health. Exceptions live in the
  committed `.ci/audit-ignore.toml`, each carrying an id, a reason and an expiry date; an expired
  exception, a stub reason, or an exception that matches nothing fails the run with its reason
  printed, so the ignore file cannot quietly become a mute button. The verdict itself is
  `scripts/ci/audit_report.py` and a saved report replays offline with `--report`. It runs from a
  new `.github/workflows/security.yml` - one thin Audit job, same pinned actions, one
  `bash scripts/ci/audit.sh` step - on every commit *and* weekly, because an advisory is normally
  published after the commit that pinned the version; the coverage job and the benchmark job are
  untouched and pinned step-for-step so an audit job cannot quietly stand in for either. And the
  render check now installs from committed `package.json` + `package-lock.json` with `npm ci`
  (jsdom 29.1.1, `lockfileVersion` 3), the installed tree cached in `ci.yml` keyed on
  `hashFiles('package-lock.json')`, second run a no-op, still exit 0 with npm or the registry
  missing - it just says out loud which half it skipped. Guard tests run the script for real: a
  planted high advisory, an expired exception, an unused one and a stub reason all refuse to go
  green. Documented in [`docs/ci.md` §4.5-§4.6](ci.md#45-the-dependency-audit-a-pin-is-only-as-safe-as-the-advisory-against-it).

* **Hardened workflow files: per-job timeouts, SHA-pinned actions, a retrying install
  (`mini-hv3.3`).** Three ways a green tree could still waste a runner or lie about what ran, all
  closed at once. Every job in `.github/workflows/ci.yml`, `benchmark.yml` and `release.yml` now
  declares `timeout-minutes` (lint 10, test 30 per matrix leg, deploy 15, benchmark 30, release
  and PyPI 20 - a little above the observed wall clock) instead of inheriting GitHub's 360-minute
  default, so a hang is a red X that names its last step rather than six hours of silence. Every
  `uses:` is now a full commit SHA with its release in a trailing comment
  (`uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262  # v4.4.0`), because a
  floating `@v4` is a pointer upstream can move and the version that runs would change with no
  diff here. And `uv sync --frozen` is retried - three attempts, linear backoff, each attempt
  printed - inside `scripts/ci/uv_env.sh` rather than as a YAML step, so local, `act` and the
  hosted runner all retry identically and the workflow keeps its no-logic rule; the two refusals
  no retry can fix (a missing pinned interpreter, a stale `uv.lock`) are named and not retried.
  The knobs are `UV_SYNC_ATTEMPTS` and `UV_SYNC_RETRY_DELAY`. The whole set is refused by new
  guard tests in [`tests/test_ci_contract.py`](../tests/test_ci_contract.py) - a job without a
  timeout, a `uses:` at a mutable ref, a pin without its version comment, a table row in
  [`docs/ci.md`](ci.md) that disagrees with the YAML - plus retry tests that run it against a
  fake `uv` that fails its first call. Documented in
  [`docs/ci.md` §4.2-§4.4](ci.md#42-the-action-pins-a-job-runs-a-commit-not-a-moving-tag).

* **`make bootstrap`: one command from a bare clone to a green test run (`mini-hv3.5`).** Setting
  this box up was four manual steps across two documents - `apt install libportaudio2`, `uv sync`,
  `make hooks`, then discovering the rest by failure - and each one was a different person's first
  afternoon. `scripts/setup/bootstrap.sh` is those steps in the order that works: it reports the
  platform and the plan before doing anything, checks the prerequisites and prints the exact
  `apt`/`dnf` line for what only you can install (it has no `sudo` and wants none, and a missing
  `libportaudio2` is a warning because the fake backend needs no sound card), installs uv at a
  pinned version but only after the installer's sha256 matches the pin in the script, builds
  `.venv` through `scripts/ci/uv_env.sh` - so `uv sync --frozen`, or the pip fallback on stderr
  when uv cannot be had - installs the act-mcp hook through `install-hooks.sh --status`, runs
  `minirew doctor` (skipped by name when the tree predates it), and ends with `make quick` plus one
  verdict line saying what is ready, what needs a password or hardware, and what to run next.
  `--dry-run` prints the plan and the read-only checks and writes nothing; `--offline` refuses every
  step that needs the network; `--yes` is the unattended form; a second run changes nothing on
  disk. [`tests/test_bootstrap.py`](../tests/test_bootstrap.py) drives all of it against a throwaway
  clone in a temp HOME with a stub `curl` as a network tripwire - no root, no network, no sound
  card - and [`docs/ci.md` §4.1](ci.md) says which parts of CI the command covers and which stay
  with `make ci`.

* **`minirew doctor`: one command that says whether this box is ready to measure (`mini-hv3.2`).**
  Until now the answer was [docs/quickstart.md](quickstart.md) plus a failure - the sweep that
  died on `PortAudio library not found`, the rig file naming a microphone that was never
  plugged in, the calibration path pointing at a file on another machine, the Flex HT the
  daemon could not open because `99-minirew-minidsp.rules` never made it into
  `/etc/udev/rules.d`. Eleven checks now ask those questions up front - package (version,
  editable or wheel), config (which file won the `-c` / `$MINIREW_CONFIG` / `minirew.toml`
  race, and does it validate), rig (which of the four sources a run would use), audio stack,
  devices (does each configured name exist at the configured rate, and what were the nearest
  names that do), calibration file (exists and parses, or what it covers), the minidsp-rs
  daemon, the udev rules (installed, and current), the run store (writable, and how much room
  is left in it), a named control API (up, and does the token work), and the act-mcp
  post-commit hook. Each row is `ok`/`warn`/`fail`/`skip` with the reason and the command that
  fixes it; exit is `1` on any `fail` so a shell loop can gate on it, and `--strict` makes the
  warnings gate too. The clause that makes it usable everywhere is that a check with no
  hardware to ask reports `skip` and says what would have made it run - so on the fake
  backend, in a container, on a laptop, `minirew doctor` and `minirew --json doctor` name all
  eleven rows and exit `0`, and `scripts/ci/test.sh` now runs it as its last step for exactly
  that reason. New module [`src/minirew/setup_checks.py`](../src/minirew/setup_checks.py)
  (one small function per check, each taking the `DoctorContext` that carries its own `/sys`,
  `/dev`, `/etc/udev/rules.d` and environ - which is how the failure states are testable at
  all), `cmd_doctor` in the CLI, the checks in
  [docs/cli.md § doctor](cli.md#doctor-is-this-box-ready-to-measure), and
  `tests/test_setup_checks.py`.

* **§5.1 of the quickstart: gain staging, the one setup step with no button.** The page already
  promised "set the amp gains so the mic sees about 75 dB" and then never said which knob that was or
  what happens if you leave the job to the trims - which matters on sensitive speakers behind a
  high-power amp, where the device is perfectly content to hold the level down with −10 dB of trim on
  every output (`TrimLimits` is −40 … +15 dB in 0.5 dB steps, and `minirew trims` calls that
  *all reachable*). The new subsection says the coarse work belongs to the amp and the fine work to
  the trims, why a trim is only meaningful relative to the play level it was measured at (so
  `--level` is not a volume knob), and the three bills a hot stage sends later: the margin that lives
  in a trim a preset switch can zero, the signal-path head-room the sub bus is already spending
  (ADR/optimizer's own worked example, +2.74 and +6.94 dBFS), and the hiss of a small signal into a
  high-gain amp - plus the two rig-shaped cautions, do not ear-balance a consolidated sub pair, and
  MSO's `sub_trim + 10 dB` convention has to be reconciled with any master re-staging. It also names
  the convention the page rests on (-20 dBFS ⇒ 75 dB ⇒ 0 dBFS ≈ 95 dB SPL at the seat) and the rival a
  high-power amp is usually aligned to (-20 dBFS ⇒ 85 dB, 0 dBFS ⇒ 105 dB SPL, the LFE's 115 dB peak),
  with the advice that the second stage is repaired by playing the probe at −30 dBFS rather than by
  attenuating the amp - per run with `--level`, or per channel with `sweep = { level_dbfs = -30 }` so
  §6 and §11 measure at the level §5 solved at - and the measured price of that, 10 dB of SNR (the
  fake's `snr` column: 57.0 → 47.0 dB). `scripts/ci/quickstart_check.sh`
  replays it as step **07b** (a rig played 10 dB hot: `off-level` verdicts, exit 1 with the gate, and
  a feasible all-negative trim solve), so the page's central claim - that nothing here complains about
  a badly staged rig - is a tested statement, and the replay is now 18 steps.

* **A verdict for this box on its old firmware (`flex_htx_legacy_firmware`).** Upstream keyed
  `(32, 113)` as `FlexHtx` until commit `5c5d91be` and keys `(32, 115)` today, so a Flex HTx still on
  the firmware its 2024 presets came from is `Generic` to a current `minidspd`: same hardware, one
  flag away from working, and *not* the "not this project" refusal it used to fall into. It sits
  between `flex_htx` and the two Flex HT verdicts, says why it is legacy and that a firmware update
  retires the flag, and counts as Flex-family so `minirew device probe` reports it instead of
  shrugging at it.

* **The whole calibration in one test, and the map that says where each clause lives
  (`mini-pep`).** `tests/test_remote_control_acceptance.py` performs the epic's sentence once,
  against a live `minirew serve` on a real socket with the simulated room: put the reference
  rig's seven-output profile, start the session, follow the SSE stream to its terminal event,
  read the decimated magnitude and IR for every output, check what each sweep was worth,
  optimise all seven, download the Flex HT preset and hand it to `minidsp.config_io` (trim,
  delay and PEQ compared against the plan, slot by slot), verify the plan against a second
  measurement, read the store, then read the same story from a shell with `--remote --json`
  and `fetch` it into a local run store. Its last three classes are documentation guards: a
  route the docs name has to be a route the server advertises, a field name the map puts in
  backticks has to be a field the flow received, and every number and citation in the map is
  recomputed. The map is [`docs/remote-control.md`](remote-control.md), now the epic's front
  door, and `src/minirew/server/device.py::route_inventory` is why it can say "nine calls over
  six paths" without anyone having to remember it.

* **The box itself: gain, mute, presets, source and labels (`mini-pep.7`).** `minirew device`
  grew `status`, `preset`, `source`, `master` and `label`, and `/api/device` grew to nine calls over six
  paths, which is what the console's new "the box" fieldset drives - `GET /api/device` (identity, verdict, master state,
  sources, the preset of record and its labels in one call), `GET|PATCH /api/device/presets`,
  `GET|PATCH /api/device/sources`, `PATCH /api/device/master`, `GET|PATCH /api/device/labels` and
  `PUT /api/device/preset-of-record`. What the box cannot report stays unreported rather than zero:
  per-output gain, mute and delay are not in the daemon's device list, so they are served from the
  preset of record and labelled `read_from: "preset"`, a box that reports no meters says
  `meters_reported: false`, and an input source on a Flex HT is answered with upstream's own
  reason (`Source::mapping` has no row for `hw_id` 31, so a write would select `NotInstalled`
  silently) instead of a control that would lie. Renaming a port is the one write that needs no
  box, no gate and no permission: it appends a **version** to the stored preset
  (`minirew.history.PresetStore.set_labels`) with a note naming every rename, which is what makes
  a port rename a maintenance-log entry rather than a silent overwrite of a file. Device writes
  remain gated: a refusal is a `403 device_write_gated` carrying `would_post`, the daemon endpoint
  and the `minidsp ...` command, the CLI exits `2` and prints the same, and a write attempted while
  a session is running is the `409 device_busy` the audio lock already uses.
  [ADR 0004](adr/0004-minidsp-transport.md) carries two amendments (the label decision, the budget
  sentence), `data/upstream/` now vendors `protocol/src/source.rs` so the source table is evidence
  rather than a transcription, and [docs/api.md](api.md) / [docs/cli.md](cli.md) /
  [docs/web-ui.md](web-ui.md) document the surface.

* **One delay convention for the plan and the delay table (`mini-lu3`, the epic close).**
  `minirew optimize` now takes `--delay-reference CHANNEL` and `--delay-headroom-ms MS`, the twins
  of `delays --reference`/`--headroom-ms`, and both fall back to a new `[delays]` config section
  (`reference`, `headroom_ms`; the default reserve is the recorded rig's 12 ms). Before this the
  plan always timed to whichever output arrived first - on the reference rig's layout that is the
  centre, while the rig's own REW notes aligned to the left - so `optimize` and `delays` disagreed
  by a constant on every output and nothing said which convention a plan had used.
  `plan.json` now carries a `minirew-timing/1` block (reference, seat, reserve, who named what,
  whether anything was clamped, the merged pair's applied relative delay), `report.md` prints it
  under `## Time alignment`, and `POST /api/optimize` takes `delay_reference`/`delay_headroom_ms`
  so a remote plan under a convention is the same plan. Refusals, as usual, are one line and exit 2:
  an unknown reference speaker, a negative reserve, or a timing knob on `--from-rew` (a REW export
  has no impulse response to time).
* **The epic's deliverable, proved in one place (`tests/test_optimizer_epic_acceptance.py`).**
  One 5.2 session on the fake backend, then the epic sentence clause by clause: every output gets
  all five decisions (PEQ, delay, trim, crossover, predicted post-EQ curve) in one document; the
  Flex HT constraints hold on the whole plan at once (ten filter slots per output, every filter
  inside the declared ranges, cut-only, the summed budgets, the LR4 plan with the centre at its own
  corner, the head-room budget walking every stage of every output); and the two delay surfaces are
  shown to be the same arithmetic given the same convention - including the sub legs, which match
  only when `delays` is handed the pair the plan solved, which is the point of that rule.

* **Signal-path head-room (`mini-lu3.10`).** `minidsp/headroom.py` budgets what a plan does to the
  digital level on every output of a Flex HT preset - source level through bass management, the sub
  merges, the PEQ cascade and the output trim - against a clip guard and a configured margin. Every
  output publishes both summing models (uncorrelated and in phase, the two bounds
  `docs/bass-management.md` §6 has always printed) because 7 dB between them is too much to guess,
  plus the per-knob adjustments that would buy the margin back, in the order the operator would
  really make them (PEQ boosts, the LFE's +10 dB, one bass-bus leg, the trim last) and with what
  each one costs. `minirew xml write` runs it before writing and **warns** by default - a level over
  budget is often the room's gain structure, not the plan's fault, and the reference rig's own preset
  is over 0 dBFS worst-case on two outputs - with `--refuse-on-headroom` / `[headroom].mode =
  "refuse"` and `[headroom].refuse_margin_db` as the opt-in gate; `WriteReport.headroom` is the whole
  budget and `minirew optimize` publishes it in `plan.json` as a `minirew-headroom/1` block, which
  the markdown report prints as a table. Worked example (the vendored rig, whose `−9.30`/`−5.09`
  MSO trims become `+0.70`/`+4.90` device gains once the LFE is paid its `+10 dB`) in
  [docs/optimizer.md § signal-path head-room](optimizer.md#headroom). Five new settings in one new
  `[headroom]` section, with ADR 0003 Decision 3 amended; ADR 0002 carries the refusal-policy
  amendment next to its head-room decision.

* **The interpreter, uv and the lock are pinned (`mini-hv3.1`).** A fresh clone and a CI job
  are meant to be the same machine, and three things had been free to disagree: `uv sync` took
  whatever `python3` was on PATH (`requires-python` is a floor, so a box on 3.14 got a 3.14
  environment and a 3.11 job did not), nothing checked that `uv.lock` still matched
  `pyproject.toml`, and a uv old enough to read the lock a different way was welcome to try.
  So `.python-version` at the repo root names **3.12** - one of the three rows of the test
  matrix, and what every non-matrix job installs - and `scripts/ci/uv_env.sh` now exports
  `UV_PYTHON_DOWNLOADS=never`, the rule the matrix has always set per job, so an interpreter is
  installed deliberately (`uv python install 3.12`) rather than downloaded behind the tests' back,
  and a `uv sync` that fails because of it says which command fixes it.
  `[tool.uv] required-version = ">=0.5"` is the same refusal aimed at uv itself. And
  **`scripts/ci/lock_check.sh`** (`make lock-check`, the `Lock file is current` step at the
  front of the lint job) runs `uv lock --check`, because every install here is
  `uv sync --frozen`, which reads the lock and never the manifest: a bump that skipped
  `uv lock` was a green job measuring a package set nobody declared. Red prints the fix (`uv
  lock`, then commit **both** files), a machine with no uv gets the skip and the reason, and a
  box without the pinned interpreter still gets a real verdict, because drift depends on
  `requires-python` - which `uv.lock` records - and not on which patch release did the
  resolving. `tests/test_ci_contract.py` pins the lot: the pin exists, is a matrix row, is what
  every literal `setup-python` installs, the step is in the lint job, and the gate is green on
  a matching tree and red on a stale one (stubbed uv for the states a real one is not allowed to
  be in). One consequence for releases: `uv lock` is no longer an optional extra step, since the
  version is recorded in the lock too - [docs/ci.md §5](ci.md#5-releases-versioning-the-changelog-and-the-tag).

### Fixed

* **`sample-rate` could not be satisfied: two cards with different default rates failed no matter
  what the rig said.** The check compared each card's advertised `default_samplerate` with
  `samplerate`, so a UMIK-1 reporting 48 kHz next to a Flex HT the console had left at 44.1 kHz was
  a permanent failure - 48000 failed the box, 44100 failed the mic, and every other number failed
  both. That was measuring the wrong thing: the rig's rate is asked of *both* devices when the stream
  opens (`sd.Stream(samplerate=…)`), so a default is only what the last program left behind and
  carries no information about what the card can do. The check now asks the question that decides the
  measurement - can each card be *opened* at the rig's rate, via PortAudio's `check_input`/
  `check_output` - reports a harmless leftover default as `ok` with a note, and fails only a card
  that refuses (`will not open at 48000 Hz`, with the `aplay -D hw:… -r 48000` command that proves
  which one). A refusal is not assumed to be about the rate: `SoundDeviceBackend.rate_support` returns
  a `RateCheck` whose `ok` is `None` - and whose `reason` says so - when a card refuses its *own*
  default as well, because that is a PCM someone else owns, never a rate it cannot do. Where nothing
  can be asked the row now reports a **skip** ("`44100 Hz`, while the rig asks for `48000 Hz`" /
  *unverified, not wrong*, with `sudo fuser -v /dev/snd/*` as the next command) instead of the old
  comparison, which was the version that kept failing whatever the rig said: the honest reading of an
  unverifiable default is ignorance, not a fault. The row also now says what a non-48k rig really
  costs, since the rate is not in the UMIK's calibration file at all - it is a decibel scale - but
  the peq fit is designed at the box's own 48 kHz while verification re-reads those filters at the
  rig's rate, so a 44.1 kHz rig compares a 48 kHz design against a 44.1 kHz reading (8.8 % in
  frequency) and §14 item 18 records the gap. `docs/deployment.md` §6.1 is rewritten around the
  distinction, and §13 gained the row for the symptom.

* **`minirew.toml` described the box, and nothing on the command line read it as the rig.** The
  server bridged `config.to_rig()` for its default rig, so `serve` measured the machine the config
  named; `rig_from_args` ignored it entirely, so the same file - `[audio] input_device`,
  `[mic] calibration_path`, `[layout]`, all truthfully printed by `minirew config` - changed nothing
  about what `measure` did, which stayed on the built-in reference rig. `minirew rig --out` made it
  worse by seeding that reference rig, so the honest-looking answer to "why do I have both?" was
  "edit both, twice". Now a command given no `--rig`/`--profile` measures the rig the config
  describes, `rig --out` seeds from it and says so (`wrote rigs/myroom.toml (seeded from
  minirew.toml)`), and the order is `--profile` > `--rig` > config > built-in reference. Two things
  are deliberately unchanged: a named rig file wins outright, and with no config file at all the
  built-in 5.2 rig still makes a bare checkout measurable - including its three seats, where the
  bridged config rig has one.

* **A card the kernel had bound could be missing from `minirew audio list` with nothing to explain
  it.** `devices`/`audio list` print exactly what PortAudio enumerated, and PortAudio silently drops
  any ALSA device it cannot open - another process owns the PCM, or the user cannot open
  `/dev/snd/*` - so a Flex HT sitting in `/proc/asound/cards` and `aplay -l` produced a two-row
  table and no reason, which reads exactly like a dead box. `audio list` now appends
  `note: N kernel card(s) the kernel bound but this backend did not list: <card>` with the two
  commands that settle it. A holder running as you is PipeWire/WirePlumber, and
  `docs/deployment.md` 6.2 is the cure (`systemctl --user mask pipewire pipewire-pulse
  wireplumber`); the note deliberately does not print on `--backend fake`, where every real card is
  by definition "missing". `audio probe`'s `playback-device` failure says the same thing when the
  rig names a card that is not there. Both
  read :file:`/proc/asound/cards`; neither consults the minidsp daemon, which is control-plane
  (§9) and has no business in the audio path.

* **The config file's `[audio] backend` did not choose the backend, so every command quietly ran on
  the simulated rig.** `--backend` carried a hard argparse default of the string `"fake"`, which
  meant no command could tell "the operator said fake" from "nobody said anything", and the value
  `minirew config` prints was decoration everywhere except `minirew serve` - which already resolved
  it from the config (`server/settings.py`, `backend or config.audio.backend`), and is the reason
  only the CLI looked broken. So a `minirew.toml` with `backend = "alsa"` printed its settings
  truthfully, then `minirew audio list` enumerated `Flex HT (fake)` / `UMIK-2 (fake)`, and a
  `measure` measured that simulated world and closed with `... via fake`. Nor was there a
  file-level way to say it: a rig file cannot carry a `backend` key at all (`Rig` has no such
  field, and `Rig.from_mapping` refuses it - `unknown rig option(s): ['backend']`), and there is no
  `MINIREW_BACKEND`. `--backend` is now *absent* by default and resolved once in `main` - the flag,
  then `[audio] backend`, then `fake` - and `audio list`/`minirew devices` print
  `backend: <name> (N device(s))`, because a listing that never says which world it came from is
  how this stayed invisible. One behaviour change to know about: on a box whose config says `alsa`,
  `minirew audio probe` without `--self-test` now really opens the sound card - that is the point -
  while `--self-test` still never touches hardware. Pinned in `tests/test_cli_backend.py`.

* **A wrong `mic_model` was a silent, constant error in every dB SPL number, with nothing to catch
  it.** `mic_model` is the nominal dBV/Pa the dBFS→pascal scale is built from (UMIK-1: −45 dBV/Pa
  with 18 dB internal gain; UMIK-2: −33 dBV/Pa at 0), and the calibration file's `Sens Factor` is
  only a per-unit correction on top of it - so describing this box's **UMIK-1** as the default
  `umik2`, with its own `AGain = 18dB` file overriding the UMIK-2's zero-gain nominal, put 0 dBFS at
  108.98 dB SPL instead of 120.98: every level read 12 dB low and `minirew trims` answered by
  boosting every output by 12 dB. Nothing downstream could see it, because §5's gate, §6's QC and
  §11's verification all share the scale and agree with each other perfectly. Three changes: a
  `mic-model` check in `minirew audio probe` that compares the attached capture device (its
  `umik_model`, parsed from the USB product string, was already available and unused) against
  `rig.mic_model` and **fails** with the dB consequence in the hint; `mic_model` is validated and
  normalised at rig load (`minirew: ConfigError: mic_model must be one of ['umik1', 'umik2'], got
  'umik3'`, exit 2) instead of surfacing as a bare `ValueError` mid-measurement on real hardware -
  the simulated backend ignored the key entirely, so CI could never have found it either; and the
  capture-device fallback now searches for the model the rig names instead of a hardcoded `"2"`, so
  a stale `input_device = "UMIK-2"` no longer blames a mic you do not own. `normalise_mic_model`
  is public so `config.py`'s `[mic] model` and the rig file agree, and the 12 dB figure is pinned as
  a test against the vendored `7103798` file. In the runbook: §2 now captures the `mic-model` row and
  says what changes for a mono UMIK-1, §3 shows the key it used to omit, §4 prices a wrong model and
  names the manifest fields that would tell on it, and §13 gains the row. `docs/deployment.md` and
  `docs/cli.md` stopped asserting a stereo mic where it does not matter.

* **A partial `sweep` table in a rig file reset the channel's band to the satellite's.** Writing
  `sweep = { level_dbfs = -30 }` on a subwoofer - the honest way to measure a hot system quieter, which
  [docs/quickstart.md §5.1](quickstart.md#51-which-knob-gain-staging-and-what-a-badly-staged-rig-costs)
  now recommends - built the spec from bare `SweepSpec()` defaults instead of that channel *kind*'s
  reference sweep, so SubFront silently went from `10-150` Hz to `100-20000` Hz at 6 s. The file read
  fine, the sub got swept up into its cone break-up, and the band column was the only thing that
  changed. A partial table now edits `DEFAULT_SWEEPS[kind]` (`ChannelSpec.from_mapping`), so naming any
  subset of `fstart`/`fend`/`duration_s`/`level_dbfs` keeps the rest of the kind's reference; naming
  them all still overrides, an unknown kind still reports `kind must be one of (...)` rather than a
  lookup error, and full-table rigs round-trip as before. The inheritance is the kind's *whole*
  reference sweep, which for a sub includes its 0.5 s ring-out tail - on the CI acceptance rig, whose
  sub sweeps are shortened to 0.6 s, that inherited tail moved the level reading by about a dB and
  turned two `ok` verdicts into `off-level`, so the fixture now names `trailing_silence_s` rather than
  inheriting it: a rig that shortens a sweep should say so completely.

* **This repo has been describing the wrong box.** Everything device-facing said the rig was a
  miniDSP **Flex HT** at `hw_id 31 / dsp_version 113`, because that is what the preset exports in
  `tests/fixtures/minidsp/` look like: they stamp `<dspversion>113</dspversion>`, and minidsp-rs
  issue #698's Flex HT is `31 / 113`, so a file stamp was read as a product id. `minirew device
  probe` on the box says **`hw_id 32, dsp_version 115`** - a **Flex HTx** (firmware MCU 1.91 / DSP
  1.14, console 1.2.5), which is the one pair upstream's own probe table matches, so this box needs
  no `--force-kind flexhtx` at all and the three limits ADR 0004 attaches to that flag (no source
  control, no input PEQ bank, no meters) are about the *other* product. ADR 0004 now carries a dated
  amendment with the readings and what they change; its Decision 4 table and its hardware gate are
  retargeted to `32 / 115`, and E3/E4 say where the inference went wrong. Corrected in
  `src/minirew/device.py` (identity constants, gate message, `classify`'s refusal),
  `src/minirew/server/device.py` (the source list, which the HTx *does* have: Analog, Toslink,
  Spdif, Usb, Hdmi), `docs/cli.md`, `docs/quickstart.md` §5 and §14,
  `tests/fixtures/README.md` and `data/upstream/README.md`. The string `minirew xml inspect` prints
  as the file's device, `miniDSP 2x4x9 Flex HT`, is the same mistake in machine-readable form and now
  reads `miniDSP 2x4x9 Flex HTx` - regenerated through `scripts/dev/minidsp_addrmap.py`, golden
  included. One live consequence outside the docs:
  `deploy/udev/99-minirew-audio.rules` matched `ATTRS{product}=="Flex HT"` exactly, so on an HTx the
  USB-autosuspend pin was a silent no-op - both of its product matches now glob `Flex HT*`, which
  covers the HT and the HTx and nothing else invented. `113` turns out to be shared by two products,
  which is the lesson: a preset's version stamp is a settings generation, and only a probe names a
  box. Guarded by `TestWhichBoxTheRigIs`, which pins the probe identity against the file stamps and
  checks the ADR and the CLI page still carry it. Same file, same over-eager sentence: `data/upstream/README.md`
  had called the factory export's 200 unfamiliar names "the input PEQ bank". They are not - 80 are
  `PEQ_9_1 … PEQ_16_10`, the *output* bank under its HTx names, and 120 are the other families'
  `9..16` half; the input bank is worse than that, it *reuses* the `1..8` names at different words
  (`PEQ_1_1` is word 838 in the 2024 preset and 1656 in the 1.2.5 one, while output 1's first slot
  moved name to `PEQ_9_1` and kept the word). Both halves are asserted now, in
  `test_the_factory_export_agrees_with_upstreams_map_element_for_element`, along with the 770/770
  name-and-address agreement with upstream's symbol table and the recorded sha256, which the
  vendoring guard now checks for every file in `data/upstream/` instead of the two it named.

* **The documentation that had drifted from the code it describes.** `docs/api.md` documented a
  `GET /api/exports/{id}/csv` that no commit ever wrote (the CSV is `summary.csv` in the run
  directory, served as a session artefact, and that is what it says now); described QC rows
  with fields the server has never returned (`suggestion`, `clnr_db`, `fmax_hz`, `taps`,
  `latency_ms`, `target_error_db`) and verdicts that do not exist (`no-input`, `error`,
  `cancelled`) instead of the `QC_VERDICTS` and `QcThresholds` the verdict is really judged on;
  and claimed the session plot payload carries a smoothed target curve, which it does not - the
  Measure tab draws what was measured, and a target belongs to a plan. `docs/web-ui.md`
  repeated the wrong limits, the wrong verdict list and the same target curve.
  `docs/data-store.md` named a preset-version delete route that is not the route.
  `src/minirew/__init__.py` sent readers to a `docs/architecture.md` no commit made, and the
  README's Layout table - the real module map - had no row for `src/minirew/server/` at all.
  Every one of these is a guard now
  (`TestTheDocumentsSayWhatTheCodeDoes`), including the retired names refused one by one.


## [0.1.0] - 2026-12-26

The first tagged release: the whole acquisition-and-correction toolchain for a Linux box with a
UMIK-2 and a miniDSP Flex HT, with the CI that keeps it honest. Everything under `Added` is
new in this release; the history on `main` before this tag is not an API and is not described
here.

### Added

* **Measurement acquisition.** Log-sweep / tone / noise generation with level control
  (`minirew.signals`), ALSA capture through `sounddevice` plus a `FakeBackend` that a
  simulated room drives so every path runs in CI without a sound card (`minirew.audio_io`),
  UMIK-2 calibration files and SPL weightings (`minirew.calibration`), sweep deconvolution to
  an impulse response with clipping detection (`minirew.impulse`), transfer functions with
  fractional-octave smoothing and REW `*.txt` export/import (`minirew.transfer`).
* **The rig model and the session store.** Outputs, speakers, microphone positions and the
  reference 5.2 rig (`minirew.rig`); measurement sessions, the run store, resume and run
  reports (`minirew.session`); multi-position merging and averaging (`minirew.merge`); output
  identification - which output drives which speaker (`minirew.identify`).
* **Time and level alignment.** IR arrival extraction and the device delay plan, including the
  merged-subwoofer rule (`minirew.delay`); SPL metering and the gain-trim solver
  (`minirew.spl`).
* **Target curves and bass management.** Harman load, shaping, per-channel-class aims and the
  stored-target schema (`minirew.target`); the LR4 crossover plan, sub routing and LFE
  accounting (`minirew.bassmgmt`).
* **The optimiser.** The PEQ fitter against the device's own response model, with its limits,
  null rule and head-room accounting (`minirew.optimizer`); the multi-sub consolidation search
  (the MSO-lite objective); planning from REW's own measurement exports (`--from-rew`).
* **The plan and its artefacts.** `plan.json`, `report.md`, `report.html`, the REW PEQ text
  codec, the figures and `minirew report --check` as a self-validating contract
  (`minirew.report`, `minirew.plots`).
* **The closed loop after the plan.** Score a plan against the re-measurement (1/6-octave RMS,
  worst octave band, delivered level), the null audit and the accept/refine/stop decision
  behind `verification.json` / `.md` (`minirew.verify`).
* **The Flex HT settings XML, read and written.** The reverse-engineered word-address map, the
  float32/delay encodings, bypass polarity and biquad conventions (`minirew.minidsp`),
  `minirew xml write|inspect|diff|validate`, and the gated push path with a daemon adapter and
  a probe verdict (`minirew.device`).
* **The console.** `minirew measure|spl|summary|trims|delays|merge|identify|optimize|verify|report|xml|…`,
  one vocabulary across commands, with `--json` and documented exit codes
  ([docs/cli.md](cli.md)); the stored-plan history - list, diff, annotate, prune
  (`minirew.history`).
* **The control API and the web console.** `minirew serve` with bearer auth, the error
  envelope, the session lifecycle and the SSE event stream (`minirew.server`,
  [docs/api.md](api.md), [docs/web-ui.md](web-ui.md)); and the same commands over the network
  via `--remote URL --token`, so a laptop without a sound card drives the box that has the rig
  (`minirew.remote`).
* **The Linux deployment.** The systemd unit and sidecar, the dedicated user in `audio`, the
  `EnvironmentFile` and token policy, udev rules for the UMIK-2 and the Flex HT, the
  idempotent installer and the OCI image (`deploy/`, `scripts/deploy/install.sh`,
  [docs/deployment.md](deployment.md)).
* **The CI that lets this be shipped rather than pushed.** Lint and types, pytest with the
  coverage floor at 85 % and the simulated-rig smoke run, the optimiser / web-console /
  headless-CLI / quickstart / deployment checks, a benchmark job that fails on a >20 %
  regression, and `scripts/ci/run_all.sh` to run both workflows locally through act-mcp after
  every commit ([docs/ci.md](ci.md)).
* **This release's own release flow.** Single-source version, this file, the release gate and
  the tag-triggered release workflow (see below).
* **Versioning, the changelog and the tagged-release flow** (`mini-me4.6`).
  `[project] version` in `pyproject.toml` is the only place a version is written down and
  `minirew.__version__` reads it back via `importlib.metadata`; this file keeps one section per
  release with `Added`/`Fixed`/`Breaking`; `scripts/ci/release_check.sh` fails the build when
  the commits since the last tag contain no version bump or no changelog entry (and ci.yml runs
  its always-true subset on every commit); `.github/workflows/release.yml` builds the
  sdist/wheel and publishes a GitHub Release with the artefacts on a `v*` tag, and publishes to
  PyPI only for a final tag in a repository that set `PYPI_PUBLISH=true`.
  `make release-check` and `make release-build` are the local halves, and
  [docs/ci.md §5](ci.md#5-releases-versioning-the-changelog-and-the-tag) is the procedure.

### Fixed

* Nothing was carried in from an earlier release: 0.1.0 is the first tag, so there are no
  fixed-in-this-release notes to preserve yet. From here on, a fix that a user would notice gets
  a line here in the release that ships it.

### Breaking

* None. This is the first release, so there is no earlier documented behaviour to break.
  Pre-`0.1.0` working trees - the untagged history on `main` - are explicitly not an interface:
  the plan and session JSON schemas, the API routes and the CLI flags are frozen from this tag
  forward, and any change to them from here appears under `### Breaking` with a migration note.

### Changed

* Repository foundations this release stands on, for the record: `uv.lock` as the one
  environment of record (`uv sync` locally, `uv sync --frozen` in CI), `ruff` + `mypy` as the
  lint/type pair, the vendored miniDSP/REW/MSO fixture set pinned to an upstream commit and
  verified against its manifest, and the ADRs under `docs/adr/` that record the Flex HT XML
  interpretation, how a plan becomes a preset, and the scope boundaries with the settings
  budget.
