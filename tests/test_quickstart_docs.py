"""The quickstart runbook stays a page you can paste (``mini-e39.1``).

``docs/quickstart.md`` is the page a second person follows start-to-finish on a fresh Linux
box, so its contract is not prose: it is that the commands are the commands, in an order that
works. Three things hold it to that, and each is a test here rather than a hope:

* **every ``minirew`` line in the page parses against the real parser.** A flag that gets
  renamed, a subcommand that was never ``show``, a ``--resume`` that quietly started needing a
  value - each one is a wasted afternoon for the reader and a failure here. (The precedent is
  ``tests/test_cli_docs.py`` for ``docs/cli.md``; this is the same idea for a page whose unit
  is a *sequence* of commands.)
* **the page still covers the ticket's happy path**, in order, including the physical things REW
  users expect to be told (mic at ear height at 90 degrees, the sweep level, one output at a
  time, subs after the satellites), and it still says out loud which steps have not been
  verified on hardware.
* **the replay is real**: ``scripts/ci/quickstart_check.sh`` runs the documented commands and
  is wired into the Makefile and the CI test job, so the page rots loudly.
"""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest
import yaml

from minirew.cli import build_parser

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "quickstart.md"
REPLAY = REPO / "scripts" / "ci" / "quickstart_check.sh"
MAKEFILE = REPO / "Makefile"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
README = REPO / "README.md"

# A placeholder for the "…" an abridged transcript line stands in for: it keeps `--remote …`
# well-formed for the parser without pretending to know the value.
ELLIPSIS = "\u2026"
PLACEHOLDER = "placeholder"


@pytest.fixture(scope="module")
def page() -> str:
    return DOC.read_text(encoding="utf-8")


def subcommand_names() -> set[str]:
    for action in build_parser()._actions:  # noqa: SLF001 - argparse offers no public hook
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices or {})
    return set()  # pragma: no cover


def _fenced_blocks(text: str) -> list[list[str]]:
    """The lines of every fenced block, with ``\\``-continuations joined."""
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for raw in text.splitlines():
        if raw.startswith("```"):
            if current is None:
                current = []
                blocks.append(current)
            else:
                current = None
            continue
        if current is None:
            continue
        if current and current[-1].endswith("\\"):
            current[-1] = current[-1][:-1] + " " + raw.strip()
        else:
            current.append(raw.strip())
    return blocks


def _command(line: str) -> str | None:
    """The ``minirew`` command on a transcript line, or None if the line is not one."""
    text = line
    if text.startswith("$ "):
        text = text[2:].strip()
    elif text.startswith("#"):
        return None
    if not text.startswith("minirew"):
        return None
    if "$(" in text or "`" in text:
        return None  # a shell substitution we cannot evaluate here
    text = text.split("|", 1)[0]  # `minirew config | head -20` documents `minirew config`
    text = text.split(" #", 1)[0]  # a trailing comment is not an argument
    text = re.sub(r"\s+\([^)]*\)\s*$", "", text)  # `(exit 2 expected)` is an annotation
    return text.strip()


def _is_command(line: str) -> bool:
    """A command, not a transcript line that happens to start with the word ``minirew``.

    The serve banner ("minirew 0.1.0 control API on …") and the refusal ("minirew:
    CalibrationError: …") are both output, and both would otherwise be parsed as commands.
    """
    words = line.split()
    if len(words) < 2 or words[0] != "minirew":
        return False
    return words[1].startswith("-") or words[1] in subcommand_names()


def documented_commands() -> list[str]:
    """Every ``minirew …`` line the page tells the reader to run."""
    found: list[str] = []
    for block in _fenced_blocks(DOC.read_text(encoding="utf-8")):
        for line in block:
            command = _command(line)
            if command and _is_command(command):
                found.append(command)
    return found


def tokens(command: str) -> list[str]:
    return shlex.split(command.replace(ELLIPSIS, PLACEHOLDER))[1:]


def test_there_are_documented_commands_to_check(page: str) -> None:
    assert len(documented_commands()) >= 25, "the page stopped looking like a runbook"


def test_every_documented_command_is_a_command_the_parser_accepts() -> None:
    """The headline: nothing in the runbook is a command minirew does not implement."""
    parser = build_parser()
    broken: list[str] = []
    for command in documented_commands():
        try:
            parser.parse_args(tokens(command))
        except SystemExit as exc:  # argparse exits 2 on anything it does not recognise
            broken.append(f"  {command}\n    exit {exc.code}")
    assert not broken, "docs/quickstart.md documents commands the parser refuses:\n" + "\n".join(
        broken
    )


