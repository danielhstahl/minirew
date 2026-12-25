#!/usr/bin/env python3
"""Re-record the optimiser's plan/report goldens (``mini-lu3.6``).

    make report-goldens      # or: .venv/bin/python scripts/dev/report_goldens.py
    make optimize-check      # the same session, end to end, through the installed CLI

The committed files under ``tests/golden/report/`` are what ``minirew optimize`` produces for
the fixture session (``tests/conftest.py::fixture_session``): one satellite and a sub pair at
two seats, measured on the fake backend, so the numbers are synthetic but real to the code -
every engine in the plan ran.

    plan.json            the plan document, stamped with a fixed ``generated_at``
    report.md            the markdown report (same content, plotted by reference)
    plan-table.txt       the table ``minirew optimize`` prints
    rew/<channel>.txt    the REW PEQ text, byte for byte

``tests/test_report.py`` compares the goldens with a *numeric tolerance*: a fitted filter is
the output of a bounded least-squares solve, and the last digit of it is not a contract.  What
the comparison does pin is the structure - which channels exist, which decisions were made,
how many filters, and every word of the prose - so a plan that changed shape fails loudly
while a coefficient that moved in the 4th decimal does not wake anyone at 3am.

Re-record deliberately, read the diff, and never by reflex.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from minirew.report import (
    ARTIFACT_NAMES,
    plan_from_session,
    plan_table,
    write_artifacts,
)

REPO = Path(__file__).resolve().parents[2]
GOLDEN = REPO / "tests" / "golden" / "report"

#: The stamp every golden is written with: a plan's ``generated_at`` is its only volatile field.
STAMP = "2026-12-25T10:00:00+00:00"

from minirew.session import run_measurement  # noqa: E402

sys.path.insert(0, str(REPO / "tests"))
from conftest import VENDOR_PRESET, report_rig  # noqa: E402


def build_session(root: Path) -> Path:
    """The fixture session, measured into *root* (the same rig the tests use)."""
    report = run_measurement(report_rig.__wrapped__(), "fake", root=root, run_id="fixture")
    if not report.ok:
        raise SystemExit(f"the fixture session failed: {report.counts}")
    return report.root


def main() -> int:
    work = GOLDEN / ".work"
    if work.exists():
        shutil.rmtree(work)
    session = build_session(work)
    plan = plan_from_session(session, stamp=STAMP)

    out = work / "artifacts"
    artifacts = write_artifacts(plan, out, template=VENDOR_PRESET)
    missing = artifacts.missing()
    if missing:
        raise SystemExit(f"the writer did not produce: {missing}")

    GOLDEN.mkdir(parents=True, exist_ok=True)
    shutil.copy(out / ARTIFACT_NAMES["plan"], GOLDEN / "plan.json")
    shutil.copy(out / ARTIFACT_NAMES["markdown"], GOLDEN / "report.md")
    rew_out = GOLDEN / "rew"
    if rew_out.exists():
        shutil.rmtree(rew_out)
    rew_out.mkdir()
    for channel, path in sorted(artifacts.rew.items()):
        shutil.copy(path, rew_out / f"{channel}.txt")
    (GOLDEN / "plan-table.txt").write_text(plan_table(plan) + "\n", encoding="utf-8")
    shutil.rmtree(work)

    recorded = sorted(path.relative_to(GOLDEN) for path in GOLDEN.rglob("*") if path.is_file())
    print(f"recorded {len(recorded)} golden file(s) under {GOLDEN.relative_to(REPO)}:")
    for name in recorded:
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
