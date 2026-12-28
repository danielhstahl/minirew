"""The epic ``mini-pep`` deliverable, in one place: a whole calibration over one port.

The epic exists because REW cannot be remotely controlled. Its deliverable is one sentence -
*the user can sit with a laptop anywhere on the LAN, drive a whole calibration (arm mic,
measure 7 outputs, view plots, optimize, download the Flex HT XML) with no GUI installed
locally and no VNC* - and each child ticket proved its own half (``mini-pep.1`` the API,
``.2`` the console, ``.3`` the plans, ``.4`` the store, ``.5`` the service, ``.6`` the CLI,
``.7`` the box). Each of those tests is honest about what it covers and silent about the
seam, and the seam is where this epic would fail: a route that only works in a test client, a
console that needs a second server, a plan you can only download from the machine that wrote
it, an artefact you cannot prove you downloaded.

So this module performs the sentence once, end to end, against **a real ``minirew serve``
process on a real socket** (uvicorn in a thread, ``--backend fake``, one bearer token), and
reads every answer through :class:`minirew.remote.RemoteClient` - the standard-library
client the CLI itself uses, because "no GUI installed locally" is a claim about the client,
not only about the browser:

* :class:`TestOnePortOneToken` - one process, one port, one secret: health without a token,
  everything else refused with the error envelope, and the console served from the same
  origin as its API with nothing third-party in it.
* :class:`TestArmTheMicRemotely` - the capture device and the seven outputs are named over
  HTTP, and the profile that says so round-trips through the same port.
* :class:`TestMeasureSevenOutputs` - one session, seven jobs done, and a QC verdict for
  every one of them: a verdict from the published vocabulary, a note with every verdict that
  is not ``ok``, nothing clipped, and the run still there when asked again.
* :class:`TestWatchItHappen` - the SSE stream in the documented order with one terminal
  event, ids as a sequence, progress that never goes backwards, a verdict on the ``job_done``
  event rather than only on the resource, and a stream that resumes from ``Last-Event-ID``.
* :class:`TestViewThePlots` - every job's decimated magnitude and IR envelope with its
  verdict and the smoothing that was applied beside it, which is how the operator decides -
  remotely - that a sweep is garbage. No target curve, because the plan owns the target.
* :class:`TestOptimizeAndDownloadThePreset` - the plan covers all seven, every artefact
  downloads under its content-addressed name with a digest that matches, a stale ``?sha=``
  is refused, and the Flex HT XML that arrives **parses with this repo's own Flex HT reader
  and carries the plan's own PEQ, trims and delays** (the seam with epic ``mini-yyl``).
* :class:`TestTheVerificationClosesTheLoop` - re-measure, POST, and the plan is scored.
* :class:`TestTheSameStoryFromAShell` - the same live session and plan read back by
  ``minirew --remote``, with exit codes a shell can branch on (``mini-pep.6``).
* :class:`TestTheStoreRemembersIt` - both sessions and both plans listed, annotated, diffed
  and prune-able through ``/api/history`` (``mini-pep.4``).
* :class:`TestTheBoxIsReachable` - ``/api/device``'s nine calls over six paths all need the
  token, and a box that is not there is answered three different honest ways: the status read
  keeps answering with ``reachable: false``, the source read that cannot be answered without
  it is ``503 device_unreachable``, and a write is ``403 device_write_gated`` with the payload
  it would have sent (``mini-pep.7``; the gate and the fake daemon are
  ``tests/test_server_device.py``).
* :class:`TestTheDeployedServiceServesThisApp` - the unit that ships installs *this* API, and
  takes its token from an ``EnvironmentFile`` (``mini-pep.5``).
* :class:`TestTheDocumentsSayWhatTheCodeDoes`, :class:`TestTheAcceptanceMapIsHonest` and
  :class:`TestTheDocPointersResolve` - the anti-rot guards, and the reason this module exists
  at all: every ``METHOD /api/...`` the documents name is an operation the running server
  advertises, every field name the acceptance map puts in backticks is a field this run
  received, the QC verdicts and thresholds the API reference lists are the ones
  ``server/quality.py`` judges by (with the retired names refused individually), every
  citation and count in ``docs/remote-control.md`` resolves and is recomputed here, and every
  ``docs/*.md`` a source file cites exists - the standing rule
  ``tests/test_settings_budget.py`` and ``tests/test_minidsp_xml_acceptance.py`` apply to
  other prose.

Deliberately *not* here: the per-route contracts (``tests/test_server_*.py``), the console's
rendering (``scripts/ci/web_ui_smoke.py``, ``scripts/ci/web_render_check.js``,
``tests/test_web_js.py``), the CLI's own refusal paths (``tests/test_cli_remote.py``), the
codec's bit-exactness (``tests/test_minidsp_*.py``). This file is about the *flow*: that one
port is enough, that the artefacts are provable, and that the two clients agree.

The measurement is real audio through the fake room simulator (``mini-pep.1``'s
``backend_factory`` seam) with the reference rig's geometry and seven short sweeps, so the
whole module needs no sound card, no microphone, no miniDSP and no network.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import API_TOKEN
from minirew.cli import REMOTE_COMMANDS, build_parser
from minirew.cli import main as cli_main
from minirew.minidsp import config_io
from minirew.remote import RemoteClient, RemoteError
from minirew.rig import Rig
from minirew.server.app import create_app
from minirew.server.device import route_inventory
from minirew.server.progress import EVENT_TYPES
from minirew.server.quality import QC_VERDICTS, QcThresholds
from minirew.server.settings import ServerSettings
from minirew.server.store import ProfileStore

REPO = Path(__file__).resolve().parents[1]
MAP_DOC = REPO / "docs" / "remote-control.md"
TEMPLATE = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"

#: The epic's seven tickets - the map has to account for every one of them.
EPIC_TICKETS = tuple(f"mini-pep.{n}" for n in range(1, 8))
#: The reference rig's outputs, in Flex HT output order.
EPIC_CHANNELS = ("L", "R", "C", "SL", "SR", "SubFront", "SubBack")
PLAN_ID = "epic-plan"
PLAN_B_ID = "epic-plan-fewer-filters"
SESSION_ID = "epic-remote"
POST_SESSION_ID = "epic-remote-post-preset"
#: The docs this module grades: every one that names an ``/api/...`` route.
API_DOCS = (
    "docs/api.md",
    "docs/web-ui.md",
    "docs/cli.md",
    "docs/data-store.md",
    "docs/deployment.md",
    "docs/quickstart.md",
    "docs/parity.md",
    "docs/adr/0003-scope-and-settings-budget.md",
    "docs/adr/0004-minidsp-transport.md",
    "docs/remote-control.md",
    "README.md",
)

pytestmark = pytest.mark.slow


# ---------------------------------------------------------------------------------------
# the rig: the reference room, seven short sweeps, one seat
# ---------------------------------------------------------------------------------------


def epic_rig_document() -> dict[str, Any]:
    """``rigs/ht52.toml``'s seven outputs and geometry, with sweeps short enough for CI.

    The geometry comes from the reference rig on purpose: the claim being tested is that all
    seven Flex HT outputs really measured, and a rig whose delays were all equal would let a
    session that mixed two outputs up look fine. The sweeps are the API fixtures' 0.6 s ones -
    this module is about the remote surface, not about sweep length.
    """
    satellite = {"fstart": 150.0, "fend": 8000.0, "duration_s": 0.6, "level_dbfs": -18.0}
    # ``trailing_silence_s`` is pinned on purpose. A partial sweep table edits the sub kind's
    # reference sweep, and that reference rings out for 0.5 s; on a 0.6 s CI sweep the slow-C
    # window does not fit the tail, so an inherited 0.5 s moves the level reading by about a dB and
    # the verdicts below were set against a short tail. Name it, do not inherit it.
    sub = {
        "fstart": 20.0,
        "fend": 120.0,
        "duration_s": 0.6,
        "level_dbfs": -18.0,
        "trailing_silence_s": 0.3,
    }

    def output(
        name: str, number: int, kind: str, group: str, xyz: list[float], sweep: dict[str, float]
    ) -> dict[str, Any]:
        return {
            "name": name,
            "output": number,
            "kind": kind,
            "group": group,
            "spl_target_db": 78.0 if kind == "sub" else 75.0,
            "position_m": list(xyz),
            "sweep": dict(sweep),
        }

    return {
        "name": "epic-remote",
        "samplerate": 48000,
        "output_device": "Flex HT",
        "input_device": "UMIK-2",
        "input_channels": 1,
        "mic_capsule": "left",
        "mic_model": "umik2",
        "spl_weighting": "c",
        "spl_time_weight": "slow",
        "ir_length_s": 0.25,
        "smoothing": ["1/6"],
        "channels": [
            output("L", 1, "satellite", "mains", [-1.5, 2.6, 0.9], satellite),
            output("R", 2, "satellite", "mains", [1.5, 2.6, 0.9], satellite),
            output("C", 3, "satellite", "center", [0.0, 2.7, 0.9], satellite),
            output("SL", 4, "satellite", "surround", [-2.9, -1.2, 0.9], satellite),
            output("SR", 5, "satellite", "surround", [2.9, -1.2, 0.9], satellite),
            output("SubFront", 6, "sub", "subs", [-2.2, 3.0, 0.0], sub),
            output("SubBack", 7, "sub", "subs", [2.7, -2.4, 0.0], sub),
        ],
        "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.1]}],
    }


# ---------------------------------------------------------------------------------------
# one control API on a real socket, with nothing local to lean on
# ---------------------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class ControlApi:
    """``minirew serve``, in a thread, on a port, on the fake backend.

    A real socket rather than a ``TestClient`` because the epic's claim is about a machine
    that is not this one: the bearer header, the SSE frames, the ``Content-Disposition`` names
    and the digests all have to survive a socket, and an in-process shortcut would not prove
    it.  No ``backend_factory`` is passed either: ``--backend fake`` alone has to be enough,
    which is exactly what ``minirew serve --backend fake`` on a box with no sound card means.
    """

    def __init__(self, root: Path, *, token: str = API_TOKEN) -> None:
        import uvicorn

        self.root = root
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.settings = ServerSettings.resolve(
            root=root,
            data_dir=root / "store",
            token=token,
            backend="fake",
        ).ensure_dirs()
        self.app = create_app(
            self.settings,
            profiles=ProfileStore(
                self.settings.profiles_dir, default_rig=Rig.from_mapping(epic_rig_document())
            ),
        )
        self.uvicorn = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_config=None,
                log_level="warning",
            )
        )
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)

    def start(self) -> ControlApi:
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

    def client(self, *, token: str | None = "keep") -> RemoteClient:
        """A client for this server; pass ``token=None`` for the unauthenticated view."""
        return RemoteClient(self.url, token=self.token if token == "keep" else token)

    def anon(self) -> RemoteClient:
        return self.client(token=None)


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ControlApi]:
    server = ControlApi(tmp_path_factory.mktemp("remote-epic-root")).start()
    yield server
    server.stop()


# ---------------------------------------------------------------------------------------
# the story, performed once
# ---------------------------------------------------------------------------------------


def cli(*argv: str) -> tuple[int, str, str]:
    """``minirew ...`` in this process with both streams captured (the house pattern)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(list(argv))
    return int(code), out.getvalue(), err.getvalue()


