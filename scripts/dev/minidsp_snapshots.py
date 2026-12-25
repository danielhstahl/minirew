#!/usr/bin/env python3
"""Re-record the three ``minirew xml inspect|diff|validate`` snapshots (``mini-yyl.5``).

    make snapshots          # or: .venv/bin/python scripts/dev/minidsp_snapshots.py

The committed tables under ``tests/golden/minidsp/`` are what the CLI prints for the vendored
reference presets, and ``tests/test_minidsp_xml_cli.py`` compares them byte for byte.  They
can only drift if the output changed on purpose, so read the diff before committing it -
these three tables are the command's user interface.

Every path is recorded relative to the repository root, which is what makes the files
portable between machines and checkouts.
"""

from __future__ import annotations

import sys
from pathlib import Path

from minirew.minidsp.inspection import diff_files, inspect_file, validate_file

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path("tests/fixtures/minidsp")
GOLDEN = Path("tests/golden/minidsp")

#: ``before``, ``after``, the three snapshots and what each one is the table of.
A = FIXTURES / "Flex HTx-settings-2.xml"
B = FIXTURES / "Flex HTx-settings-2-extradbbumpright.xml"

SNAPSHOTS: tuple[tuple[str, str], ...] = (
    ("inspect-settings-2.txt", "one preset: gains, delays, live PEQs, crossovers"),
    ("diff-settings-2-to-bumper.txt", "the +1 dB commit: one value change, three byte moves"),
    ("validate-settings-2.txt", "the schema and limit checks, all passing"),
)


def render(name: str) -> str:
    if name.startswith("inspect-"):
        return inspect_file(A).text()
    if name.startswith("diff-"):
        return diff_files(A, B).text()
    if name.startswith("validate-"):
        return validate_file(A).text()
    raise AssertionError(f"no renderer for {name}")  # pragma: no cover


def main(argv: list[str]) -> int:
    if not (REPO / A).is_file():  # pragma: no cover - only when run from elsewhere
        print(f"run this from a checkout of minirew (no {A})", file=sys.stderr)
        return 2
    for name, what in SNAPSHOTS:
        target = REPO / GOLDEN / name
        body = render(name)
        target.write_text(body.rstrip() + "\n")
        print(f"{target.relative_to(REPO)}: {len(body.splitlines())} lines - {what}")
    del argv
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
