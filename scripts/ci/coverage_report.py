#!/usr/bin/env python3
"""Diff coverage and the package floor, as a block on the pull request (mini-hv3.9).

The coverage job already gates the package at 85 % and uploads ``coverage.xml``; what it could
not tell you was what *this patch* covers.  A reviewer looking at a PR had to open the artifact
and diff it by hand to answer "did the new code get tested?", which is the question a red X
cannot answer either way.  This script reads the Cobertura XML that ``pytest --cov`` just wrote,
diffs the tree against the base ref, and prints one Markdown block that says:

* the package total against the floor - **reported**, not enforced: ``scripts/ci/test.sh`` owns
  that gate and this script must not become a second, subtly different copy of it;
* the top uncovered files, so "the total went down" has a name next to it;
* **diff coverage**: of the lines this patch adds that coverage could actually measure, how
  many ran - plus the changed source files that were not measured at all, which is a different
  problem and is said as its own thing.

``--fail-under-diff <pct>`` is the only thing here that can fail a run, and nothing is opted in
today: it exists so a branch can adopt a patch-coverage gate without touching the 85 % package
floor that guards everything else.

Where the block goes:

* stdout, always - so ``make cov`` shows the same text the job shows;
* appended to ``$GITHUB_STEP_SUMMARY`` when running under Actions (``--no-summary`` to skip);
* as a pull-request comment through ``gh``, when there is a token and a pull request to write
  to - otherwise it prints why it did not (see ``scripts/ci/pr_comment.py``).

Usage::

    scripts/ci/coverage_report.py                       # coverage.xml, base from the environment
    scripts/ci/coverage_report.py --base HEAD^          # the last commit is the patch
    scripts/ci/coverage_report.py --coverage c.xml --no-diff
    scripts/ci/coverage_report.py --fail-under-diff 80  # opt this branch in to a patch gate

Exit codes: ``0`` reported; ``1`` a ``--fail-under-diff`` gate was breached; ``2`` the inputs are
unusable (no ``coverage.xml``, unparseable XML).  A missing git base is not an error: the block
says diff coverage is unavailable and names the flag that fixes it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_comment  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_COVERAGE = ROOT / "coverage.xml"
#: The package floor, as the Makefile and scripts/ci/test.sh declare it.  Duplicated on purpose
#: as a *default* only: the wrapper passes COV_FAIL_UNDER, and the floor guard
#: (scripts/ci/check_coverage_floor.py) is what keeps the two copies honest.
DEFAULT_FLOOR = 85.0
#: How many uncovered files the block lists.
DEFAULT_TOP = 10
#: The marker that makes this report's PR comment findable, so forty pushes make one comment.
MARKER = "<!-- mini-hv3.9:coverage-report -->"

#: ``@@ -1,3 +4,5 @@`` / ``@@ -4 +5 @@`` - the new-side range is what we need.
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_PLUS = re.compile(r"^\+\+\+ (?:b/)?(.+)$")


class ReportError(RuntimeError):
    """The inputs are unusable: no coverage.xml, or one that is not Cobertura."""


@dataclass(frozen=True)
class FileCoverage:
    """One ``<class>`` element: which of a file's executable lines ran."""

    path: str
    lines: tuple[int, ...] = ()
    uncovered: frozenset[int] = frozenset()

    @property
    def statements(self) -> int:
        return len(self.lines)

    @property
    def covered(self) -> int:
        return len(self.lines) - len(self.uncovered)

    @property
    def rate(self) -> float:
        return 0.0 if not self.lines else self.covered / len(self.lines)

    def score(self, added: Sequence[int]) -> tuple[int, int, tuple[int, ...]]:
        """``(measurable, covered, uncovered line numbers)`` for a set of added lines."""
        known = set(self.lines)
        measurable = [n for n in added if n in known]
        missed = sorted(n for n in measurable if n in self.uncovered)
        return len(measurable), len(measurable) - len(missed), tuple(missed)


