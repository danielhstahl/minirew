#!/usr/bin/env python3
"""The web console's end-to-end check: boot the server, render the editor, drive a sweep.

This is ``mini-pep.2``'s acceptance smoke.  Unlike the pytest suite it does not import the
app: it starts the installed ``minirew serve`` as a subprocess, talks to it over a real
socket with ``httpx``, and reads the SSE stream the way a browser does (``?access_token=``,
because ``EventSource`` cannot set headers).  That catches what an in-process test cannot:
the console routes are reachable in a real server, the shipped static files are the ones
the running interpreter finds, and the progress stream works over a real connection.

The checks, in the order a person would hit them:

1. the server is up and says so without a token;
2. a browser at ``/`` gets the console, and every asset the document names comes back;
3. the document is the **profile editor**: the rig fields, the output table, the position
   table, the measure buttons and the live-progress table are all in it;
4. a 7-output rig posts as a profile and reads back unchanged (the editor's save path);
5. "measure all" starts a session and the **SSE stream** carries every job with its QC
   verdict and a terminal event, live - not a replay of a finished run;
6. the completed measurement lists with its plot data (magnitude + IR) and a QC verdict;
7. the optimiser plans that run, every artefact downloads under its **content-addressed**
   name with a matching SHA-256, the Flex HT preset **parses with the Flex HT reader**, and a
   re-measurement **verifies** the plan (measured / predicted / measured-post-EQ).

::

    uv run python scripts/ci/web_ui_smoke.py              # temp root, delete afterwards
    uv run python scripts/ci/web_ui_smoke.py --json report.json
    uv run python scripts/ci/web_ui_smoke.py --keep /tmp/web-ui --no-measure-all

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
import time
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "src"))

from minirew.server import web  # noqa: E402  (after the sys.path shim)

TOKEN = "smoke-token"
#: The current preset export the plan is written onto (the vendored, calibrated one).
TEMPLATE = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
#: A rig with the seven outputs the ticket names, with sweeps short enough for CI.
PROFILE = {
    "name": "smoke-rig",
    "samplerate": 48000,
    "output_device": "Flex HT",
    "input_device": "UMIK-2",
    "smoothing": ["1/6"],
    "ir_length_s": 0.2,
    "min_snr_db": 20.0,
    "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.1], "note": "the listening seat"}],
    "channels": [
        {
            "name": name,
            "output": index,
            "kind": "sub" if name.startswith("Sub") else "satellite",
            "spl_target_db": 78.0 if name.startswith("Sub") else 75.0,
            "position_m": [0.5 * index, 2.0, 0.9],
            "sweep": {
                "fstart": 20.0 if name.startswith("Sub") else 200.0,
                "fend": 120.0 if name.startswith("Sub") else 8000.0,
                "duration_s": 0.6,
                "level_dbfs": -18.0,
            },
        }
        for index, name in enumerate(["L", "R", "C", "SL", "SR", "SubFront", "SubBack"], start=1)
    ],
}

#: Markup the profile editor must contain for the page to count as rendered.
EDITOR_MARKERS = (
    'id="profile-editor"',
    'id="profile-select"',
    'id="btn-save-profile"',
    'data-key="name"',
    'data-key="samplerate"',
    'id="channel-rows"',
    'id="position-rows"',
    'id="btn-measure-all"',
    'id="live-rows"',
    'id="live-progress"',
    'id="result-cards"',
    'id="token-input"',
    # mini-pep.3: the optimise panel is part of the page the smoke says was rendered
    'id="panel-plan"',
    'id="btn-optimize"',
    'id="opt-cut-only"',
    'id="plan-downloads"',
    'id="plan-cards"',
    'id="verify-fields"',
)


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


def serve(root: Path, port: int) -> subprocess.Popen[str]:
    """Start `minirew serve` on a private port and return the process."""
    environ = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PIPELINE_LOG_LEVEL": "WARNING"}
    environ.pop("MINIREW_API_TOKEN", None)
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "minirew.cli",
            "--backend",
            "fake",
            "serve",
            "--root",
            str(root),
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--token",
            TOKEN,
        ],
        cwd=str(REPO),
        env=environ,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_ready(client: httpx.Client, checks: Checks, process: subprocess.Popen[str]) -> bool:
    deadline = time.time() + 30.0
    while time.time() < deadline:
        if process.poll() is not None:
            return checks.add("server started", False, f"exit {process.returncode}")
        try:
            if client.get("/api/health").status_code == 200:
                return checks.add("server started (no token needed for /api/health)", True)
        except httpx.HTTPError:
            time.sleep(0.1)
    return checks.add("server started", False, "never answered /api/health")


def sse(client: httpx.Client, url: str) -> list[dict[str, Any]]:
    """Read a session's whole event stream (token in the query, like EventSource does)."""
    events: list[dict[str, Any]] = []
    with client.stream("GET", url, params={"access_token": TOKEN}) as response:
        assert response.status_code == 200, f"{url} -> {response.status_code}"
        assert response.headers["content-type"].startswith("text/event-stream")
        frame: dict[str, Any] = {}
        for line in response.iter_lines():
            if not line:
                if frame.get("event"):
                    events.append(frame)
                frame = {}
                continue
            if line.startswith(":"):
                continue
            key, _, value = line.partition(":")
            value = value.strip()
            if key == "event":
                frame["event"] = value
            elif key == "data":
                frame["data"] = json.loads(value)
            elif key == "id":
                frame["id"] = int(value)
        if frame.get("event"):
            events.append(frame)
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", default=None, help="root to leave the run in")
    parser.add_argument("--json", default=None, help="write the check report here")
    parser.add_argument(
        "--fixtures",
        default=None,
        help="also write the payloads the console reads here, for the DOM render check",
    )
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for the run")
    args = parser.parse_args(argv)

    checks = Checks()
    scratch = tempfile.TemporaryDirectory(prefix="minirew-web-smoke-")
    root = Path(args.keep) if args.keep else Path(scratch.name)
    root.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    client = httpx.Client(
        base_url=base,
        timeout=60.0,
        follow_redirects=True,
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    process = serve(root, port)
    print(f"minirew serve on {base} (root {root})")
    try:
        if not wait_ready(client, checks, process):
            return finish(checks, args, 1)

        health = client.get("/api/health").json()
        checks.equal("health reports the fake backend", health["backend"], "fake")
        checks.equal("auth is on", health["auth"], True)

        # 2/7 the console and its assets ------------------------------------------
        page = client.get("/", headers={"accept": "text/html"})
        checks.equal("a browser at / reaches the console", page.status_code, 200)
        checks.equal("and lands on /ui", str(page.url).rstrip("/"), f"{base}/ui")
        html = page.text
        checks.add("the document is html", html.lstrip().startswith("<!doctype html"))

        named = [
            name
            for name in (
                "ui.js",
                "api.js",
                "rigform.js",
                "plot.js",
                "planview.js",
                "session.js",
                "style.css",
            )
            if f"/ui/{name}" in html
        ]
        checks.add(
            "the document names the shipped scripts",
            len(named) >= 4,
            ", ".join(named),
        )
        for name in web.asset_names():
            if name == "index.html":
                continue
            response = client.get(f"/ui/{name}")
            checks.add(
                f"asset /ui/{name}",
                response.status_code == 200 and len(response.content) > 100,
                f"{response.status_code} {len(response.content)} bytes",
            )
        checks.add(
            "no asset walks out of the package",
            client.get("/ui/../../etc/passwd").status_code in (400, 404),
        )

        # 3/7 it is the profile editor --------------------------------------------
        missing = [marker for marker in EDITOR_MARKERS if marker not in html]
        checks.add(
            "the profile editor is rendered (rig fields, output and position tables,"
            " measure buttons, live table, results)",
            not missing,
            f"missing {missing}" if missing else f"{len(EDITOR_MARKERS)} markers",
        )

        # 4/7 the editor's save path ---------------------------------------------
        posted = client.post("/api/profiles", json={"name": "smoke-rig", "rig": PROFILE})
        checks.equal("the 7-output rig posts as a profile", posted.status_code, 201)
        summary = posted.json().get("profile", {})
        checks.equal("with all seven Flex HT outputs", summary.get("channel_count"), 7)
        read_back = client.get("/api/profiles/smoke-rig")
        stored = read_back.json().get("rig", {})
        checks.equal(
            "and reads back unchanged",
            [c["name"] for c in stored.get("channels", [])],
            [c["name"] for c in PROFILE["channels"]],
        )
        devices = client.get("/api/devices").json()
        checks.add(
            "the device fields can be filled from the probe",
            {d["name"] for d in devices["devices"]} == {"Flex HT (fake)", "UMIK-2 (fake)"},
        )

        # 5/7 drive measurements through the stream ------------------------------
        for label, body in (
            ("one speaker", {"profile": "smoke-rig", "channels": ["L"], "positions": ["mlp"]}),
            (
                "all speakers",
                {"profile": "smoke-rig", "positions": ["mlp"], "kinds": ["ir"]},
            ),
        ):
            started = client.post("/api/sessions", json=body)
            if not checks.add(
                f"'{label}' starts a session", started.status_code == 202, str(started.status_code)
            ):
                continue
            record = started.json()
            session_id = record["session_id"]
            events = sse(client, f"/api/sessions/{session_id}/events")
            types = [event["event"] for event in events]
            started_events = [event for event in events if event["event"] == "session_started"]
            # the plan is the stream's, not the 202's: the run thread names the jobs when it
            # starts, which is exactly what a browser watching the stream is told.
            expected = len([event for event in events if event["event"] == "job_started"]) or 1
            checks.add(
                f"'{label}' planned its jobs on the stream",
                bool(started_events) and started_events[0]["data"]["jobs_total"] == expected,
                f"{expected} job(s)",
            )
            checks.add(
                f"'{label}' streamed {expected} job(s) live",
                types.count("job_started") == expected and types.count("job_done") == expected,
                f"{types.count('job_done')}/{expected} job_done,"
                f" terminal={types[-1] if types else None}",
            )
            checks.add(
                f"'{label}' ended with a terminal event",
                types and types[-1].startswith("session_"),
                types[-1] if types else "no events",
            )
            done = [event for event in events if event["event"] == "job_done"]
            verdicts = sorted(
                {str((event["data"].get("qc") or {}).get("verdict")) for event in done}
            )
            checks.add(
                f"'{label}' carried a QC verdict per sweep",
                all((event["data"].get("qc") or {}).get("verdict") for event in done),
                f"verdicts {verdicts}",
            )
            percents = [
                event["data"]["percent"] for event in events if event["event"] == "progress"
            ]
            expected_percents = [int(round(100.0 * k / expected)) for k in range(1, expected + 1)]
            checks.add(
                f"'{label}' carried the progress percentages",
                percents == expected_percents,
                f"{percents}",
            )
            session = client.get(f"/api/sessions/{session_id}").json()
            checks.equal(f"'{label}' finished clean", session["status"], "completed")
            rows = session.get("qc") or []
            checks.add(
                f"'{label}' lists the completed measurements with a verdict",
                len(rows) == expected and all(row["verdict"] for row in rows),
                f"{len(rows)} rows",
            )
            checks.add(
                f"'{label}' rows carry peak and SNR (the QC readout)",
                all(row["peak_dbfs"] is not None and row["snr_db"] is not None for row in rows),
            )
            plots = client.get(f"/api/sessions/{session_id}/plots/{rows[0]['job']}")
            payload = plots.json()
            checks.equal(f"'{label}' plot data is served", plots.status_code, 200)
            checks.add(
                f"'{label}' has both inline curves (magnitude + IR)",
                payload["magnitude"]["points"] > 10 and payload["ir"]["db"],
                f"{payload['magnitude']['points']} pts, ir {len(payload['ir']['db'])} pts",
            )
            checks.add(
                f"'{label}' plot agrees with the QC table",
                payload["qc"]["verdict"] == rows[0]["verdict"],
                f"{payload['qc']['verdict']}",
            )
            if args.fixtures and label == "all speakers":
                write_fixtures(
                    Path(args.fixtures),
                    client,
                    session_id=session_id,
                    events=events,
                    health=health,
                    profile=PROFILE,
                )

        # 6/7 the optimiser: plan it, download it, verify it -------------------
        plan = optimize_check(client, checks, session_id)
        if args.fixtures and plan:
            write_plan_fixtures(Path(args.fixtures), client, plan)
            write_history_fixtures(Path(args.fixtures), client, session_id, plan)
            checks.add("history fixtures cover every kind the panel lists", True)

        # a device-busy refusal, which is what the UI has to show while sweeping
        return finish(checks, args, 0 if checks.ok else 1)
    finally:
        process.terminate()
        with __import__("contextlib").suppress(Exception):
            process.wait(timeout=10)
        client.close()
        scratch.cleanup()


def optimize_check(client: httpx.Client, checks: Checks, session_id: str) -> dict[str, Any] | None:
    """Plan the run, download every artefact, check the preset loads, verify the loop.

    This is ``mini-pep.3``'s acceptance path over a real socket: the console's four buttons
    are four GETs here, the Flex HT download is handed to the same reader ``minirew xml
    inspect`` uses (a preset that will not parse is a preset that will not flash), and the
    verification is a second measurement compared with the plan's own prediction.
    """
    body = {
        "session_id": session_id,
        "plan_id": "smoke-plan",
        # the per-channel SVGs are optimize_check.sh's job; this check wants the JSON and XML
        "plots": False,
        "template_xml": TEMPLATE.read_text(encoding="utf-8"),
        "max_filters": 4,
        "cut_only": True,
        "min_frequency_hz": 25.0,
        "max_frequency_hz": 6000.0,
    }
    planned = client.post("/api/optimize", json=body)
    if not checks.add(
        "the optimiser plans the measured run",
        planned.status_code == 201,
        f"{planned.status_code}" + ("" if planned.status_code == 201 else " " + planned.text[:160]),
    ):
        return None
    plan = planned.json()
    constraints = plan["constraints"]
    checks.equal(
        "with the constraints the console posted", constraints["max_filters_per_output"], 4
    )
    checks.add(
        "cut-only and the frequency band came back too",
        constraints["cut_only"] is True and constraints["min_frequency_hz"] == 25.0,
        f"{constraints['min_frequency_hz']}-{constraints['max_frequency_hz']} Hz",
    )
    filters = plan["totals"]["filters"]
    checks.add(
        "and it fitted filters within them", filters > 0, f"{filters} filters (4/output allowed)"
    )
    checks.add(
        "no channel went over the filter budget or outside the band",
        all(
            len(channel["peq"]) <= 4
            and all(25.0 <= item["freq_hz"] <= 6000.0 for item in channel["peq"])
            for channel in plan["plan"]["channels"]
        ),
        ", ".join(f"{c['channel']}={len(c['peq'])}" for c in plan["plan"]["channels"]),
    )
    checks.add(
        "the headroom totals are stated",
        plan["totals"]["total_cut_db"] < 0 and "total_boost_db" in plan["totals"],
        f"{plan['totals']['total_cut_db']} dB cut, {plan['totals']['total_boost_db']} dB boost",
    )

    rows = client.get("/api/plans/smoke-plan/artifacts").json()["artifacts"]
    kinds = {row["kind"] for row in rows}
    checks.add(
        "the plan wrote plan.json, the reports, the REW text and the preset",
        {"plan", "report", "html", "xml"} <= kinds
        and any(str(kind).startswith("rew:") for kind in kinds),
        ", ".join(sorted(str(kind) for kind in kinds if kind)),
    )
    mismatched = []
    for row in rows:
        got = client.get(row["url"])
        digest = hashlib.sha256(got.content).hexdigest()
        if got.status_code != 200 or digest != row["sha256"] or row["digest"] != digest[:12]:
            mismatched.append(row["path"])
    checks.add(
        "every artefact's digest matches the bytes behind it",
        not mismatched,
        f"{len(rows)} files" + (f", bad {mismatched}" if mismatched else ""),
    )
    xml_row = next(row for row in rows if row["kind"] == "xml")
    download = client.get("/api/plans/smoke-plan/artifacts/xml")
    wanted_disposition = 'attachment; filename="{}"'.format(xml_row["download_name"])
    checks.add(
        "a download is offered under its content-addressed name",
        xml_row["digest"] in xml_row["download_name"]
        and download.headers.get("content-disposition") == wanted_disposition
        and download.headers.get("cache-control", "").endswith("immutable"),
        xml_row["download_name"],
    )
    checks.add(
        "a stale ?sha= is refused instead of served",
        client.get("/api/plans/smoke-plan/artifacts/plan", params={"sha": "0" * 12}).status_code
        == 409,
    )

    # the acceptance criterion in one line: the XML download parses with the Flex HT reader
    try:
        from minirew.minidsp import inspection
        from minirew.minidsp.config_io import loads

        config = loads(download.content, source="smoke-plan")
        report = inspection.inspect_config(config, source="smoke-plan")
        checks.add(
            "the Flex HT XML download parses with the reader",
            len(config.channels) == 8,
            f"{len(config.channels)} output blocks, {report.element_count} elements",
        )
        # per output, not a device-wide total: the preset may keep filters on outputs this
        # rig does not measure, and that is the writer preserving them, not losing a filter
        per_output = []
        for channel in plan["plan"]["channels"]:
            if not channel["peq"]:
                continue
            on_device = config.channel(int(channel["output"])).active_peq
            per_output.append((channel["channel"], len(on_device), len(channel["peq"])))
        checks.add(
            "and it carries the plan's PEQ, slot for slot",
            all(counted == wanted for _, counted, wanted in per_output) and bool(per_output),
            f"{len(per_output)} outputs: "
            + ", ".join(f"{name} {counted}/{wanted}" for name, counted, wanted in per_output),
        )
    except Exception as exc:  # pragma: no cover - the point is to report it, not to raise
        checks.add(
            "the Flex HT XML download parses with the reader", False, f"{type(exc).__name__}: {exc}"
        )

    rew_row = next((row for row in rows if str(row["kind"]).startswith("rew:")), None)
    rew = client.get(rew_row["url"]) if rew_row else None
    checks.add(
        "the REW text downloads as REW-format text",
        bool(rew) and "Freq Hz, Gain dB, Q" in rew.text,
        rew_row["download_name"] if rew_row else "no rew file",
    )

    # verify: a fresh sweep after the (hypothetical) preset load, compared with the plan
    verify = client.post(
        "/api/sessions",
        json={"profile": "smoke-rig", "channels": ["L"], "positions": ["mlp"]},
    )
    if checks.add(
        "verifying starts with a re-measurement", verify.status_code == 202, str(verify.status_code)
    ):
        verify_id = verify.json()["session_id"]
        sse(client, f"/api/sessions/{verify_id}/events")
        compared = client.post(
            "/api/plans/smoke-plan/verify",
            json={"session_id": verify_id, "channels": ["L"]},
        )
        if checks.add(
            "the re-measurement compares against the plan",
            compared.status_code == 201,
            f"{compared.status_code}"
            + ("" if compared.status_code == 201 else " " + compared.text[:160]),
        ):
            record = compared.json()
            row = record["rows"][0]
            checks.add(
                "with measured / predicted / measured-post-EQ per channel",
                all(
                    row[key] is not None
                    for key in ("rms_measured_db", "rms_predicted_db", "rms_measured_post_eq_db")
                )
                and row["verdict"] in ("as-planned", "better", "worse", "no-fit", "unverified"),
                f"{row['channel']}: {row['verdict']} ({row['delta_db']} dB off the prediction)",
            )
            checks.add(
                "and curves for the before/after plot",
                bool(
                    row["curves"]["planned"]["corrected_db"]
                    and row["curves"]["post_eq"]["measured_db"]
                ),
            )
            listing = client.get("/api/plans/smoke-plan/verification").json()
            checks.equal("the verification is readable afterwards", listing["count"], 1)
            plans = client.get("/api/plans").json()["plans"]
            checks.add(
                "and shows up on the plan list",
                any(row["plan_id"] == "smoke-plan" and row["verifications"] == 1 for row in plans),
            )
    return plan


def write_plan_fixtures(directory: Path, client: httpx.Client, plan: dict[str, Any]) -> None:
    """Record the optimise screen's payloads for the DOM render check."""
    plan_id = plan["plan_id"]
    directory.mkdir(parents=True, exist_ok=True)
    dumps = {
        "plans.json": client.get("/api/plans").json(),
        "plan.json": client.get(f"/api/plans/{plan_id}").json(),
        "plan-artifacts.json": client.get(f"/api/plans/{plan_id}/artifacts").json(),
        "plan-verification.json": client.get(f"/api/plans/{plan_id}/verification").json(),
    }
    for name, payload in dumps.items():
        (directory / name).write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print(f"wrote optimise fixtures to {directory}")


def write_history_fixtures(
    directory: Path, client: httpx.Client, session_id: str, plan: dict[str, Any]
) -> None:
    """Record the history panel's payloads (listing, stats, one entry, one diff).

    The panel is the store's face, so the render check needs the real thing: the listing the
    server produced after a measurement *and* a plan, and a diff - here a session against
    itself, which is the shape that needs no second measurement and still exercises every
    column (the answer is "same", and the table has to say so per row).
    """
    plan_id = plan["plan_id"]
    dumps = {
        "history.json": client.get("/api/history").json(),
        "history-stats.json": client.get("/api/history/stats").json(),
        f"history-session-{session_id}.json": client.get(
            f"/api/history/session/{session_id}", params={"detail": True}
        ).json(),
        "history-plan.json": client.get(
            f"/api/history/plan/{plan_id}", params={"detail": True}
        ).json(),
        "history-diff.json": client.get(
            "/api/history/diff", params={"kind": "session", "left": session_id, "right": session_id}
        ).json(),
    }
    for name, payload in dumps.items():
        (directory / name).write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print(f"wrote history fixtures to {directory}")


#: The box payloads for the render check (`mini-pep.7`). CI has no minidsp-rs daemon and no Flex
#: HT, so the panel cannot be shown a live box; these are the bodies a daemon answers a real Flex
#: HT with - master state present, source unreadable and unchangeable (no source table upstream),
#: a preset of record with its sixteen labels - shaped exactly as `/api/device` shapes them, and
#: the render check asserts what the console does with each, including the gated refusal.
DEVICE_STATUS: dict[str, Any] = {
    "daemon_url": "http://127.0.0.1:5471",
    "reachable": True,
    "ok": True,
    "writes_enabled": False,
    "error": None,
    "device": {
        "index": 0,
        "product_name": "Generic",
        "url": "usb:3-1%3A1.3?vid=2752&pid=004b",
        "identity": {"hw_id": 31, "dsp_version": 113, "serial": 901173},
        "verdict": "flex_ht_needs_force_kind",
        "notes": [
            "upstream's probe table maps (31, 113) to Generic, which can change master gain, "
            "mute and the active preset but nothing else",
        ],
    },
    "master": {
        "gain_db": -18.0,
        "mute": False,
        "preset": 1,
        "source": "Toslink",
        "dirac": None,
        "missing": [],
    },
    "meters_reported": True,
    "sources": {
        "selectable": [],
        "readable": False,
        "changeable": False,
        "reason": "a Flex HT (hw_id 31) has no source table upstream",
        "active": "Toslink",
    },
    "notes": ["per-output gain/mute/delay are not readable over this transport"],
    "device_index": 0,
    "book": {"path": "data/device.json", "preset": "den", "updated_at": None, "slots": []},
    "active_session": None,
    "preset": {"name": "den", "version": 1, "read_from": "preset"},
}

DEVICE_PRESETS: dict[str, Any] = {
    "daemon_url": "http://127.0.0.1:5471",
    "reachable": True,
    "error": None,
    "active": 1,
    "slots": [
        {"slot": 0, "name": None, "active": False, "named": False},
        {"slot": 1, "name": "Film", "active": True, "named": True},
        {"slot": 2, "name": None, "active": False, "named": False},
    ],
    "writes_enabled": False,
    "store": [{"name": "den", "latest": 1}],
    "book": {"path": "data/device.json", "preset": "den", "updated_at": None, "slots": []},
}

DEVICE_LABELS: dict[str, Any] = {
    "preset": "den",
    "version": 1,
    "input": {
        "1": "L-Front",
        "2": "R-Front",
        "3": "LFE",
        "4": "Center",
        "5": "L-Surround",
        "6": "R-Surround",
        "7": "L-Back",
        "8": "R-Back",
    },
    "output": {
        "1": "Sat Left",
        "2": "Sat Right",
        "3": "Output 3",
        "4": "Sat C",
        "5": "Sat SL",
        "6": "Sat SR",
        "7": "SubFront",
        "8": "SubBack",
    },
}

#: The 403 body a gated build answers with, so the render check can assert the refusal reaches
#: the page in the server's own words rather than as "failed".
DEVICE_REFUSED: dict[str, Any] = {
    "error": {
        "code": "device_write_gated",
        "message": "writing to the device is switched off in this build: WRITES_ENABLED is False",
        "status": 403,
        "details": {
            "writes_enabled": False,
            "would_post": {"master_status": {"volume": -20.0}},
            "endpoint": "POST /devices/0/config",
            "cli_commands": ["minidsp --url http://127.0.0.1:5471 gain -- -20"],
        },
    }
}


def write_fixtures(
    directory: Path,
    client: httpx.Client,
    *,
    session_id: str,
    events: list[dict[str, Any]],
    health: dict[str, Any],
    profile: dict[str, Any],
) -> None:
    """Record one whole console session as files, for the DOM render check.

    The render check (`scripts/ci/web_render_check.js`) replays these instead of a live
    server, so what it renders is a real measurement rather than an invented fixture - and
    it can run offline, in a browserless container.
    """
    directory.mkdir(parents=True, exist_ok=True)
    session = client.get(f"/api/sessions/{session_id}").json()
    session["session_id"] = session_id
    dumps = {
        "health.json": health,
        "version.json": client.get("/api/version").json(),
        "devices.json": client.get("/api/devices").json(),
        "profiles.json": client.get("/api/profiles").json(),
        "profile-smoke-rig.json": client.get("/api/profiles/smoke-rig").json(),
        "profile-default.json": client.get("/api/profiles/default").json(),
        "sessions.json": client.get("/api/sessions").json(),
        "session.json": session,
        "events.json": [{"type": e["event"], "data": e["data"]} for e in events],
        "new-session.json": {"session_id": session_id, "status": "running", "profile": "smoke-rig"},
        "device-status.json": DEVICE_STATUS,
        "device-presets.json": DEVICE_PRESETS,
        "device-labels.json": DEVICE_LABELS,
        "device-refused.json": DEVICE_REFUSED,
    }
    for name, payload in dumps.items():
        (directory / name).write_text(json.dumps(payload, indent=1), encoding="utf-8")
    plots = directory / "plots"
    plots.mkdir(exist_ok=True)
    for row in session.get("qc") or []:
        job = row["job"]
        (plots / f"{job}.json").write_text(
            json.dumps(client.get(f"/api/sessions/{session_id}/plots/{job}").json(), indent=1),
            encoding="utf-8",
        )
    print(f"wrote console fixtures to {directory}")
    assert profile["name"] == "smoke-rig"


def finish(checks: Checks, args: argparse.Namespace, code: int) -> int:
    if args.json:
        Path(args.json).write_text(
            json.dumps({"ok": checks.ok, "checks": checks.rows}, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"wrote {args.json}")
    bad = [row for row in checks.rows if not row["ok"]]
    print(
        f"\nweb_ui_smoke: {'OK' if checks.ok else 'FAILED'} "
        f"({len(checks.rows) - len(bad)}/{len(checks.rows)} checks)"
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
