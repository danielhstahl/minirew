"""``minirew verify`` at the command line (``mini-lu3.8``).

The loop's behaviour on rooms is
[`tests/validation/test_closed_loop.py`](validation/test_closed_loop.py); what this file pins is
the *command*: that it plans, measures, scores and writes; that its exit code means what the
ticket says it means; that ``--json`` is a document and not a log; and that the two ways of
hearing the room back - the fake world, and runs somebody else measured - are distinguishable in
the output, because a verified simulation is not a verified room.

The session is the one ``tests/conftest.py`` measures once for the report tests (three outputs,
two seats, short sweeps), so nothing here waits on a sound card.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from minirew.cli import main
from minirew.report import ARTIFACT_NAMES, validate_artifacts
from minirew.verify import DECISION_ACCEPT, REMEASURE_FAKE, VERIFICATION_SCHEMA


def run(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def run_json(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict, str]:
    code, out, err = run("--json", *argv, capsys=capsys)
    return code, json.loads(out), err


class TestTheLocalLoop:
    def test_it_closes_the_loop_and_writes_everything(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "artifacts"
        code, text, err = run(
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(out),
            "--max-passes",
            "2",
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0, text + err
        assert "closed loop:" in text
        assert "re-measured by" in text, "the report has to say who did the measuring"
        for key in ("plan", "verification", "verification_md", "verification_html"):
            assert (out / ARTIFACT_NAMES[key]).is_file(), key
        assert not (out / ARTIFACT_NAMES["plots_dir"]).exists(), "--no-plots means no plots"
        assert (out / ARTIFACT_NAMES["verification"]).is_file()

    def test_the_directory_checks_out_afterwards(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "artifacts"
        assert (
            run(
                "verify",
                "--session",
                str(fixture_session),
                "--out",
                str(out),
                "--max-passes",
                "2",
                "--no-plots",
                capsys=capsys,
            )[0]
            == 0
        )
        checked = validate_artifacts(out)
        assert checked.ok, checked.text()
        assert any(check.name == "verification" for check in checked.checks)

    def test_the_json_is_a_document_with_its_own_schema(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, payload, err = run_json(
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--max-passes",
            "2",
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0, err
        assert payload["schema"] == VERIFICATION_SCHEMA
        assert payload["re_measured_by"] == REMEASURE_FAKE
        assert payload["decision"], "every run states a decision"
        assert payload["passes"], "a closed loop ran: there are passes"
        first = payload["passes"][0]
        assert first["session"], "each pass names the run it was measured in"
        assert Path(first["session"]).is_dir()
        row = first["rows"][0]
        for key in ("before", "predicted", "after", "nulls", "score_db", "verdict"):
            assert key in row, key
        assert row["after"], "a measured pass has a measured score, not a prediction"

    def test_the_rig_and_tolerance_travel_in_the_document(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, payload, _ = run_json(
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--max-passes",
            "1",
            "--tolerance-db",
            "2.25",
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0
        assert payload["options"]["tolerance_db"] == pytest.approx(2.25)
        assert payload["rig"], "the rig the session was measured on comes from its manifest"

    def test_strict_makes_a_room_that_is_not_flat_a_failed_command(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        argv = [
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--max-passes",
            "1",
            "--tolerance-db",
            "0.05",  # nothing is ever this flat: the verdict has to be "not accepted"
            "--no-plots",
        ]
        lenient = run(*argv, capsys=capsys)
        assert lenient[0] == 0, "a room left off target is still a command that ran"
        strict = run(*argv, "--strict", capsys=capsys)
        assert strict[0] == 1, strict[1] + strict[2]

    def test_two_passes_are_two_measurements(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, payload, _ = run_json(
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--max-passes",
            "2",
            "--no-plots",
            capsys=capsys,
        )
        sessions = [entry["session"] for entry in payload["passes"]]
        assert len(sessions) == 2 and len(set(sessions)) == 2, "a pass is a run, not a guess"
        assert all(Path(name).is_dir() for name in sessions)
        assert payload["passes"][1]["filters"] >= payload["passes"][0]["filters"]


class TestTheOperatorsOwnRuns:
    def test_post_sessions_are_not_reported_as_a_simulation(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--post-session` is the no-simulation path, and the document has to say so."""
        code, payload, err = run_json(
            "verify",
            "--session",
            str(fixture_session),
            "--post-session",
            str(fixture_session),
            "--post-session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0, err
        assert payload["re_measured_by"] != REMEASURE_FAKE
        assert "session(s) measured after the plan was applied" in payload["re_measured_by"]
        assert all(entry["rows"] for entry in payload["passes"])

    def test_a_real_backend_without_the_word_that_the_preset_is_in_still_refuses(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing can see a preset go into a box, so the command writes and declines to judge."""
        code, text, err = run(
            "--backend",
            "alsa",
            "verify",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0, text + err
        assert "not verified" in text.lower()
        assert "load" in text.lower() and "verify --session" in text, "it says what to do next"
        assert (tmp_path / "artifacts" / ARTIFACT_NAMES["verification"]).is_file()
        document = json.loads(
            (tmp_path / "artifacts" / ARTIFACT_NAMES["verification"]).read_text(encoding="utf-8")
        )
        assert document["decision"] != DECISION_ACCEPT


class TestItsRefusals:
    def test_a_session_that_is_not_there_is_a_one_line_refusal(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run("verify", "--session", str(tmp_path / "nowhere"), capsys=capsys)
        assert code == 2
        assert "not a session" in err
        assert "Traceback" not in err

    def test_the_stored_plan_is_still_what_the_remote_half_needs(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run("verify", "--remote", "http://127.0.0.1:1/", capsys=capsys)
        assert code == 2
        assert "--plan-id" in err