@dataclass(frozen=True)
class Totals:
    """The package numbers, taken from the ``<coverage>`` element where it has them.

    ``rate`` is the one the floor is compared with, and it is deliberately *not* the line rate:
    this project runs coverage with ``branch = true``, and ``pytest --cov-fail-under`` - the gate
    in ``scripts/ci/test.sh`` - counts a covered branch as half a statement, exactly the way it
    counts a covered line as one.  Showing a line-only 94.0 % next to a gate that printed 91.9 %
    on the same run would be two numbers for one question, and the one that fails the job wins.
    """

    statements: int
    covered: int
    rate: float
    by_file: list[FileCoverage] = field(default_factory=list)
    line_rate: float = 0.0
    branches_valid: int = 0
    branches_covered: int = 0

    @property
    def uncovered(self) -> int:
        return self.statements - self.covered

    @property
    def branch_rate(self) -> float | None:
        return None if not self.branches_valid else self.branches_covered / self.branches_valid


@dataclass(frozen=True)
class DiffFile:
    """One changed source file and the line numbers the patch adds to it."""

    path: str
    added: int
    measurable: int
    covered: int
    uncovered: tuple[int, ...] = ()

    @property
    def rate(self) -> float | None:
        return None if not self.measurable else self.covered / self.measurable


@dataclass(frozen=True)
class DiffCoverage:
    """Diff coverage, or the reason there is none."""

    base: str
    files: list[DiffFile] = field(default_factory=list)
    unmeasured: list[str] = field(default_factory=list)
    skipped_paths: int = 0
    unavailable: str = ""

    @property
    def measurable(self) -> int:
        return sum(f.measurable for f in self.files)

    @property
    def covered(self) -> int:
        return sum(f.covered for f in self.files)

    @property
    def rate(self) -> float | None:
        return None if not self.measurable else self.covered / self.measurable


# ---------------------------------------------------------------------------------
# coverage.xml
# ---------------------------------------------------------------------------------


def _source_roots(root: ET.Element, repo: Path) -> list[str]:
    """Repo-relative prefixes for the ``filename`` attributes below.

    coverage.py writes each ``<source>`` as an absolute path (``/home/runner/work/x/src/minirew``
    on a runner), so the repo-relative form has to be re-derived to line up with a ``git diff``
    path.
    """
    roots: list[str] = []
    for node in root.iter("source"):
        text = (node.text or "").strip()
        if not text:
            continue
        path = Path(text)
        if not path.is_absolute():
            path = repo / path
        try:
            roots.append(str(path.resolve().relative_to(repo.resolve())))
        except ValueError:
            roots.append(str(path))
    return roots


def parse_cobertura(coverage_xml: Path, repo: Path = ROOT) -> Totals:
    """Read a Cobertura report into per-file and package totals."""
    try:
        text = coverage_xml.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ReportError(f"no coverage report at {coverage_xml} (run `make cov` first)") from exc
    except OSError as exc:
        raise ReportError(f"cannot read {coverage_xml}: {exc}") from exc
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ReportError(f"{coverage_xml} is not Cobertura XML: {exc}") from exc
    if root.tag != "coverage":
        raise ReportError(f"{coverage_xml} has no <coverage> root - is it a Cobertura report?")

    roots = _source_roots(root, repo)
    files: list[FileCoverage] = []
    for klass in root.iter("class"):
        filename = str(klass.get("filename") or "")
        if not filename:
            continue
        prefix = roots[0] if roots else ""
        path = str(Path(prefix) / filename) if prefix else filename
        numbers: list[int] = []
        missing: set[int] = set()
        for line in klass.iter("line"):
            raw = line.get("number")
            if raw is None:
                continue
            number = int(str(raw))
            numbers.append(number)
            if int(str(line.get("hits") or 0)) == 0:
                missing.add(number)
        files.append(FileCoverage(path=path, lines=tuple(numbers), uncovered=frozenset(missing)))

    statements = _int(root.get("lines-valid"))
    covered_total = _int(root.get("lines-covered"))
    line_rate = _float(root.get("line-rate"))
    if statements <= 0 and files:
        statements = sum(f.statements for f in files)
        covered_total = sum(f.covered for f in files)
    if line_rate is None:
        line_rate = 0.0 if not statements else covered_total / statements
    branches_valid = _int(root.get("branches-valid"))
    branches_covered = _int(root.get("branches-covered"))
    # coverage.py's own total, from the header: covered statements plus fully-taken branches over
    # all statements and branches (a partial branch counts as not covered, the same way the text
    # report counts it).  That is the number `--cov-fail-under` compares to the floor, so it is the
    # number this block has to show - not the line rate the header's line-rate attribute carries.
    total_measurable = statements + branches_valid
    rate = (covered_total + branches_covered) / total_measurable if total_measurable else line_rate
    return Totals(
        statements=statements,
        covered=covered_total,
        rate=rate,
        by_file=files,
        line_rate=line_rate,
        branches_valid=branches_valid,
        branches_covered=branches_covered,
    )


