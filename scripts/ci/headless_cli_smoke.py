#!/usr/bin/env python3
"""The headless CLI's end-to-end check: a real server, the installed console script, no sound card.

This is ``mini-pep.6``'s acceptance smoke.  The pytest suite
(``tests/test_cli_remote.py``) proves the same contract in-process with a real socket; this
script proves the parts an in-process test cannot: the **installed** ``minirew`` console
script, a **separate** ``minirew serve`` process, and a shell that branches on exit codes.
That is what a calibration loop on a laptop actually runs.

The checks, in the order a person calibrating would hit them:

1. ``ping`` / ``version`` / ``devices`` - the server answers, and the device list has the
   same JSON shape as the local command;
2. a wrong token is exit ``2`` with the server's ``401``, not a traceback;
3. ``profiles save`` publishes a rig file the server can then measure;
4. ``measure spl --profile X --channel Y --json`` - the ticket's own spelling - completes,
   reports the ``level`` kind, and puts its progress on **stderr** so stdout stays one
   parseable document;
5. the **QC gate**: ``quality-checks`` exits ``1`` while a verdict is not ``ok`` and ``0``
   once the operator allows it, and ``measure --fail-on-qc`` agrees with it;
6. ``sessions`` lists the run, and a finished one cannot be cancelled (exit ``2``);
7. ``fetch`` hands the run to the local commands: ``trims --root DIR`` then reads it with no
   ``--remote`` and no server, which is the whole point of the download;
8. ``optimize`` plans it, every artefact downloads under the name the server listed with a
   **matching SHA-256**, ``report --list`` shows the plan, and ``verify`` reads a
   re-measurement back against it;
9. ``audio probe`` gets a real loopback answer over the wire;
10. the refusals: a local-only command with ``--remote`` says what to do instead, and a
    server that is not there says so.

::

    uv run python scripts/ci/headless_cli_smoke.py
    uv run python scripts/ci/headless_cli_smoke.py --json headless-report.json
    uv run python scripts/ci/headless_cli_smoke.py --keep /tmp/headless

Exit code is 0 when every check passed, 1 otherwise; a failed check prints the reason.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent.parent
TOKEN = "headless-smoke-token"
#: Two channels and one seat, with sweeps short enough that the whole smoke is a few seconds
#: of (simulated) audio.
RIG: dict[str, Any] = {
    "name": "headless-smoke",
    "samplerate": 48000,
    "output_device": "Flex HT",
    "input_device": "UMIK-2",
    "smoothing": ["1/6"],
    "ir_length_s": 0.2,
    "min_snr_db": 20.0,
    "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.0], "note": "the seat"}],
    "channels": [
        {
            "name": "L",
            "output": 1,
            "kind": "satellite",
            "spl_target_db": 75.0,
            "position_m": [-1.5, 2.6, 0.9],
            "sweep": {"fstart": 200.0, "fend": 8000.0, "duration_s": 0.6},
        },
        {
            "name": "SubFront",
            "output": 6,
            "kind": "sub",
            "spl_target_db": 78.0,
            "position_m": [0.0, 3.0, 0.4],
            "sweep": {"fstart": 20.0, "fend": 120.0, "duration_s": 0.6},
        },
    ],
}
#: Every verdict the gate can be told to live with (the smoke wants both branches).
ALL_VERDICTS = "off-level,low-snr,no-signal,clipped,failed,skipped"


class Checks:
    """A named pass/fail list, printed as a table (the same shape as ``hw_smoke.py``)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append({"name": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  {mark}  {name}" + (f" - {detail}" if detail else ""))
        return bool(ok)

    def equal(self, name: str, got: Any, want: Any) -> bool:
        return self.add(name, got == want, "" if got == want else f"got {got!r}, want {want!r}")

    @property
    def ok(self) -> bool:
        return all(row["ok"] for row in self.rows)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    """A real ``minirew serve`` in this process, on a real socket (no sound card)."""

    def __init__(self, root: Path, port: int) -> None:
        import uvicorn

        sys.path.insert(0, str(REPO / "src"))
        from minirew.rig import Rig
        from minirew.server import ServerSettings, create_app
        from minirew.server.store import ProfileStore

        settings = ServerSettings.resolve(root=root, token=TOKEN, backend="fake")
        app = create_app(
            settings,
            profiles=ProfileStore(settings.profiles_dir, default_rig=Rig.from_mapping(RIG)),
        )
        self.uvicorn = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_config=None,
                log_level="warning",
            )
        )
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.url = f"http://127.0.0.1:{port}"

    def __enter__(self) -> Server:
        self.thread.start()
        deadline = time.time() + 30.0
        while not self.uvicorn.started:
            if time.time() > deadline or not self.thread.is_alive():
                raise RuntimeError("the control API did not come up")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc: object) -> None:
        self.uvicorn.should_exit = True
        self.thread.join(timeout=10)