def test_every_documented_command_names_a_real_subcommand() -> None:
    """The subcommands the page walks through, taken from what the parser resolved."""
    parser = build_parser()
    used: set[str] = set()
    for command in documented_commands():
        name = getattr(parser.parse_args(tokens(command)), "command", None)
        if name:
            used.add(str(name))
    assert used <= subcommand_names(), sorted(used - subcommand_names())
    assert len(used) >= 12, f"the page only exercises {sorted(used)}"


# ---------------------------------------------------------------------------------------
# the ticket's happy path, in order
# ---------------------------------------------------------------------------------------

# (what the page must say, in the order the ticket lists it). Each entry is a stage name and
# the strings that prove the stage is there - kept loose on purpose: the test is that the step
# exists, not that the sentence is fixed.
HAPPY_PATH: list[tuple[str, tuple[str, ...]]] = [
    ("install", ("## 1. Install", "uv sync", "libportaudio2")),
    ("the audio probe", ("## 2. Probe the audio path", "minirew audio probe", "UMIK-2")),
    ("the rig / mic placement", ("## 3. Write the rig file", "input_device", "output = 1")),
    ("the calibration file", ("## 4. Load the microphone calibration", "calibration_file")),
    (
        "SPL-level the outputs",
        ("## 5. SPL-level the seven outputs", "measure spl", "minirew trims"),
    ),
    ("the sweeps", ("## 6. Measure every output", "minirew measure --rig")),
    ("merge and time alignment", ("## 7. Average the seats", "minirew merge", "minirew delays")),
    ("optimize", ("## 8. Plan the correction", "minirew optimize")),
    ("download / check the XML", ("flex-ht-settings.xml", "report --check", "xml validate")),
    ("import to the Flex HT", ("## 10. Load the preset into the Flex HT", "Import")),
    ("verify with a re-measure", ("## 11. Verify with a re-measure", "--post-session")),
    ("from a laptop over the LAN", ("## 12.", "minirew serve", "--remote")),
]


def test_the_page_walks_the_tickets_happy_path_in_order(page: str) -> None:
    position = 0
    missing: list[str] = []
    for stage, needles in HAPPY_PATH:
        found = max(page.find(needle, position) for needle in needles)
        if found < position:
            missing.append(f"{stage} ({', '.join(needles)})")
            continue
        position = found
    assert not missing, "docs/quickstart.md no longer covers, in order: " + "; ".join(missing)


REW_PHYSICAL_NOTES: dict[str, str] = {
    "the mic at ear height": "ear height",
    "pointed at the ceiling, 90-degree file": "pointed at the ceiling",
    "the sweep and SPL levels": "75 dB SPL",
    "the play level": "-20 dBFS",
    "one output at a time": "one output at a time",
    "subwoofers after the satellites": "Satellites first",
    "the sub band and the satellite band": "10 – 150 Hz",
}


def test_the_physical_steps_rew_users_already_know_are_written_down(page: str) -> None:
    missing = {label: text for label, text in REW_PHYSICAL_NOTES.items() if text not in page}
    assert not missing, f"docs/quickstart.md is missing: {missing}"


def test_gain_staging_names_the_knobs_and_what_a_bad_stage_costs(page: str) -> None:
    """§5.1 exists because a badly staged rig is silent: every tool is satisfied at -10 dB.

    The claims worth pinning are the ones a reader might otherwise skip: which knob does the coarse
    work, that a trim is defined *relative to the play level of the measurement*, and that the
    device window is wide enough to hide the problem - `minirew.spl.TrimLimits` is -40 … +15 dB in
    0.5 dB steps, so nothing has to complain.
    """
    text = " ".join(page.split())
    assert "### 5.1 Which knob: gain staging" in page
    for needle in (
        "Stage analogue, correct digital",
        "all reachable",
        "0.5 dB steps",
        "at the play level of the measurement",
        "[docs/optimizer.md § signal-path head-room](optimizer.md#headroom)",
        # The rival convention: a high-power amp aligned to -20 dBFS = 85 dB SPL is told to move
        # the probe, not the amp, so the near-zero trims survive.
        "85 dB SPL",
        "105 dB SPL",
        "level_dbfs = -30",
    ):
        assert needle in text, f"§5.1 no longer says: {needle!r}"


