# minirew - one place for the four things CI runs.
#
# Every target is a thin wrapper around scripts/ci/*.sh, so `make cov` and the
# GitHub Actions job named "Tests and coverage" run exactly the same code.
# `make help` lists the lot.

PYTHON ?= .venv/bin/python
RUFF   ?= .venv/bin/ruff
MYPY   ?= .venv/bin/mypy
COV_FAIL_UNDER ?= 80
BENCH_ARGS     ?= --compare

# uv is the environment manager of record: `uv sync` then `uv run make <target>`.
UV ?= uv

.DEFAULT_GOAL := help
.PHONY: help install sync lint lint-fix format type test quick cov bench bench-update \
        smoke clean help-ci

help: ## show these targets
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install: ## install the package + dev tools into .venv (pip path)
	$(PYTHON) -m pip install -e '.[dev]'

sync: ## create/refresh the uv environment from uv.lock (includes dev tools)
	$(UV) sync

lint: ## ruff check + ruff format --check + mypy (what the lint job runs)
	bash scripts/ci/lint.sh

lint-fix: ## apply ruff and ruff-format fixes
	bash scripts/ci/lint.sh --fix

format: ## rewrite the tree with ruff format
	$(RUFF) format src tests scripts

type: ## mypy over src/ only
	$(MYPY) src

test: ## pytest + the simulated hardware smoke run
	bash scripts/ci/test.sh

quick: ## pytest without the slow-marked numerics
	bash scripts/ci/test.sh --quick

cov: ## pytest with coverage, gated at COV_FAIL_UNDER (default 80)
	COV_FAIL_UNDER=$(COV_FAIL_UNDER) bash scripts/ci/test.sh --cov

bench: ## benchmarks, failing on a regression vs the committed baseline
	bash scripts/ci/bench.sh $(BENCH_ARGS)

bench-update: ## re-record scripts/benchmark/baselines.json on this machine
	bash scripts/ci/bench.sh --update

smoke: ## hardware smoke self-test against the fake backend
	$(PYTHON) scripts/hw_smoke.py --self-test --json >smoke-report.json
	@echo "wrote smoke-report.json"

clean: ## remove caches, coverage output and run directories
	rm -rf .pytest_cache .ruff_cache .coverage coverage.xml coverage.cobertura.xml \
		smoke-report.json smoke.json runs dist build src/*.egg-info
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +

help-ci: ## show which CI job runs which target
	@echo "lint      -> make lint          (ruff check, ruff format --check, mypy src)"
	@echo "test      -> make cov           (pytest --cov, COV_FAIL_UNDER=80, smoke self-test)"
	@echo "benchmark -> make bench         (scripts/benchmark/run_benchmarks.py --compare)"
	@echo "hw-smoke  -> make smoke         (simulated rig, no hardware)"
