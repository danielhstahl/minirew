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

The advisory ids are deliberately fake - `GHSA-0000-0000-000N` / `CVE-2026-0000N` - so a
fixture can never be mistaken for a live advisory, and so no `.ci/audit-ignore.toml` entry can
accidentally match one.

They are pip-audit's real JSON shape (`{"dependencies": [{"name", "version", "vulns": [...]}]}`)
with one addition: a `severity` field, which pip-audit does not write today.
`scripts/ci/audit_report.py` honours a severity that a report already carries - that is what
lets a saved artifact be re-judged offline (`--report`, `--severity off`) - and it is also what
makes these tests hermetic: a guard test that called osv.dev would go red when a rating changed
upstream, which is a different fact than the one being pinned.
