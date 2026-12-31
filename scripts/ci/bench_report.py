#!/usr/bin/env python3
"""The benchmark trend block for a pull request (mini-hv3.9).

``scripts/ci/bench.sh`` answers one question - is any case more than 20 % slower than
``benchmarks/baseline.json`` - and its answer is a red X or nothing at all.  A case that got
12 % slower is *not* a failure and is still worth reading: "this made deconvolution 12 % slower,
under the gate but slower" is exactly the sentence that used to be buried in a job log, and a
single run cannot say whether a case has been drifting for a week.

So this script adds the two things the gate does not do, and nothing else:

* **the band under the gate.** Cases between ``--warn-under`` (default 10 %) and the gate are
  printed as a warning, and the job stays green; the gate itself stays in
  ``scripts/benchmark/compare.py``, which is the only place that decides pass or fail;
* **the history.** Each run's per-case medians are appended to ``benchmarks/history.json``
  (bounded, newest last), which turns "slower" into "slower for the fourth run in a row" and
  gives every case a *vs previous run* column.  Like the baseline, the committed copy of that
  file is updated deliberately - ``make bench`` refreshes it, the job reads it and uploads the
  version it wrote, and nobody rewrites it behind your back.

Output goes to stdout, to ``$GITHUB_STEP_SUMMARY`` when running under Actions, and to the pull
request as one comment when there is a token that may write one (``scripts/ci/pr_comment.py``).
None of those three can fail the job:

``0`` the block was produced - warnings included, because a warning is not a gate;
``2`` the report or the baseline is missing or unreadable, so there is nothing to summarise.

Usage::

    scripts/ci/bench_report.py                       # benchmarks/last.json vs the committed baseline
    scripts/ci/bench_report.py --report r.json --baseline b.json --history h.json
    scripts/ci/bench_report.py --no-history          # look, do not write
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_comment  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORT = ROOT / "benchmarks" / "last.json"
DEFAULT_BASELINE = ROOT / "benchmarks" / "baseline.json"
DEFAULT_HISTORY = ROOT / "benchmarks" / "history.json"

HISTORY_SCHEMA = "minirew-bench-history/1"
#: How many runs the history keeps.  Enough for a month of active work on one file, small enough
#: that the committed file stays readable in a diff.
MAX_ENTRIES = 30
#: A change this small is not a result; it is the runner being a shared machine.
NOISE = 0.05
#: The ticket's warning band: from here up to the gate, "slower, under the gate" is worth saying.
WARN_UNDER = 0.10
#: The marker that makes this report's PR comment findable, so one push does not stack forty.
MARKER = "<!-- mini-hv3.9:bench-report -->"


def _load_compare() -> Any:
    """Import ``scripts/benchmark/compare.py`` - the gate, so the verdicts here are its verdicts.

    ``scripts/`` is not a package, so it is loaded by path the same way the tests load it.
    """
    path = ROOT / "scripts" / "benchmark" / "compare.py"
    spec = importlib.util.spec_from_file_location("minirew_bench_compare", path)
    if spec is None or spec.loader is None:  # pragma: no cover - the file is committed
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compare = _load_compare()


class ReportError(RuntimeError):
    """A report, a baseline or a history file that cannot be used."""


@dataclass(frozen=True)
class Case:
    """One row of the trend table."""

    case_id: str
    label: str
    ns: int | None
    base_ns: int | None
    vs_base: float | None
    vs_prev: float | None
    prev_ns: int | None
    verdict: str
    note: str

    @property
    def delta(self) -> str:
        return "-" if self.vs_base is None else f"{self.vs_base * 100.0:+.1f}%"

    @property
    def prev_delta(self) -> str:
        return "-" if self.vs_prev is None else f"{self.vs_prev * 100.0:+.1f}%"


@dataclass(frozen=True)
class Verdict:
    """The three sentences the block leads with, plus the gate's own status."""

    worst_slower: Case | None
    worst_faster: Case | None
    within_noise: int
    compared: int
    warned: list[Case]
    over_gate: list[Case]

    @property
    def trips_gate(self) -> bool:
        return bool(self.over_gate)