def _int(value: str | None) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _float(value: str | None) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def top_uncovered(totals: Totals, limit: int = DEFAULT_TOP) -> list[FileCoverage]:
    """The files with the most uncovered lines - a total that moved needs a name with it."""
    ranked = sorted(
        (f for f in totals.by_file if f.statements > f.covered),
        key=lambda f: (-(f.statements - f.covered), f.path),
    )
    return ranked[:limit]


# ---------------------------------------------------------------------------------
# the diff against the base ref
# ---------------------------------------------------------------------------------


def _git(args: list[str], repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=False
    )


def _event_before() -> str:
    """The ``before`` sha of a ``push`` event, which is exactly the patch that was pushed."""
    path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not path or not Path(path).is_file():
        return ""
    try:
        payload: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    before = payload.get("before") if isinstance(payload, Mapping) else None
    text = str(before or "")
    return text if re.fullmatch(r"[0-9a-f]{7,40}", text) else ""


def resolves(ref: str, repo: Path) -> bool:
    """Is ``ref`` something this clone can diff against?  A shallow clone may not have it."""
    return _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo).returncode == 0


def resolve_base(explicit: str = "", repo: Path = ROOT) -> tuple[str, str]:
    """Which ref the patch is measured against, and how that was decided.

    Order of trust: the ``--base`` flag, ``MINIREW_COV_BASE``, ``GITHUB_BASE_REF`` (what a
    pull_request run is told), the ``before`` of a push event, and finally ``HEAD^`` - the last
    commit, which is the patch a local ``make cov`` is asking about.  Returns ``(ref, why)``, and
    the ref is "" when nothing usable was found.

    An explicit ``--base`` that does not resolve is *not* silently replaced: reporting diff
    coverage against a different ref than the one that was asked for is worse than saying the
    shallow clone cannot see it.  A defaulted one is allowed to fall through to the next
    candidate, since none of them was asserted.
    """
    if explicit:
        return (
            (explicit, "--base")
            if resolves(explicit, repo)
            else ("", f"--base {explicit} does not resolve in this clone")
        )
    for candidate, why in (
        (os.environ.get("MINIREW_COV_BASE", "").strip(), "MINIREW_COV_BASE"),
        (os.environ.get("GITHUB_BASE_REF", "").strip(), "GITHUB_BASE_REF (the pull request base)"),
        (_event_before(), "the push event's `before`"),
        ("HEAD^", "HEAD^ (the last commit)"),
    ):
        if not candidate:
            continue
        # A Actions checkout has the base branch as `origin/main`, not `main`: GITHUB_BASE_REF
        # names the bare branch, so both spellings have to be tried or the PR run reports the
        # diff as unavailable for the dumbest possible reason.
        names = [candidate] if candidate.startswith("HEAD") else [candidate, f"origin/{candidate}"]
        for name in names:
            if resolves(name, repo):
                return name, why
    return "", "no base ref resolved"


def changed_lines(base: str, repo: Path = ROOT) -> dict[str, list[int]]:
    """``path -> added line numbers`` for the patch ``base...HEAD``.

    ``--unified=0`` keeps the hunks to exactly the added lines; the new-side range of each ``@@``
    header is the line numbering the coverage report uses.
    """
    diff = _git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--unified=0",
            "--find-renames",
            f"{base}...HEAD",
        ],
        repo,
    )
    if diff.returncode != 0:
        first = (diff.stderr or diff.stdout).strip().splitlines()
        raise ReportError(f"`git diff {base}...HEAD` failed: {first[:1]}")
    out: dict[str, list[int]] = {}
    current = ""
    for line in diff.stdout.splitlines():
        if line.startswith("+++ "):
            match = _PLUS.match(line)
            if match is None or match.group(1) == "/dev/null":
                current = ""
                continue
            current = match.group(1)
            out.setdefault(current, [])
            continue
        if not line.startswith("@@") or not current:
            continue
        hunk = _HUNK.match(line)
        if hunk is None:
            continue
        start = int(hunk.group(1))
        count = int(hunk.group(2) or "1")
        if count <= 0:  # a pure deletion adds no lines
            continue
        out[current].extend(range(start, start + count))
    return {path: sorted(set(lines)) for path, lines in out.items()}