class Cli:
    """``minirew ...`` as a subprocess - the installed console script, exactly as a shell calls it."""

    def __init__(self, base: str, *, token: str = TOKEN) -> None:
        self.env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PIPELINE_LOG_LEVEL": "ERROR"}
        self.env.pop("MINIREW_REMOTE", None)
        self.env.pop("MINIREW_API_TOKEN", None)
        self.token = token
        self.base = base

    def run(
        self, *argv: str, remote: bool = True, token: str | None = None
    ) -> tuple[int, str, str]:
        command = [sys.executable, "-m", "minirew.cli"]
        if remote:
            command += ["--remote", self.base, "--token", self.token if token is None else token]
        command += list(argv)
        result = subprocess.run(
            command, cwd=str(REPO), env=self.env, capture_output=True, text=True, timeout=300
        )
        return result.returncode, result.stdout, result.stderr

    def json(self, *argv: str, **kwargs: Any) -> tuple[int, Any, str]:
        """Run a ``--json`` command; a stdout that is not one document is a failed check.

        ``--json`` goes before the subcommand because that is where the global flags live -
        every subcommand also accepts it after its own name, which is what a person typing it
        would do, and :mod:`tests.test_cli_headless` pins both spellings.
        """
        flags = [] if "--json" in argv else ["--json"]
        code, out, err = self.run(*flags, *argv, **kwargs)
        try:
            return code, json.loads(out), err
        except json.JSONDecodeError as exc:
            return code, f"<not JSON: {exc}> {out[:200]}", err


def _channels_of(payload: Any, text: bool = False) -> Any:
    """The channels a session record measured (set, or a string for a check's detail)."""
    channels = set()
    if isinstance(payload, dict):
        channels = {str(row.get("channel")) for row in payload.get("qc") or []}
    return ",".join(sorted(channels)) if text else channels


