# CI on your machine: running the workflows after every commit

Every commit on this repository runs two GitHub Actions workflows, and every `v*` tag runs a
third:

| workflow | file | what it gates |
| --- | --- | --- |
| CI | `.github/workflows/ci.yml` | **the pins** (`.python-version` = the interpreter the non-matrix jobs use, and `uv.lock` matching `pyproject.toml` - the `Lock file is current` step, `scripts/ci/lock_check.sh`), **lint + types**, **tests with the coverage floor** (85 %) + the simulated-rig smoke run + `minirew doctor` on a box with nothing attached (mini-hv3.2) + the optimiser, web-console and headless-CLI checks, the **deployment artifacts** (systemd unit, udev rules, installer, container - `make deploy-check`), and the **release contract** (`make release-check --consistency`: the version, its one source, this changelog) |
| Benchmark | `.github/workflows/benchmark.yml` | the DSP hot paths against the committed `benchmarks/baseline.json` (20 % gate) |
| Release | `.github/workflows/release.yml` | the release gate, then the **sdist + wheel** and the **GitHub Release** that carries them - on a `v*` tag only (§ [5](#5-releases-versioning-the-changelog-and-the-tag)) |

The first two trigger on `push` (every branch), `pull_request` and `workflow_dispatch`, so
"after every commit" is what the hosted runner does.  This document is about doing the same
thing **locally**, before you push, through the act-mcp action runner - and about §4, what
pins a clone to CI's interpreter and package set - and about §5, how a version actually gets
shipped.

```bash
bash scripts/setup/bootstrap.sh --dry-run # what a fresh clone needs, planned out loud  (== `make bootstrap`)
bash scripts/ci/run_all.sh          # every workflow, best available runner  (== `make ci`)
bash scripts/ci/run_all.sh --list   # what would run, and where - runs nothing
bash scripts/dev/install-hooks.sh   # git runs run_all.sh after every commit  (== `make hooks`)
```

---

## 1. `scripts/ci/run_all.sh`

One command, every workflow in `.github/workflows`, per-job verdicts.  It holds no CI logic
of its own - the same
rule the workflow files follow: workflows and entry points stay thin, `scripts/ci/*.sh` and
`scripts/ci/run_workflows.py` do the work and are unit-tested (`tests/test_run_all.py`).

That thinness is checked, not assumed: `tests/test_ci_contract.py` fails the build if a `run:`
step in any workflow stops being one call into `scripts/ci`, or if the script it names is
missing, not executable, or does not parse (`bash -n`).  A thin pointer to nothing is the one
thing a thin workflow must never be - and `--list` / `--dryrun` would both happily resolve a
workflow that calls a script nobody has.

```
run_all: workspace /home/you/src/minirew
run_all: runner act-mcp (mcp http://host.docker.internal:59054/mcp)
run_all: 8 job(s) from 3 workflow(s); logs -> .ci/logs

WORKFLOW       JOB                                       STATUS  SECONDS  DETAIL                  LOG
-------------  ----------------------------------------  ------  -------  ----------------------  -------------------------
benchmark.yml  Benchmark                                 PASS    1.9      all runnable steps...   .ci/logs/benchmark__...
ci.yml         Lint and types                            PASS    3.2      pass                    .ci/logs/ci__lint.log
ci.yml         Tests and coverage (python-version=3.11)  PASS    14.3     pass                    .ci/logs/ci__test...
release.yml    Gate, build and publish                   PASS    0.3      all runnable steps...   .ci/logs/release__...
...
run_all: OK - 3 workflow(s), 6 pass, 0 fail, 2 skipped
```

The release job runs here too and publishes nothing: off a `v*` tag every step of it reports a
clean no-op (§ [5](#5-releases-versioning-the-changelog-and-the-tag)).

| flag | what it does |
| --- | --- |
| *(no flags)* | every workflow in `.github/workflows`, on the best runner available |
| `--workflow NAME` | **one workflow only** - `ci`, `ci.yml`, `benchmark`, or a glob; repeatable |
| `--job NAME` | only jobs whose job id or job name matches; repeatable |
| `--list` | print the workflows, the jobs (matrix rows expanded) and the chosen runner, then exit |
| `--dryrun` | plan only: `act --dryrun` for act / act-mcp, no steps executed for `local` |
| `--runner act-mcp\|act\|local` | force a runner instead of auto-detecting |
| `--require-mcp` | never fall back: exit `3` if act-mcp did not answer |
| `--ci-dir PATH` | where the logs go (default `.ci`, `$CI_DIR`) |

Exit codes - the hook and any caller key off these:

| code | meaning |
| --- | --- |
| `0` | every job passed (skipped jobs are reported, they are not failures) |
| `1` | at least one job failed - fix it before you push |
| `2` | this workspace has nothing to run (no `.github/workflows/*.yml`) or the filters matched nothing |
| `3` | the required act-mcp runner was not usable (`--require-mcp` / `--runner act-mcp`) |

Everything it produces goes under `.ci/`, which is gitignored: `.ci/logs/<workflow>__<job>.log`
(one per job, plus one per workflow for the act/act-mcp runners), `.ci/summary.json`
(the per-job verdicts, machine-readable), `.ci/artifacts/` (what an `upload-artifact` step
would have uploaded: `coverage.xml`, `smoke-report.json`, `benchmarks/last.json`), and
`.ci/post-commit.log` when the hook runs it in the background.

### Which runner it picks

First available wins, `--runner` forces one:

1. **act-mcp as a CLI** - `$ACT_MCP_BIN`, else `act-mcp` or `mact` on `PATH`.
   Defaults to `run --workspace <repo> --workflow <file>`; `$ACT_MCP_CLI_ARGS` restates that
   for other builds (`{workspace}`, `{workflow}`, `{name}` are substituted).
2. **act-mcp over MCP/HTTP** - `$ACT_MCP_URL`, else the `act-mcp` entry in `.pi/mcp.json`
   (which is what this repo ships: `http://host.docker.internal:59054/mcp`).  A plain
   stdlib JSON-RPC client: `initialize`, `tools/list`, then one `tools/call` per workflow.
   The run tool is found by name (`run_workflow`, ...) and its arguments are built from its
   own `inputSchema`, so a renamed surface still works; `$ACT_MCP_TOOL` pins the tool name
   and `$ACT_MCP_ARGS_JSON` adds or overrides arguments.
3. **`act`** (nektos/act) - `act push --workspace <repo> --workflow <file>`.
   `$ACT_BIN` overrides the binary, `$ACT_EXTRA_ARGS` adds flags (`--platform`, `--reuse`, ...),
   `$ACT_EVENT` changes `push` to `pull_request`.
4. **local** - each job's `run:` steps executed on this host.  A fallback, not a replacement:
   it does not isolate anything, one interpreter stands in for a `python-version` matrix
   (the other rows are reported `skipped`, not faked), and `uses:` steps it cannot emulate are
   reported `skipped` with the reason.  `checkout`, `setup-python`, `setup-uv` are no-ops
   because `.venv`/`uv` is already here, and `upload-artifact` copies to `.ci/artifacts/`.

### `mact.log`: "no `.github` directory"

The runner used to refuse this workspace:

```
act-mcp: workspace .../minidsp_peq has no `.github` directory, so there are no GitHub Actions
workflows to run
  fix: point --workspace at the repository root that contains .github/workflows/*.yml
```

That condition no longer applies here: `.github/workflows/ci.yml` and
`.github/workflows/benchmark.yml` are committed, `run_all.sh` always passes
`--workspace <repo root>`, and the precondition is now a check with that same hint attached
(exit `2`, `run_workflows.discover_workflows`) instead of a mystery failure.  If you ever see
it again, you are pointing at a directory that is not the repo root - `bash
scripts/ci/run_all.sh` always uses the repo root, so run it instead of a hand-made call.
`mact.log` itself is gitignored scratch; do not read a stale one as current state.

---

## 2. The post-commit hook

```bash
make hooks                     # == bash scripts/dev/install-hooks.sh
bash scripts/dev/install-hooks.sh --status     # installed? current?
bash scripts/dev/install-hooks.sh --remove     # uninstall (only ever removes our own block)
bash scripts/dev/install-hooks.sh --dir .githooks   # committed hook dir + core.hooksPath
```

`scripts/dev/install-hooks.sh` installs `scripts/dev/post-commit` into
`$(git rev-parse --git-path hooks)/post-commit`, wrapped in a marker block so `--status` and
`--remove` can tell ours from yours.  A foreign hook is never overwritten: it refuses, and
`--force` backs the original up to `post-commit.pre-minirew.bak` first.

**Why post-commit and not pre-commit:** the commit already exists, so a red workflow can
never cost you work - the hook reports, it does not gate.

Knobs (environment wins over `git config`):

```bash
MACT_HOOK=0 git commit ...          # skip the hook for this commit
MACT_HOOK_ASYNC=1 git commit ...    # run in the background -> .ci/post-commit.log
MACT_WORKFLOW=benchmark git commit  # only one workflow after the commit
git config mact.runner local        # force a runner for this clone
git config mact.require-mcp true    # never fall back to the local runner
```

`git commit --no-verify` does **not** skip `post-commit` (a git fact, not a bug): use
`MACT_HOOK=0`.

---

## 3. act locally: what it needs, and what it cannot do

`act` runs each job in a container, so:

* **docker is required.**  `docker info` must work for your user; if the daemon is not
  running, act-mcp and `act` both fail and `run_all.sh` falls back to `local` (and says so).
  In a container without `/var/run/docker.sock` mounted, act can never work - use
  `--runner local` there.
* **first run pulls an image** (`catthehacker/ubuntu:act-latest` by default, GBs).  Point
  `ACT_IMAGE`/`--image` at a mirror if your network cares.
* **`--dryrun` is the cheap check.**  It resolves the workflow, the matrix and the images and
  prints what *would* run without starting containers:
  `bash scripts/ci/run_all.sh --dryrun --workflow ci`.
* **labels.**  A job's `runs-on` is a label set and act needs an image or a `--platform`
  mapping for it, otherwise the job never runs.  `ubuntu-latest` is fine; the hardware jobs
  are not - the udev/USB steps (`scripts/hw_smoke.py` against a real UMIK-2 or Flex HT, and
  anything that would `chmod` a `/dev/...` node or talk USB) are labelled
  `runs-on: [self-hosted, hardware]` precisely so that act, act-mcp and the hosted runner all
  *skip* them.  `--dryrun` shows them in the plan; the local fallback reports them as
  `skipped: runs-on ['self-hosted', 'hardware'] needs a matching act label / --platform`.
  To run one on your own box: `act push --self-hosted -j <job>`, or as root after
  `--device /dev/snd -device /dev/bus/usb` (which is `ACT_EXTRA_ARGS`), and that is still only
  honest if the rig is actually plugged in.
* **secrets are not there.**  Nothing in the commit workflows reads a secret any more: the Codecov
  upload was dropped (its token is never set on a fork, so the step was a permanent skip), and
  `coverage.xml` is the record either way - it lands in `.ci/artifacts/ci/` as an artifact. If a
  Codecov step ever comes back it has to be conditional on `secrets.CODECOV_TOKEN`, and
  `tests/test_ci_contract.py` is what says so.
* **the release workflow is a no-op here**, and says so: its steps ask `release_mode.sh` what
  kind of run this is, find a branch instead of a `v*` tag, and exit 0. Point `RELEASE_REF` at a
  tag to rehearse one (§ [5](#5-releases-versioning-the-changelog-and-the-tag)).
* **nothing is cached across runs** unless you pass `--reuse` via `ACT_EXTRA_ARGS`.

### Running one workflow, or one job, only

```bash
bash scripts/ci/run_all.sh --workflow benchmark         # the benchmark workflow, nothing else
bash scripts/ci/run_all.sh --workflow ci --job lint     # just the lint job
bash scripts/ci/run_all.sh --workflow 'benchmark*' --dryrun
```

...and below the wrapper, the underlying commands are the same ones the jobs run:

```bash
make lint          # scripts/ci/lint.sh
make test          # scripts/ci/test.sh --no-lint: floor guard, pytest --cov at 85 %, smoke run, `minirew doctor`
make bench         # scripts/ci/bench.sh --compare against benchmarks/baseline.json
make lock-check    # scripts/ci/lock_check.sh: uv.lock still matches pyproject.toml
```

The test job runs four more scripts after `test.sh`, and they are the only steps in either
workflow that exercise an installed console script rather than the library:

* **inside `test.sh`, step 6 is `minirew doctor`** (`mini-hv3.2`): the readiness check run on
  the runner itself. Nothing is attached to a CI box - no sound card, no Flex HT - so the
  contract it is testing is its own: every hardware-shaped check must come back `ok`/`skip`
  and the command must exit `0`. Red here means the checks broke, not the rig.

* `make optimize-check` (`scripts/ci/optimize_check.sh`) measures a synthetic room on the
  fake backend, writes the optimiser's four artefacts and finishes with
  `minirew report --check`. See [`docs/optimizer-report.md`](optimizer-report.md) §6.
* `make headless-check` (`scripts/ci/headless_check.sh`, which runs
  `scripts/ci/headless_cli_smoke.py`) drives a real control API with the **installed**
  `minirew` console script: `ping`/`version`/`devices`, a wrong token as exit 2, `profiles
  save`, `measure spl --profile X --channel Y --json` (progress on stderr, one JSON document
  on stdout), the QC gate in both directions, `sessions --cancel` on a finished run, `fetch`
  handing the run to `minirew trims` with no server in sight, `optimize` with every artefact
  re-hashed, `report --list`, `verify`, `audio probe`, and the two refusals (a local-only
  command, a server that is not there). Nothing to skip: fake backend, no sound card, no node.
  The report goes to `headless-report.json` (the coverage artifact), or
  `HEADLESS_JSON=`/`--no-json` for none. See [`docs/cli.md`](cli.md).
* `make web-check` (`scripts/ci/web_check.sh`) checks the web console three ways: `node
  --check` over the shipped scripts, `scripts/ci/web_ui_smoke.py` (a real `minirew serve`
  on a real socket: profile PUT, a session started, the SSE stream followed to its terminal
  event, the plot data read back), and `scripts/ci/web_render_check.js`, which runs the
  served page in **jsdom** against the payloads the smoke recorded - the editor renders,
  saving posts the rig, `a` starts a run, both plots get stroked. jsdom is installed by a
  best-effort step (`scripts/ci/jsdom_install.sh`, always exit 0); with no network the render
  check reports SKIP rather than failing the build. See
  [`docs/web-ui.md`](web-ui.md) §6.
* `make quickstart-check` (`scripts/ci/quickstart_check.sh`) replays
  [`docs/quickstart.md`](quickstart.md) - the runbook from a fresh install to a verified Flex
  HT preset - as the operator types it, on the fake backend: probe, rig file, the calibration
  refusal and the calibration recorded in the manifest, the SPL run and the trim solve, the
  `off-level` gate as exit 1, the measurement run, `quality-checks`, merge, delays, `optimize`
  onto a vendored template, the same plan written onto a factory-shaped template (the §8.1 case:
  the sub-bus note it quotes, the plan's values proven not to depend on the template, and the
  label cure proven to restore the sub bus), `report --check` / `xml validate` / `xml inspect` /
  `xml diff`, the
  `minidsp-rs` payload review (and `--apply`'s refusal), the re-measure and `verify`, and a
  real `minirew serve` driven over `--remote` including the artefact download. It ends
  `quickstart: PASS - N documented steps replayed …` and prints, as step 18, the hardware-only
  steps it could not fake. `--keep DIR` leaves the artefacts, `--verbose` keeps every command's
  output.

The same `--workflow` idea reaches act itself: `act push --workflow
.github/workflows/benchmark.yml`, or `-j benchmark` for a single job.

---

## 4. The three pins: the interpreter, uv, and the lock

A fresh clone and a CI job are supposed to be the same machine, downloading the same packages
onto the same interpreter.  Three rules make that true, and all three are declared in the tree
rather than remembered by whoever set up a runner:

| pin | where it is declared | what it refuses |
| --- | --- | --- |
| the interpreter: **3.12** | `.python-version` (plus `UV_PYTHON_DOWNLOADS=never` in `scripts/ci/uv_env.sh`, and `UV_PYTHON` per matrix row in `ci.yml`) | `uv sync` picking up whatever `python3` is on PATH, or downloading an interpreter the tests were never run on - a box without 3.12 is told to `uv python install 3.12` instead |
| the package set | `uv.lock`, gated by `scripts/ci/lock_check.sh` (`Lock file is current`, `make lock-check`) | a `pyproject.toml` bump that skipped `uv lock`: every install here is `uv sync --frozen`, which reads the lock and never the manifest, so the drift is a green job measuring something nobody declared. Red means: `uv lock`, then commit **both** files (`make lock` runs it for you) |
| the uv binary | `[tool.uv] required-version = ">=0.5"` in `pyproject.toml` | an uv too old to read this lock the way it was written - it says so instead of resolving a second way and rewriting the file |

`scripts/ci/lock_check.sh` is the only one of the three that is a step of its own, because it
is the only one that can drift inside a green tree: `uv lock --check` answers "does the lock
still match the manifest?" in milliseconds, and on a machine with no uv it reports the skip
and what it skipped rather than passing silently.  `tests/test_ci_contract.py` pins the rest:
that `.python-version` exists, is a row of the test matrix, matches what the non-matrix jobs
install, and that the lock step is still there.

### 4.1 `make bootstrap`: which parts of CI the one command covers

`make bootstrap` (`scripts/setup/bootstrap.sh`, `mini-hv3.5`) is the bare-clone-to-green-tests
half of this page - the four steps that used to be scattered across README and the quickstart,
in the order that works. It is worth saying exactly which parts of CI it stands in for, and
which it does not, because "I ran bootstrap" is a claim about a specific set of things:

| bootstrap step | what it does | the CI step it matches |
| --- | --- | --- |
| prerequisites | git, curl/wget, python >= 3.11, `libportaudio2` looked up in the loader cache, node + jsdom as *optional* (only `make web-check` wants them), and the exact `apt`/`dnf` line for anything missing - never `sudo` itself | the hosted image plus `actions/setup-node` and `scripts/ci/jsdom_install.sh`; no job installs `libportaudio2`, which is why the test job's own `doctor` step reports it as a warning rather than a failure |
| uv | installed only if missing, at `UV_VERSION` and only after its installer's sha256 matches the pin in the script; anything else - airgapped, mismatch, no `sha256sum` - is reported and falls through to the pip path | `astral-sh/setup-uv@v5` + `actions/setup-python@v5` |
| `.venv` | `scripts/ci/uv_env.sh` again: `uv sync --frozen`, or `pip install -e '.[dev]'` on stderr when there is no uv | every job's install step, and the `UV_PYTHON_DOWNLOADS=never` rule above |
| git hook | `scripts/dev/install-hooks.sh --status`, install when it is missing or stale, status reported either way (§2) | the trigger this whole page is about |
| `minirew doctor` | the readiness audit, skipped out loud when the tree predates the subcommand | the test job's `doctor` step (§1, mini-hv3.2) |
| `make quick` | pytest with the `slow` marks deselected and coverage off | the fast half of the test job, and nothing else |

The last thing it prints is one verdict line - `READY` or `NOT READY` with the counts behind it -
followed by three lists: what needs your password (the `apt`/`dnf` lines it will not run), what
needs the rig attached (the checks no software box can answer), and what to run next. The exit
code is that verdict: `0` ready, `1` anything failed or was refused, `2` bad arguments.

What bootstrap does **not** cover is still CI's, or `make ci`'s (§1): the **coverage floor**
(`make cov`, 85 %), the **benchmark gate** against `benchmarks/baseline.json` (`make bench`),
the **lock-drift gate** (`make lock-check`), the lint job's `ruff` + `mypy`, the
deployment-artifact / headless / web / quickstart replays, and every interpreter in the test
matrix but the one this box has. `make ci` runs those locally through act-mcp, and the hook
bootstrap installs is what runs them after your first commit - so the honest summary is:
bootstrap gets a stranger to a tree that has been tested once; `make ci` is what says it is
still green for the other nine interpretations of "green".

## 5. Releases: versioning, the changelog and the tag

So the loop ships *versions* instead of a moving `main`.  Three files and one tag do the whole
job, and each part is a command you can run before you trust it:

| piece | file | local half |
| --- | --- | --- |
| the version (one source) | `pyproject.toml` `[project] version` | `make release-mode` |
| the release entry | `docs/CHANGELOG.md` | `make release-check` / `make release-notes` |
| the gate | `scripts/ci/release_check.py` behind `scripts/ci/release_check.sh`, `scripts/ci/release_mode.sh` and `scripts/ci/release_build.sh` | `make release-build` |
| the publish | `.github/workflows/release.yml` | *(only a real runner can publish)* |

### The version has one source

`[project] version` in `pyproject.toml` is the only place a version is written down.
`minirew.__version__` reads it back through `importlib.metadata`, so `minirew version`, the
control API's `/health`, a plan's `tool` block and the wheel's `METADATA` all report the same
number, and there is exactly one line to change per release.  A literal `__version__ = "…"`
somewhere under `src/` is a second source, so `release_check.py` fails the build when it finds
one (it also notes, without failing, when `uv.lock` still records the old number - and that
note is now decoration rather than advice, because the `Lock file is current` step
(`scripts/ci/lock_check.sh`) is red for any `pyproject.toml` the committed lock was not
re-recorded from, a version bump included: `uv lock`, commit both files).

A source tree that was never installed has no metadata to read and reports `0.0.0+unknown`.
Every CI job installs the project, so no job ever sees that.

### The changelog is the release's own sentence about itself

[`docs/CHANGELOG.md`](CHANGELOG.md) keeps one `## [X.Y.Z] - YYYY-MM-DD` section per release,
each with at least one of `### Added` / `### Fixed` / `### Breaking` (the other Keep a
Changelog headings - `Changed`, `Deprecated`, `Removed`, `Security` - are allowed, unknown ones
are refused).  Unreleased work accumulates under `## [Unreleased]`; the release commit turns
that heading into the version's own and stamps the date.  A release section is also the
GitHub Release body, which is why its heading is `##` and not `#`.

### The gate: `scripts/ci/release_check.sh`

```bash
make release-check                       # preflight the release this tree would cut
bash scripts/ci/release_check.sh --json  # the same verdict, machine-readable
bash scripts/ci/release_check.sh --consistency   # the always-true subset (what ci.yml runs)
RELEASE_REF=refs/tags/v1.2.0 make release-check  # judge the tag before pushing it
```

It fails (exit 1) when any of these is true, and says which:

* `pyproject.toml` declares no version, or not a `X.Y.Z` one;
* a version literal is hard-coded under `src/`;
* `docs/CHANGELOG.md` is missing, has no section for the version, that section has none of
  Added/Fixed/Breaking, no bullets, no date, or a subsection the format does not know;
* **the version is not ahead of the last tag** - the bump; or
* **`docs/CHANGELOG.md` was not touched in the commits since the last tag** - the entry;
* the tag being pushed does not name the version, or that version is already tagged elsewhere.

The bolded rules - and the tag ones - are the *release-state* rules: they are only true of a
release commit, which is why `ci.yml` runs `--consistency` (everything else) on every commit
instead of the whole gate.  An ordinary commit between two releases is *supposed* to be at the
last released version, and demanding a bump there would make every green commit red.

### Cutting a release

```bash
git switch -c release/v1.2.0
# 1. docs/CHANGELOG.md: move [Unreleased] to `## [1.2.0] - 2026-01-31`, keep ≥1 of
#    Added/Fixed/Breaking, and leave the bullets that describe what a user notices.
# 2. pyproject.toml: version = "1.2.0"
uv lock                              # not optional: uv.lock records the version too, and the
                                     # `Lock file is current` step is red if it disagrees
git add pyproject.toml uv.lock       # the lock and the manifest belong to the same commit
bash scripts/ci/release_check.sh     # must print PASS before anything is tagged
git commit -am "release: v1.2.0"
git push -u origin HEAD              # open the PR; CI's release step is the consistency subset
# ...merge, then, from the merge commit:
git switch master && git pull
git tag v1.2.0
git push origin v1.2.0               # this is the release: the workflow does the rest
```

Rules worth knowing, because they are what the gate encodes:

* **the tag is `v` + the version in `pyproject.toml`.** `v1.2` and `v1.2.0.1` are refused;
  the tag is checked against the file, not the other way round.
* **tag the merge commit on the default branch**, not your local branch tip, so the artefacts
  and the tree the tag names are the ones CI tested.
* **a version is never re-used.** If `v1.2.0` is tagged, the next release is `1.2.1` or `1.3.0`
  (`scripts/ci/release_check.py` refuses a tag that points elsewhere).  Half-published tags
  cannot be re-tried in place; `git tag -d v1.2.0 && git push origin :v1.2.0` and the delete of
  the GitHub Release are manual, deliberately.
* **`-rc1` is a pre-release**: GitHub pre-release, published, never PyPI.
* **`-dryrun` rehearses and publishes nothing** (next subsection).

### Rehearsing: the dry-run tag

```bash
git tag v1.2.0-dryrun && git push origin v1.2.0-dryrun   # the whole pipeline, publishing nothing
git tag -d v1.2.0-dryrun                                 # delete it once you have read the log
```

A `-dryrun` tag runs the same workflow, the same gate and the same build, uploads the same
artefacts, and stops there: no GitHub Release, no PyPI.  The two release-state rules are
reported as notes instead of failures, because a rehearsal is often cut from the very commit
the real tag will later point at.  `workflow_dispatch` with its `dry_run` input (default `true`)
is the same rehearsal without a tag - and a dispatch can only rehearse, because there is no tag
to publish, so unticking it leaves the workflow with nothing to do.  PyPI additionally requires
the repository variable `PYPI_PUBLISH=true` *and* a `pypi` environment, so a repository that has
set neither cannot publish by accident.

To run the release workflow locally before any of this (no docker needed - `uses:` steps are
reported as skipped and the `run:` steps all execute):

```bash
RELEASE_REF=refs/tags/v1.2.0-dryrun bash scripts/ci/run_all.sh --workflow release --runner local
```

### What the workflow publishes

| tag | mode | GitHub Release | PyPI |
| --- | --- | --- | --- |
| `v1.2.0` | `release` | published, with `dist/*` attached and the changelog section as the body | only if `vars.PYPI_PUBLISH` is `true` and the `pypi` environment exists |
| `v1.2.0-rc1` | `prerelease` | published as a pre-release | never |
| `v1.2.0-dryrun` | `dry-run` | nothing | nothing |
| a branch / dispatch | `none` / dry-run | nothing | nothing |

`scripts/ci/release_mode.sh` is what decides, from the ref, the `dry_run` dispatch input and
`PYPI_PUBLISH` - and only those.  Its step outputs are what the `if:` lines read, so the
policy is one command away on a laptop (`make release-mode`) instead of buried in expressions.

---

## 6. Troubleshooting

| symptom | what it is |
| --- | --- |
| exit `2`, "no `.github` directory" | run from the repo root / use `scripts/ci/run_all.sh` (see `mact.log`) |
| exit `3`, "act-mcp ... not reachable" | the MCP server is down; `git config --unset mact.require-mcp` to allow the fallback, or start act-mcp |
| `note: no act-mcp runner available; falling back` on stderr | expected on a machine with no act-mcp; the verdict came from act or from `local` |
| every job `skipped`, nothing ran | your filters matched nothing (`--list` shows what would run), or `--dryrun` was left on |
| docker errors | daemon down or socket not mounted; `--runner local` still gives a real verdict |
| `tests/test_run_all.py` fails after editing the runner | the runner's contract changed: the tests pin the exit codes, the precedence and the log parsing |