def diff_coverage(
    totals: Totals,
    base: str,
    source_roots: Sequence[str],
    repo: Path = ROOT,
) -> DiffCoverage:
    """Diff coverage for the changed source files, restricted to the measured source tree."""
    if not base:
        return DiffCoverage(base="", unavailable="no base ref to diff against")
    try:
        changed = changed_lines(base, repo)
    except ReportError as exc:
        return DiffCoverage(base=base, unavailable=str(exc))
    known = {f.path: f for f in totals.by_file}
    files: list[DiffFile] = []
    unmeasured: list[str] = []
    outside = 0
    for path, added in sorted(changed.items()):
        if not added:  # a deletion adds no lines to cover
            continue
        if not _in_roots(path, source_roots):
            outside += 1
            continue
        measured = known.get(path)
        if measured is None:
            unmeasured.append(path)
            continue
        measurable, covered, missed = measured.score(added)
        files.append(
            DiffFile(
                path=path,
                added=len(added),
                measurable=measurable,
                covered=covered,
                uncovered=missed,
            )
        )
    note = ""
    if not files:
        note = (
            "no changed file is a measured source file"
            if changed
            else "the diff against the base ref is empty"
        )
    return DiffCoverage(
        base=base, files=files, unmeasured=unmeasured, skipped_paths=outside, unavailable=note
    )


def _in_roots(path: str, roots: Sequence[str]) -> bool:
    return any(path == root or path.startswith(f"{root}/") for root in roots)


def _roots_of(totals: Totals) -> tuple[str, ...]:
    """The source roots the report measures, derived from the files it names.

    ``src/minirew/audio_io.py`` and ``src/minirew/minidsp/biquads.py`` both say ``src/minirew``,
    which is the prefix a diff path has to start with to count as measured source.
    """
    roots: set[str] = set()
    for item in totals.by_file:
        parts = Path(item.path).parts
        if len(parts) > 2:
            roots.add(str(Path(*parts[:2])))
    return tuple(sorted(roots)) or ("src/minirew",)


# ---------------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------------


def pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100.0:.1f}%"


def _diff_lines(diff: DiffCoverage, fail_under_diff: float | None) -> list[str]:
    lines: list[str] = []
    rate = diff.rate
    if diff.files:
        lines.append(
            f"**Diff coverage: {pct(rate)}** - {diff.covered} of {diff.measurable} new "
            f"executable lines covered, across {len(diff.files)} changed source file(s) "
            f"against `{diff.base}`."
        )
    elif diff.unavailable:
        lines.append(f"**Diff coverage: unavailable** - {diff.unavailable}.")
    else:
        lines.append(
            f"**Diff coverage: n/a** - this patch adds no executable lines against `{diff.base}`."
        )
    for item in diff.files:
        tail = "" if item.measurable else " (none of them executable)"
        missed = f" - never ran: {_ranges(item.uncovered)}" if item.uncovered else ""
        lines.append(
            f"- `{item.path}`: {pct(item.rate)} of {item.added} added line(s){missed}{tail}"
        )
    if diff.unmeasured:
        lines.append(
            "- changed under the source tree but not measured by coverage: "
            + ", ".join(f"`{p}`" for p in diff.unmeasured)
        )
    if diff.skipped_paths:
        lines.append(
            f"- {diff.skipped_paths} changed file(s) outside the measured source tree "
            "are not part of diff coverage."
        )
    if fail_under_diff is None:
        lines.append(
            "Patch gate: not enabled - this branch has not opted in. "
            "`--fail-under-diff <pct>` opts it in without touching the package floor."
        )
    else:
        breached = rate is not None and rate * 100.0 < fail_under_diff
        lines.append(
            f"Patch gate: **{fail_under_diff:g}%**, "
            f"{'BREACHED' if breached else 'held'} - the only line on this page that can fail a run."
        )
    return lines


