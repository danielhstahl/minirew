# minirew - one place for the things CI runs.
#
# Every target is a thin wrapper around scripts/ci/*.sh, so `make cov` and the GitHub
# Actions job named "Tests and coverage" run exactly the same code.  `make help` lists
# the lot, `make help-ci` maps each CI job to its target.

PYTHON ?= .venv/bin/python
RUFF   ?= .venv/bin/ruff
MYPY   ?= .venv/bin/mypy
# The coverage floor the test job is gated at.  Keep it at 85:
# scripts/ci/check_coverage_floor.py and tests/test_ci_contract.py fail the build if it
# drops below that without a written reason in the same file.
COV_FAIL_UNDER ?= 85
BENCH_ARGS     ?= --compare
# Where the console smoke leaves the payloads the jsdom render check replays.  Empty means
# a temporary directory, which is what two runs sharing a checkout want.
WEB_FIXTURES   ?=

# uv is the environment manager of record: `uv sync` then `uv run make <target>`.
# The CI jobs install with `uv sync --frozen` themselves (scripts/ci/uv_env.sh), so every
# target also works on a bare checkout.  Two pins come with that, both set by
# scripts/ci/uv_env.sh and .python-version: the interpreter (3.12, what the non-matrix CI jobs
# use) and the rule that uv never downloads an interpreter on its own - install one on purpose
# with `uv python install 3.12`.
UV ?= uv
# Passed straight to scripts/setup/bootstrap.sh by `make bootstrap`, e.g.
# `make bootstrap BOOTSTRAP_ARGS=--dry-run` to see the plan, or `--yes` for a rebuilt box.
BOOTSTRAP_ARGS ?=

.DEFAULT_GOAL := help
.PHONY: help bootstrap install sync lock lock-check lint lint-fix format type test quick cov floor bench bench-update \
        smoke ci ci-container hooks hooks-status ci-status fixtures fixtures-refresh fixtures-fetch addrmap spike snapshots \
        optimize-check report-goldens web-check headless-check deploy-check devcontainer-check quickstart-check \
        release-check release-mode release-build release-notes audit audit-raw clean help-ci bench-report

help: ## show these targets
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

bootstrap: ## one command from a bare clone to a green test run (prereqs, uv, .venv, hook, doctor, quick)
	bash scripts/setup/bootstrap.sh $(BOOTSTRAP_ARGS)

install: ## install the package + dev tools into .venv (pip path)
	$(PYTHON) -m pip install -e '.[dev]'

sync: ## create/refresh the uv environment from uv.lock (includes dev tools)
	$(UV) sync

lock: ## re-record uv.lock from pyproject.toml (commit it together with pyproject.toml)
	$(UV) lock

lock-check: ## the lock-drift gate: uv.lock must still match pyproject.toml (the lint job's first step)
	bash scripts/ci/lock_check.sh

audit: ## the dependency audit: everything uv.lock pins, against the published advisories (mini-hv3.4)
	bash scripts/ci/audit.sh

audit-raw: ## the same audit against the synced .venv instead of uv.lock (a box with no uv)
	bash scripts/ci/audit.sh --venv

lint: ## ruff check + ruff format --check + mypy (what the lint job runs)
	bash scripts/ci/lint.sh

lint-fix: ## apply ruff and ruff-format fixes
	bash scripts/ci/lint.sh --fix

format: ## rewrite the tree with ruff format
	$(RUFF) format src tests scripts

type: ## mypy over src/ only
	$(MYPY) src

test: ## what the test job runs: pytest with the coverage floor + the smoke run
	bash scripts/ci/test.sh --no-lint

quick: ## pytest without the slow-marked numerics and without coverage
	bash scripts/ci/test.sh --no-lint --no-cov --quick

cov: ## pytest with the coverage floor, then the coverage block (floor, top uncovered, diff coverage)
	@status=0; \
	COV_FAIL_UNDER=$(COV_FAIL_UNDER) bash scripts/ci/test.sh --no-lint || status=1; \
	COV_FAIL_UNDER=$(COV_FAIL_UNDER) bash scripts/ci/coverage_report.sh || status=1; \
	exit $$status