def test_the_page_says_which_backend_a_listing_came_from(page: str) -> None:
    """§2's device listing has to name its own world, and say who chose it.

    `--backend`'s default used to outrank the config file, so a box whose `minirew.toml` said
    `backend = "alsa"` still saw `Flex HT (fake)` / `UMIK-2 (fake)` and had no way to notice it was
    looking at the simulation. The first line of the listing is the fix; the precedence sentence is
    the part an operator can act on.
    """
    text = " ".join(page.split())
    for needle in (
        "backend: fake (2 device(s))",
        "it names the backend the listing came from",
        "`[audio] backend` in the config file",
        "then `fake`",
    ):
        assert needle in text, f"the page no longer says: {needle!r}"


def test_the_page_translates_the_rig_output_number_to_an_alsa_slot(page: str) -> None:
    """`output` is a stream slot, not a speaker name - and `speaker-test` numbers slots differently.

    The rig file's `output` and `speaker-test`'s channel number differ by exactly one, while the
    *names* speaker-test prints come from ALSA's map for whatever channel count was asked for (its
    5.1 map puts "center" on channel 4). Someone who translates by name instead of number wires the
    centre to the wrong slot and every level after it is wrong, so pin the arithmetic.
    """
    text = " ".join(page.split())
    for needle in (
        "`output - 1`",
        "goes to ALSA channel 2",
        "`FL FR RL RR FC LFE`",
        "never by the name",
    ):
        assert needle in text, f"the page no longer says: {needle!r}"


def test_the_page_says_which_file_a_command_actually_reads(page: str) -> None:
    """Two files, one resolution order, and the page has to give both.

    The rig file used to be the only thing a local command read, so everything §2 tells you to put
    in `minirew.toml` - devices, mic, layout - was decoration for `measure`, while `minirew rig
    --out` seeded the built-in reference rig and made you edit both files and trust neither. The
    table and the order are the fix; pinning them stops the page drifting back.
    """
    text = " ".join(page.split())
    for needle in (
        "`--profile`, then `--rig`, then the rig your config",
        "`minirew.toml` (`--config`)",
        "seeded from minirew.toml",
        "name it and it replaces the config's rig outright",
    ):
        assert needle in text, f"the page no longer says: {needle!r}"


def test_the_mic_model_is_documented_as_the_spl_scale(page: str) -> None:
    """`mic_model` turns dBFS into dB SPL, so the page has to price a wrong one.

    The page is written around a box with a UMIK-1 while the tool writes `umik2`, which is a 12 dB
    error with an `AGain = 18dB` calibration file - the sort of constant offset every internal
    verdict happily agrees with. Pin the numbers and the check that catches them.
    """
    text = " ".join(page.split())
    assert 'mic_model = "umik2"' in page, "§3's rig listing stopped showing the key the tool writes"
    for needle in (
        "120.98 dB SPL",
        "108.98 dB SPL",
        "12 dB",
        "mic-model",  # the probe check, not just the rig key
        "mic_model must be one of",
    ):
        assert needle in text, f"the page no longer says: {needle!r}"


def test_the_page_says_what_was_not_verified_on_hardware(page: str) -> None:
    """The ticket's honesty clause: no run of the page has had a Flex HT in front of it."""
    text = " ".join(page.split())  # prose wraps, the claim does not
    assert "unverified on hardware" in text
    assert "What could not be tested here" in text
    assert "Deviations found while writing it" in text
    numbered = re.findall(
        r"^(\d+)\. \*\*", page.split("Deviations found while writing it", 1)[1], re.M
    )
    assert len(numbered) >= 8, f"the deviation list shrank to {len(numbered)} rows"


# ---------------------------------------------------------------------------------------
# the replay that proves it
# ---------------------------------------------------------------------------------------

# The commands the replay must contain, i.e. the runbook's own spine. A step that leaves the
# script without leaving the page is the failure mode this guards.
REPLAY_COMMANDS = (
    "audio probe",
    "rig --out",
    "profiles save",
    "identify",
    "measure spl",
    "trims",
    "quality-checks",
    "merge",
    "delays",
    "optimize",
    "report --check",
    "xml validate",
    "xml inspect",
    "xml diff",
    "device push",
    "verify",
    "history note",
    "serve",
    "ping",
    "fetch",
)