def render(
    totals: Totals,
    floor: float,
    diff: DiffCoverage,
    *,
    fail_under_diff: float | None,
    top: int = DEFAULT_TOP,
) -> str:
    """The block, as Markdown - the same text for the log, the step summary and the comment."""
    verdict = "PASS" if totals.rate * 100.0 >= floor else "FAIL"
    if totals.branches_valid:
        detail = (
            f"{totals.covered:,} of {totals.statements:,} lines ({pct(totals.line_rate)}) and "
            f"{totals.branches_covered:,} of {totals.branches_valid:,} branches "
            f"({pct(totals.branch_rate)}) - the total `pytest --cov-fail-under` gates, which is "
            "not the line rate on its own."
        )
    else:
        detail = (
            f"{totals.covered:,} of {totals.statements:,} lines, {totals.uncovered:,} uncovered."
        )
    out: list[str] = [
        "## Coverage",
        "",
        f"**{pct(totals.rate)}** of the package is covered against an **{floor:g}%** floor - "
        f"{verdict}: {detail}",
        "",
        *_diff_lines(diff, fail_under_diff),
        "",
        f"### Top uncovered files (of {len(totals.by_file)} measured)",
        "",
    ]
    ranked = top_uncovered(totals, top)
    if not ranked:
        out.append("Nothing is uncovered: every measured line ran.")
    else:
        out += ["| file | covered | lines | uncovered lines |", "| --- | --- | --- | --- |"]
        for item in ranked:
            out.append(
                f"| `{item.path}` | {pct(item.rate)} | {item.statements} | "
                f"{item.statements - item.covered} |"
            )
        if len(totals.by_file) > top:
            out.append("")
            out.append(
                f"The {top} with the most uncovered lines are listed; "
                f"{len(totals.by_file) - top} more measured files have gaps too."
            )
    return "\n".join(out) + "\n"


def _ranges(numbers: tuple[int, ...], limit: int = 8) -> str:
    """``12, 13, 14, 20`` -> ``12-14, 20``, capped so one file cannot fill the page."""
    if not numbers:
        return "-"
    parts: list[str] = []
    start = previous = numbers[0]
    for position, number in enumerate(numbers[1:], start=1):
        if number == previous + 1:
            previous = number
            continue
        parts.append(_span(start, previous))
        if len(parts) >= limit:
            return ", ".join([*parts, f"(+{len(numbers) - position} more lines)"])
        start = previous = number
    parts.append(_span(start, previous))
    return ", ".join(parts)


def _span(start: int, end: int) -> str:
    return str(start) if start == end else f"{start}-{end}"


def as_json(
    totals: Totals, floor: float, diff: DiffCoverage, *, fail_under_diff: float | None
) -> dict[str, Any]:
    """The machine-readable twin of the block (uploaded next to the coverage artifact)."""
    return {
        "schema": "minirew-coverage-report/1",
        "total_percent": round(totals.rate * 100.0, 2),
        "line_percent": round(totals.line_rate * 100.0, 2),
        "floor_percent": floor,
        "floor_ok": totals.rate * 100.0 >= floor,
        "lines": {"valid": totals.statements, "covered": totals.covered},
        "branches": {"valid": totals.branches_valid, "covered": totals.branches_covered},
        "diff": {
            "base": diff.base,
            "unavailable": diff.unavailable,
            "measurable": diff.measurable,
            "covered": diff.covered,
            "percent": None if diff.rate is None else round(diff.rate * 100.0, 2),
            "gate_percent": fail_under_diff,
            "gate_ok": fail_under_diff is None
            or diff.rate is None
            or diff.rate * 100.0 >= fail_under_diff,
            "files": [
                {
                    "path": f.path,
                    "added": f.added,
                    "measurable": f.measurable,
                    "covered": f.covered,
                    "uncovered_lines": list(f.uncovered),
                    "percent": None if f.rate is None else round(f.rate * 100.0, 2),
                }
                for f in diff.files
            ],
            "unmeasured": diff.unmeasured,
        },
        "top_uncovered": [
            {
                "path": f.path,
                "uncovered": f.statements - f.covered,
                "percent": round(f.rate * 100.0, 2),
            }
            for f in top_uncovered(totals, 10_000)
        ],
    }


