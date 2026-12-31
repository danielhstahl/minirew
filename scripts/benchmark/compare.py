#!/usr/bin/env python3
"""Benchmark gate: compare a benchmark report with the committed baseline (mini-me4.3).

The baseline is ``benchmarks/baseline.json``, committed on purpose: benchmarks guard the
DSP hot paths and get re-baselined **explicitly**, never silently.  This script is the only
thing allowed to rewrite it, and only when told to:

    # measure first (scripts/ci/bench.sh does both steps)
    .venv/bin/python scripts/benchmark/run_benchmarks.py --out benchmarks/last.json

    .venv/bin/python scripts/benchmark/compare.py --report benchmarks/last.json
    .venv/bin/python scripts/benchmark/compare.py --report benchmarks/last.json --tolerance 0.4
    .venv/bin/python scripts/benchmark/compare.py --report benchmarks/last.json --update
    cat benchmarks/last.json | .venv/bin/python scripts/benchmark/compare.py

Exit codes:

* ``0`` every case is within tolerance;
* ``1`` a case is more than ``--tolerance`` (default **20 %**) slower than the baseline -
  the diff table says which ones and by how much;
* ``2`` usage error, missing baseline, or the baseline and the harness disagree about which
  cases exist (a new or a removed case: re-baseline with ``--update`` and commit it).

The metric compared is ``ns_per_op`` (the median of the run's repetitions).  A case the
harness skipped because its subject is not in the tree yet - the PEQ optimiser, the Flex
HT XML codec - is reported and never compared.

When ``$GITHUB_STEP_SUMMARY`` is set (GitHub Actions) the same table is appended to it as
Markdown, so the run page shows the per-case numbers without opening the artifact; pass
``--summary PATH`` to write it somewhere else, or ``--no-summary`` to suppress it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE = ROOT / "benchmarks" / "baseline.json"
#: The ticket's gate: more than 20 % slower on ns/op is a regression.
DEFAULT_TOLERANCE = 0.20
#: Faster than this is worth saying out loud; smaller moves are noise.
IMPROVEMENT_THRESHOLD = -0.05

EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_DRIFT = 2

#: Verdicts that mean "the baseline and the harness have drifted apart".
DRIFT = ("new", "gone")
REGRESSED = "regressed"


class CompareError(RuntimeError):
    """Bad usage, a missing file or a report this script cannot read."""


@dataclass(frozen=True)
class Row:
    """One line of the diff table."""

    case_id: str
    label: str
    verdict: str
    ns: int | None = None
    base_ns: int | None = None
    change: float | None = None
    mb_per_s: float | None = None
    note: str = ""

    @property
    def delta_text(self) -> str:
        if self.change is None:
            return "-"
        return f"{self.change * 100.0:+.1f} %"


def load_report(path: str, *, what: str) -> dict[str, Any]:
    """Read a benchmark report or baseline: a path, or stdin when ``path == '-'``."""
    if path == "-":
        text = sys.stdin.read()
    else:
        file = Path(path)
        if not file.is_file():
            raise CompareError(f"{what} not found: {path}")
        text = file.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CompareError(f"{what} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or "cases" not in data:
        raise CompareError(f"{what} has no 'cases' object - is it a run_benchmarks.py report?")
    return data


def cases_of(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cases = report.get("cases")
    return cases if isinstance(cases, dict) else {}


def baseline_tolerance(baseline: dict[str, Any]) -> float:
    """A baseline may record the tolerance it was gated at; otherwise the ticket's 20 %."""
    value = baseline.get("tolerance", (baseline.get("meta") or {}).get("tolerance"))
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TOLERANCE


