# CI on your machine: running the workflows after every commit

Every commit on this repository runs three GitHub Actions workflows, and every `v*` tag runs a
fourth:

| workflow | file | what it gates |
| --- | --- | --- |
| CI | `.github/workflows/ci.yml` | **the pins** (`.python-version` = the interpreter the non-matrix jobs use, and `uv.lock` matching `pyproject.toml` - the `Lock file is current` step, `scripts/ci/lock_check.sh`), **lint + types**, **tests with the coverage floor** (85 %) + the simulated-rig smoke run + `minirew doctor` on a box with nothing attached (mini-hv3.2) + the optimiser, web-console and headless-CLI checks, the **deployment artifacts** (systemd unit, udev rules, installer, container - `make deploy-check`), and the **release contract** (`make release-check --consistency`: the version, its one source, this changelog) |
| Benchmark | `.github/workflows/benchmark.yml` | the DSP hot paths against the committed `benchmarks/baseline.json` (20 % gate) |
| Security | `.github/workflows/security.yml` | **the locked dependency set against the published advisories** (`make audit`, `scripts/ci/audit.sh`) - on every commit *and* on a weekly schedule, because an advisory is normally published after the commit that pinned the version (§ [4.5](#45-the-dependency-audit-a-pin-is-only-as-safe-as-the-advisory-against-it)) |
| Release | `.github/workflows/release.yml` | the release gate, then the **sdist + wheel** and the **GitHub Release** that carries them - on a `v*` tag only (§ [5](#5-releases-versioning-the-changelog-and-the-tag)) |

The first three trigger on `push` (every branch), `pull_request` and `workflow_dispatch`, so
"after every commit" is what the hosted runner does; the Security workflow adds a `schedule`
because its answer changes without the tree moving.  This document is about doing the same
thing **locally**, before you push, through the act-mcp action runner - and about §4, what
pins a clone to CI's interpreter and package set - and about §5, how a version actually gets
shipped.

```bash
bash scripts/setup/bootstrap.sh --dry-run # what a fresh clone needs, planned out loud  (== `make bootstrap`)
bash scripts/ci/run_all.sh          # every workflow, best available runner  (== `make ci`)
bash scripts/ci/run_all.sh --list   # what would run, and where - runs nothing
bash scripts/dev/install-hooks.sh   # git runs run_all.sh after every commit  (== `make hooks`)
bash scripts/ci/hook_status.sh      # was the last commit actually checked?     (== `make ci-status`)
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
run_all: 9 job(s) from 4 workflow(s); logs -> .ci/logs

WORKFLOW       JOB                                       STATUS  SECONDS  DETAIL                  LOG
-------------  ----------------------------------------  ------  -------  ----------------------  -------------------------
benchmark.yml  Benchmark                                 PASS    1.9      all runnable steps...   .ci/logs/benchmark__...
ci.yml         Lint and types                            PASS    3.2      pass                    .ci/logs/ci__lint.log
ci.yml         Tests and coverage (python-version=3.11)  PASS    14.3     pass                    .ci/logs/ci__test...
security.yml   Dependency audit                          PASS    0.9      pass                    .ci/logs/security__...
release.yml    Gate, build and publish                   PASS    0.3      all runnable steps...   .ci/logs/release__...
...
run_all: OK - 4 workflow(s), 7 pass, 0 fail, 2 skipped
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
| `--no-record` | run without writing the `.ci/last-run.json` heartbeat (§ [2.1](#21-the-heartbeat-ci-last-runjson-and-make-ci-status)) |

Exit codes - the hook and any caller key off these:

| code | meaning |
| --- | --- |
| `0` | every job passed (skipped jobs are reported, they are not failures) |
| `1` | at least one job failed - fix it before you push |
| `2` | this workspace has nothing to run (no `.github/workflows/*.yml`) or the filters matched nothing |
| `3` | the required act-mcp runner was not usable (`--require-mcp` / `--runner act-mcp`) |

Everything it produces goes under `.ci/`, which is gitignored (with one exception, below): `.ci/logs/<workflow>__<job>.log`
(one per job, plus one per workflow for the act/act-mcp runners), `.ci/summary.json`
(the per-job verdicts, machine-readable), `.ci/last-run.json` (the **heartbeat**: which
commit this run checked, on which runner, with what result - § [2.1](#21-the-heartbeat-ci-last-runjson-and-make-ci-status)),
`.ci/artifacts/` (what an `upload-artifact` step
would have uploaded: `coverage.xml`, `smoke-report.json`, `benchmarks/last.json`,
`audit-report.json`), and `.ci/post-commit.log` when the hook runs it in the background.
The one committed thing in there is `.ci/audit-ignore.toml`, the audit's exception list - a
list of things to review cannot live in a directory nobody can see (§ [4.5](#45-the-dependency-audit-a-pin-is-only-as-safe-as-the-advisory-against-it)).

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
MINIREW_RUNNER=local git commit ... # force a runner for this one commit
git config mact.runner local        # force a runner for this clone
git config mact.require-mcp true    # never fall back to the local runner
```

`MINIREW_RUNNER` is `run_all.sh`'s own knob (`--runner` in env form) and the hook passes it
on, so `MINIREW_RUNNER=local make ci` and `MINIREW_RUNNER=local git commit ...` force the
same runner.

`git commit --no-verify` does **not** skip `post-commit` (a git fact, not a bug): use
`MACT_HOOK=0`.  Skipping is honest but not free: nothing runs, so nothing is recorded, and
`make ci-status` will tell you HEAD was never checked (§ 2.1).

### 2.1 The heartbeat: `.ci/last-run.json`, and `make ci-status`

A hook that was never installed, and a hook that died halfway, look exactly the same from the
outside: silence.  So every run records itself.  `scripts/ci/run_all.sh` writes
`.ci/last-run.json` after it prints its table:

```bash
bash scripts/ci/hook_status.sh      # three lines: hook, runner, HEAD's record (== `make ci-status`)
bash scripts/ci/hook_status.sh --json   # the same answer as one object (what `minirew doctor` reads)
make hooks-status                   # the same command, from the Makefile
```

```
hook       OK    installed and current (/you/src/minirew/.git/hooks/post-commit)
runner     OK    act-mcp (mcp http://host.docker.internal:59054/mcp)
heartbeat  OK    HEAD 9b16dfbac81c checked by post-commit on act-mcp - OK: 3 workflow(s), 6 pass, 0 fail,
                  2 skipped (412.6s, finished 2026-12-31T05:17:04Z, 8 job(s): 6 pass / 0 fail / 2 skipped)
```

The record carries the **commit sha**, the **runner** the run actually used
(`act-mcp` / `act` / `local`), the **workflow set**, the **per-job results**, and
**started/finished timestamps plus duration** - so "was this commit checked, and how" is a
question you can ask after the fact instead of one you had to be watching to answer:

```bash
$ python -c 'import json; r=json.load(open(".ci/last-run.json")); print(r["commit"][:12], r["runner"], r["result"], r["summary"])'
9b16dfbac81c act-mcp OK 3 workflow(s), 6 pass, 0 fail, 2 skipped
```

The record is written atomically (`tmp` file, `os.replace`) and inside a `try` that catches
everything: a record that cannot be written is a note on stderr, never a different exit code
and never a swallowed table.  And if `run_all.sh` dies before it can write one - an
interpreter that will not start, a `--require-mcp` refusal - the hook writes a witness with
`recorded_by: "post-commit (fallback)"`, which `hook_status.sh` reads as "something ran, but
it proves nothing", not as a pass.

| exit | line | what it means, and the fix |
| --- | --- | --- |
| `0` | all three | the hook is installed and current, and HEAD has a green recorded run |
| `1` | `hook` | missing, stale (older than `scripts/dev/post-commit`) or somebody else's: `make hooks` |
| `2` | `heartbeat` | HEAD has no trustworthy record: `make hooks`, then commit - or `make ci` |
| `3` | `heartbeat` | HEAD was checked by `local`/`act` while act-mcp resolves here: `make ci` |
| `4` | `heartbeat` | the recorded run was not green: read `.ci/logs/` before you push |
| `5` | - | not a git repository, so there is no HEAD to ask about |

The runner line is what `run_all.sh --list` resolves to, and an explicit choice
(`git config mact.runner`, `$MINIREW_RUNNER`) is *respected* rather than second-guessed - the
line says it is forced and names what auto-detection would have picked, so the choice stays
visible instead of quietly silencing the act-mcp rule.  Nothing here re-runs anything:
`hook_status.sh` reads records, it does not start containers, which is what makes it cheap
enough for `minirew doctor` (§ [4.1](#41-make-bootstrap-which-parts-of-ci-the-one-command-covers)) to call.

### 2.2 Self-installing

`make bootstrap` installs the hook as its fourth step (§ 4.1), so a fresh clone is hooked
before its first commit, and the hook ends every run it makes with the one command that puts
it back:

```
post-commit: re-install this hook after a fresh clone with: make hooks   (docs/ci.md 2)
```

`install-hooks.sh --status` names the same command when it has to complain, and
`minirew doctor`'s `hook` check delegates to `hook_status.sh`, so a clone without the hook
hears `after-commit CI check not installed: make hooks` from three directions.

---

## 3. act locally: what it needs, and what it cannot do

`act` runs each job in a container, so:

* **docker is required.**  `docker info` must work for your user; if the daemon is not
  running, act-mcp and `act` both fail and `run_all.sh` falls back to `local` (and says so).
  In a container without `/var/run/docker.sock` mounted, act can never work - use
  `--runner local` there.  It is said at the time you ask, too: an `act` runner with no engine
  reachable gets a second line, `note act needs a container engine and none is reachable
  here: ...`, from `--list` as well as from a real run, so the box in §3.1 reports the missing
  mount instead of failing inside act forty seconds later.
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
* **a failed step does not end the job here - not quite.**  The local fallback follows Actions
  closely enough to keep running the steps that say they must run anyway: after a step exits
  non-zero, every later step whose `if` is `always()` (the coverage block and the benchmark trend
  block, §4.8) still runs, and the rest are reported as `[skip] <step>: the job already failed at
  <step>`. `if: always()` is exactly what a local run needs to reproduce, because it is what puts
  the numbers on a red run; stopping at the first failure would print the summary only on the runs
  that did not need it. The job's verdict is still the first failure's.
* **secrets are not there.**  Nothing in the commit workflows reads a secret any more: the Codecov
  upload was dropped (its token is never set on a fork, so the step was a permanent skip), and
  `coverage.xml` is the record either way - it lands in `.ci/artifacts/ci/` as an artifact. If a
  Codecov step ever comes back it has to be conditional on `secrets.CODECOV_TOKEN`, and
  `tests/test_ci_contract.py` is what says so.
* **the release workflow is a no-op here**, and says so: its steps ask `release_mode.sh` what
  kind of run this is, find a branch instead of a `v*` tag, and exit 0. Point `RELEASE_REF` at a
  tag to rehearse one (§ [5](#5-releases-versioning-the-changelog-and-the-tag)).
* **nothing is cached across runs** unless you pass `--reuse` via `ACT_EXTRA_ARGS`.
* **job timeouts are not enforced.**  `timeout-minutes` (§4.3) is a hosted-runner feature; the
  `local` fallback runs the steps until you stop it.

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
make audit         # scripts/ci/audit.sh: uv.lock against the published advisories (security.yml)
```

The test job runs four more scripts after `test.sh`, and they are the only steps in either
workflow that exercise an installed console script rather than the library:

* **inside `test.sh`, step 6 is `minirew doctor`** (`mini-hv3.2`): the readiness check run on
  the runner itself. Nothing is attached to a CI box - no sound card, no Flex HT - so the
  contract it is testing is its own: every hardware-shaped check must come back `ok`/`skip`
  and the command must exit `0`. Red here means the checks broke, not the rig. Its
  `interpreter` row is the one hardware-free check that reads a pin: it compares the running
  interpreter with `.python-version` (`mini-hv3.1`) so a box on an interpreter no CI job runs
  is told so instead of being called ready, and it reports `skip` on the matrix legs, which
  name their own interpreter through `$UV_PYTHON` on purpose.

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
  saving posts the rig, `a` starts a run, both plots get stroked. jsdom is pinned in
  `package.json` / `package-lock.json` and installed by a best-effort step
  (`scripts/ci/jsdom_install.sh`, always exit 0, `npm ci` against that lock file - see
  § [4.6](#46-the-render-checks-node-dependency-pinned-installed-with-npm-ci)); with no
  network the render check reports SKIP rather than failing the build. See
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

### 3.1 The dev container: a box that already has what the jobs need

`deploy/container/Containerfile.dev` builds a **development** image - the runtime image's
system libraries plus the toolchain the jobs install: the 3.12 of `.python-version`, uv at the
pin `scripts/setup/bootstrap.sh` uses, node 20 for the jsdom render check, `act` and the
`docker` client, git/curl/make, `libportaudio2` and the ALSA utils. It exists for the box where
you cannot (or should not) install those: a locked-down laptop, a container with no root, the
one machine whose `apt` you are not allowed to touch. `.devcontainer/devcontainer.json` builds
the same image for VS Code's *Dev Containers: Reopen in Container*, and its
`postCreateCommand` is `make bootstrap`, so opening the folder leaves you in a tree whose tests
have just run.

```bash
docker build -f deploy/container/Containerfile.dev -t minirew:dev .   # or: make devcontainer-check
docker run --rm -it minirew:dev bash
make bootstrap BOOTSTRAP_ARGS=--yes && make lint && make quick        # inside
```

`make devcontainer-check` (`scripts/ci/dev_container_check.sh`) is those commands as one check:
it builds the image, then a throwaway image `FROM` it that COPYs this checkout in (so your host
`.venv` is never what passed), compares each installed tool against the pin the Containerfile
claims, runs `make bootstrap` + `make lint` + `make quick` inside, and finishes with what
`scripts/ci/run_all.sh --list` says about the runner. With no `podman` or `docker` it **skips
and says so** rather than reds - the same rule `scripts/ci/deploy_check.sh --container` follows.

The versions are written in two places (the Containerfile and `devcontainer.json`) and **checked
as one**: `tests/test_dev_container.py` reads the CI files themselves and fails if the pinned
interpreter is not the one in `.python-version` and a row of the `ci.yml` matrix, if the uv
pin is under `[tool.uv] required-version` or disagrees with bootstrap's, if node's major is not
what `actions/setup-node` installs or is under `package.json`'s `engines` floor, or if the two
copies of a version stop matching each other. That is what keeps a dev image from drifting a
month after the ticket that added it.

What a container cannot do by itself, and does not pretend to:

| mount | what it buys, and what it costs |
| --- | --- |
| `/dev/snd` (`--device`, plus `--group-add <host audio gid>`) | real capture and playback: the UMIK-2 and the Flex HT are `/dev/snd/*` nodes on the host, mode `0660` group `audio` **there**. Without it `minirew audio list` is empty and every hardware check reports `skip`, which is exactly what CI does and is fine for the suite |
| `/var/run/docker.sock` (`-v`, plus `--group-add <host docker gid>`) | `make ci` under `act`: act needs a daemon and the only one available is the host's. Three costs, all in `.devcontainer/devcontainer.json`'s commented `runArgs`: the container's user must be in the **host's** docker gid; act hands the daemon a *host* path, so a job container only sees the checkout if that same absolute path exists on the host; and anything that stops or removes containers now reaches every container that daemon runs - which is why `"shutdownActions": []` is not decorative |
| nothing (the default) | the honest case, and the one CI itself is: no socket, so act can never start a job container. `bash scripts/ci/run_all.sh --list` then prints `runner act (...)` **and** `note act needs a container engine and none is reachable here: no docker socket and no $DOCKER_HOST (mount /var/run/docker.sock, or --runner local)` - and `--runner local` remains available, at act's expense: no isolation, no other Pythons |
| still skipped either way | the `runs-on: [self-hosted, hardware]` jobs. act needs `--self-hosted` and an image carrying those labels, and the udev/USB steps are only honest with the rig plugged in - mounted socket or not (§3) |

The image ships **no sudo** and **no `.venv`**: a package you need is a line added to the
Containerfile (so the next box gets it too), and the environment belongs to the checkout -
`make bootstrap` builds it, from `uv.lock`, on the pinned interpreter. The build does warm
uv's and npm's caches from the two committed lock files, which is both why the first `uv sync`
inside a container is not a download and a build-time proof that the locked sets install on
that interpreter.

---

## 4. The pins: the interpreter, uv, the lock, and the actions

A fresh clone and a CI job are supposed to be the same machine, downloading the same packages
onto the same interpreter, running the same actions.  Four rules make that true, and all four
are declared in the tree rather than remembered by whoever set up a runner.  (§4.5 and §4.6 are
then about what those pins point *at*: the advisories published against the locked Python set,
and the one Node dependency the render check installs.  §4.7 pins the three things that are not
dependencies at all - whether a test may reach the network, and what "now" and "1 234,5" mean.)

| pin | where it is declared | what it refuses |
| --- | --- | --- |
| the interpreter: **3.12** | `.python-version` (plus `UV_PYTHON_DOWNLOADS=never` in `scripts/ci/uv_env.sh`, and `UV_PYTHON` per matrix row in `ci.yml`) | `uv sync` picking up whatever `python3` is on PATH, or downloading an interpreter the tests were never run on - a box without 3.12 is told to `uv python install 3.12` instead |
| the package set | `uv.lock`, gated by `scripts/ci/lock_check.sh` (`Lock file is current`, `make lock-check`) | a `pyproject.toml` bump that skipped `uv lock`: every install here is `uv sync --frozen`, which reads the lock and never the manifest, so the drift is a green job measuring something nobody declared. Red means: `uv lock`, then commit **both** files (`make lock` runs it for you) |
| the uv binary | `[tool.uv] required-version = ">=0.5"` in `pyproject.toml` | an uv too old to read this lock the way it was written - it says so instead of resolving a second way and rewriting the file |
| the actions themselves | every `uses:` in `.github/workflows/*.yml` is a full commit SHA with its version in a comment (§4.2) | a retagged upstream (`@v4` moved to a new commit) changing what a job runs with no diff in this repository |

`scripts/ci/lock_check.sh` is the only one of the three that is a step of its own, because it
is the only one that can drift inside a green tree: `uv lock --check` answers "does the lock
still match the manifest?" in milliseconds, and on a machine with no uv it reports the skip
and what it skipped rather than passing silently.  `tests/test_ci_contract.py` pins the rest:
that `.python-version` exists, is a row of the test matrix, matches what the non-matrix jobs
install, and that the lock step is still there.

A pin nobody reads is a comment, so the *interpreter* pin has two readers. `minirew doctor`'s
`interpreter` row compares the running interpreter with `.python-version` and `warn`s - with
the `uv python install` that fixes it - on a box whose `.venv` was built on something else, so
a box on an interpreter no CI job runs is told rather than called ready; it reports `skip` on
the matrix legs, which name their own interpreter through `UV_PYTHON` on purpose
(`tests/test_setup_checks.py`). And `tests/test_setup_epic_acceptance.py` is the epic-level
version of the same idea: it walks the whole setup contract - the pins, doctor on a box with no
hardware, `make bootstrap`'s plan, the after-commit heartbeat, the workflow hygiene, and the
rule that each of those gates has both a test and a line in this page - in one module, so a
seam between two of them has somewhere to fail.

### 4.1 `make bootstrap`: which parts of CI the one command covers

`make bootstrap` (`scripts/setup/bootstrap.sh`, `mini-hv3.5`) is the bare-clone-to-green-tests
half of this page - the four steps that used to be scattered across README and the quickstart,
in the order that works. It is worth saying exactly which parts of CI it stands in for, and
which it does not, because "I ran bootstrap" is a claim about a specific set of things:

| bootstrap step | what it does | the CI step it matches |
| --- | --- | --- |
| prerequisites | git, curl/wget, python >= 3.11, `libportaudio2` looked up in the loader cache, node + jsdom as *optional* (only `make web-check` wants them), and the exact `apt`/`dnf` line for anything missing - never `sudo` itself | the hosted image plus `actions/setup-node` and `scripts/ci/jsdom_install.sh`; no job installs `libportaudio2`, which is why the test job's own `doctor` step reports it as a warning rather than a failure |
| uv | installed only if missing, at `UV_VERSION` and only after its installer's sha256 matches the pin in the script; anything else - airgapped, mismatch, no `sha256sum` - is reported and falls through to the pip path | `astral-sh/setup-uv` + `actions/setup-python`, both SHA-pinned (§4.2) |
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

### 4.2 The action pins: a job runs a commit, not a moving tag

Every `uses:` line in all three workflows names a full 40-character commit SHA, with the release
it is kept in a trailing comment:

```yaml
- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262  # v4.4.0
```

| action | pinned version | commit |
| --- | --- | --- |
| `actions/checkout` | `v4.4.0` | `11d5960a326750d5838078e36cf38b85af677262` |
| `actions/setup-python` | `v5.6.0` | `a26af69be951a213d495a4c3e4e4022e16d87065` |
| `astral-sh/setup-uv` | `v5.4` | `d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86` |
| `actions/setup-node` | `v4.4.0` | `49933ea5288caeca8642d1e84afbd3f7d6820020` |
| `actions/cache` | `v4.4.3` | `5133f8478ae37519f216edff3829e4b9a478972f` |
| `actions/upload-artifact` | `v4.6.2` | `ea165f8d65b6e75b540449e92b4886f43607fa02` |
| `actions/download-artifact` | `v4.3.0` | `d3f86a106a0bac45b974a628896c90dbdf5c8093` |
| `softprops/action-gh-release` | `v2.6.2` | `3bb12739c298aeb8a4eeaf626c5b8d85266b0e65` |
| `pypa/gh-action-pypi-publish` | `v1.12.4` | `76f52bc884231f62b9a034ebfe128415bbaabdfc` |

**Why.** `@v4` is a pointer upstream can move at any time: somebody retags `v4` on a Tuesday
evening and every job here starts running code nobody reviewed, with nothing in `git log` to show
it. A commit SHA cannot move, so the workflow file states exactly what runs - the same instinct
as bootstrap's sha256-pinned uv installer (§4.1) and the committed `uv.lock`. The comment is what
keeps a SHA reviewable: `git log -p` on a workflow then reads `v4.4.0 → v4.5.0` instead of two
opaque hex strings.

**Enforced, not remembered.** `tests/test_ci_contract.py` fails the suite if a `uses:` ref is not
40 hex characters, if a pin has no version comment, or if the table above stops agreeing with the
workflow files.

**Bumping a pin** takes about three minutes - and do not type a SHA off a web page, resolve it:

```bash
action=actions/upload-artifact           # owner/repo
tag=v4.6.2                               # the release you want; read its notes first
ref="$(git ls-remote "https://github.com/$action" "refs/tags/$tag^{}" | cut -f1)"
[[ -n "$ref" ]] || ref="$(git ls-remote "https://github.com/$action" "refs/tags/$tag" | cut -f1)"
printf '%s -> %s\n' "$tag" "$ref"       # this is what goes after the `@` in the workflow
```

The `^{}` suffix is the peeled commit and it is the one to use when it exists: annotated tags
(`astral-sh/setup-uv`, `pypa/gh-action-pypi-publish`) otherwise print the *tag object's* SHA,
which GitHub will not accept in a `uses:`.  Lightweight tags (`actions/checkout`,
`actions/setup-python`, `actions/setup-node`, `actions/upload-artifact`,
`actions/download-artifact`, `actions/cache`, `softprops/action-gh-release`) have no peeled
ref, so the plain tag ref already is the commit.

Then:

1. change **every** `uses:` line for that action - most of them are used in more than one
   workflow - and keep the `# vX.Y.Z` comment honest; it is the only human-readable half;
2. read the upstream release notes first: a major bump (`v4` → `v5`) is a deliberate behaviour
   change and belongs in a commit of its own, not folded into a chore;
3. `bash scripts/ci/test.sh --no-lint` (or `make test`), which is where a stale comment or a
   stale row in the table above turns red.

No `dependabot.yml` / Renovate is configured here, so bumps stay manual: a bot PR that moves a
SHA is a change to the machinery that runs these tests, and it should read like one.

### 4.3 Job timeouts: a hang is a red X, not a six-hour runner

An unset `timeout-minutes` means GitHub's own default - 360 minutes per job.  Nothing here needs
six hours, so every job declares its own ceiling, set a little above the wall clock it really
takes:

| workflow | job | `timeout-minutes` | what the time is for (observed) |
| --- | --- | --- | --- |
| `ci.yml` | `lint` | 10 | lock-drift check, `ruff`, `mypy`, `act --list`, release-consistency (~1-2 min) |
| `ci.yml` | `test` | 30 | **per matrix leg**: pytest under coverage, then the smoke, doctor, optimiser, web, headless and quickstart replays (~10-14 min) |
| `ci.yml` | `deploy` | 15 | staged install plus a live control API off the EnvironmentFile (~2 min) |
| `benchmark.yml` | `benchmark` | 30 | the fixed-seed DSP workloads and the baseline compare (~2 min) |
| `security.yml` | `audit` | 10 | `uv export` + one OSV pass over the locked set, then the table (~30 s) |
| `release.yml` | `release` | 20 | the gate, the sdist + wheel, the artefact checks (~1-2 min) |
| `release.yml` | `pypi` | 20 | uploading two files that were already built |

A job that hits its ceiling is reported as a timeout, and the log's last started step is where it
hung - which is the first question you would ask anyway.  Raise a number when a leg genuinely got
slower; the guard test names the job whose value no longer matches this table and refuses anything
outside `1..360` (GitHub caps a job at 360 min, so a bigger number is decoration).

They are per **job** on purpose.  A step-level `timeout-minutes` would be more precise, but the
step that matters is `bash scripts/ci/test.sh` - one call into a script (§1) - so the precision
would have to live in the script regardless.

### 4.4 Retries: the install gets three attempts

`uv sync --frozen` downloads the whole dependency set from the index.  One dropped connection in
the middle of that is a flake, not a broken tree, and until now it arrived as an unrelated red X
that someone re-ran by hand.  `scripts/ci/uv_env.sh` - the helper every CI job and every local
entry point installs through - now retries it:

```
== uv sync --frozen (installs the project + dev tools from uv.lock, on python 3.12, pinned by .python-version) ==
uv sync --frozen: attempt 1 of 3
error: Failed to fetch: files.pythonhosted.org (connection reset by peer)
uv sync --frozen: attempt 1 of 3 failed; retrying in 5s
uv sync --frozen: attempt 2 of 3
Resolved 52 packages in 1.1s
uv sync --frozen: OK on attempt 2 of 3 (the earlier attempts were flakes)
```

| knob | default | meaning |
| --- | --- | --- |
| `UV_SYNC_ATTEMPTS` | `3` | tries before the install is declared broken |
| `UV_SYNC_RETRY_DELAY` | `5` | base backoff in seconds, linear (5 s, then 10 s); `0` waits for nothing |

Two refusals are **not** retried, because waiting cannot fix them and the message that names the
fix is already printed: uv could not find the interpreter `.python-version` pins (the
`UV_PYTHON_DOWNLOADS=never` rule, §4), and `uv.lock` disagrees with `pyproject.toml` (which
`scripts/ci/lock_check.sh` gates anyway).  Everything else gets all three attempts.

It lives in the sourced helper rather than in a YAML retry step for the same reason everything
else here does (§1): the workflow files hold no logic.  A retry in the YAML would also only exist
on a hosted runner, so local and `act` would keep dying on the first hiccup while CI quietly
retried.  `tests/test_ci_contract.py` runs the retry for real against a fake `uv` that fails its
first call, and asserts the log reports the second attempt.

### 4.5 The dependency audit: a pin is only as safe as the advisory against it

`make audit` (`scripts/ci/audit.sh`, `mini-hv3.4`) asks the question the four pins above do not:
not "is this the same package set everywhere" but "is this package set known to be broken".
`uv.lock` pins 51 packages, and a pin is permanent in exactly the way an advisory is not - the
CVE against a version is usually published weeks after the commit that pinned it, on a tree that
has not moved since.  So it runs on every commit *and* on a weekly schedule
(`.github/workflows/security.yml`, Mondays 04:37 UTC), and it audits the **lock**, not the box:

```bash
bash scripts/ci/audit.sh                # what CI runs: uv export --frozen | pip-audit, severity-gated
bash scripts/ci/audit.sh --venv         # a box with no uv: audit the synced .venv instead
bash scripts/ci/audit.sh --report F     # judge a saved report, no network (replays an artifact)
bash scripts/ci/audit.sh --strict       # no tool / no service is an error, not a reported skip
```

| piece | where it lives | what it is for |
| --- | --- | --- |
| the audited set | `uv export --frozen --no-emit-project` - the same file `uv sync --frozen` installs from | so the answer is about `uv.lock`, and therefore about every clone, every matrix leg and `make ci` at once, rather than about whatever happens to be in one `.venv` |
| the advisories | `pip-audit --no-deps --vulnerability-service osv` (via `uv tool run`, or `.venv/bin/pip-audit` when it is installed) | pip-audit finds the advisory; `--no-deps` because the export already is the whole closure |
| the severity | `scripts/ci/audit_report.py`, one osv.dev lookup per advisory found | pip-audit reports no severity, and the gate is severity-shaped: **high and critical fail**, moderate and low are printed and left alone, and an advisory whose rating could not be read fails too - "nobody told us how bad it is" is not a clean bill of health |
| the exceptions | `.ci/audit-ignore.toml`, committed | see below |
| the record | `.ci/artifacts/audit-raw.json` (pip-audit's own output) and `audit-report.json` (the verdict), both uploaded, plus the same table in `$GITHUB_STEP_SUMMARY` | a verdict that can be re-run offline: `bash scripts/ci/audit.sh --report .ci/artifacts/audit-raw.json --severity off` |

```
== advisories ==
PACKAGE  VERSION  ADVISORY         SEVERITY  FIX  STATUS
pillow   13.0.0   CVE-2026-137940  moderate  -    INFORMATIONAL  osv:GHSA-rr9w-vmjp-9cg9

AUDIT: OK - 0 failing, 0 ignored with a reason and a date, 1 informational
```

**The exception file, and why it has an expiry.** `.ci/audit-ignore.toml` is where "this one does
not apply here" gets written down:

```toml
[[exception]]
id      = "GHSA-rr9w-vmjp-9cg9"   # the advisory, by either of its names
package = "pillow"                # optional, and worth writing
reason  = "no untrusted images reach this code path; the upstream fix is a major bump"
expires = "2026-07-01"            # the day this stops being true
tracker = "mini-hv3.4"            # optional
```

Four rules fail the run, and they are the reason the file is worth having: an entry with no
reason (or one under 20 characters), an entry with no expiry, an entry whose expiry has passed,
and an entry that matches nothing in the report.  Each prints with the reason that is on file, so
the failure message carries the thing you needed in order to decide.  An ignore list that can
only silence is a mute button, and mute buttons get left on; an ignore list that expires is a
calendar reminder that somebody once wrote down *why*.  The file is committed on purpose
(`.gitignore` ignores `.ci/*` and un-ignores exactly that path) - an exception list nobody can
review is not an exception list.

A red audit is fixed the same way as any dependency bump: `uv add <pkg>@<fixed-version>` (or
raise the floor in `pyproject.toml`), `uv lock`, commit `pyproject.toml` and `uv.lock` together -
`scripts/ci/lock_check.sh` is the sibling gate that makes that commit complete.  There are no
exceptions in force right now; the commented example in the file is the shape to copy when there
is one.

**Enforced, not remembered.** `tests/test_ci_contract.py` runs the script for real: a planted
high advisory makes it exit non-zero, a valid exception makes it green again, an expired or
unused exception fails with its reason in the output, and a stub reason ("will fix") is refused.
It also refuses a `security.yml` that stops being thin, loses a trigger, drops the schedule,
forgets its `timeout-minutes`, or starts containing the coverage or benchmark job instead of
sitting alongside them.

### 4.6 The render check's Node dependency: pinned, installed with npm ci

The one Node dependency in this repository is jsdom, and it is only used by the render half of
`make web-check` - the step that executes the served console against a DOM.  It used to be
installed as `npm install --no-save --prefix .ci/jsdom jsdom`, i.e. "whatever npm resolves
today", which meant the check that proves the console still paints could change behaviour between
two identical commits.  So:

| piece | where | what it pins |
| --- | --- | --- |
| `package.json` | repo root, committed | `"jsdom": "29.1.1"` - an exact version, not a range |
| `package-lock.json` | repo root, committed | the whole tree, integrity hashes included (`lockfileVersion` 3) |
| `scripts/ci/jsdom_install.sh` | the CI step, and `make web-check`'s helper | `npm ci` against those two files into `.ci/jsdom`; exits 0 whatever happens, but never silently: every path prints which half of the console check it just skipped, and why |
| the cache | `ci.yml`, `actions/cache` keyed on `hashFiles('package-lock.json')` | the installed tree, so it changes exactly when the pinned version does - and a warm cache is what makes the install step a no-op instead of a download |

The script compares the version already in `.ci/jsdom` against the locked one before asking the
registry anything, so the second run is a no-op (`already present at 29.1.1 (the locked version)
- no-op`) and a stale tree is replaced by `npm ci`.  Bumping it is a two-file commit, the same
shape as `pyproject.toml` + `uv.lock`:

```bash
npm install jsdom@29.2.0 && npm install --package-lock-only   # then commit both files
bash scripts/ci/jsdom_install.sh --status                     # locked vs installed; installs nothing
```

`tests/test_ci_contract.py` refuses the two files drifting apart, an exact-version spec turning
back into a range, the script losing `npm ci`, and the cache key losing the lock file.

### 4.7 Hermeticity: no egress, and a pinned clock, timezone and locale

The dependency pins make a job *install* the same way; this is about it *running* the same way.
A green job that only passes on the machine that recorded it is not a setup, so the test job is
hermetic in three specific senses, and each one is guarded by a test that fails when the
property is lost.

| pin | where it is declared | what it refuses |
| --- | --- | --- |
| **no outbound network** | `tests/conftest.py` wraps `socket.socket.connect`, `connect_ex`, `create_connection` and `getaddrinfo` for the whole session | a test reaching anything but loopback: the attempt raises `NetworkBlocked` before the syscall, with the host, the policy and the way out in the message. Loopback stays open on purpose - the `minirew serve` + `minirew --remote` smokes, the web checks and the API tests all talk to a server the test itself started on `127.0.0.1` |
| the policy, defaulted | `export MINIREW_TEST_NETWORK="${MINIREW_TEST_NETWORK:-deny}"` in `scripts/ci/test.sh` | a job that forgot to be strict. A value that is not exactly `allow` keeps the guard on, so a typo is neither an outage nor a hole |
| the sanctioned exception | the `allow_network` fixture in `tests/conftest.py` | egress becoming accidental: a test that wants the internet has to say so, in one line, next to the request. There are none in the tree, and `tests/test_hermetic.py` fails if a committed file under `tests/` grows a public URL - loopback, a reserved placeholder name (`*.invalid`, `*.example`, `*.test`), a documentation address, or a line marked `hermetic: documentation-only` are what it accepts instead |
| **a pinned clock** | `minirew.util.utc_now` is the only call in the package that asks a clock what time it is, and `frozen_clock` / `freeze_clock()` in `tests/conftest.py` replace that binding (and every module that imported it) | a run id, a `manifest.json`, a plan's `generated_at` or a preset's `<lastsaved>` depending on when CI ran. `tests/test_determinism.py` greps `src/` for a bare `datetime.now` and refuses one |
| **a pinned timezone and locale** | `TZ=UTC` and `LC_ALL`/`LANG` (the first UTF-8 locale the box has, `C.UTF-8` on a runner) exported by `scripts/ci/test.sh`, re-pinned by the conftest inside the process | a stamp that moves with the runner's zone and a number that prints with the runner's separators. `TZ` is exported, so the CLI subprocesses the script starts (smoke, doctor, optimize) agree with pytest |

Loosening it is always deliberate, and always one run:

```bash
MINIREW_TEST_NETWORK=allow scripts/ci/test.sh     # egress for this run only (also: make test)
bash scripts/dev/fetch_fixtures.sh                # re-vendor upstream fixtures (needs egress;
                                                  # it is a plain script, so no guard applies)
```

and inside one test:

```python
def test_the_registry_answers(allow_network):  # why: this test's whole subject is a real fetch
    ...
```

A refusal reads like this, and that is the whole point - the fix is in the message:

```
NetworkBlocked: the test suite is hermetic: socket.create_connection to metrics.example:443
was refused before leaving the process.
  policy:   deny (MINIREW_TEST_NETWORK=unset -> deny by default)
  allowed:  loopback only - 127.0.0.0/8 and ::1, so a server this test started still works
  way out:  ask for the `allow_network` fixture in conftest, with one line saying why, or run
            the job with MINIREW_TEST_NETWORK=allow
```

Two honest limits. The guard is in-process, so a *child* process - the `minirew serve` a remote
smoke starts - is not policed by the wrappers; the exported variable is what tells it what the
job decided, and nothing in the suite starts a child that wants the internet. And the audit job
(§4.5) is allowed to talk to the advisory feeds: `scripts/ci/audit.sh` is not run under pytest,
which is where the guard lives.

The clock pin is what lets "reproducible" be tested in one run instead of two runs eight hours
apart: `tests/test_determinism.py` freezes the clock at two instants, writes the plan, report,
table and REW text twice, and requires the bytes to match - in a different timezone, again.
The committed goldens under `tests/golden/report/` are stamped with a fixed `generated_at`
(`make report-goldens` re-records them, deliberately), so a golden that ever drifts with the
date is a golden that was recorded wrong.

`pytest` announces all of this in its header line before the first test runs, so there is no
need to guess what a stranger's run was configured with:

```
hermetic: network=deny (MINIREW_TEST_NETWORK=unset, so deny), tz=UTC, locale=C.UTF-8
```

and at the end of a run it says out loud how much it refused:

```
hermetic: refused 3 outbound connects: metrics.example:443, pypi.org:443
```

### 4.8 What the jobs tell you on the pull request: diff coverage and the benchmark trend

Both measurement jobs used to report a verdict and nothing else. The coverage job gated the
package at 85 %, the benchmark job failed on a >20 % regression, and everything a reviewer
actually wanted to know - *does this patch test its own code*, *did this make deconvolution
slower, and is it slower every week* - was in an artifact or scrolled past in a log. Two thin
steps now put those numbers on the pull request, one per job, each still a single call into
`scripts/ci`:

```bash
bash scripts/ci/coverage_report.sh     # == `make cov` (step 2 of the coverage job)
bash scripts/ci/bench_report.sh        # == `make bench` (step 2 of the benchmark job)
```

| piece | what it answers | where the block goes |
| --- | --- | --- |
| `scripts/ci/coverage_report.py` | the package total against the floor, the files with the most uncovered lines, and **diff coverage**: of the lines this patch adds that coverage could measure, how many ran | stdout, `$GITHUB_STEP_SUMMARY`, and one PR comment |
| `scripts/ci/bench_report.py` | the cases between 10 % and the 20 % gate - slower, under the gate, warning - and the trend, from `benchmarks/history.json` | stdout, `$GITHUB_STEP_SUMMARY`, and one PR comment |
| `scripts/ci/pr_comment.py` | how a block gets onto the pull request: find its own comment by marker, edit it, never stack | the only code in either script that touches GitHub at all |

```
## Coverage

**91.9%** of the package is covered against an **85%** floor - PASS: 18,969 of 20,182 lines (94.0%)
and 4,931 of 5,814 branches (84.8%) - the total `pytest --cov-fail-under` gates, which is not the
line rate on its own.

**Diff coverage: 50.0%** - 2 of 4 new executable lines covered, across 1 changed source file(s)
against `main`.
- `src/minirew/alpha.py`: 50.0% of 4 added line(s) - never ran: 13-14
- changed under the source tree but not measured by coverage: `src/minirew/newmodule.py`
Patch gate: not enabled - this branch has not opted in.
```

The headline is the **same total the gate compares against**, not the line rate: this package runs
coverage with `branch = true`, so a fully-taken branch counts as one and the total can read 91.9 %
while the lines alone read 94.0 %. Printing the second number next to a job that failed on the
first is how a summary gets ignored, so the block prints both and labels which one is the gate's.
Diff coverage itself is line-based, and says what it could not measure: a changed file the report
does not know about is named as unmeasured, and changed files outside `src/minirew` are counted out
loud rather than silently dropped.

**Reporting, not gating - with one opt-in exception.** `scripts/ci/test.sh` remains the coverage
gate and `scripts/benchmark/compare.py` the benchmark gate; the blocks report the same numbers
and cannot fail a job. The exception is deliberate and switched off everywhere today:
`coverage_report.py --fail-under-diff <pct>` will exit non-zero when a patch covers less than
that, so a branch can adopt a patch-coverage gate without touching the 85 % package floor,
without waiting for every other branch, and without a second copy of the package floor existing
anywhere. `--fail-under` is the floor *shown*, and `scripts/ci/coverage_report.sh` passes
`COV_FAIL_UNDER`, so the number on the page is the number that was enforced.

Both steps run with `if: always()`. That is not decoration: the run somebody wants the
diff-coverage number on is the run the floor just turned red, and the run worth a trend block is
the one that blew the gate. So neither script installs anything (standard library only, so a
broken `.venv` cannot take the report down with the step above it), neither can exit non-zero for
a reason it is reporting, and neither fails for want of an input: with no `coverage.xml` or no
`benchmarks/last.json` - which is what an `always()` step finds when the step above it died at
`uv sync` - it prints `SKIPPED`, names the step that should have written the file, and exits 0,
so the red X stays on the failure worth reading. (`--allow-missing` is that bargain; run the
script by hand without it and a missing file is still exit 2.)

**Which ref "this patch" is measured against.** In order: `--base`, `MINIREW_COV_BASE`,
`GITHUB_BASE_REF` (what a `pull_request` run is handed), the `before` of a `push` event, and
`HEAD^`. The `test` job's checkout is `fetch-depth: 0` because a depth-1 clone cannot resolve
any of them; an explicit `--base` that the clone cannot see is reported as missing rather than
quietly replaced by a different ref. A run with no diff to show still prints the package block.

**`benchmarks/history.json`, the trend, and why it is committed.** A job cannot read the previous
job's workspace, so a trend needs a file that outlives a run. It is committed for the same reason
the baseline is: `make bench` appends this run's per-case medians (bounded to the last 30), a
human commits the diff, and the next run has a previous run to compare against. The job reads it,
appends its own entry in the workspace and uploads it with the artifact; it never rewrites the
committed copy. So yes, `make bench` leaves `benchmarks/history.json` modified in your tree -
that is the same bargain as `make bench-update`: commit the diff when the run is one worth
remembering (it usually is, that is what the trend is made of), check it out when it is not. An
unreadable history is a lost trend and a printed note, never a red job.

**A test session is not a workflow step.** `make ci` runs the suites from inside a job, and half
of `tests/test_ci_contract.py` runs `scripts/ci/*.sh` for real - so the report scripts would
gladly append their fixture output to the *job's own* run summary, and a planted
`**FAIL** - example-dsp GHSA-0000-...` advisory table from a fixture used to land above the real
coverage block on every coverage job. `tests/conftest.py` now scrubs `$GITHUB_STEP_SUMMARY`,
`$GITHUB_OUTPUT` and `$GITHUB_ENV` in `pin_environment()`, next to the timezone and the locale:
the same reason, the same mechanism - a child of the suite cannot depend on, or write into,
something outside the test. A test that means to exercise those variables sets them itself.

**Least privilege, and the honest degradation.** Workflow-level `permissions:` is still
`contents: read`. `pull-requests: write` is set on exactly the two jobs that post a comment, and
nothing else. `scripts/ci/pr_comment.py` posts through `gh api` and needs a token; with none -
which is what a fork gets, since a `pull_request` run from a fork is read-only by design - it
prints which condition was missing (`no GITHUB_TOKEN`, `gh is not installed`, `not a
pull_request event`, `posting failed`) and leaves the block in the step summary. One comment per
report per pull request: the body carries an HTML marker, and the next push edits that comment
instead of stacking a second one. `MINIREW_PR_NUMBER=123` points it at a pull request from a
local run.

**Enforced, not remembered.** `tests/test_ci_reports.py` renders both blocks from committed
fixtures (`tests/ci_fixtures/coverage`, `tests/ci_fixtures/bench`) and a throwaway `git` repo -
no network, no GitHub. It pins that a 14 % regression is a warning on a green job while a 26 %
one is still `compare.py`'s failure, that `--fail-under-diff` is the only thing in the coverage
report that can fail a run, that a below-floor total is reported without being re-gated here, that
the step summary is appended rather than overwritten, that the history is bounded and survives
corruption, and that the PR comment is created once and updated after that - against a stub `gh`
that records its calls, so the token handling is tested and never printed.
`tests/test_ci_contract.py` pins the wiring: one step per job, `if: always()`, and
`pull-requests: write` scoped to the jobs that have a step to use it.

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
| a job log ends in `timed out after 10m` / `The operation was canceled. ... timeout` | the job hit its `timeout-minutes` (§4.3). The last step it started is where it hung; fix the hang rather than raising the number |
| `uv sync --frozen: attempt 1 of 3 failed; retrying in 5s` | an index hiccup, and the retry is doing its job. Only the last attempt's error is the real one (§4.4) |
| the local fallback hangs on an install | `timeout-minutes` is a hosted-runner feature; the `local` runner does not enforce it. Ctrl-C is your timeout (§3) |
| `NetworkBlocked: the test suite is hermetic: ... to <host> was refused` | a test tried to leave the machine (§4.7). Loopback is open, so this is a real external host: point the test at a fixture or a server it started itself, or ask for `allow_network` with a reason |
| `hermetic: refused N outbound connects` at the end of a green run | the guard caught attempts that the code then swallowed. Green is not the same as innocent - go and look at what it refused |
| a report/plan golden changes between two runs of the same commit | something stamps with the wall clock again; `tests/test_determinism.py` names the module (the rule is: ask `minirew.util.utc_now`, and take `frozen_clock` if you need the answer to be fixed) |