def test_the_replay_script_runs_the_documented_spine() -> None:
    assert REPLAY.is_file(), "docs/quickstart.md promises scripts/ci/quickstart_check.sh"
    text = REPLAY.read_text(encoding="utf-8")
    missing = [command for command in REPLAY_COMMANDS if command not in text]
    assert not missing, f"quickstart_check.sh no longer replays: {missing}"
    assert "quickstart: PASS" in text, "the script stopped printing a verdict"
    assert "fake" in text, "the replay must not need audio hardware"


def test_the_replay_covers_every_numbered_step_of_the_page(page: str) -> None:
    """§1..§12 are steps; §13 and §14 are prose about the steps."""
    steps = re.findall(r"^## (\d+)\.", page, re.M)
    assert steps, "the page lost its numbered steps"
    replayed = REPLAY.read_text(encoding="utf-8")
    missing = [step for step in steps if f"§{step}" not in replayed and int(step) <= 12]
    assert not missing, f"no replay step for docs/quickstart.md §{', §'.join(missing)}"


def test_the_replay_is_wired_into_the_makefile_and_the_test_job() -> None:
    make = MAKEFILE.read_text(encoding="utf-8")
    assert "quickstart-check:" in make, "make quickstart-check does not exist"
    assert "scripts/ci/quickstart_check.sh" in make
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    runs = [
        str(step["run"]).strip()
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]
    assert "bash scripts/ci/quickstart_check.sh" in runs, (
        "the CI test job does not replay the runbook"
    )


# ---------------------------------------------------------------------------------------
# the page's own references
# ---------------------------------------------------------------------------------------

LINK = re.compile(r"\]\(([^)#][^)]*)\)")


def test_relative_links_across_the_docs_resolve() -> None:
    """No `docs/acquisition.md`: a cited page that does not exist is a dead end at 1 a.m.

    This caught nothing when the page was written, which is how §14 came to have a row about a
    file `rigs/ht52.toml` had been citing for months.
    """
    targets = [README, *sorted((REPO / "docs").rglob("*.md"))]
    broken: list[str] = []
    for path in targets:
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in LINK.finditer(line):
                link = match.group(1).strip()
                if link.startswith(("http://", "https://", "mailto:")):
                    continue
                if not (path.parent / link.split("#")[0]).exists():
                    broken.append(f"{path.relative_to(REPO)}:{line_no} -> {link}")
    assert not broken, "dangling relative links:\n" + "\n".join(broken)


def test_the_page_links_the_pages_that_go_deeper(page: str) -> None:
    for target in (
        "cli.md",
        "deployment.md",
        "parity.md",
        "optimizer-peq.md",
        "optimizer-multisub.md",
        "delay-alignment.md",
        "web-ui.md",
        "adr/0002-the-writer-turns-a-plan-into-a-preset.md",
        "adr/0004-minidsp-transport.md",
    ):
        assert target in page, f"docs/quickstart.md should point at {target}"


def test_the_readme_points_at_the_runbook() -> None:
    text = README.read_text(encoding="utf-8")
    assert "docs/quickstart.md" in text, "the README must point at the runbook"
    assert "quickstart-check" in text, "the README must mention the replay"


def test_the_parser_still_has_the_subcommands_the_page_is_built_on() -> None:
    """A cheap tripwire: if one of these goes, a whole step of the page goes with it."""
    names = subcommand_names()
    assert {
        "measure",
        "trims",
        "delays",
        "merge",
        "identify",
        "optimize",
        "verify",
        "xml",
        "device",
        "serve",
        "audio",
        "profiles",
        "history",
        "rig",
        "config",
    } <= names


def test_ellipsis_placeholder_is_only_used_where_a_transcript_is_abridged() -> None:
    """Keeps `tokens()` honest: an elided argument must not hide a missing flag value."""
    for command in documented_commands():
        assert PLACEHOLDER not in command
        if ELLIPSIS in command:
            assert tokens(command), f"nothing left to parse in {command!r}"


def test_the_page_is_numbered_and_has_a_table_of_contents_shape(page: str) -> None:
    headings = re.findall(r"^## (.+)$", page, re.M)
    assert len(headings) >= 14, "the page shrank below the ticket's scope"
    numbered = [h for h in headings if re.match(r"^\d+\.", h)]
    assert len(numbered) >= 12, "the steps are what makes this a runbook"
