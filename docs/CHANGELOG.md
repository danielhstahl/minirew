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
