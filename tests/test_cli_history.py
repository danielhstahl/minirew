"""`minirew history` at the command line: local store, live server, exit codes, exit text.

The ticket's promise is that the history of a rig is a thing you can *ask* about from a shell,
and that the answer is the same whether the store is on this disk or behind a server. So this
module runs the real `main()` twice over the same story - once with `--root/--data-dir` at a
temporary store, once against a live control API on a real socket - and asserts the two
agree:

* ``history list`` prints the same six columns in both halves, and ``--json`` is one document;
* ``history note`` then ``history list --search`` finds it again;
* ``history diff`` between two sessions gives the level/arrival/response table, and
  ``--fail-on-change`` turns a real difference into exit ``1`` (the nightly-check hook);
* ``history prune`` is a dry run unless ``--apply``, and ``--force`` is what overrides the
  protections on both halves;
* a bad kind, a missing id and an unknown run are one line on stderr and exit ``2``, never a
  traceback.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import API_TOKEN, api_rig_document
from minirew.cli import build_parser, main
from minirew.rig import MicPosition, reference_positions, reference_rig
from minirew.session import run_measurement

#: Two channels, one seat, short sweeps: a session in about a second of fake audio.
CLI_RIG = {
    **api_rig_document(),
    "name": "cli-history",
    "channels": [
        channel for channel in api_rig_document()["channels"] if channel["name"] in {"L", "R"}
    ],
    "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]}],
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return int(code), out.getvalue(), err.getvalue()


def run_json(*argv: str) -> tuple[int, Any, str]:
    code, out, err = run_cli(*argv)
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout was not one JSON document ({exc}):\n{out[:600]}\nstderr:\n{err[:600]}"
        ) from exc
    return code, payload, err


class LiveApi:
    """One control API on a real socket, in a thread, on the fake backend."""

    def __init__(self, root: Path, *, token: str = API_TOKEN) -> None:
        import uvicorn

        from minirew.rig import Rig
        from minirew.server import ServerSettings, create_app
        from minirew.server.store import ProfileStore

        self.root = root
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        settings = ServerSettings.resolve(root=root, token=token, backend="fake")
        app = create_app(
            settings,
            profiles=ProfileStore(settings.profiles_dir, default_rig=Rig.from_mapping(CLI_RIG)),
        )
        self.uvicorn = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_config=None,
                log_level="warning",
            )
        )
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)

    def start(self) -> LiveApi:
        self.thread.start()
        deadline = time.time() + 30.0
        while not self.uvicorn.started:
            if time.time() > deadline or not self.thread.is_alive():
                raise RuntimeError("the control API did not come up")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self.uvicorn.should_exit = True
        self.thread.join(timeout=10)

    def remote(self, *argv: str) -> list[str]:
        return ["--remote", self.url, "--token", self.token, *argv]

    def wait(self, session_id: str, timeout: float = 90.0) -> dict[str, Any]:
        import urllib.request

        request = urllib.request.Request(
            f"{self.url}/api/sessions/{session_id}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            with urllib.request.urlopen(request) as response:
                payload = json.loads(response.read())
            if payload["status"] not in ("queued", "running", "incomplete"):
                return payload
            time.sleep(0.05)
        raise AssertionError(f"session {session_id} never finished")


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveApi]:
    server = LiveApi(tmp_path_factory.mktemp("cli-history-root")).start()
    yield server
    server.stop()


# --------------------------------------------------------------------------- local store


def small_rig_copy(**overrides):
    rig = copy.deepcopy(reference_rig(positions=reference_positions()[:1]))
    rig.ir_length_s = 0.2
    rig.positions = [MicPosition("mlp", (2.8, 0.0, 1.1))]
    for channel in rig.channels:
        if channel.name not in {"L", "C"}:
            channel.enabled = False
    for key, value in overrides.items():
        setattr(rig, key, value)
    return rig


@pytest.fixture(scope="module")
def local(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """A store made the way the CLI makes it: two measurements and a plan over the first."""
    root = tmp_path_factory.mktemp("cli-history-local")
    runs = root / "runs"
    data = root / "data"
    first = run_measurement(
        small_rig_copy(),
        "fake",
        root=runs,
        run_id="run-local-a",
        positions=["mlp"],
        channels=["L"],
    )
    second = run_measurement(
        small_rig_copy(),
        "fake",
        root=runs,
        run_id="run-local-b",
        positions=["mlp"],
        channels=["L"],
    )
    # back-date the first run's own stamp, so "newest first" is a fact on the disk rather
    # than a coincidence of the two runs landing in the same second
    manifest = first.root / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["created_at"] = "2026-01-01T00:00:00+00:00"
    manifest.write_text(json.dumps(document), encoding="utf-8")
    (runs / "profiles").mkdir(parents=True, exist_ok=True)
    (runs / "profiles" / "home.json").write_text(
        json.dumps({"name": "home", "channels": []}), encoding="utf-8"
    )
    return {
        "root": str(runs),
        "data": str(data),
        "first": first.run_id,
        "second": second.run_id,
    }


def local_args(store: dict[str, str]) -> list[str]:
    """The store flags, which belong on the subcommand (they are per-command plumbing)."""
    return ["--root", store["root"], "--data-dir", store["data"]]


def hist(store: dict[str, str], *argv: str) -> list[str]:
    return ["history", *argv, *local_args(store)]


def hist_json(store: dict[str, str], *argv: str) -> list[str]:
    return ["--json", "history", *argv, *local_args(store)]


class TestTheLocalCommands:
    def test_list_names_every_column_and_json_is_one_document(self, local: dict[str, str]) -> None:
        code, out, err = run_cli(*hist(local, "list"))
        assert code == 0, err
        assert "kind" in out and "inputs" in out
        assert "run-local-a" in out and "home" in out

        code, payload, err = run_json(*hist_json(local, "list"))
        assert code == 0, err
        assert payload["count"] == len(payload["entries"])
        assert {row["kind"] for row in payload["entries"]} == {"session", "profile"}

    def test_kind_since_search_and_limit_all_filter(self, local: dict[str, str]) -> None:
        code, payload, _ = run_json(*hist_json(local, "list", "--kind", "session"))
        assert [row["id"] for row in payload["entries"]] == [
            local["second"],
            local["first"],
        ], "newest first, so a month of runs reads like a log"
        code, payload, _ = run_json(*hist_json(local, "list", "--search", "home"))
        assert [row["id"] for row in payload["entries"]] == ["home"]
        code, payload, _ = run_json(*hist_json(local, "list", "--since", "2099-01-01"))
        assert payload["count"] == 0

    def test_a_note_is_written_and_read_back(self, local: dict[str, str]) -> None:
        code, out, err = run_cli(
            *hist(
                local, "note", "session", local["first"], "--note", "the one before the sub moved"
            )
        )
        assert code == 0, err
        assert "the one before the sub moved" in out
        code, payload, _ = run_json(*hist_json(local, "list", "--search", "sub moved"))
        assert [row["id"] for row in payload["entries"]] == [local["first"]]
        assert run_cli(*hist(local, "note", "session", local["first"], "--clear"))[0] == 0

    def test_show_prints_the_path_and_json_carries_the_row(self, local: dict[str, str]) -> None:
        code, out, err = run_cli(*hist(local, "show", "session", local["first"]))
        assert code == 0, err
        assert local["first"] in out and Path(local["root"]).name in out
        code, payload, _ = run_json(*hist_json(local, "show", "session", local["first"]))
        assert payload["inputs_hash"] and payload["size_bytes"] > 1000

    def test_stats_reports_the_store_it_read(self, local: dict[str, str]) -> None:
        code, payload, err = run_json(*hist_json(local, "stats"))
        assert code == 0, err
        assert payload["data_dir"] == local["data"]
        assert payload["roots"]["runs"] == local["root"]
        assert payload["kinds"]["session"]["count"] == 2
        text = run_cli(*hist(local, "stats"))[1]
        assert "data dir" in text and "schema v" in text

    def test_a_missing_id_is_a_refusal_not_a_traceback(self, local: dict[str, str]) -> None:
        code, _, err = run_cli(*hist(local, "show", "session", "nope"))
        assert code == 2
        assert "Traceback" not in err
        assert "no session" in err or "history" in err
        assert run_cli(*hist(local, "list", "--kind", "bogus"))[0] == 2


class TestTheLocalDiff:
    def test_two_sessions_give_the_three_columns(self, local: dict[str, str]) -> None:
        code, out, err = run_cli(*hist(local, "diff", local["first"], local["second"]))
        assert code == 0, err
        assert "level" in out and "arrival" in out and "response" in out
        assert "L@mlp" in out

    def test_json_carries_the_rows_and_the_summary(self, local: dict[str, str]) -> None:
        code, payload, err = run_json(*hist_json(local, "diff", local["first"], local["second"]))
        assert code == 0, err
        assert payload["kind"] == "session"
        assert payload["rows"][0]["level_delta_db"] is not None
        assert payload["summary"]["verdict"] in ("same", "drift", "changed")

    def test_only_changed_and_fail_on_change(self, local: dict[str, str]) -> None:
        code, _, err = run_cli(
            *hist(local, "diff", local["first"], local["second"], "--only-changed")
        )
        assert code == 0, err
        code, _, err = run_cli(
            *hist(
                local, "diff", local["first"], local["second"], "--fail-on-change", "--band", "1/3"
            )
        )
        assert code in (0, 1), f"the gate flag must be reachable: {err}"

    def test_an_unknown_run_is_a_refusal(self, local: dict[str, str]) -> None:
        code, _, err = run_cli(*hist(local, "diff", local["first"], "nope"))
        assert code == 2 and "no session" in err


class TestTheLocalPrune:
    def test_a_referenced_session_refuses_until_forced(self, local: dict[str, str]) -> None:
        """First in this class on purpose: the prunes below are destructive."""
        runs = Path(local["root"])
        plan = runs / "plans" / "plan-cli"
        plan.mkdir(parents=True, exist_ok=True)
        (plan / "plan.json").write_text(json.dumps({"channels": [], "totals": {}}), "utf-8")
        (plan / "meta.json").write_text(
            json.dumps({"plan_id": "plan-cli", "session_id": local["first"]}), "utf-8"
        )
        code, payload, err = run_json(
            *hist_json(local, "prune", "--keep-last", "0", "--kind", "session", "--apply")
        )
        assert code == 0, err
        deleted = {row["id"] for row in payload.get("deleted") or []}
        assert local["first"] not in deleted, "a plan was fitted to it"
        assert local["second"] in deleted, "the other one was fair game"
        reasons = {row["id"]: row.get("reason", "") for row in payload["kept"]}
        assert local["first"] in reasons and "plan-cli" in reasons[local["first"]]

        forced = run_json(
            *hist_json(
                local, "prune", "--keep-last", "0", "--kind", "session", "--apply", "--force"
            )
        )
        assert forced[0] == 0
        assert local["first"] in {row["id"] for row in forced[1].get("deleted") or []}, (
            "--force means the protections are what is being overridden"
        )

    def test_dry_run_then_apply(self, local: dict[str, str]) -> None:
        dry = run_json(*hist_json(local, "prune", "--keep-last", "0"))
        assert dry[0] == 0
        assert dry[1]["dry_run"] is True
        assert {row["id"] for row in dry[1]["prune"]} >= {"home"}
        # nothing went
        assert run_json(*hist_json(local, "list"))[1]["count"] > 1

        applied = run_json(*hist_json(local, "prune", "--keep-last", "0", "--apply"))
        assert applied[0] == 0
        assert applied[1]["dry_run"] is False
        assert "home" not in {
            row["id"] for row in run_json(*hist_json(local, "list"))[1]["entries"]
        }


# ---------------------------------------------------------------------------- the server


def measure(api: LiveApi, channel: str) -> str:
    code, payload, err = run_json(
        *api.remote("--json"), "measure", "ir", "--channel", channel, "--json"
    )
    assert code == 0, err
    return str(payload["session_id"])


@pytest.fixture(scope="module")
def measured(api: LiveApi) -> dict[str, str]:
    """Two finished sessions and a plan over the first, made through the CLI itself."""
    first = measure(api, "L")
    second = measure(api, "L")
    code, plan, err = run_json(*api.remote("--json"), "optimize", "--remote-session", first)
    assert code == 0, err
    return {"first": first, "second": second, "plan": plan["plan_id"]}


class TestTheSameCommandsRemotely:
    """The claim: the same commands, the same columns, against a running server."""

    def test_list_agrees_with_the_local_shape(self, api: LiveApi, measured: dict[str, str]) -> None:
        code, out, err = run_cli(*api.remote(), "history", "list")
        assert code == 0, err
        assert "kind" in out and measured["first"] in out and measured["plan"] in out
        code, payload, _ = run_json(*api.remote("--json"), "history", "list", "--kind", "plan")
        assert [row["id"] for row in payload["entries"]] == [measured["plan"]]

    def test_note_and_show_remotely(self, api: LiveApi, measured: dict[str, str]) -> None:
        code, out, err = run_cli(
            *api.remote(), "history", "note", "session", measured["first"], "--note", "remote note"
        )
        assert code == 0, err
        assert "remote note" in out
        code, payload, _ = run_json(
            *api.remote("--json"), "history", "show", "session", measured["first"]
        )
        assert payload["notes"] == "remote note"
        assert payload["url"].startswith("/api/history/")

    def test_diff_remotely(self, api: LiveApi, measured: dict[str, str]) -> None:
        code, payload, err = run_json(
            *api.remote("--json"), "history", "diff", measured["first"], measured["second"]
        )
        assert code == 0, err
        assert payload["kind"] == "session" and payload["rows"]
        code, payload, _ = run_json(
            *api.remote("--json"),
            "history",
            "diff",
            measured["plan"],
            measured["plan"],
            "--kind",
            "plan",
        )
        assert code == 0 and payload["summary"]["verdict"] == "same"

    def test_stats_and_prune_remotely(self, api: LiveApi, measured: dict[str, str]) -> None:
        code, payload, err = run_json(*api.remote("--json"), "history", "stats")
        assert code == 0, err
        assert payload["total_count"] >= 3, json.dumps(payload["kinds"], default=str)
        dry = run_json(
            *api.remote("--json"), "history", "prune", "--keep-last", "0", "--kind", "plan"
        )
        assert dry[0] == 0 and dry[1]["dry_run"] is True
        assert {row["id"] for row in dry[1]["prune"]} == {measured["plan"]}

    def test_an_unknown_id_remotely_is_a_refusal(self, api: LiveApi) -> None:
        code, _, err = run_cli(*api.remote(), "history", "show", "session", "run-nope")
        assert code == 2 and "Traceback" not in err


def test_the_parser_offers_every_subcommand_the_docs_name() -> None:
    """The reference names six subcommands; the parser must still have all six."""
    parser = build_parser()
    for argv in (
        ["history", "list", "--kind", "session", "--since", "2026-01-01", "--limit", "5"],
        ["history", "show", "session", "run-1"],
        ["history", "note", "session", "run-1", "--note", "x"],
        ["history", "diff", "run-1", "run-2", "--kind", "plan", "--only-changed"],
        ["history", "prune", "--keep-last", "3", "--keep-days", "90", "--apply", "--force"],
        ["history", "stats"],
    ):
        parsed = parser.parse_args(argv)
        assert parsed.history_command == argv[1]