floor: ## show every declared coverage floor and whether the guard accepts them
	$(PYTHON) scripts/ci/check_coverage_floor.py --print

bench: ## benchmarks: the >20% gate (compare.py), then the trend block (warning band + history)
	@status=0; \
	bash scripts/ci/bench.sh $(BENCH_ARGS) || status=1; \
	bash scripts/ci/bench_report.sh || status=1; \
	exit $$status

bench-update: ## re-record benchmarks/baseline.json on this machine (then commit it)
	bash scripts/ci/bench.sh --update

bench-report: ## the benchmark trend block on its own, from the last benchmarks/last.json
	bash scripts/ci/bench_report.sh

smoke: ## hardware smoke self-test against the fake backend
	$(PYTHON) scripts/hw_smoke.py --self-test --json >smoke-report.json
	@echo "wrote smoke-report.json"

doctor: ## is this box ready to measure? (install, config, rig, audio, devices, calibration, minidsp, udev, store)
	$(PYTHON) -m minirew.cli doctor

ci: ## run every workflow (coverage, benchmarks, release) locally: act-mcp -> act -> local
	bash scripts/ci/run_all.sh

hooks: ## install the post-commit hook that runs `make ci` after every commit
	bash scripts/dev/install-hooks.sh

hooks-status: ## is the after-commit hook installed and current, and did HEAD get checked?
	bash scripts/ci/hook_status.sh

ci-status: ## the same three answers as hooks-status: hook, runner, HEAD's run record (.ci/last-run.json)
	bash scripts/ci/hook_status.sh

fixtures: ## verify the vendored miniDSP/REW/MSO fixtures against tests/fixtures/expected.json
	$(PYTHON) scripts/dev/fixtures.py --check

fixtures-refresh: ## re-record sha256/size/shape in the fixture manifest after a deliberate change
	$(PYTHON) scripts/dev/fixtures.py --refresh

fixtures-fetch: ## re-pull the fixtures from the pinned upstream commit, then verify (needs curl)
	bash scripts/dev/fetch_fixtures.sh

addrmap: ## regenerate data/minidsp_addr_map.json from the vendored Flex HT presets
	$(PYTHON) scripts/dev/minidsp_addrmap.py

spike: ## re-derive every numeric claim in docs/minidsp-xml.md (float32, bypass, biquads)
	$(PYTHON) scripts/dev/minidsp_spike.py --quiet

snapshots: ## re-record the `xml inspect|diff|validate` tables under tests/golden/minidsp/
	$(PYTHON) scripts/dev/minidsp_snapshots.py

optimize-check: ## optimiser end to end on the fake backend: measure, plan, four artefacts, check
	bash scripts/ci/optimize_check.sh

web-check: ## the web console: script syntax, live SSE smoke, and the jsdom render check
	FIXTURES=$(WEB_FIXTURES) bash scripts/ci/web_check.sh

headless-check: ## the remote CLI: real server + installed console script, no sound card (mini-pep.6)
	bash scripts/ci/headless_check.sh

deploy-check: ## the Linux service: staged install, EnvironmentFile -> live server, udev/units (mini-pep.5)
	bash scripts/ci/deploy_check.sh

devcontainer-check: ## build deploy/container/Containerfile.dev and prove bootstrap/lint/quick pass in it (mini-hv3.8)
	bash scripts/ci/dev_container_check.sh

quickstart-check: ## replay docs/quickstart.md end to end with no hardware (mini-e39.1)
	bash scripts/ci/quickstart_check.sh

release-check: ## the release gate: version bump + changelog entry since the last tag (mini-me4.6)
	bash scripts/ci/release_check.sh

release-mode: ## what kind of release this ref is, and what it would publish (writes nothing)
	bash scripts/ci/release_mode.sh

release-build: ## build the sdist + wheel and prove they carry the declared version
	bash scripts/ci/release_build.sh

release-notes: ## the changelog section for the version pyproject.toml declares
	$(PYTHON) scripts/ci/release_check.py notes

report-goldens: ## re-record the plan/report goldens under tests/golden/report/ (read the diff!)
	$(PYTHON) scripts/dev/report_goldens.py

