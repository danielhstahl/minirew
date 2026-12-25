"""The CLI reference stays true to the parser (``mini-pep.6``: "documented" is part of done).

A command that exists but is not written down is a command nobody uses, and - worse - a script
written against the *documented* surface breaks the day someone adds the missing one. So this
module makes the drift a test failure in both directions:

* every subcommand the parser offers is in ``docs/cli.md``, and every command the page names
  is in the parser;
* every command the ``--remote`` dispatcher knows is on the page, on the right side of the
  "has a remote spelling" line (the page's own table says which);
* the exit-code table is the one the code actually uses;
* the README points here rather than growing its own copy of the flag list.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from minirew.cli import REMOTE_COMMANDS, RESULT_FAILED_EXIT, build_parser

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "cli.md"
README = REPO / "README.md"


def subcommand_names() -> set[str]:
    for action in build_parser()._actions:  # noqa: SLF001 - argparse offers no public hook
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices or {})
    return set()  # pragma: no cover


def _reference_rows(page: str) -> dict[str, str]:
    """The command-reference table as ``{first cell: remote column}`` (no leading backtick)."""
    table = page.split("## Command reference", 1)[1].split("##", 1)[0]
    rows: dict[str, str] = {}
    for line in table.splitlines():
        if not line.startswith("|") or line.startswith("| ---") or line.startswith("| command"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) >= 3:
            rows[cells[0].strip("`").split()[0]] = cells[2]
    return rows


@pytest.fixture(scope="module")
def page() -> str:
    return DOC.read_text(encoding="utf-8")


class TestTheReferenceCoversTheParser:
    def test_every_subcommand_is_documented(self, page: str) -> None:
        missing = [name for name in sorted(subcommand_names()) if f"`{name}" not in page]
        assert not missing, f"docs/cli.md does not mention: {', '.join(missing)}"

    def test_the_page_names_no_command_that_does_not_exist(self, page: str) -> None:
        names = subcommand_names()
        table = page.split("## Command reference", 1)[1].split("##", 1)[0]
        row_names = re.findall(r"^\| `([a-z][a-z0-9-]*)", table, re.MULTILINE)
        assert row_names, "the command reference table has no rows"
        unknown = [name for name in row_names if name not in names]
        assert not unknown, f"docs/cli.md documents commands that do not exist: {unknown}"

    def test_every_remote_command_is_documented_as_remote(self, page: str) -> None:
        rows = _reference_rows(page)
        for command in sorted(REMOTE_COMMANDS):
            named = [key for key in rows if key == command or key.startswith(f"{command} ")]
            assert named, f"{command} works with --remote but is not in the reference table"
            assert any(not rows[key].startswith("no") for key in named), (
                f"{command} dispatches remotely but the table says local-only: {named}"
            )

    def test_the_page_says_which_commands_stay_local(self, page: str) -> None:
        rows = _reference_rows(page)
        local = [key for key, remote in rows.items() if remote.startswith("no")]
        for command in local:
            assert command not in REMOTE_COMMANDS, (
                f"{command} is documented as local-only but dispatches remotely"
            )
        assert {"trims", "delays", "xml"} <= set(local), (
            "the analysis commands stay local on purpose"
        )


class TestTheContractInThePage:
    def test_the_exit_code_table_is_the_one_the_code_uses(self, page: str) -> None:
        table = page.split("Exit codes are the contract", 1)[1].split("##", 1)[0]
        for code in ("0", "1", "2", "4"):
            assert f"| `{code}` |" in table, f"exit {code} is undocumented"
        assert RESULT_FAILED_EXIT == 1, "the gate's exit code changed; docs/cli.md says 1"

    def test_json_and_stderr_are_documented_as_the_split_they_are(self, page: str) -> None:
        assert "stdout is the data, stderr is everything else" in page

    def test_the_readme_points_here_for_the_flag_list(self) -> None:
        text = README.read_text(encoding="utf-8")
        assert "docs/cli.md" in text, "the README must point at the reference, not duplicate it"