def compare(
    report: dict[str, Any],
    baseline: dict[str, Any],
    tolerance: float,
    *,
    partial: bool = False,
) -> list[Row]:
    """One :class:`Row` per case, from both reports.

    ``partial=True`` says "this report is a filtered subset", which suppresses the
    gone-everywhere-else drift that a ``--case`` run would otherwise produce.
    """
    current = cases_of(report)
    old = cases_of(baseline)
    rows: list[Row] = []
    for case_id, case in current.items():
        label = str(case.get("label", case_id))
        if case.get("status") != "ok":
            rows.append(Row(case_id, label, "skipped", note=str(case.get("reason", "skipped"))))
            continue
        ns = case.get("ns_per_op")
        mb = case.get("mb_per_s")
        reference = old.get(case_id, {})
        base_ns = reference.get("ns_per_op") if reference.get("status") == "ok" else None
        if base_ns is None:
            note = "not in the baseline: run --update and commit it"
            rows.append(Row(case_id, label, "new", ns=ns, mb_per_s=mb, note=note))
            continue
        change = float(ns) / float(base_ns) - 1.0
        verdict = (
            REGRESSED
            if change > tolerance
            else ("improved" if change < IMPROVEMENT_THRESHOLD else "ok")
        )
        rows.append(
            Row(
                case_id,
                label,
                verdict,
                ns=int(ns),
                base_ns=int(base_ns),
                change=change,
                mb_per_s=mb,
                note=f"limit {tolerance * 100.0:.0f} %",
            )
        )
    if not partial:
        for case_id, reference in old.items():
            if case_id not in current:
                rows.append(
                    Row(
                        case_id,
                        str(reference.get("label", case_id)),
                        "gone",
                        base_ns=reference.get("ns_per_op"),
                        note="in the baseline but not in this run",
                    )
                )
    return rows


def verdict_exit(rows: list[Row]) -> int:
    """1 if anything regressed, 2 if the case set drifted, else 0."""
    if any(r.verdict == REGRESSED for r in rows):
        return EXIT_REGRESSION
    if any(r.verdict in DRIFT for r in rows):
        return EXIT_DRIFT
    return EXIT_OK


def verdict_text(rows: list[Row]) -> str:
    code = verdict_exit(rows)
    bad = [r for r in rows if r.verdict in (REGRESSED, *DRIFT)]
    if code == EXIT_OK:
        return "benchmarks within tolerance of the baseline"
    if code == EXIT_REGRESSION:
        names = ", ".join(r.case_id for r in bad if r.verdict == REGRESSED)
        return f"BENCHMARK REGRESSION over tolerance: {names}"
    names = ", ".join(r.case_id for r in bad)
    return f"baseline is stale (cases added/removed since it was recorded): {names}"


# ---------------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------------


_COLUMNS = ("case", "ns/op", "baseline ns/op", "delta", "MB/s", "verdict", "note")


def _cells(row: Row) -> list[str]:
    mb = row.mb_per_s
    return [
        row.case_id,
        "-" if row.ns is None else f"{row.ns:,}",
        "-" if row.base_ns is None else f"{row.base_ns:,}",
        row.delta_text,
        "-" if mb is None else f"{mb:,.1f}",
        row.verdict,
        row.note,
    ]


def format_table(rows: list[Row], *, banner: str = "") -> list[str]:
    """Fixed-width diff table, one line per case (what a CI log should show)."""
    out: list[str] = []
    if banner:
        out += [banner, ""]
    table = [list(_COLUMNS), *[_cells(r) for r in rows]]
    widths = [max(len(r[i]) for r in table) for i in range(len(_COLUMNS))]
    out += ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in table]
    return out


def format_markdown(rows: list[Row], *, banner: str = "", baseline_path: str = "") -> str:
    """The same table as a GitHub step-summary Markdown block."""
    lines = [f"## Benchmarks{' ' + banner if banner else ''}", ""]
    if baseline_path:
        lines.append(f"Compared with `{baseline_path}`.")
        lines.append("")
    lines += ["| " + " | ".join(_COLUMNS) + " |", "|" + "|".join([" --- "] * len(_COLUMNS)) + "|"]
    for row in rows:
        cells = [c.replace("|", "/") for c in _cells(row)]
        if row.verdict == REGRESSED:
            cells[5] = f"**{REGRESSED}**"
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    lines.append(f"**{verdict_text(rows)}**")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------
# Re-baselining (explicit, and only ever this)
# ---------------------------------------------------------------------------------