clean: ## remove caches, coverage output and run directories
	rm -rf .pytest_cache .ruff_cache .coverage coverage.xml coverage.cobertura.xml \
		smoke-report.json smoke.json runs dist build src/*.egg-info release-notes.md
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +

help-ci: ## show which CI job runs which target
	@echo "lint      -> make lint          (ruff check, ruff format --check, mypy src)"
	@echo "test      -> make test          (uv sync, floor guard, pytest --cov at $(COV_FAIL_UNDER)% + smoke)"
	@echo "cov       -> make cov           (test.sh, then coverage_report.sh: the floor, the top uncovered files, diff coverage)"
	@echo "benchmark -> make bench         (run_benchmarks.py + compare.py + bench_report.py: the gate and the trend block, .github/workflows/benchmark.yml)"
	@echo "audit     -> make audit         (scripts/ci/audit.sh: the locked set vs the published advisories, .github/workflows/security.yml)"
	@echo "(guard)   -> make floor         (scripts/ci/check_coverage_floor.py)"
	@echo "(guard)   -> make lock-check    (scripts/ci/lock_check.sh: uv.lock matches pyproject.toml, mini-hv3.1)"
	@echo "(guard)   -> make audit         (scripts/ci/audit.sh: uv.lock vs the published advisories - .github/workflows/security.yml, mini-hv3.4)"
	@echo "(guard)   -> make fixtures      (scripts/dev/fixtures.py: vendored reference data vs its manifest)"
	@echo "(docs)    -> make addrmap       (scripts/dev/minidsp_addrmap.py: Flex HT word map -> data/)"
	@echo "(docs)    -> make spike         (scripts/dev/minidsp_spike.py: the Flex HT XML proofs)"
	@echo "(snap)    -> make snapshots     (scripts/dev/minidsp_snapshots.py: the xml CLI tables)"
	@echo "(plan)    -> make optimize-check (scripts/ci/optimize_check.sh: the CI plan check, mini-lu3.6)"
	@echo "(goldens) -> make report-goldens (scripts/dev/report_goldens.py: the plan/report goldens)"
	@echo "(web)     -> make web-check      (scripts/ci/web_check.sh: the console render + SSE smoke, mini-pep.2)"
	@echo "(remote)  -> make headless-check (scripts/ci/headless_check.sh: minirew --remote end to end, mini-pep.6)"
	@echo "(deploy)  -> make deploy-check    (scripts/ci/deploy_check.sh: the systemd/udev/container artifacts, mini-pep.5)"
	@echo "(devbox)  -> make devcontainer-check (scripts/ci/dev_container_check.sh: build the DEV image and run bootstrap/lint/quick in it, mini-hv3.8)"
	@echo "(docs)    -> make quickstart-check (scripts/ci/quickstart_check.sh: docs/quickstart.md replayed, mini-e39.1)"
	@echo "(release) -> make release-check (scripts/ci/release_check.sh: version bump + changelog entry since the last tag)"
	@echo "(release) -> make release-mode  (scripts/ci/release_mode.sh: what this ref may publish - .github/workflows/release.yml)"
	@echo "(release) -> make release-build  (scripts/ci/release_build.sh: the sdist and wheel that carry the version)"
	@echo "(release) -> make release-notes  (the changelog section this version ships)"
	@echo "ci        -> make ci            (scripts/ci/run_all.sh: ci.yml + benchmark.yml, through act-mcp)"
	@echo "hooks     -> make hooks         (post-commit hook that runs make ci; docs/ci.md)"
	@echo "hooks-status -> make hooks-status (hook installed + current, the runner, HEAD's .ci/last-run.json)"
	@echo "ci-status -> make ci-status      (the same check: it answers 'was this commit checked, and how')"
	@echo "doctor    -> make doctor        (minirew doctor: is this box ready to measure, mini-hv3.2)"
	@echo "bootstrap -> make bootstrap     (scripts/setup/bootstrap.sh: bare clone to a green quick run, mini-hv3.5)"
	@echo "             it is the install plus the quick suite; the coverage floor and the benchmarks are 'make ci'"