# ---------------------------------------------------------------------------------
# where the block goes
# ---------------------------------------------------------------------------------


def emit(markdown: str, *, summary: str | None, comment: bool) -> None:
    """Print it, append it to the step summary, and offer it to the pull request.

    ``summary`` is the file to append to, or ``None`` for "do not touch the step summary at all"
    (``--no-summary``) - which is not the same question as "the environment did not name one".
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
            title="coverage report - scripts/ci/coverage_report.py (mini-hv3.9)",
        )
        print(outcome.line)


# ---------------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/ci/coverage_report.py",
        description=(
            "the coverage block: package total vs the floor, top uncovered files, diff coverage"
        ),
    )
    parser.add_argument("--coverage", default=str(DEFAULT_COVERAGE), help="Cobertura XML to read")
    parser.add_argument(
        "--repo",
        default=str(ROOT),
        help="the git repository to diff (default: this repository; a test points it elsewhere)",
    )
    parser.add_argument(
        "--base", default="", help="ref to diff against (default: from the environment)"
    )
    parser.add_argument("--no-diff", action="store_true", help="report the package only")
    parser.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help=f"the floor to show against (default {DEFAULT_FLOOR:g}, or COV_FAIL_UNDER)",
    )
    parser.add_argument(
        "--fail-under-diff",
        type=float,
        default=None,
        metavar="PCT",
        help="fail (exit 1) when diff coverage is under PCT; unset means no patch gate",
    )
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help="uncovered files to list")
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
        help="no coverage.xml is a reported skip (exit 0), not a usage error (exit 2)",
    )
    parser.add_argument("--json", dest="json_out", default="", help="also write this JSON verdict")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    try:
        totals = parse_cobertura(Path(args.coverage), repo)
    except ReportError as exc:
        # A report step is never the thing that fails a job for want of an input: the step that
        # writes coverage.xml already went red, and a second red X on top of it only hides the
        # first. `scripts/ci/coverage_report.sh` passes --allow-missing for exactly that reason,
        # and says which step it is waiting on. A missing file without the flag is still a 2:
        # somebody typed a command, and the file they named is not there.
        if args.allow_missing:
            print(f"coverage_report: SKIPPED - {exc}")
            print(
                "  nothing to report: the step that runs pytest --cov did not produce a report",
                file=sys.stderr,
            )
            return 0
        print(f"coverage_report: {exc}", file=sys.stderr)
        return 2

    floor = args.fail_under if args.fail_under is not None else _declared_floor()

    if args.no_diff:
        diff = DiffCoverage(base="", unavailable="not asked for (--no-diff)")
    else:
        base, why = resolve_base(args.base, repo)
        diff = diff_coverage(totals, base, _roots_of(totals), repo)
        if diff.unavailable:
            diff = DiffCoverage(
                base=diff.base,
                unmeasured=diff.unmeasured,
                skipped_paths=diff.skipped_paths,
                unavailable=f"{diff.unavailable} (base: {why})",
            )

    markdown = render(totals, floor, diff, fail_under_diff=args.fail_under_diff, top=args.top)
    emit(
        markdown,
        summary=None if args.no_summary else args.summary,
        comment=not args.no_comment,
    )

    if args.json_out:
        payload = as_json(totals, floor, diff, fail_under_diff=args.fail_under_diff)
        Path(args.json_out).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")

    if (
        args.fail_under_diff is not None
        and diff.rate is not None
        and diff.rate * 100.0 < args.fail_under_diff
    ):
        print(
            f"coverage_report: diff coverage {pct(diff.rate)} is under the "
            f"{args.fail_under_diff:g}% patch gate",
            file=sys.stderr,
        )
        return 1
    return 0


def _declared_floor() -> float:
    declared = (os.environ.get("COV_FAIL_UNDER", "") or "").strip()
    try:
        return float(declared) if declared else DEFAULT_FLOOR
    except ValueError:
        return DEFAULT_FLOOR


if __name__ == "__main__":
    sys.exit(main())