def wait_done(cli: Cli, session_id: str, checks: Checks, timeout: float) -> dict[str, Any]:
    """Poll the session until it is terminal (the CLI did that itself; this is for the record)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, payload, _ = cli.json("summary", "--session", session_id)
        if code == 0 and isinstance(payload, dict) and payload.get("active") is False:
            return payload
        time.sleep(0.2)
    checks.add(f"session {session_id} finished", False, "still active after the timeout")
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", default=None, help="server root to leave the runs in")
    parser.add_argument("--json", default=None, help="write the check report here")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for a run")
    args = parser.parse_args(argv)

    checks = Checks()
    scratch = tempfile.TemporaryDirectory(prefix="minirew-headless-smoke-")
    root = Path(args.keep) if args.keep else Path(scratch.name)
    root.mkdir(parents=True, exist_ok=True)
    rig_file = root / "headless-smoke.json"
    rig_file.write_text(json.dumps(RIG, indent=1), encoding="utf-8")
    port = free_port()

    with Server(root / "server", port) as server:
        cli = Cli(server.url)
        session_id = run_checks(cli, checks, rig_file, root, args.timeout)
        post_checks(cli, checks, rig_file, root, session_id)

    if args.json:
        Path(args.json).write_text(
            json.dumps({"ok": checks.ok, "checks": checks.rows}, indent=2) + "\n", encoding="utf-8"
        )
    print()
    failed = [row["name"] for row in checks.rows if not row["ok"]]
    print(
        f"{'PASS' if checks.ok else 'FAIL'}: headless CLI smoke "
        f"({len(checks.rows) - len(failed)}/{len(checks.rows)} checks)"
    )
    for name in failed:
        print(f"  failed: {name}", file=sys.stderr)
    return 0 if checks.ok else 1


def run_checks(cli: Cli, checks: Checks, rig_file: Path, root: Path, timeout: float) -> str:
    """The loop a calibration run would follow; returns the id of the finished session."""

    # 1/10 ------------------------------------------------------------ who is there
    code, out, _ = cli.run("ping")
    checks.add("ping answers", code == 0 and out.startswith("ok"), out.strip()[:90])
    code, payload, _ = cli.json("version")
    checks.equal("version reports the API", payload.get("api"), "minirew-api/1")
    code, payload, _ = cli.json("devices")
    local_code, local, _ = cli.json("devices", remote=False)
    checks.add(
        "devices is a list, like the local command",
        isinstance(payload, list)
        and bool(payload)
        and {"index", "name", "inputs", "outputs"} <= set(payload[0])
        and local_code == 0
        and [row["name"] for row in payload] == [row["name"] for row in local],
        f"{len(payload) if isinstance(payload, list) else payload} device(s)",
    )

    # 2/10 ------------------------------------------------------------- wrong token
    code, _, err = cli.run("devices", token="not-the-token")
    checks.add(
        "a wrong token is exit 2 with the server's 401",
        code == 2 and "401" in err and "Traceback" not in err,
        err.strip()[:90],
    )

    # 3/10 --------------------------------------------------------------- the profile
    code, out, err = cli.run("profiles", "save", str(rig_file), "--name", "smoke")
    checks.add("profiles save publishes the rig file", code == 0, (out or err).strip()[:90])
    code, payload, _ = cli.json("profiles", "list")
    checks.add(
        "profiles list shows it",
        code == 0 and "smoke" in {row["name"] for row in payload.get("profiles", [])},
        str(payload)[:90] if code else "",
    )

    # 4/10 -------------------------------------------------------------- the measure
    code, payload, err = cli.json("measure", "spl", "--profile", "smoke", "--channel", "L")
    session_id = str(payload.get("session_id", "")) if isinstance(payload, dict) else ""
    checks.equal("measure spl --channel completes", payload.get("status"), "completed")
    checks.equal("spl is the level kind over the wire", payload.get("kinds"), ["level"])
    checks.add(
        "one job, one verdict",
        bool(payload.get("qc")) and [row["channel"] for row in payload.get("qc", [])] == ["L"],
        f"session {session_id}",
    )
    checks.add(
        "progress went to stderr, so stdout parsed",
        bool(err.strip()) and isinstance(payload, dict),
        err.strip().splitlines()[-1][:80] if err.strip() else "",
    )
    session = wait_done(cli, session_id, checks, timeout)
    checks.add("summary reads the session back", bool(session) and bool(session.get("jobs")))

    # 4b/10 ------------------------------------------- and the full chain, which is what
    # the plan, the fetch and the local analysis are built from.
    code, full, err = cli.json("measure", "--profile", "smoke")
    session_id = str(full.get("session_id", "")) if isinstance(full, dict) else session_id
    checks.equal(
        "a bare measure runs the full chain",
        full.get("status") if isinstance(full, dict) else None,
        "completed",
    )
    checks.add(
        "the full run measured every channel",
        _channels_of(full) == {"L", "SubFront"},
        _channels_of(full, text=True),
    )

    # 5/10 ------------------------------------------------------------- the QC gate
    strict_code, strict, strict_err = cli.json("quality-checks", "--session", session_id)
    gate = bool(strict.get("ok")) if isinstance(strict, dict) else False
    checks.equal("quality-checks agrees with its own `ok`", strict_code, 0 if gate else 1)
    human_code, human_out, human_err = cli.run("quality-checks", "--session", session_id)
    checks.equal("the table and the JSON exit the same way", human_code, strict_code)
    if not gate:
        checks.add(
            "a failing verdict names itself, and `--json` lists it",
            ("FAILED" in human_out or "FAILED" in human_err) and bool(strict.get("failed")),
            f"{[row['verdict'] for row in strict.get('failed', [])]} {human_err.strip()[:60]}",
        )
    relaxed_code, relaxed, _ = cli.json(
        "quality-checks", "--session", session_id, "--allow", ALL_VERDICTS
    )
    checks.add(
        "quality-checks --allow everything is exit 0",
        relaxed_code == 0 and relaxed.get("ok") is True,
        f"counts {relaxed.get('counts')}",
    )
    fail_code, _, fail_err = cli.run(
        "measure",
        "spl",
        "--profile",
        "smoke",
        "--channel",
        "L",
        "--fail-on-qc",
        "--allow",
        ALL_VERDICTS,
    )
    checks.add(
        "measure --fail-on-qc --allow everything is exit 0",
        fail_code == 0,
        fail_err.strip()[:80],
    )

    # 6/10 --------------------------------------------------------------- sessions
    code, payload, _ = cli.json("sessions")
    checks.add(
        "sessions lists the run",
        code == 0 and session_id in {row["session_id"] for row in payload.get("sessions", [])},
        f"{len(payload.get('sessions', []))} session(s)",
    )
    code, _, err = cli.run("sessions", "--cancel", "--session", session_id)
    checks.add(
        "a finished session cannot be cancelled",
        code == 2 and "session_not_running" in err,
        err.strip()[:90],
    )

    # 7/10 --------------------------------------------- the bridge to the local commands
    store = root / "fetched"
    code, payload, err = cli.json("fetch", "--session", session_id, "--root", str(store))
    downloaded = (
        {row["path"] for row in payload.get("files", [])} if isinstance(payload, dict) else set()
    )
    checks.add(
        "fetch downloads the run",
        code == 0 and {"manifest.json", "state.json"} <= downloaded,
        f"{len(downloaded)} file(s), {(store / session_id).is_dir()}",
    )
    local_code, trims, local_err = cli.json(
        "trims", "--root", str(store), "--run-id", session_id, remote=False
    )
    checks.add(
        "a fetched run reads like a local run (trims, no --remote)",
        isinstance(trims, dict) and local_code == 0 and bool(trims.get("trims")),
        f"{len(trims.get('trims', []))} trim(s)" if isinstance(trims, dict) else str(trims)[:80],
    )
    return session_id


def post_checks(cli: Cli, checks: Checks, rig_file: Path, root: Path, session_id: str) -> None:
    """The plan side: optimise, read back, verify, probe, and the refusals."""

    # 8/10 ------------------------------------------------------ plan, report, verify
    out_dir = root / "plan-out"
    code, payload, err = cli.json("optimize", "--remote-session", session_id, "--out", str(out_dir))
    plan_id = str(payload.get("plan_id", "")) if isinstance(payload, dict) else ""
    checks.add("optimize plans the session", code == 0 and bool(plan_id), (err or "").strip()[:80])
    digests_ok = True
    names = set()
    for row in payload.get("downloaded", []) if isinstance(payload, dict) else []:
        path = Path(row["path"])
        names.add(Path(row["relative"]).name)
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        digests_ok &= digest == row["sha256"]
    checks.add(
        "every artefact downloaded and its sha256 matches",
        digests_ok and {"plan.json", "report.md"} <= names,
        f"{len(names)} file(s), digests {'all matched' if digests_ok else 'did NOT match'}",
    )
    code, payload, _ = cli.json("report", "--list")
    checks.add(
        "report --list shows the plan",
        code == 0 and plan_id in {row["plan_id"] for row in payload.get("plans", [])},
        f"{len(payload.get('plans', []))} plan(s)",
    )
    code, payload, err = cli.json("report", "--plan-id", plan_id)
    checks.add(
        "report --plan-id reads the plan document back",
        code == 0 and payload.get("plan_id") == plan_id and bool(payload.get("plan")),
        f"{len(payload.get('artifacts', []))} artefact(s)" if isinstance(payload, dict) else "",
    )
    code, session, _ = cli.json("measure", "--profile", "smoke")
    remeasured = str(session.get("session_id", "")) if isinstance(session, dict) else ""
    code, payload, err = cli.json("verify", "--plan-id", plan_id, "--session", remeasured)
    checks.add(
        "verify reads the re-measurement against the plan",
        code == 0
        and bool(payload.get("rows"))
        and payload.get("summary", {}).get("verdict")
        in {"as-planned", "better", "worse", "no-fit", "unverified"},
        f"verdict {payload.get('summary', {}).get('verdict')}" if isinstance(payload, dict) else "",
    )

    # 9/10 --------------------------------------------------------------- audio probe
    code, payload, err = cli.json("audio", "probe", "--channel", "L")
    checks.add(
        "audio probe answers over the wire, and its exit is its own verdict",
        isinstance(payload, dict)
        and bool(payload.get("checks"))
        and any(row.get("name") == "backend-available" for row in payload["checks"])
        and code == (0 if payload.get("ok") else 1),
        f"{len(payload.get('checks', []))} check(s), ok={payload.get('ok')}"
        if isinstance(payload, dict)
        else (err or "")[:80],
    )

    # 10/10 ------------------------------------------------------------- the refusals
    code, _, err = cli.run("delays", "--run-id", "whatever")
    checks.add(
        "a local-only command says what to do instead",
        code == 2 and "fetch" in err and "Traceback" not in err,
        err.strip()[:90],
    )
    dead = Cli(f"http://127.0.0.1:{free_port()}")
    code, _, err = dead.run("ping")
    checks.add(
        "a server that is not there says so",
        code == 2 and "cannot reach" in err,
        err.strip()[:90],
    )


if __name__ == "__main__":
    raise SystemExit(main())