# ---------------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------------


def load_json(path: Path, *, what: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ReportError(f"no {what} at {path}") from exc
    except OSError as exc:
        raise ReportError(f"cannot read {what} ({path}): {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReportError(f"{what} ({path}) is not JSON: {exc}") from exc
    if not isinstance(data, dict) or "cases" not in data:
        raise ReportError(
            f"{what} ({path}) has no 'cases' object - is it a run_benchmarks.py report?"
        )
    return data


def read_history(path: Path) -> list[dict[str, Any]]:
    """The committed history, or ``[]`` with a note when it is missing or unusable.

    A corrupt history is a lost trend, not a red job: it says so and starts again.
    """
    if not path.is_file():
        print(f"note: no history at {path} yet - the trend starts with this run")
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"note: {path} is unreadable ({exc}) - starting the history again")
        return []
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        print(f"note: {path} has no 'entries' list - starting the history again")
        return []
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("cases"), dict)]


def entry_of(report: dict[str, Any], *, ts: str, sha: str) -> dict[str, Any]:
    """This run, in the shape the history keeps: one number per case that actually ran."""
    cases = {
        case_id: int(case["ns_per_op"])
        for case_id, case in (report.get("cases") or {}).items()
        if isinstance(case, dict) and case.get("status") == "ok" and case.get("ns_per_op")
    }
    meta = report.get("meta") or {}
    entry: dict[str, Any] = {"ts": ts, "cases": cases}
    if sha:
        entry["sha"] = sha
    for key in ("reps", "machine", "python"):
        if key in meta:
            entry[key] = meta[key]
    return entry


def append_entry(
    entries: list[dict[str, Any]], entry: dict[str, Any], limit: int
) -> list[dict[str, Any]]:
    """Newest last, bounded to ``limit`` so the committed file cannot grow without end."""
    return (entries + [entry])[-max(1, limit) :]


# ---------------------------------------------------------------------------------
# the table
# ---------------------------------------------------------------------------------


