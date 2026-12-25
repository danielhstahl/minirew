#!/usr/bin/env python3
"""Guard the CI coverage floor (ticket mini-me4.2).

The floor lives in exactly one kind of place - a ``COV_FAIL_UNDER`` default in
:file:`scripts/ci/test.sh`, :file:`Makefile` or :file:`.github/workflows/*.yml` - and
this script fails if it drifts.  A floor nobody can reach is worse than no floor, and a
floor that quietly slides from 85 to 60 during a deadline is how a codebase ends up with
no tests at all, so anything below ``ABSOLUTE_FLOOR`` has to be argued for in writing.

The rules:

1. ``scripts/ci/test.sh`` must still define the ``COV_FAIL_UNDER`` default and still
   hand it to pytest as ``--cov-fail-under`` (a gate that is not wired up is not a gate).
2. Every floor declared in the CI files must be an integer in ``[0, 100]``.
3. A floor below ``ABSOLUTE_FLOOR`` is allowed only if the same file carries a
   ``coverage-floor-justify: <reason>`` comment with a real sentence behind it.

Usage (the test job runs it; ``make floor`` wraps it):

    scripts/ci/check_coverage_floor.py            # one verdict line, exit 1 on a problem
    scripts/ci/check_coverage_floor.py --print    # also list every floor that was found
    scripts/ci/check_coverage_floor.py --json     # machine-readable

``tests/test_ci_contract.py`` imports this module and asserts both that the repository
passes today and that the guard really fires when the floor is lowered.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from re import Match

#: The floor CI may never fall below without a written justification.
ABSOLUTE_FLOOR = 85

#: Minimum length of a justification, so `# coverage-floor-justify: oops` is not a decision.
MIN_JUSTIFICATION_CHARS = 40

#: The single machine-readable line `scripts/ci/test.sh` prints.
#:
#: >>> parse_coverage_line("COVERAGE: 85.3%")
#: 85.3
COVERAGE_LINE_RE = re.compile(r"^COVERAGE:\s*(?P<pct>\d+(?:\.\d+)?)%$")

#: The only licence for a floor below ABSOLUTE_FLOOR: a comment line that *starts* with the
#: marker, e.g. ``# coverage-floor-justify: the DSP split lands next release``.  Anchored on
#: purpose, so prose that merely mentions the marker (this docstring does) cannot licence a
#: lower floor.
JUSTIFY_RE = re.compile(
    r"^\s*(?:#|//+)\s*coverage-floor-justify\s*:\s*(?P<reason>.+?)\s*$", re.IGNORECASE
)

#: Where a floor may be declared, and how.  Keys are globs relative to the repo root.
FLOOR_PATTERNS: dict[str, str] = {
    "scripts/ci/test.sh": r'COV_FAIL_UNDER\s*=\s*"\$\{COV_FAIL_UNDER:-(?P<floor>\d+)\}"',
    "Makefile": r"COV_FAIL_UNDER\s*\?=\s*(?P<floor>\d+)",
    ".github/workflows/*.yml": r"COV_FAIL_UNDER\s*:\s*[\"']?(?P<floor>\d+)",
    ".github/workflows/*.yaml": r"COV_FAIL_UNDER\s*:\s*[\"']?(?P<floor>\d+)",
}

#: The entry point the gate has to be wired into.
ENTRY_POINT = "scripts/ci/test.sh"


@dataclass(frozen=True)
class Floor:
    """One declared coverage floor."""

    path: str
    value: int
    line: int

    def __str__(self) -> str:
        return f"{self.path}:{self.line} COV_FAIL_UNDER={self.value}"


@dataclass(frozen=True)
class Problem:
    """One reason the coverage floor is not trustworthy."""

    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


def parse_coverage_line(line: str) -> float | None:
    """Return the percentage in test.sh's machine line, or None for any other line."""
    match = COVERAGE_LINE_RE.match(line.strip())
    if match is None:
        return None
    return float(match.group("pct"))


