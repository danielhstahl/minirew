# CI fixtures: planted inputs for the workflow guard tests

Not `tests/fixtures/` (that directory is vendored upstream data, hash-checked against
`expected.json`, and `tests/test_fixtures.py` refuses anything it does not list) and not
`tests/golden/` (that is the committed output of this repo's own writers). These are
**synthetic inputs**, hand-written so a guard test can assert what a script does with a
document it cannot otherwise be handed on demand.

| file | what it pretends to be | asserted in |
| --- | --- | --- |
| `audit/clean.json` | a `pip-audit --format json` report with nothing to report | `tests/test_ci_contract.py::test_audit_passes_a_clean_report_and_writes_both_artefacts` |
| `audit/advisory-high.json` | the same, carrying one HIGH advisory (`GHSA-0000-0000-0001`) | `…::test_audit_refuses_a_high_advisory_with_no_exception`, and the exception-file tests around it |
| `audit/advisory-no-severity.json` | an advisory with no rating anywhere | `…::test_audit_refuses_an_advisory_whose_severity_could_not_be_read` |
| `coverage/coverage.xml` | a `pytest --cov --cov-report=xml` Cobertura report for four small files: 73 of 90 lines covered, i.e. **81.1 %** - deliberately below the 85 % floor, with three files of different sizes so the "top uncovered" order is checkable by eye | `tests/test_ci_reports.py::test_the_committed_coverage_fixture_is_the_package_it_describes` and the block tests around it |
| `bench/baseline.json` | a `run_benchmarks.py` baseline with five cases (one `skipped`, so the reserved-case path is exercised) | `tests/test_ci_reports.py`, as the reference every run below is compared with |
| `bench/run-warning.json` | the same cases at **+14 %, +3 %, +1 %, -10 %**: a worst case inside the 10-20 % band and nothing over the gate | `…::test_a_12_percent_regression_is_a_warning_on_a_green_job` |
| `bench/run-regressed.json` | one case at **+26 %**, over the gate | `…::test_over_the_gate_is_said_here_and_failed_by_compare_not_here` |
| `bench/history.json` | two earlier `benchmarks/history.json` entries, so the "vs previous run" column has a previous run | `…::test_the_trend_column_compares_with_the_previous_run_in_the_history` |

The case ids are prefixed `fixture_` for the same reason the advisory ids are `GHSA-0000-…`: a
planted input must never be mistakable for a real measurement of this repo's hot paths. The
coverage fixture's `<source>` is the relative `src/minirew` rather than coverage.py's absolute
path, so the file names the same repo-relative paths wherever the test runs.

The advisory ids are deliberately fake - `GHSA-0000-0000-000N` / `CVE-2026-0000N` - so a
fixture can never be mistaken for a live advisory, and so no `.ci/audit-ignore.toml` entry can
accidentally match one.

They are pip-audit's real JSON shape (`{"dependencies": [{"name", "version", "vulns": [...]}]}`)
with one addition: a `severity` field, which pip-audit does not write today.
`scripts/ci/audit_report.py` honours a severity that a report already carries - that is what
lets a saved artifact be re-judged offline (`--report`, `--severity off`) - and it is also what
makes these tests hermetic: a guard test that called osv.dev would go red when a rating changed
upstream, which is a different fact than the one being pinned.