def cli_json(*argv: str) -> tuple[int, Any, str]:
    """A ``--json`` command whose stdout has to be exactly one document."""
    code, out, err = cli(*argv)
    try:
        return code, json.loads(out), err
    except json.JSONDecodeError as exc:  # pragma: no cover - a failed assertion is the point
        raise AssertionError(f"stdout was not one JSON document ({exc}):\n{out[:400]}") from exc


def optimize_body(session_id: str, plan_id: str, **overrides: Any) -> dict[str, Any]:
    """What the console's Optimise tab posts: the session, the constraints, the box's own preset.

    ``template_xml`` travels inline rather than as a path because a laptop has no path on the
    server - the same reason the console pastes the export it was given. No per-channel SVGs:
    ``make optimize-check`` owns those, and this is about the wire.
    """
    body: dict[str, Any] = {
        "session_id": session_id,
        "plan_id": plan_id,
        "plots": False,
        "template_xml": TEMPLATE.read_text(encoding="utf-8"),
        "max_filters": 4,
        "cut_only": True,
        "min_frequency_hz": 25.0,
        "max_frequency_hz": 6000.0,
    }
    body.update(overrides)
    return body


@pytest.fixture(scope="module")
def flow(api: ControlApi, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The epic's sentence, performed once; every class below reads a clause off it.

    Nothing here reaches into ``api.app``: the fixture only holds what a laptop could hold - a
    URL, a token, the preset export it was handed, and a rig document of its own.
    """
    client = api.client()
    doc = epic_rig_document()
    story: dict[str, Any] = {"url": api.url, "rig_document": doc}

    # ... arm the mic: what is plugged in, and the profile that says so.
    story["devices"] = client.devices()
    story["profile"] = client.put_profile(doc)

    # ... measure all seven outputs, watching the stream a browser would watch.
    started = client.start_session({"profile": doc["name"], "run_id": SESSION_ID})
    story["started"] = started
    story["events"] = list(client.stream_events(started["session_id"]))
    story["session"] = client.wait_for_session(started["session_id"], follow=False)
    story["qc"] = client.quality_checks(started["session_id"])
    jobs = [str(row["id"]) for row in story["session"]["jobs"]]
    story["jobs"] = jobs
    story["plots"] = {job: client.plots(started["session_id"], job, points=200) for job in jobs}
    story["run_artifacts"] = client.session_artifacts(started["session_id"])["artifacts"]
    # the QC table as a file: what ``fetch`` brings, and what a shell loop reads
    story["verdicts"] = json.loads(client.session_file(started["session_id"], "verdicts.json").body)

    # ... optimise, then download the preset the way a browser downloads it.
    story["plan"] = client.optimize(optimize_body(started["session_id"], PLAN_ID))
    story["artifacts"] = client.plan_artifacts(PLAN_ID)["artifacts"]
    xml_row = next(row for row in story["artifacts"] if row["kind"] == "xml")
    story["xml_row"] = xml_row
    fetched = client.plan_file(PLAN_ID, str(xml_row["path"]), sha=str(xml_row["digest"]))
    story["preset_bytes"] = fetched.body
    story["preset_headers"] = {str(k).lower(): str(v) for k, v in fetched.headers.items()}

    # ... flash it (imagined), re-measure two outputs, and have the plan scored.
    again = client.start_session(
        {"profile": doc["name"], "run_id": POST_SESSION_ID, "channels": ["L", "SubFront"]}
    )
    story["post_session"] = client.wait_for_session(again["session_id"], follow=False)
    story["verification"] = client.verify(
        PLAN_ID, {"session_id": again["session_id"], "channels": ["L", "SubFront"]}
    )
    story["verifications"] = client.verification(PLAN_ID)

    # ... a second plan, so the store has two things to compare.
    story["plan_b"] = client.optimize(
        optimize_body(started["session_id"], PLAN_B_ID, max_filters=1)
    )

    # ... and the store, reconciled with the filesystem the CLI would have written.
    story["history"] = client.get("/api/history")
    story["history_stats"] = client.get("/api/history/stats")
    story["noted"] = client.put(f"/api/history/plan/{PLAN_ID}/notes", {"note": "the epic's plan"})
    story["annotated"] = client.get(f"/api/history/plan/{PLAN_ID}")
    story["diff"] = client.get(
        "/api/history/diff", kind="plan", left=PLAN_ID, right=PLAN_B_ID, table="true"
    )
    story["prune"] = client.post("/api/history/prune", {"dry_run": True})

    # ... the same run read back by the CLI, on the same server.
    story["cli_prefix"] = ["--remote", api.url, "--token", api.token or "", "--json"]
    story["fetched_run"] = tmp_path_factory.mktemp("remote-epic-fetch")
    return story


def qc_row(table: dict[str, Any], job: str) -> dict[str, Any]:
    """One job's row out of a QC table, so a test can say *which* row it means."""
    for row in table.get("checks", table.get("qc", [])):
        if str(row.get("job")) == job:
            return dict(row)
    raise AssertionError(f"no QC row for {job}")


def header(headers: dict[str, str], name: str) -> str:
    """Case-insensitive header lookup (socket headers are not case-stable)."""
    return str(headers.get(name.lower(), ""))


# ---------------------------------------------------------------------------------------
# "no GUI installed locally and no VNC": one port, one token
# ---------------------------------------------------------------------------------------


class TestOnePortOneToken:
    def test_health_answers_without_the_secret_and_says_what_it_is(self, api: ControlApi) -> None:
        """A healthcheck needs no token, and says which backend it is standing in for."""
        health = api.anon().health()
        assert health["status"] == "ok"
        assert health["backend"] == "fake"
        assert health["auth"] is True, "the token must be reported as required"

    def test_everything_else_refuses_the_envelope_way(self, api: ControlApi) -> None:
        """``401 unauthorized`` as a document, not a bare status - a client switches on ``code``."""
        for path in ("/api/version", "/api/profiles", "/api/sessions", "/api/plans"):
            with pytest.raises(RemoteError) as refused:
                api.anon().get(path)
            assert refused.value.status == 401, path
            assert refused.value.code == "unauthorized", path

    def test_the_vocabulary_is_published_so_no_client_has_to_guess(self, api: ControlApi) -> None:
        """``/api/version`` is the client contract: kinds, statuses, event names, verdicts."""
        version = api.client().version()
        assert version["api"] == "minirew-api/1"
        assert version["event_types"] == list(EVENT_TYPES)
        assert set(version["qc_verdicts"]) >= {"ok", "clipped", "no-signal"}
        assert set(version["plan_artefact_kinds"]) >= {"plan", "xml", "report", "html"}
        assert "sub" in version["channel_kinds"]

    def test_a_wrong_token_is_refused_the_same_way_as_no_token(self, api: ControlApi) -> None:
        with pytest.raises(RemoteError) as refused:
            RemoteClient(api.url, token="not-the-token").version()
        assert refused.value.status == 401

    def test_an_unknown_route_is_an_envelope_too(self, api: ControlApi) -> None:
        with pytest.raises(RemoteError) as refused:
            api.client().get("/api/nothing-here")
        assert refused.value.status == 404
        assert refused.value.code == "not_found"

    def test_the_console_comes_from_the_same_port_as_the_api_it_calls(
        self, api: ControlApi, flow: dict[str, Any]
    ) -> None:
        """ "No GUI installed locally" means the page and its data share an origin.

        The root is content-negotiated, which is what lets one port carry both halves of the
        epic: a browser is sent to the console, a JSON client gets the document that names
        every entry point - and a client with nothing but the URL still finds
        ``/openapi.json`` from it.
        """
        page = api.anon().request("GET", "/", headers={"Accept": "text/html"})
        assert page.status == 200, page.status
        assert "text/html" in str(page.headers.get("content-type", "")), page.headers
        assert "<html" in page.text().lower()
        assert page.url.startswith(flow["url"]), page.url
        document = api.anon().request("GET", "/", headers={"Accept": "application/json"}).json()
        assert document["ui"] == "/ui" and document["openapi"] == "/openapi.json"

    def test_the_console_names_no_third_party_origin(self, api: ControlApi) -> None:
        """No CDN, no bundler: a page that needs the public internet is not a LAN tool."""
        html = api.anon().request("GET", "/ui").text()
        external = re.findall(r'(?:src|href)\s*=\s*"(https?://[^"]+)"', html)
        assert external == [], f"the console reaches outside the box for: {external}"

    def test_every_asset_the_console_names_is_served_by_the_same_server(
        self, api: ControlApi
    ) -> None:
        """The shipped statics are the running server's statics (package data, not a build)."""
        html = api.anon().request("GET", "/ui").text()
        assets = sorted(set(re.findall(r'(?:src|href)\s*=\s*"(/ui/[^"]+)"', html)))
        assert assets, "the console links no assets of its own"
        for asset in assets:
            answer = api.anon().request("GET", asset)
            assert answer.status == 200, f"{asset} -> {answer.status}"
            assert answer.body, f"{asset} came back empty"

    def test_the_openapi_document_is_served_so_a_client_need_not_copy_this_repo(
        self, api: ControlApi
    ) -> None:
        document = api.client().get("/openapi.json")
        assert document["info"]["title"] == "minirew control API"
        assert {"/api/sessions", "/api/optimize", "/api/plans/{plan_id}"} <= set(document["paths"])


# ---------------------------------------------------------------------------------------
# "arm mic"
# ---------------------------------------------------------------------------------------


class TestArmTheMicRemotely:
    def test_the_capture_and_playback_devices_are_named_over_http(
        self, api: ControlApi, flow: dict[str, Any]
    ) -> None:
        """``GET /api/devices`` is the arming step: the UMIK-2 in, the Flex HT out."""
        devices = flow["devices"]
        assert devices["backend"] == "fake"
        names = " ".join(str(row.get("name", "")) for row in devices["devices"])
        assert "UMIK" in names.upper(), devices
        assert "FLEX" in names.upper(), devices

    def test_the_profile_that_arms_the_mic_round_trips_through_the_port(
        self, flow: dict[str, Any], api: ControlApi
    ) -> None:
        """The seven-output document a laptop posts is the document the server measures."""
        rig = flow["profile"]["rig"]
        assert rig["input_device"] == "UMIK-2"
        assert rig["output_device"] == "Flex HT"
        assert rig["mic_capsule"] == "left"
        assert [row["name"] for row in rig["channels"]] == list(EPIC_CHANNELS)
        # read back, not merely echoed: it is stored, validated and re-serialised
        again = api.client().profile(str(rig["name"]))
        assert [row["name"] for row in again["rig"]["channels"]] == list(EPIC_CHANNELS)

    def test_a_rig_the_server_cannot_measure_is_refused_before_anything_runs(
        self, api: ControlApi
    ) -> None:
        """The profile is validated server-side, so a laptop's typo is a 400, not a bad run."""
        with pytest.raises(RemoteError) as refused:
            api.client().start_session({"profile": "epic-remote", "channels": ["Nonexistent"]})
        assert refused.value.status == 400


# ---------------------------------------------------------------------------------------
# "measure 7 outputs", with live progress
# ---------------------------------------------------------------------------------------


class TestMeasureSevenOutputs:
    def test_the_session_was_accepted_immediately(self, flow: dict[str, Any]) -> None:
        """``202`` and a name: the sweep happens on a worker, the laptop only watches.

        ``jobs_total`` is ``0`` in the answer on purpose - the answer is written before the
        job list is built, which is why the progress stream and the resource, not the
        acceptance, are the place the seven jobs are counted.
        """
        started = flow["started"]
        assert started["session_id"] == SESSION_ID
        assert started["status"] in {"queued", "running"}
        assert started["channels"] == list(EPIC_CHANNELS)
        assert started["positions"] == ["mlp"]
        assert started["backend"] == "fake"

    def test_every_one_of_the_seven_outputs_measured(self, flow: dict[str, Any]) -> None:
        session = flow["session"]
        assert session["status"] == "completed", session["counts"]
        assert session["jobs_total"] == len(EPIC_CHANNELS)
        assert session["counts"]["done"] == len(EPIC_CHANNELS)
        by_channel = {str(row["channel"]): row for row in session["jobs"]}
        assert set(by_channel) == set(EPIC_CHANNELS)
        for name in EPIC_CHANNELS:
            assert by_channel[name]["status"] == "done", name
            assert by_channel[name]["artifacts"], f"{name} wrote nothing"
        # and every one of them has a level: the SPL lives on the meter rows, not the journal
        levels = {str(row["job"]): row for row in session["levels"]}
        assert set(levels) == {f"{c}@mlp" for c in EPIC_CHANNELS}
        for job, row in levels.items():
            assert row["spl_db"] is not None, job
            assert row["snr_db"] is not None, job

    def test_no_sweep_was_garbage(self, flow: dict[str, Any]) -> None:
        """QC is part of "measure": one verdict per job, and a note when it is not ok.

        Which verdicts come out is the fake room's business (its satellites land a little
        under the rig's 75 dB aim, which is the reference workflow's own level), so what is
        pinned here is the readout the operator acts on: a verdict for every job, a
        suggestion with every bad one, and the two facts that say a sweep is usable at all -
        nothing clipped, and the SNR is above the rig's floor.
        """
        qc = flow["qc"]
        assert qc["count"] == len(EPIC_CHANNELS)
        verdicts = {str(row["job"]): row for row in qc["checks"]}
        assert set(verdicts) == {f"{c}@mlp" for c in EPIC_CHANNELS}
        assert {str(row["verdict"]) for row in qc["checks"]} <= set(QC_VERDICTS)
        assert any(str(row["verdict"]) == "ok" for row in qc["checks"]), qc["counts"]
        for row in qc["checks"]:
            assert row["clipped"] is False, row["job"]
            assert float(row["snr_db"] or 0.0) >= 20.0, row["job"]
            if str(row["verdict"]) != "ok":
                assert str(row["note"]), f"{row['job']}: {row['verdict']} with no suggestion"
        assert qc["ok"] is (len(qc["failed"]) == 0)
        named = {str(row["job"]) for row in qc["failed"]}
        assert named == {
            str(row["job"]) for row in qc["checks"] if str(row["verdict"]) not in {"ok"}
        }

    def test_the_finished_run_is_still_there_when_asked_again(self, api: ControlApi) -> None:
        """A session on disk outlives the stream, so a crash costs progress, not data."""
        listed = api.client().sessions()
        assert SESSION_ID in {str(row["session_id"]) for row in listed["sessions"]}
        assert api.client().session(SESSION_ID)["status"] == "completed"

    def test_a_run_id_cannot_be_started_twice(self, api: ControlApi) -> None:
        """A finished run is a record, not a template; the resumable path says so explicitly."""
        with pytest.raises(RemoteError) as refused:
            api.client().start_session({"profile": "epic-remote", "run_id": SESSION_ID})
        assert refused.value.status in {400, 409}

    def test_the_run_downloads_as_a_directory_of_its_own(self, flow: dict[str, Any]) -> None:
        """The run artefacts are listed with their paths, which is what ``fetch`` walks."""
        paths = {str(row["path"]) for row in flow["run_artifacts"]}
        assert {"manifest.json", "state.json", "levels.csv", "verdicts.json"} <= paths, sorted(
            paths
        )
        assert any(path.endswith("ir.npz") for path in paths), "no impulse responses to fetch"


# --------------------------------------------------------------------------------------
# "watch it happen": the stream is the diff, the resource is the snapshot
# --------------------------------------------------------------------------------------


class TestWatchItHappen:
    """`GET /api/sessions/{id}/events`, as a reconnecting `EventSource` sees it.

    The two halves are a pair and the documents say so: the resource answers "what does
    the server know now", the stream answers "what changed since I last looked" - which
    is why the event ids have to be a sequence a client can resume from.
    """

    def test_the_stream_is_the_documented_order_with_one_terminal_event(
        self, flow: dict[str, Any]
    ) -> None:
        events = [row for row in flow["events"] if row.get("event")]
        kinds = [str(row["event"]) for row in events]
        assert set(kinds) <= set(EVENT_TYPES), sorted(set(kinds) - set(EVENT_TYPES))
        assert kinds[0] in {"session_queued", "session_started"}
        assert kinds.count("session_started") == 1
        assert kinds[-1] == "session_completed", kinds[-1]
        assert kinds.count("job_started") == len(EPIC_CHANNELS)
        assert kinds.count("job_done") == len(EPIC_CHANNELS)
        for channel in EPIC_CHANNELS:
            job = f"{channel}@mlp"
            assert any(
                row["event"] == "job_done" and row["data"].get("job") == job for row in events
            ), f"no job_done for {job}"

    def test_the_stream_opens_with_the_retry_hint_a_reconnecting_client_needs(
        self, flow: dict[str, Any]
    ) -> None:
        """The first frame is ``retry: 1000`` - the reconnect interval, not an event."""
        first = flow["events"][0]
        assert "event" not in first and first.get("retry")

    def test_the_ids_are_a_sequence_and_the_progress_never_went_backwards(
        self, flow: dict[str, Any]
    ) -> None:
        events = [row for row in flow["events"] if row.get("event")]
        ids = [int(row["id"]) for row in events if row.get("id") is not None]
        assert ids == sorted(ids) and len(set(ids)) == len(ids)
        assert ids == list(range(ids[0], ids[0] + len(ids))), "event ids are not a sequence"
        percents = [int(row["data"]["percent"]) for row in events if row["event"] == "progress"]
        assert percents == sorted(percents), percents
        assert percents[-1] == 100

    def test_a_verdict_arrived_on_the_job_event_not_only_on_the_resource(
        self, flow: dict[str, Any]
    ) -> None:
        """The live table updates on ``job_done``; that is what makes it live rather than a log."""
        done = [row for row in flow["events"] if row.get("event") == "job_done"]
        assert len(done) == len(EPIC_CHANNELS)
        by_job = {str(row["data"]["job"]): row for row in done}
        assert set(by_job) == {f"{c}@mlp" for c in EPIC_CHANNELS}
        for job, row in by_job.items():
            assert row["data"]["qc"]["verdict"], job
            # the event's row and the finished session's row are the same decision
            assert row["data"]["qc"]["verdict"] == qc_row(flow["qc"], job)["verdict"], job

    def test_a_client_that_fell_behind_resumes_rather_than_restarts(self, api: ControlApi) -> None:
        """``Last-Event-ID`` is what a reconnecting ``EventSource`` sends by itself."""
        tail = [
            row
            for row in api.client().stream_events(SESSION_ID, last_event_id=1)
            if row.get("event")
        ]
        assert tail, "a finished session replayed nothing at all"
        assert all(int(row["id"]) > 1 for row in tail if row.get("id") is not None)
        assert {str(row["event"]) for row in tail} <= set(EVENT_TYPES)


# ---------------------------------------------------------------------------------------
# "view plots"
# ---------------------------------------------------------------------------------------


class TestViewThePlots:
    def test_every_output_has_plot_data_without_being_asked_to_fetch_a_full_curve(
        self, flow: dict[str, Any]
    ) -> None:
        for channel in EPIC_CHANNELS:
            magnitude = flow["plots"][f"{channel}@mlp"]["magnitude"]
            assert magnitude["freqs"] and magnitude["db"]
            assert magnitude["points"] == len(magnitude["freqs"]) == len(magnitude["db"])
            assert magnitude["points"] <= 201, channel
            assert magnitude["freqs"] == sorted(magnitude["freqs"]), f"{channel}: not monotonic"
            assert magnitude["band_hz"][0] < magnitude["band_hz"][1], channel

    def test_the_impulse_response_is_there_too_and_says_when_the_energy_arrived(
        self, flow: dict[str, Any]
    ) -> None:
        for channel in EPIC_CHANNELS:
            impulse = flow["plots"][f"{channel}@mlp"]["ir"]
            assert impulse["t_ms"] and impulse["db"]
            assert len(impulse["t_ms"]) == len(impulse["db"])
            assert impulse["peak_dbfs"] is not None, channel
            assert impulse["arrival_ms"] is not None, channel
            assert impulse["samples"] > 0 and impulse["length_ms"] > 0, channel

    def test_the_verdict_and_the_smoothing_come_with_the_curves(self, flow: dict[str, Any]) -> None:
        """One payload answers "is this sweep usable", which is the whole point of the tab.

        The target curve is deliberately not here: what a room was aimed at belongs to a
        plan, and drawing it under a bare measurement is how a target gets mistaken for a
        result. The smoothing that was applied is named as the octave fraction the run
        stored, so the curve on screen can be traced back to a setting.
        """
        for channel in EPIC_CHANNELS:
            payload = flow["plots"][f"{channel}@mlp"]
            assert payload["qc"]["verdict"], channel
            assert payload["smoothing"] in payload["smoothis"], channel
            assert "target" not in payload, "the session plot must not invent a target"
            assert payload["plots_url"] == f"/api/sessions/{SESSION_ID}/plots/{channel}@mlp"

    def test_the_run_carries_the_machine_readable_verdict_table(self, api: ControlApi) -> None:
        """The file face of the QC table travels with the run, not only with the HTTP answer."""
        document = json.loads(api.client().session_file(SESSION_ID, "verdicts.json").body)
        assert document["run_id"] == SESSION_ID
        assert document["count"] == len(EPIC_CHANNELS)
        assert {str(row["job"]) for row in document["checks"]} == {
            f"{c}@mlp" for c in EPIC_CHANNELS
        }
        assert document["thresholds"], "the table must say what its verdicts were judged on"
        # the file's own verdict agrees with its rows, which is what a shell loop reads it for
        assert document["ok"] is all(str(row["verdict"]) == "ok" for row in document["checks"]), [
            row["verdict"] for row in document["checks"]
        ]


# ---------------------------------------------------------------------------------------
# "optimize" and "download the Flex HT XML"
# ---------------------------------------------------------------------------------------


class TestOptimizeAndDownloadThePreset:
    def test_the_plan_covers_all_seven_outputs(self, flow: dict[str, Any]) -> None:
        plan = flow["plan"]
        assert plan["plan_id"] == PLAN_ID
        assert plan["channels"] == list(EPIC_CHANNELS)
        assert len(plan["plan"]["channels"]) == len(EPIC_CHANNELS)

    def test_the_constraints_that_ran_came_back_in_the_answer(self, flow: dict[str, Any]) -> None:
        """A re-plan must be reproducible from the plan, so the plan says what it obeyed."""
        constraints = flow["plan"]["constraints"]
        assert constraints["max_filters_per_output"] == 4
        assert constraints["cut_only"] is True
        for channel in flow["plan"]["plan"]["channels"]:
            assert len(channel["peq"]) <= 4, channel["channel"]
            assert all(item["gain_db"] <= 0.0 for item in channel["peq"]), channel["channel"]
            assert all(25.0 <= item["freq_hz"] <= 6000.0 for item in channel["peq"]), channel[
                "channel"
            ]

    def test_every_artefact_is_content_addressed_and_none_of_them_is_missing(
        self, flow: dict[str, Any]
    ) -> None:
        rows = flow["artifacts"]
        kinds = {str(row["kind"]) for row in rows}
        assert {"plan", "report", "html", "xml"} <= kinds
        for channel in EPIC_CHANNELS:
            assert f"rew:{channel}" in kinds, f"no REW text for {channel}"
        for row in rows:
            assert re.fullmatch(r"[0-9a-f]{64}", str(row["sha256"])), row["path"]
            assert str(row["download_name"]).startswith(Path(str(row["path"])).stem), row
            assert str(row["digest"]) in str(row["download_name"])

    def test_the_preset_download_is_the_bytes_the_digest_promised(
        self, flow: dict[str, Any], tmp_path: Path
    ) -> None:
        """The artefact a laptop keeps has to be provably the one the plan wrote."""
        row = flow["xml_row"]
        body = flow["preset_bytes"]
        assert hashlib.sha256(body).hexdigest() == row["sha256"]
        assert header(flow["preset_headers"], "content-disposition") == (
            f'attachment; filename="{row["download_name"]}"'
        )
        # and the digest in the name is the digest of the bytes, so a bookmark outlives a re-plan
        saved = tmp_path / str(row["download_name"])
        saved.write_bytes(body)
        assert hashlib.sha256(saved.read_bytes()).hexdigest() == row["sha256"]

    def test_the_preset_that_arrives_is_a_flex_ht_preset_this_repo_can_read(
        self, flow: dict[str, Any]
    ) -> None:
        """The seam with epic ``mini-yyl``: a preset that will not parse will not flash."""
        config = config_io.loads(flow["preset_bytes"], source="downloaded plan preset")
        assert config.sample_rate_hz == 48000
        assert len(config.channels) >= len(EPIC_CHANNELS)
        # a re-read of the same bytes loses nothing
        again = config_io.loads(flow["preset_bytes"], source="second read")
        assert again.serialize() == config.serialize()

    def test_the_downloaded_preset_carries_the_plans_own_numbers(
        self, flow: dict[str, Any]
    ) -> None:
        """Not "a preset arrived" but "the plan arrived": trim, delay and PEQ, per output.

        The PEQ slots are read through ``active_peq`` - the reader's answer to "what is in
        the signal path" - so a preset that wrote a filter and forgot to bypass the old ones
        cannot pass. Gain and delay are compared on the device's own grid.
        """
        config = config_io.loads(flow["preset_bytes"], source="plan preset")
        by_channel = {str(row["channel"]): row for row in flow["plan"]["plan"]["channels"]}
        assert set(by_channel) >= set(EPIC_CHANNELS)
        for name in EPIC_CHANNELS:
            planned = by_channel[name]
            channel = config.channel(int(planned["output"]))
            assert channel.gain_db == pytest.approx(float(planned["gain_db"]), abs=0.02), name
            assert channel.delay_samples == pytest.approx(
                round(float(planned["delay_ms"]) * 48.0), abs=1
            ), f"{name} delay"
            on_device = list(channel.active_peq)
            assert len(on_device) == len(planned["peq"]), (
                f"{name}: the preset has {len(on_device)} live PEQ slots, the plan fitted"
                f" {len(planned['peq'])}"
            )
            for slot, wanted in zip(on_device, planned["peq"], strict=True):
                assert slot.freq_hz == pytest.approx(float(wanted["freq_hz"]), abs=0.01), name
                assert slot.q == pytest.approx(float(wanted["q"]), abs=0.01), name
                # the device stores gain on its own grid (mini-yyl.3): a tenth of a dB is the
                # step it offers, not sloppiness in the writer
                assert slot.boost_db == pytest.approx(float(wanted["gain_db"]), abs=0.11), name

    def test_a_stale_digest_is_refused_instead_of_silently_being_the_new_one(
        self, api: ControlApi, flow: dict[str, Any]
    ) -> None:
        row = flow["xml_row"]
        with pytest.raises(RemoteError) as refused:
            api.client().plan_file(PLAN_ID, str(row["path"]), sha="0" * 12)
        assert refused.value.status == 409
        assert refused.value.code == "artefact_changed"

    def test_the_plan_and_its_reports_read_back_as_documents(self, api: ControlApi) -> None:
        listed = api.client().plans()
        assert PLAN_ID in {str(row["plan_id"]) for row in listed["plans"]}
        read_back = api.client().plan(PLAN_ID)
        assert [row["channel"] for row in read_back["plan"]["channels"]] == list(EPIC_CHANNELS)
        kinds = {str(row["kind"]) for row in api.client().plan_artifacts(PLAN_ID)["artifacts"]}
        assert "xml" in kinds

    def test_a_download_of_a_plan_that_does_not_exist_is_a_404_not_a_crash(
        self, api: ControlApi
    ) -> None:
        with pytest.raises(RemoteError) as refused:
            api.client().plan_file("no-such-plan", "plan.json")
        assert refused.value.status == 404


# ---------------------------------------------------------------------------------------
# the loop closes: re-measure and score the plan
# ---------------------------------------------------------------------------------------


class TestTheVerificationClosesTheLoop:
    def test_the_remeasurement_is_scored_against_what_the_plan_predicted(
        self, flow: dict[str, Any]
    ) -> None:
        record = flow["verification"]
        assert record["rows"], "no per-channel verdicts"
        assert {str(row["channel"]) for row in record["rows"]} == {"L", "SubFront"}
        assert record["summary"]["verdict"] in {
            "as-planned",
            "better",
            "worse",
            "no-fit",
            "unverified",
        }

    def test_the_verification_outlives_the_browser_tab(self, api: ControlApi) -> None:
        listing = api.client().verification(PLAN_ID)
        assert listing["count"] >= 1
        assert listing["latest"]["summary"]["verdict"] in {
            "as-planned",
            "better",
            "worse",
            "no-fit",
            "unverified",
        }


# ---------------------------------------------------------------------------------------
# ``minirew --remote`` is the same story from a shell
# ---------------------------------------------------------------------------------------


class TestTheSameStoryFromAShell:
    def test_the_server_answers_the_first_command_a_script_runs(self, api: ControlApi) -> None:
        code, payload, err = cli_json("--remote", api.url, "--token", api.token, "--json", "ping")
        assert code == 0, err
        assert payload["status"] == "ok"
        assert payload["auth"] is True

    def test_the_finished_run_reads_like_a_local_run(self, flow: dict[str, Any]) -> None:
        code, summary, err = cli_json(*flow["cli_prefix"], "summary", "--session", SESSION_ID)
        assert code == 0, err
        assert summary["session_id"] == SESSION_ID
        assert len(summary["jobs"]) == len(EPIC_CHANNELS)
        assert {str(row["verdict"]) for row in summary["qc"]} <= set(QC_VERDICTS)
        assert {str(row["channel"]) for row in summary["jobs"]} == set(EPIC_CHANNELS)

    def test_the_qc_gate_is_an_exit_code_a_shell_can_branch_on(self, flow: dict[str, Any]) -> None:
        """The gate, not the verdicts: a non-`ok` row is a non-zero exit, and `--allow` opens it.

        This fake room's satellites land a little under the rig's 75 dB aim, so the honest
        expectation is "the exit code follows the table" rather than "the exit code is 0" -
        which is also the clause a CI script cares about.
        """
        code, payload, err = cli_json(
            *flow["cli_prefix"], "quality-checks", "--session", SESSION_ID
        )
        assert payload["count"] == len(EPIC_CHANNELS), err
        assert payload["ok"] is (len(payload["failed"]) == 0), payload["failed"]
        assert (code == 0) is payload["ok"], f"exit {code} disagrees with the table"
        if not payload["ok"]:
            allowed = ",".join(sorted({str(row["verdict"]) for row in payload["failed"]}))
            relaxed, opened, err = cli_json(
                *flow["cli_prefix"],
                "quality-checks",
                "--session",
                SESSION_ID,
                "--allow",
                allowed,
            )
            assert relaxed == 0, err
            assert opened["allowed"], opened

    def test_fetch_hands_the_remote_run_to_the_local_commands(self, flow: dict[str, Any]) -> None:
        """This is the clause that makes "no GUI, no VNC" true: the analysis runs on the laptop."""
        root = flow["fetched_run"]
        code, payload, err = cli_json(
            *flow["cli_prefix"], "fetch", "--session", SESSION_ID, "--root", str(root)
        )
        assert code == 0, err
        run = root / SESSION_ID
        assert (run / "manifest.json").is_file()
        assert {str(row["path"]) for row in payload["files"]} >= {
            "manifest.json",
            "state.json",
            "verdicts.json",
        }
        # a local command: no --remote, no server - the fetched directory is a real run store
        code, trims, err = cli_json("--json", "trims", "--root", str(root), "--run-id", SESSION_ID)
        assert code == 0, err
        assert sorted(str(row["channel"]) for row in trims["trims"]) == sorted(EPIC_CHANNELS)

    def test_the_plan_and_its_reports_are_readable_from_a_shell(self, flow: dict[str, Any]) -> None:
        code, listing, err = cli_json(*flow["cli_prefix"], "report", "--list")
        assert code == 0, err
        assert PLAN_ID in {str(row["plan_id"]) for row in listing["plans"]}
        code, document, err = cli_json(*flow["cli_prefix"], "report", "--plan-id", PLAN_ID)
        assert code == 0, err
        assert document["plan_id"] == PLAN_ID
        assert len(document["plan"]["channels"]) == len(EPIC_CHANNELS)

    def test_the_store_reads_from_a_shell_too(self, flow: dict[str, Any]) -> None:
        code, payload, err = cli_json(*flow["cli_prefix"], "history", "list", "--kind", "plan")
        assert code == 0, err
        assert PLAN_ID in json.dumps(payload)

    def test_every_remote_command_the_cli_advertises_is_a_real_command(self) -> None:
        """``REMOTE_COMMANDS`` is a claim about the parser, so check it against the parser."""
        names: set[str] = set()
        for action in build_parser()._actions:  # noqa: SLF001 - the only way to introspect one
            if isinstance(action, argparse._SubParsersAction):
                names = set(action.choices or {})
        assert set(REMOTE_COMMANDS) <= names

    def test_a_command_with_no_remote_spelling_says_what_to_do_instead(
        self, api: ControlApi
    ) -> None:
        code, _, err = cli(
            "--remote", api.url, "--token", api.token, "xml", "validate", "nothing.xml"
        )
        assert code == 2
        assert "no --remote equivalent" in err


# ---------------------------------------------------------------------------------------
# the store: history, notes, diffs
# ---------------------------------------------------------------------------------------


class TestTheStoreRemembersIt:
    def test_both_sessions_and_both_plans_are_in_the_index(self, flow: dict[str, Any]) -> None:
        keys = {str(row["key"]) for row in flow["history"]["entries"]}
        assert f"session:{SESSION_ID}" in keys, sorted(keys)
        assert f"session:{POST_SESSION_ID}" in keys
        assert f"plan:{PLAN_ID}" in keys and f"plan:{PLAN_B_ID}" in keys

    def test_a_note_written_over_http_is_read_back(self, flow: dict[str, Any]) -> None:
        assert flow["noted"]["notes"] == "the epic's plan"
        assert "the epic's plan" in json.dumps(flow["annotated"])

    def test_two_plans_diff_by_which_filters_moved(self, flow: dict[str, Any]) -> None:
        diff = flow["diff"]
        assert diff["left"] == PLAN_ID and diff["right"] == PLAN_B_ID
        assert diff["inputs_same"] is True, "the two plans came from different inputs"
        assert diff["summary"]["verdict"] in {"same", "drift", "changed", "missing"}, diff[
            "summary"
        ]
        assert diff["summary"]["filters_changed"] > 0, (
            "four filters per output vs two changed nothing"
        )
        assert diff["table"], "table=true asked for the text table"
        assert diff["rows"], "no per-output rows in the diff"

    def test_the_store_reports_where_it_lives_and_its_schema(self, flow: dict[str, Any]) -> None:
        stats = flow["history_stats"]
        assert stats["schema_version"] >= 1
        assert set(stats["kinds"]) == {
            "calibration",
            "plan",
            "preset",
            "profile",
            "session",
            "target",
        }
        assert stats["total_count"] >= 4, stats["total_count"]
        assert str(stats["data_dir"]), "the store must say where it lives"

    def test_a_retention_run_reports_what_it_would_delete_without_deleting_it(
        self, api: ControlApi
    ) -> None:
        answer = api.client().post("/api/history/prune", {"dry_run": True})
        assert answer["dry_run"] is True, answer
        assert isinstance(answer["prune"], list) and isinstance(answer["kept"], list)
        assert int(answer["policy"]["keep_last"]) >= 1, answer["policy"]
        # and the store is untouched, which is the whole point of a dry run
        assert api.client().session(SESSION_ID)["status"] == "completed"


# ---------------------------------------------------------------------------------------
# the box itself (mini-pep.7) - reachable, authenticated, honest about being unreachable
# ---------------------------------------------------------------------------------------


class TestTheBoxIsReachable:
    def test_the_device_surface_is_nine_calls_over_six_paths(self) -> None:
        """The count the docs quote, measured off the router itself."""
        calls, paths = route_inventory()
        assert calls == 9
        assert paths == 6

    def test_every_device_call_needs_the_token(self, api: ControlApi) -> None:
        for path in ("", "/presets", "/sources", "/labels"):
            with pytest.raises(RemoteError) as refused:
                api.anon().get(f"/api/device{path}")
            assert refused.value.status == 401, path
        for path, body in (
            ("/master", {"gain_db": -20}),
            ("/presets", {"active": 1}),
            ("/sources", {"source": "Usb"}),
            ("/labels", {"output": {"1": "L-Front"}}),
        ):
            with pytest.raises(RemoteError) as refused:
                api.anon().request("PATCH", f"/api/device{path}", payload=body)
            assert refused.value.status == 401, path
        with pytest.raises(RemoteError) as refused:
            api.anon().request("PUT", "/api/device/preset-of-record", payload={"preset": "x"})
        assert refused.value.status == 401

    def test_a_box_that_is_not_there_answers_in_two_honest_ways(
        self, api: ControlApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No daemon on this box: the status read stays up, the source read says 503, a write is gated.

        Three different answers, and each one is on purpose. ``GET /api/device`` is the
        panel's single call and keeps answering - ``reachable: false``, ``device: null`` and
        the reason - so a console on a box with the USB unplugged still draws itself.
        ``GET /api/device/sources`` cannot be answered without the box, so it is the
        documented ``503 device_unreachable``: a service being down, not a bug. A *write*
        refuses with ADR 0004's gate before anything reaches for the socket, and shows the
        payload it would have sent.
        """
        monkeypatch.setenv("MINIREW_MINIDSP_URL", "unix:///nonexistent/minirew-epic.sock")
        status = api.client().request("GET", "/api/device")
        assert status.status == 200, status.status
        panel = status.json()
        assert panel["reachable"] is False and panel["device"] is None
        assert "minidsp-rs daemon" in str(panel["error"])
        with pytest.raises(RemoteError) as down:
            api.client().get("/api/device/sources")
        assert down.value.status == 503
        assert down.value.code == "device_unreachable"
        with pytest.raises(RemoteError) as gated:
            api.client().request("PATCH", "/api/device/master", payload={"gain_db": -20})
        assert gated.value.status == 403
        assert gated.value.code == "device_write_gated"
        assert gated.value.details["would_post"], (
            "a refusal that hides its payload is not reviewable"
        )
        assert gated.value.details["writes_enabled"] is False


# ---------------------------------------------------------------------------------------
# the deployed service serves this app (mini-pep.5)
# ---------------------------------------------------------------------------------------


class TestTheDeployedServiceServesThisApp:
    UNIT = REPO / "deploy" / "systemd" / "minirew.service"
    ENV = REPO / "deploy" / "systemd" / "minirew.env.example"

    def test_the_unit_runs_the_api_this_module_drove(self) -> None:
        text = self.UNIT.read_text(encoding="utf-8")
        assert re.search(r"^ExecStart=.*\bserve\b", text, re.M), text
        assert "EnvironmentFile=" in text
        assert "StateDirectory=" in text

    def test_the_token_comes_from_a_file_the_unit_does_not_print(self) -> None:
        env = self.ENV.read_text(encoding="utf-8")
        assert re.search(r"^MINIREW_API_TOKEN=", env, re.M), env
        unit = self.UNIT.read_text(encoding="utf-8")
        assert "MINIREW_API_TOKEN=" not in unit, "the token must live in the EnvironmentFile"

    def test_the_usb_rules_name_both_devices_the_flow_needs(self) -> None:
        audio = (REPO / "deploy" / "udev" / "99-minirew-audio.rules").read_text(encoding="utf-8")
        minidsp = (REPO / "deploy" / "udev" / "99-minirew-minidsp.rules").read_text(
            encoding="utf-8"
        )
        assert "umik" in audio.lower() or "1220" in audio
        assert "2752" in minidsp or "minidsp" in minidsp.lower()


# ---------------------------------------------------------------------------------------
# the guards: the documents say what the code does
# ---------------------------------------------------------------------------------------


METHOD_PATH = re.compile(r"(?<![/\w])(GET|POST|PUT|PATCH|DELETE)\s+(/api/[A-Za-z0-9_/{}.,|-]*)")


def advertised_operations(client: RemoteClient) -> set[tuple[str, str]]:
    """The ``(METHOD, path)`` pairs the running server advertises in its OpenAPI document."""
    document = client.get("/openapi.json")
    methods = {"get", "post", "put", "patch", "delete"}
    return {
        (method.upper(), path)
        for path, operations in document["paths"].items()
        for method in operations
        if method in methods
    }


def path_matches(documented: str, advertised: str) -> bool:
    """Does a path the docs name describe a route the server advertises?

    A segment that is ``{braced}`` on either side matches anything, because a document names
    a route the way an operator reads it (``/api/history/plan``, ``/api/history/target``)
    while a router registers it with a placeholder (``/api/history/{kind}``). Everything else
    has to agree: a renamed word, a missing segment or a route that was never written is
    still a miss, which is the whole point of the check.
    """
    left = documented.strip().strip("/").split("/")
    right = advertised.strip().strip("/").split("/")
    return len(left) == len(right) and all(
        a == b or _placeholder(a) or _placeholder(b) for a, b in zip(left, right, strict=False)
    )


def _placeholder(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


def route_mentions(text: str) -> set[tuple[str, str]]:
    """Every ``METHOD /api/...`` a document names, as written."""
    return {(m.upper(), p.rstrip("`,.")) for m, p in METHOD_PATH.findall(text)}


def _all_keys(node: Any) -> set[str]:
    """Every key name in a decoded response, however deep the payload goes."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found.add(str(key))
            found |= _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            found |= _all_keys(item)
    return found


#: Names a document may write in backticks without the API returning them: the rig's own
#: vocabulary, which the nomenclature table in ``docs/remote-control.md`` exists to map.
NOMENCLATURE = frozenset(
    {
        "channel",
        "channels",
        "output",
        "outputs",
        "position",
        "positions",
        "kind",
        "kinds",
        "gain_db",
        "delay_ms",
        "delay_samples",
        "spl_target_db",
        "min_snr_db",
        "level_tolerance_db",
        "level_floor_dbfs",
        "level_ceiling_dbfs",
        "no_signal_dbfs",
        "clip_retry_step_db",
        "max_clip_retries",
        "fstart",
        "fend",
        "duration_s",
        "level_dbfs",
        "trailing_silence_s",
        "crossover_hz",
        "highpass_hz",
        "run_dir",
        "data_dir",
        "profile",
        "rig",
        "sweep",
        "rew",
        "plan",
        "report",
        "xml",
        "meta",
        "html",
        "notes",
        "note",
        "dry_run",
        "keep_last",
        "older_than_days",
        "table",
        "detail",
        "smoothing",
        "points",
        "sha",
        "json",
        "yaml",
        "toml",
        "backend",
        "token",
        "root",
    }
)


#: Names the docs may write in backticks that are not response fields: error codes and the
#: gate's refusal details, which are part of the contract without being payload keys.
PROMISED = frozenset(
    {
        "device_write_gated",
        "device_unreachable",
        "would_post",
        "writes_enabled",
        "unauthorized",
        "forbidden",
        "invalid_request",
        "unknown_session",
        "session_running",
        "not_opened",
        "no_remote_equivalent",
        "plan_not_found",
        "device_busy",
        "session_busy",
        "ok",
        "cancelled",
        "cancelling",
        "completed",
        "completed_with_errors",
        "failed",
        "pending",
        "queued",
        "running",
        "sweep",
        "level",
        "ir",
        "satellite",
        "sub",
        "lfe",
        "mains",
        "subs",
        "center",
        "surround",
        "done",
        "skipped",
        "ping",
        "fetch",
        "history",
        "report",
        "verify",
        "trims",
        "levels",
        "measure",
        "optimize",
        "sessions",
        "devices",
        "audio",
        "profiles",
        "note",
    }
)


class TestTheDocumentsSayWhatTheCodeDoes:
    """Every route the documents name has to be a route the server advertises.

    This is the check that catches the failure mode the epic's own documentation had: prose
    describing a ``GET /api/exports/{id}/csv`` that no commit ever wrote. Placeholder names
    are free to differ (``{id}`` in prose, ``{entry_id}`` in the schema), and a concrete
    example is allowed where the schema has a placeholder (``/api/history/target`` for
    ``/api/history/{kind}``) - a segment count and a literal segment mismatch is not.
    """

    def test_every_route_the_docs_name_is_advertised_by_the_running_server(
        self, api: ControlApi
    ) -> None:
        advertised = advertised_operations(api.client())
        dangling: list[str] = []
        for document in API_DOCS:
            text = (REPO / document).read_text(encoding="utf-8")
            for method, path in sorted(route_mentions(text)):
                if not any(
                    method == known and path_matches(path, known_path)
                    for known, known_path in advertised
                ):
                    dangling.append(f"{document}: {method} {path}")
        assert not dangling, "routes the docs name that the API does not advertise:\n" + "\n".join(
            dangling
        )

    def test_the_documents_name_the_fields_a_client_actually_gets(
        self, flow: dict[str, Any]
    ) -> None:
        """Field names the docs put in front of an integrator have to be fields the server sent.

        The routes answer with plain dicts, so the OpenAPI document is no help here; the
        flow fixture is, because it is the epic's own run. Every payload that run read -
        the session resource, the QC table, one plot payload, one plan, the artefact rows,
        a verification, a diff, the store - contributes its key names, and a documented word
        has to be one of them (or a rig word the nomenclature table explains).

        This is the guard that would have caught the sentence this ticket was filed about.
        """
        declared: set[str] = set()
        for key in (
            "started",
            "session",
            "qc",
            "plots",
            "plan",
            "plan_b",
            "artifacts",
            "xml_row",
            "verification",
            "verifications",
            "diff",
            "history",
            "history_stats",
            "run_artifacts",
            "verdicts",
            "prune",
            "noted",
            "annotated",
            "devices",
            "profile",
        ):
            declared |= _all_keys(flow[key])
        declared |= {str(row.get("event", "")) for row in flow["events"] if row.get("event")}
        text = map_text()
        unknown: list[str] = []
        for name in sorted(set(re.findall(r"`([a-z][a-z0-9_]{2,})`", text))):
            if name in NOMENCLATURE or name in PROMISED:
                continue
            if name not in declared:
                unknown.append(name)
        assert not unknown, (
            f"docs/remote-control.md documents fields the API does not declare: {unknown}"
        )

    def test_the_documented_verdicts_and_thresholds_are_the_ones_the_server_judges_by(self) -> None:
        """The QC vocabulary is a contract with whoever scripts against the exit code.

        The names this repo used to publish and no longer returns are refused here by name,
        because the easy way for a document to go stale is to keep describing last month's
        row: a ``suggestion`` beside a verdict that is really called ``note``, a ``clnr_db``
        no sweep measures, a ``no-input`` that has been ``no-signal`` since the first commit.
        """
        text = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
        start = text.index("## Quality checks, and the plot data")
        end = text.index("## ", start + 10)
        section = text[start:end]
        for verdict in QC_VERDICTS:
            assert f"`{verdict}`" in section, f"verdict {verdict} is not documented"
        for threshold in QcThresholds.__dataclass_fields__:
            assert f"`{threshold}`" in section, f"threshold {threshold} is not documented"
        for gone in (
            "`suggestion`",
            "`clnr_db`",
            "`fmax_hz`",
            "`taps`",
            "`latency_ms`",
            "no-input",
        ):
            assert gone not in section, f"{gone} is not a QC field any more"
        for key in ("`freqs`", "`band_hz`", "`t_ms`", "`arrival_ms`", "`noise_floor_dbfs`"):
            assert key in section, f"plot field {key} is not documented"
        for gone in ("`preecho_ms`", "`window_hz`"):
            assert gone not in section, f"{gone} is not a plot field any more"
        assert "smoothed `target` curve" not in section, "the session plot has no target curve"

    def test_the_epic_owns_a_page_that_tells_an_operator_where_to_start(self) -> None:
        """The epic has no single front door in the docs until it has an acceptance map."""
        text = map_text()
        for target in ("api.md", "web-ui.md", "cli.md", "deployment.md", "data-store.md"):
            assert target in text, f"docs/remote-control.md should point at {target}"


def map_text() -> str:
    assert MAP_DOC.is_file(), f"{MAP_DOC} is the epic's acceptance map and it is missing"
    return MAP_DOC.read_text(encoding="utf-8")


class TestTheAcceptanceMapIsHonest:
    def test_the_map_names_every_ticket_of_the_epic(self) -> None:
        text = map_text()
        for ticket in EPIC_TICKETS:
            assert ticket in text, f"the map has no row for {ticket}"

    def test_every_citation_in_the_map_resolves(self) -> None:
        """A map that points at a file that no longer exists is worse than no map."""
        text = map_text()
        missing: list[str] = []
        for pattern in (
            r"(?<![\w/.-])tests/[A-Za-z0-9_/.\-]+\.py",
            r"(?<![\w/.-])scripts/[A-Za-z0-9_/.\-]+[A-Za-z0-9_]",
            r"(?<![\w/.-])docs/[A-Za-z0-9_/.\-]+\.md",
            r"(?<![\w/.-])deploy/[A-Za-z0-9_/.\-]+[A-Za-z0-9_]",
            r"(?<![\w/.-])src/[A-Za-z0-9_/.\-]+\.py",
        ):
            for citation in sorted(set(re.findall(pattern, text))):
                if not (REPO / citation).is_file() and not (REPO / citation).is_dir():
                    missing.append(citation)
        assert not missing, f"dangling citations in docs/remote-control.md: {missing}"

    def test_every_class_and_test_the_map_names_exists(self) -> None:
        text = map_text()
        missing: list[str] = []
        for module, klass, test in re.findall(
            r"(tests/[a-z0-9_]+\.py)::([A-Za-z_][A-Za-z0-9_]*)::([a-z_][a-z0-9_]*)", text
        ):
            path = REPO / module
            if not path.is_file():
                missing.append(f"{module} (file)")
                continue
            source = path.read_text(encoding="utf-8")
            if f"class {klass}" not in source:
                missing.append(f"{module}::{klass}")
            elif f"def {test}" not in source:
                missing.append(f"{module}::{klass}::{test}")
        assert not missing, f"the map cites something that is not there: {missing}"

    def test_every_test_module_that_claims_the_epic_is_in_the_map(self) -> None:
        """A module that says it belongs to ``mini-pep`` has to be on the map, or it is invisible."""
        text = map_text()
        unlisted: list[str] = []
        for path in sorted((REPO / "tests").glob("test_*.py")):
            body = path.read_text(encoding="utf-8")
            if any(ticket in body for ticket in EPIC_TICKETS) and path.name not in text:
                unlisted.append(path.name)
        assert not unlisted, f"tests cite mini-pep but are not in the map: {unlisted}"

    def test_every_test_class_the_map_names_is_a_class_in_this_module(self) -> None:
        """A map that cites a class nobody wrote is the drift this ticket is about, in miniature."""
        here = REPO / "tests" / "test_remote_control_acceptance.py"
        declared = set(re.findall(r"^class (Test[A-Za-z0-9_]*)", here.read_text(), re.M))
        cited = set(re.findall(r"`(Test[A-Za-z0-9_]*)`", map_text()))
        assert cited, "the map cites no test classes at all"
        assert cited <= declared, (
            f"the map names classes that are not here: {sorted(cited - declared)}"
        )

    def test_the_surface_counts_the_map_quotes_are_measured_now(self, api: ControlApi) -> None:
        """Every number in the map's surface table is recomputed here (docs that rot are bugs)."""
        text = map_text()
        operations = len(advertised_operations(api.client()))
        calls, paths = route_inventory()
        measured: dict[str, int] = {
            "operations advertised": operations,
            "paths advertised": len({path for _, path in advertised_operations(api.client())}),
            "device calls": calls,
            "device paths": paths,
            "remote CLI commands": len(REMOTE_COMMANDS),
            "SSE event types": len(EVENT_TYPES),
            "outputs in one session": len(EPIC_CHANNELS),
            "tickets mapped": len(EPIC_TICKETS),
        }
        for label, number in measured.items():
            row = next((line for line in text.splitlines() if label in line), None)
            assert row is not None, f"the map has no row for {label!r}"
            assert str(number) in row, f"{label}: the map says {row.strip()!r}, measured {number}"


class TestTheDocPointersResolve:
    """Every ``docs/*.md`` a source file cites has to exist.

    ``tests/test_quickstart_docs.py`` guards the links inside the docs; this guards the
    references the *code* makes, which is where a renamed document hides. The one that
    started this: ``minirew/__init__.py`` sent readers to a ``docs/architecture.md`` no
    commit ever made, while the module map this epic grew is ``README.md``'s Layout table.
    """

    def test_every_docs_reference_in_the_source_is_a_real_file(self) -> None:
        broken: list[str] = []
        for path in sorted((REPO / "src" / "minirew").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for reference in set(re.findall(r"docs/([A-Za-z0-9_\-./]+\.md)", text)):
                if not (REPO / "docs" / reference).is_file():
                    broken.append(f"{path.relative_to(REPO)} -> docs/{reference}")
        assert not broken, "dangling documentation pointers:\n" + "\n".join(broken)