def justify_reason(text: str) -> str | None:
    """Return the text of the `coverage-floor-justify:` comment in ``text``, if any."""
    for line in text.splitlines():
        match = JUSTIFY_RE.match(line)
        if match is not None:
            return match.group("reason").strip().strip("`\"'").strip()
    return None


def _matches(text: str, pattern: str) -> Iterator[tuple[int, Match[str]]]:
    """Yield ``(line number, match)`` for every line of ``text`` matching ``pattern``."""
    for line_no, line in enumerate(text.splitlines(), start=1):
        match = re.search(pattern, line)
        if match is not None:
            yield line_no, match


def discover_floors(root: Path) -> list[Floor]:
    """Every ``COV_FAIL_UNDER`` declaration found under ``root``."""
    floors: list[Floor] = []
    for glob, pattern in FLOOR_PATTERNS.items():
        for path in sorted(p for p in root.glob(glob) if p.is_file()):
            text = path.read_text(encoding="utf-8")
            for line_no, match in _matches(text, pattern):
                floors.append(
                    Floor(path.relative_to(root).as_posix(), int(match["floor"]), line_no)
                )
    return floors


def find_problems(root: Path) -> list[Problem]:
    """Every reason the coverage floor is not trustworthy right now."""
    entry = root / ENTRY_POINT
    if not entry.is_file():
        return [Problem(ENTRY_POINT, 1, "missing - CI has no coverage entry point")]

    problems: list[Problem] = []
    entry_text = entry.read_text(encoding="utf-8")

    floors = discover_floors(root)
    if not any(f.path == ENTRY_POINT for f in floors):
        problems.append(
            Problem(
                ENTRY_POINT, 1, f"no COV_FAIL_UNDER default - the {ABSOLUTE_FLOOR}% gate is gone"
            )
        )
    if "--cov-fail-under" not in entry_text:
        problems.append(
            Problem(ENTRY_POINT, 1, "COV_FAIL_UNDER never reaches pytest --cov-fail-under")
        )

    for floor in floors:
        text = (root / floor.path).read_text(encoding="utf-8")
        if not 0 <= floor.value <= 100:
            problems.append(
                Problem(floor.path, floor.line, f"floor {floor.value} is not a percentage")
            )
        elif floor.value < ABSOLUTE_FLOOR:
            reason = justify_reason(text)
            if reason is None:
                problems.append(
                    Problem(
                        floor.path,
                        floor.line,
                        f"floor {floor.value}% is below {ABSOLUTE_FLOOR}% with no"
                        " `coverage-floor-justify:` comment saying why",
                    )
                )
            elif len(reason) < MIN_JUSTIFICATION_CHARS:
                problems.append(
                    Problem(
                        floor.path,
                        floor.line,
                        f"floor {floor.value}% justification is only {len(reason)} chars"
                        f" (write at least {MIN_JUSTIFICATION_CHARS})",
                    )
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="guard the CI coverage floor")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parents[2]),
        help="repo root to inspect (default: two levels above scripts/ci)",
    )
    parser.add_argument(
        "--print", dest="show", action="store_true", help="list every floor that is declared"
    )
    parser.add_argument(
        "--json", dest="as_json", action="store_true", help="machine-readable output"
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    floors = discover_floors(root)
    problems = find_problems(root)

    if args.as_json:
        print(
            json.dumps(
                {
                    "absolute_floor": ABSOLUTE_FLOOR,
                    "floors": [{"path": f.path, "value": f.value, "line": f.line} for f in floors],
                    "problems": [str(p) for p in problems],
                },
                indent=2,
            )
        )
        return 1 if problems else 0

    if args.show:
        for floor in floors:
            print(f"floor: {floor}")
        print(f"guard: floors below {ABSOLUTE_FLOOR} need a coverage-floor-justify comment")
    if problems:
        print(
            f"coverage floor: FAIL ({len(problems)} problem{'' if len(problems) == 1 else 's'})"
            f" - the floor may not drop below {ABSOLUTE_FLOOR}% without a written reason",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    lowest = min((f.value for f in floors), default=ABSOLUTE_FLOOR)
    print(f"coverage floor: OK (lowest declared floor is {lowest}%, guard floor {ABSOLUTE_FLOOR}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
