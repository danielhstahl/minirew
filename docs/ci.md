# CI on your machine: running the workflows after every commit

Every commit on this repository runs two GitHub Actions workflows:

| workflow | file | what it gates |
| --- | --- | --- |
| CI | `.github/workflows/ci.yml` | **lint + types**, **tests with the coverage floor** (85 %) + the simulated-rig smoke run + the optimiser, web-console and headless-CLI checks, and the **deployment artifacts** (systemd unit, udev rules, installer, container - `make deploy-check`) |
| Benchmark | `.github/workflows/benchmark.yml` | the DSP hot paths against the committed `benchmarks/baseline.json` (20 % gate) |

Both trigger on `push` (every branch), `pull_request` and `workflow_dispatch`, so "after
every commit" is what the hosted runner does.  This document is about doing the same thing
**locally**, before you push, through the act-mcp action runner.

```bash
bash scripts/ci/run_all.sh          # both workflows, best available runner  (== `make ci`)
bash scripts/ci/run_all.sh --list   # what would run, and where - runs nothing
bash scripts/dev/install-hooks.sh   # git runs run_all.sh after every commit  (== `make hooks`)
```

---

## 1. `scripts/ci/run_all.sh`

One command, both workflows, per-job verdicts.  It holds no CI logic of its own - the same
rule the workflow files follow: workflows and entry points stay thin, `scripts/ci/*.sh` and
`scripts/ci/run_workflows.py` do the work and are unit-tested (`tests/test_run_all.py`).

```
run_all: workspace /home/you/src/minirew
run_all: runner act-mcp (mcp http://host.docker.internal:59054/mcp)
run_all: 5 job(s) from 2 workflow(s); logs -> .ci/logs

WORKFLOW       JOB                                       STATUS  SECONDS  DETAIL                  LOG
-------------  ----------------------------------------  ------  -------  ----------------------  -------------------------
benchmark.yml  Benchmark                                 PASS    1.9      all runnable steps...   .ci/logs/benchmark__...
ci.yml         Lint and types                            PASS    3.2      pass                    .ci/logs/ci__lint.log
ci.yml         Tests and coverage (python-version=3.11)  PASS    14.3     pass                    .ci/logs/ci__test...
...
run_all: OK - 2 workflow(s), 3 pass, 0 fail, 2 skipped
```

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
* **secrets are not there.**  `secrets.CODECOV_TOKEN` is unset, so the Codecov step is
  skipped (the `if:` on it is evaluated locally: no token, no step).  The `coverage.xml`
  artifact is the record either way, and it lands in `.ci/artifacts/ci/`.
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
make test          # scripts/ci/test.sh --no-lint: floor guard, pytest --cov at 85 %, smoke run
make bench         # scripts/ci/bench.sh --compare against benchmarks/baseline.json
```

The test job runs four more scripts after `test.sh`, and they are the only steps in either
workflow that exercise an installed console script rather than the library:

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
  onto a vendored template, `report --check` / `xml validate` / `xml inspect` / `xml diff`, the
  `minidsp-rs` payload review (and `--apply`'s refusal), the re-measure and `verify`, and a
  real `minirew serve` driven over `--remote` including the artefact download. It ends
  `quickstart: PASS - N documented steps replayed …` and prints, as step 17, the hardware-only
  steps it could not fake. `--keep DIR` leaves the artefacts, `--verbose` keeps every command's
  output.

The same `--workflow` idea reaches act itself: `act push --workflow
.github/workflows/benchmark.yml`, or `-j benchmark` for a single job.

---

## 4. Troubleshooting

| symptom | what it is |
| --- | --- |
| exit `2`, "no `.github` directory" | run from the repo root / use `scripts/ci/run_all.sh` (see `mact.log`) |
| exit `3`, "act-mcp ... not reachable" | the MCP server is down; `git config --unset mact.require-mcp` to allow the fallback, or start act-mcp |
| `note: no act-mcp runner available; falling back` on stderr | expected on a machine with no act-mcp; the verdict came from act or from `local` |
| every job `skipped`, nothing ran | your filters matched nothing (`--list` shows what would run), or `--dryrun` was left on |
| docker errors | daemon down or socket not mounted; `--runner local` still gives a real verdict |
| `tests/test_run_all.py` fails after editing the runner | the runner's contract changed: the tests pin the exit codes, the precedence and the log parsing |