def cases_of(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cases = report.get("cases")
    return cases if isinstance(cases, dict) else {}


def previous_case_ns(entries: list[dict[str, Any]]) -> dict[str, int]:
    """The most recent history entry's numbers - the "vs previous run" column."""
    if not entries:
        return {}
    cases = entries[-1].get("cases") or {}
    return {str(k): int(v) for k, v in cases.items() if isinstance(v, (int, float))}


def build_cases(
    report: dict[str, Any],
    baseline: dict[str, Any],
    tolerance: float,
    *,
    previous: dict[str, int],
    warn_under: float,
) -> list[Case]:
    """One :class:`Case` per case in the run, with the gate's verdict and the trend next to it."""
    rows = compare.compare(report, baseline, tolerance)
    current = cases_of(report)
    out: list[Case] = []
    for row in rows:
        case = current.get(row.case_id, {})
        ns = row.ns
        prev_ns = previous.get(row.case_id)
        vs_prev = None
        if ns and prev_ns:
            vs_prev = float(ns) / float(prev_ns) - 1.0
        verdict = row.verdict
        note = row.note
        if verdict == compare.REGRESSED:
            note = f"over the {tolerance * 100.0:.0f} % gate - this is what fails the job"
        elif row.change is not None and row.change >= warn_under:
            verdict = "warning"
            note = f"slower, under the {tolerance * 100.0:.0f} % gate"
        elif row.change is not None and abs(row.change) <= NOISE:
            verdict = "within noise"
            note = f"under +/-{NOISE * 100.0:.0f} % is not a result"
        elif row.change is not None and row.change > NOISE:
            verdict = "slower"
            note = f"slower, and nowhere near the {tolerance * 100.0:.0f} % gate"
        out.append(
            Case(
                case_id=row.case_id,
                label=row.label or str(case.get("label", row.case_id)),
                ns=row.ns,
                base_ns=row.base_ns,
                vs_base=row.change,
                vs_prev=vs_prev,
                prev_ns=prev_ns,
                verdict=verdict,
                note=note,
            )
        )
    return out


def judge(cases: list[Case], tolerance: float) -> Verdict:
    """Worst regression, worst improvement, what is noise, and whether the gate tripped."""
    measured = [c for c in cases if c.vs_base is not None]
    slower = max(measured, key=lambda c: c.vs_base or 0.0, default=None)
    faster = min(measured, key=lambda c: c.vs_base or 0.0, default=None)
    return Verdict(
        worst_slower=slower if slower and (slower.vs_base or 0) > 0 else None,
        worst_faster=faster if faster and (faster.vs_base or 0) < 0 else None,
        within_noise=sum(1 for c in measured if abs(c.vs_base or 0.0) <= NOISE),
        compared=len(measured),
        warned=[c for c in cases if c.verdict == "warning"],
        over_gate=[c for c in cases if c.vs_base is not None and c.vs_base > tolerance],
    )


# ---------------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------------


def _ms(ns: int | None) -> str:
    return "-" if ns is None else f"{ns / 1e6:.2f} ms"


def render(
    cases: list[Case],
    verdict: Verdict,
    *,
    tolerance: float,
    warn_under: float,
    history_before: int,
    history_after: int,
    history_written: bool,
    limit: int,
    baseline_path: str,
    history_path: str,
) -> str:
    """The Markdown block - identical in the log, the step summary and the PR comment."""
    out: list[str] = ["## Benchmarks - trend", ""]
    if verdict.worst_slower:
        worst = verdict.worst_slower
        if worst.vs_base and worst.vs_base > tolerance:
            band = "over the gate, which is what fails the job"
        elif worst.vs_base and worst.vs_base >= warn_under:
            band = "under the gate, but slower"
        else:
            band = f"inside the +/-{NOISE * 100.0:.0f} % band: not a result"
        out.append(
            f"**Worst regression:** `{worst.case_id}` **{worst.delta}** "
            f"({_ms(worst.base_ns)} -> {_ms(worst.ns)}) - {band}."
        )
    else:
        out.append("**Worst regression:** nothing got slower than the baseline.")
    if verdict.worst_faster:
        best = verdict.worst_faster
        out.append(
            f"**Worst improvement:** `{best.case_id}` **{best.delta}** "
            f"({_ms(best.base_ns)} -> {_ms(best.ns)})."
        )
    else:
        out.append("**Worst improvement:** nothing got faster than the baseline.")
    out.append(
        f"**Within noise (|delta| <= {NOISE * 100.0:.0f} %):** {verdict.within_noise} of "
        f"{verdict.compared} compared cases."
    )
    out.append("")
    if verdict.over_gate:
        names = ", ".join(f"`{c.case_id}`" for c in verdict.over_gate)
        out.append(
            f"**The {tolerance * 100.0:.0f} % gate tripped** on {names}. "
            "It is `scripts/benchmark/compare.py`, not this block, that fails the job."
        )
    elif verdict.warned:
        names = ", ".join(f"`{c.case_id}` ({c.delta})" for c in verdict.warned)
        out.append(
            f"**WARNING - {len(verdict.warned)} case(s) between {warn_under * 100.0:.0f} % and "
            f"the {tolerance * 100.0:.0f} % gate:** {names}. Under the gate, so the job stays "
            "green; slower is still slower."
        )
    else:
        out.append(
            f"Nothing between {warn_under * 100.0:.0f} % and the "
            f"{tolerance * 100.0:.0f} % gate: no warning, and the gate is not tripped."
        )
    out.append("")
    out.append(
        f"Compared with `{baseline_path}`; the only thing that fails this job is a case more "
        f"than {tolerance * 100.0:.0f} % slower than it."
    )
    out.append("")
    out.append("| case | label | ns/op | ms | vs baseline | vs previous run | verdict | note |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for case in cases:
        verdict_cell = (
            f"**{case.verdict}**"
            if case.verdict in ("warning", compare.REGRESSED)
            else case.verdict
        )
        out.append(
            f"| `{case.case_id}` | {case.label} | "
            f"{'-' if case.ns is None else f'{case.ns:,}'} | {_ms(case.ns)} | "
            f"{case.delta} | {case.prev_delta} | {verdict_cell} | {case.note.replace('|', '/')} |"
        )
    out.append("")
    out.append(_history_line(history_before, history_after, limit, history_path, history_written))
    return "\n".join(out) + "\n"


def _history_line(before: int, after: int, limit: int, path: str, written: bool) -> str:
    if not written:
        return (
            f"History: `{path}` holds {before} earlier run(s) and was not written "
            "(--no-history); the trend column compares this run with the last of them."
        )
    if before == 0:
        return (
            f"History: `{path}` had no earlier runs, so the trend column starts with this one; "
            f"it now holds {after} run(s) (the file keeps the last {limit})."
        )
    return (
        f"History: `{path}` held {before} earlier run(s) and now holds {after}, so the trend "
        f"column compares this run with the previous one. The file keeps the last {limit} runs."
    )


def as_json(
    cases: list[Case], verdict: Verdict, *, tolerance: float, entry: dict[str, Any]
) -> dict[str, Any]:
    """The machine-readable twin, for the artifact."""
    return {
        "schema": "minirew-bench-report/1",
        "gate_percent": tolerance * 100.0,
        "warn_percent": WARN_UNDER * 100.0,
        "trips_gate": verdict.trips_gate,
        "worst_regression": None
        if verdict.worst_slower is None
        else {
            "case": verdict.worst_slower.case_id,
            "percent": round((verdict.worst_slower.vs_base or 0) * 100, 2),
        },
        "worst_improvement": None
        if verdict.worst_faster is None
        else {
            "case": verdict.worst_faster.case_id,
            "percent": round((verdict.worst_faster.vs_base or 0) * 100, 2),
        },
        "within_noise": verdict.within_noise,
        "compared": verdict.compared,
        "cases": [
            {
                "case": c.case_id,
                "ns_per_op": c.ns,
                "vs_baseline": None if c.vs_base is None else round(c.vs_base * 100, 2),
                "vs_previous": None if c.vs_prev is None else round(c.vs_prev * 100, 2),
                "verdict": c.verdict,
            }
            for c in cases
        ],
        "history_entry": entry,
    }


def now_iso(explicit: str = "") -> str:
    """The run's stamp: ``--ts``, else ``SOURCE_DATE_EPOCH``, else UTC now.

    The two overrides exist for the tests and for a reproducible rebuild; a run really does
    happen at a time and the history is where that is recorded.
    """
    if explicit:
        return explicit
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if epoch.isdigit():
        return dt.datetime.fromtimestamp(int(epoch), dt.UTC).isoformat(timespec="seconds")
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def emit(markdown: str, *, summary: str | None, comment: bool) -> None:
    """Print it, append it to the step summary, and offer it to the pull request.

    ``summary`` is the file to append to, or ``None`` for "do not touch the step summary"
    (``--no-summary``), which is a different answer from "the environment named none".
    """
    print(markdown.rstrip())
    if summary is not None:
        target = summary.strip() or (os.environ.get("GITHUB_STEP_SUMMARY", "") or "").strip()
        if not target:
            print("(no $GITHUB_STEP_SUMMARY: the block above is what the run summary would hold)")
        else:
            try:
                with open(target, "a", encoding="utf-8") as handle:
                    handle.write("\n" + markdown)
                print(f"(appended to the run summary at {target})")
            except OSError as exc:
                print(f"note: could not write the run summary ({target}): {exc}", file=sys.stderr)
    if comment:
        outcome = pr_comment.publish(
            markdown,
            marker=MARKER,
            title="benchmark trend - scripts/ci/bench_report.py (mini-hv3.9)",
        )
        print(outcome.line)


# ---------------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/ci/bench_report.py",
        description="the benchmark trend block: warnings under the gate, and a history to trend against",
    )
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="this run's benchmark JSON")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="the committed baseline")
    parser.add_argument(
        "--history", default=str(DEFAULT_HISTORY), help="the run history to append to"
    )
    parser.add_argument(
        "--no-history", action="store_true", help="read the history, do not write it"
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=None,
        help="the gate as a fraction (default: whatever the baseline records, i.e. 0.20)",
    )
    parser.add_argument(
        "--warn-under",
        type=float,
        default=WARN_UNDER,
        help=f"from this slowdown up to the gate, say WARNING (default {WARN_UNDER})",
    )
    parser.add_argument("--max-entries", type=int, default=MAX_ENTRIES, help="history size to keep")
    parser.add_argument("--ts", default="", help="stamp for the history entry (tests, replays)")
    parser.add_argument(
        "--summary", default="", help="step-summary file (default: $GITHUB_STEP_SUMMARY)"
    )
    parser.add_argument(
        "--no-summary", action="store_true", help="do not touch the step summary; stdout only"
    )
    parser.add_argument(
        "--no-comment", action="store_true", help="never post a pull-request comment"
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="no report or no baseline is a reported skip (exit 0), not a usage error (exit 2)",
    )
    parser.add_argument("--json", dest="json_out", default="", help="also write this JSON verdict")
    args = parser.parse_args(argv)

    try:
        report = load_json(Path(args.report), what="benchmark report")
        baseline = load_json(Path(args.baseline), what="baseline")
    except ReportError as exc:
        # Same bargain as the coverage block: this step reports on a run, it does not gate one, so
        # a missing input is a loud skip (`--allow-missing`, which the wrapper always passes) and
        # the red X stays on `scripts/ci/bench.sh`, where the failure actually is.
        if args.allow_missing:
            print(f"bench_report: SKIPPED - {exc}")
            print(
                "  nothing to trend: the benchmark step did not produce a report to read",
                file=sys.stderr,
            )
            return 0
        print(f"bench_report: {exc}", file=sys.stderr)
        return 2

    tolerance = (
        args.tolerance if args.tolerance is not None else compare.baseline_tolerance(baseline)
    )
    history_path = Path(args.history)
    entries = read_history(history_path)
    previous = previous_case_ns(entries)
    cases = build_cases(
        report,
        baseline,
        tolerance,
        previous=previous,
        warn_under=args.warn_under,
    )
    verdict = judge(cases, tolerance)
    entry = entry_of(report, ts=now_iso(args.ts), sha=os.environ.get("GITHUB_SHA", "").strip())
    if not args.no_history:
        write_history(
            history_path, append_entry(entries, entry, args.max_entries), args.max_entries
        )
    markdown = render(
        cases,
        verdict,
        tolerance=tolerance,
        warn_under=args.warn_under,
        history_before=len(entries),
        history_after=min(len(entries) + 1, args.max_entries)
        if not args.no_history
        else len(entries),
        history_written=not args.no_history,
        limit=args.max_entries,
        baseline_path=_shown(Path(args.baseline)),
        history_path=_shown(history_path),
    )
    emit(
        markdown,
        summary=None if args.no_summary else args.summary,
        comment=not args.no_comment,
    )

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                as_json(cases, verdict, tolerance=tolerance, entry=entry),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    # Deliberately never 1: the band above is a warning, and compare.py owns the gate.
    return 0


def write_history(path: Path, entries: list[dict[str, Any]], limit: int) -> None:
    payload = {"schema": HISTORY_SCHEMA, "max_entries": limit, "entries": entries}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"note: could not write the history ({path}): {exc}", file=sys.stderr)


def _shown(path: Path) -> str:
    """Repo-relative when it can be, so the block does not print a runner's working directory."""
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


if __name__ == "__main__":
    sys.exit(main())