def write_baseline(
    report: dict[str, Any],
    baseline_path: Path,
    *,
    tolerance: float,
    partial: bool = False,
) -> list[str]:
    """Record ``report`` as the new baseline and say what moved.  Returns the log lines."""
    old = cases_of(read_baseline(baseline_path)) if baseline_path.is_file() else {}
    new = cases_of(report)
    meta = dict(report.get("meta") or {})
    meta["tolerance"] = tolerance
    payload = {
        "schema": report.get("schema", "minirew-bench/1"),
        "tolerance": tolerance,
        "meta": meta,
        "cases": new,
    }
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    log: list[str] = [f"wrote {baseline_path}"]
    if partial:
        log.append(
            "NOTE: this was a filtered run, so the baseline now only holds these cases; "
            "re-baseline without --case to record the full set"
        )
    for case_id, case in new.items():
        before = old.get(case_id, {}).get("ns_per_op")
        after = case.get("ns_per_op")
        if case.get("status") != "ok":
            log.append(f"  {case_id:34s} skipped ({case.get('reason', '')})")
        elif before is None:
            log.append(f"  {case_id:34s} new  {after:,} ns/op")
        else:
            change = float(after) / float(before) - 1.0
            log.append(f"  {case_id:34s} {after:,} ns/op ({change * 100.0:+.1f} % vs old)")
    for case_id in old:
        if case_id not in new:
            log.append(f"  {case_id:34s} dropped from the baseline")
    return log


def read_baseline(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="compare a minirew benchmark report with the baseline"
    )
    parser.add_argument(
        "--report",
        default="-",
        help="report written by run_benchmarks.py, or '-' for stdin (default)",
    )
    parser.add_argument(
        "--baseline", default=str(DEFAULT_BASELINE), help="committed baseline (default)"
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=None,
        help=f"allowed slowdown as a fraction, e.g. 0.2 = 20 %% (default {DEFAULT_TOLERANCE}, "
        "or the value recorded in the baseline)",
    )
    parser.add_argument(
        "--update", action="store_true", help="record the report as the new baseline and exit"
    )
    parser.add_argument(
        "--partial", action="store_true", help="the report is a subset: do not flag missing cases"
    )
    parser.add_argument(
        "--summary", default=None, metavar="PATH", help="also write a Markdown table here"
    )
    parser.add_argument(
        "--no-summary", action="store_true", help="never touch $GITHUB_STEP_SUMMARY"
    )
    args = parser.parse_args(argv)

    try:
        report = load_report(args.report, what="report")
        baseline_path = Path(args.baseline)
        if args.update:
            for line in write_baseline(
                report,
                baseline_path,
                tolerance=args.tolerance or DEFAULT_TOLERANCE,
                partial=args.partial,
            ):
                print(line)
            return EXIT_OK

        if not baseline_path.is_file():
            raise CompareError(
                f"no baseline at {baseline_path} - run 'make bench-update' and commit it"
            )
        baseline = load_report(str(baseline_path), what="baseline")
        tolerance = args.tolerance if args.tolerance is not None else baseline_tolerance(baseline)
        rows = compare(report, baseline, tolerance, partial=args.partial)
    except CompareError as exc:
        print(f"compare.py: {exc}", file=sys.stderr)
        return EXIT_DRIFT

    code = verdict_exit(rows)
    banner = verdict_text(rows)
    print("\n".join(format_table(rows, banner=f"gate: {tolerance * 100.0:.0f} % on ns/op")))
    print()
    print(banner)

    target = args.summary
    if target is None and not args.no_summary:
        target = os.environ.get("GITHUB_STEP_SUMMARY", "") or None
    if target:
        try:
            shown = str(baseline_path.resolve().relative_to(ROOT))
        except ValueError:  # pragma: no cover - a baseline outside the repo
            shown = str(baseline_path)
        # Appended, never overwritten: the step summary is one file shared by every step of the
        # job, and the benchmark trend block (scripts/ci/bench_report.py) writes alongside this
        # one since mini-hv3.9.
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(format_markdown(rows, baseline_path=shown))
    return code


if __name__ == "__main__":
    sys.exit(main())
