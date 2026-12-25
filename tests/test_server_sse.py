"""The SSE progress stream: event order, replay, live watching, and the event ring.

The ticket asks for SSE progress with asserted ordering, and ordering is the interesting
part: a browser told a job finished before it started, or never told the run ended, renders
a progress bar that lies. So the assertions here are about the *sequence*:

* the stream starts with ``session_started`` (naming the jobs it will run) and ends with
  exactly one terminal event;
* for every job, ``job_started`` comes before its ``job_done``/``job_failed``;
* the ``id:`` of each frame is the ring's sequence number, strictly increasing, and
  ``Last-Event-ID`` resumes exactly there - a reconnect replays nothing it already saw;
* a client that falls behind the ring gets one ``stream_truncated`` frame telling it to
  re-read the session resource, because silently dropping events is the worse failure.

Two halves: HTTP tests against the fake world (one with a gated backend, so "live" really
means "while it is still running"), and unit tests of
:class:`~minirew.server.progress.ProgressLog` - including its timeout and close paths, which
the HTTP layer could only reach by wasting a second.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from conftest import bearer, parse_sse, wait_until
from minirew.server.progress import EVENT_TYPES, ProgressLog

AUTH = bearer()
TERMINAL = (
    "session_completed",
    "session_completed_with_errors",
    "session_failed",
    "session_cancelled",
)


def start(client: TestClient, **body: Any) -> dict[str, Any]:
    response = client.post("/api/sessions", headers=AUTH, json=body)
    assert response.status_code == 202, response.text
    return response.json()


def read_stream(client: TestClient, session_id: str, extra: dict[str, str] | None = None):
    """The whole stream of a finished session (it replays the ring and then ends)."""
    response = client.get(f"/api/sessions/{session_id}/events", headers={**AUTH, **(extra or {})})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return parse_sse(response.text)


def wait_done(client: TestClient, session_id: str, timeout: float = 60.0) -> None:
    client.app.state.hub.wait(session_id, timeout=timeout)  # type: ignore[attr-defined]


def types_of(events: list[dict[str, Any]]) -> list[str]:
    return [event["event"] for event in events]


# ---------------------------------------------------------------------------------
# the ordering a client can rely on
# ---------------------------------------------------------------------------------


class TestEventOrder:
    def test_a_finished_run_replays_in_the_order_the_session_produced(
        self, client: TestClient
    ) -> None:
        session = start(client, channels=["L", "R"], positions=["mlp"])
        wait_done(client, session["session_id"])
        events = read_stream(client, session["session_id"])
        types = types_of(events)

        assert types[0] == "session_started"
        assert types[-1] == "session_completed"
        assert types.count("session_completed") == 1
        assert types.count("job_started") == 2
        assert types.count("job_done") == 2
        assert types.count("progress") == 2
        # the ids are the ring's sequence numbers: complete and strictly increasing
        assert [event["id"] for event in events] == list(range(1, len(events) + 1))
        # every job starts before it finishes, and its progress frame follows that
        for job in ("L@mlp", "R@mlp"):
            started = next(
                index
                for index, event in enumerate(events)
                if event["event"] == "job_started" and event["data"]["job"] == job
            )
            done = next(
                index
                for index, event in enumerate(events)
                if event["event"] == "job_done" and event["data"]["job"] == job
            )
            progress = next(
                index
                for index, event in enumerate(events)
                if event["event"] == "progress" and event["data"]["job"] == job
            )
            assert started < done < progress
        assert events[0]["data"]["jobs"] == ["L@mlp", "R@mlp"]
        assert events[-1]["data"]["counts"]["done"] == 2

    def test_a_progressive_run_carries_the_percentage_a_progress_bar_needs(
        self, client: TestClient
    ) -> None:
        session = start(client, channels=["L", "R"], positions=["mlp"])
        wait_done(client, session["session_id"])
        percents = [
            event["data"]["percent"]
            for event in read_stream(client, session["session_id"])
            if event["event"] == "progress"
        ]
        assert percents == [50, 100]

    def test_the_terminal_event_agrees_with_the_session_resource(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        wait_done(client, session["session_id"])
        last = read_stream(client, session["session_id"])[-1]
        detail = client.get(f"/api/sessions/{session['session_id']}", headers=AUTH).json()
        assert last["event"] == "session_completed"
        assert last["data"]["status"] == detail["status"]
        assert last["data"]["counts"] == detail["counts"]
        assert last["data"]["ok"] is True

    def test_a_channel_that_always_clips_is_a_job_failed_then_a_terminal_that_admits_it(
        self, api_root: Path, make_api_client: Any
    ) -> None:
        """The session's clip policy (retry three times, then give up) over the API."""
        from conftest import fake_backend_for

        def too_loud(rig: Any, ctx: Any) -> Any:
            return fake_backend_for(rig, spl_offsets={"L": 45.0})

        client = make_api_client(api_root, backend_factory=too_loud)
        session = start(client, channels=["L", "R"], positions=["mlp"])
        wait_done(client, session["session_id"])
        events = read_stream(client, session["session_id"])
        types = types_of(events)
        assert "job_failed" in types
        assert types[-1] == "session_completed_with_errors"
        failed = next(event for event in events if event["event"] == "job_failed")
        assert failed["data"]["job"] == "L@mlp"
        assert "ClippedCaptureError" in failed["data"]["error"]
        assert failed["data"]["error"] == next(
            job["error"]
            for job in client.get(f"/api/sessions/{session['session_id']}", headers=AUTH).json()[
                "jobs"
            ]
            if job["id"] == "L@mlp"
        )
        assert events[-1]["data"]["counts"]["done"] == 1


# ---------------------------------------------------------------------------------
# watching a run that is still going
# ---------------------------------------------------------------------------------


class TestLiveStream:
    def test_events_arrive_while_the_run_is_running(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        session = start(client, channels=["L", "R"], positions=["mlp"])
        types: list[str] = []
        keepalives = 0
        with client.stream(
            "GET", f"/api/sessions/{session['session_id']}/events", headers=AUTH
        ) as stream:
            for line in stream.iter_lines():
                if line.startswith(":"):
                    # The slice went by with nothing to say, which is exactly when the
                    # stream must say *something*: release the job, and count the nudge.
                    keepalives += 1
                    gate.set()
                    continue
                if not line.startswith("event:"):
                    continue
                kind = line.split(":", 1)[1].strip()
                types.append(kind)
                if kind in TERMINAL:
                    break
        assert types[0] == "session_started"
        assert types[-1] == "session_completed"
        assert types.count("job_done") == 2
        assert keepalives >= 1, "an idle slice should send a keepalive, not silence"
        # the stream opened while the run was still in flight, and saw all of it
        detail = client.get(f"/api/sessions/{session['session_id']}", headers=AUTH).json()
        assert detail["status"] == "completed"

    def test_the_stream_honours_last_event_id(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        """A reconnect names the id it last saw and gets only what came after it."""
        client = make_api_client(api_root, backend_factory=gate_factory)
        session = start(client, channels=["L", "R"], positions=["mlp"])
        current_id = 0
        seen: list[str] = []
        with client.stream(
            "GET", f"/api/sessions/{session['session_id']}/events", headers=AUTH
        ) as stream:
            for line in stream.iter_lines():
                if line.startswith("id:"):
                    current_id = int(line.split(":", 1)[1].strip())
                elif line.startswith("event:"):
                    kind = line.split(":", 1)[1].strip()
                    seen.append(kind)
                    gate.set()
                    if kind == "job_done":
                        break
        last_seen = current_id
        assert seen[-1] == "job_done" and last_seen > 1
        wait_until(lambda: gate.is_set())
        gate.set()
        wait_done(client, session["session_id"])

        events = read_stream(client, session["session_id"], {"Last-Event-ID": str(last_seen)})
        assert all(event["id"] > last_seen for event in events)
        assert events[0]["id"] == last_seen + 1
        assert types_of(events)[-1] == "session_completed"

    def test_a_garbage_last_event_id_starts_from_the_beginning(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        wait_done(client, session["session_id"])
        events = read_stream(client, session["session_id"], {"Last-Event-ID": "not-a-number"})
        assert types_of(events)[0] == "session_started"

    def test_a_client_that_fell_behind_the_ring_is_told(
        self, api_root: Path, make_api_client: Any
    ) -> None:
        """Small ring, big run: one ``stream_truncated`` frame, then the tail that survives."""
        client = make_api_client(api_root, settings={"max_events": 16})
        session = start(client)  # 3 channels x 2 positions = 6 jobs, about 20 events
        wait_done(client, session["session_id"])
        events = read_stream(client, session["session_id"])
        assert events[0]["event"] == "stream_truncated"
        assert "re-read" in events[0]["data"]["note"]
        assert types_of(events)[-1] == "session_completed"
        assert all(a["id"] < b["id"] for a, b in zip(events, events[1:], strict=False)), (
            "ids must keep increasing even after a truncation notice"
        )

    def test_a_restarted_server_says_the_log_died_with_the_old_process(
        self, client: TestClient, api_root: Path, make_api_client: Any
    ) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        wait_done(client, session["session_id"])
        second = make_api_client(api_root)
        events = parse_sse(
            second.get(f"/api/sessions/{session['session_id']}/events", headers=AUTH).text
        )
        assert types_of(events) == ["session_completed"]
        assert events[0]["data"]["replayed"] is True
        assert "journal" in events[0]["data"]["note"]

    def test_a_cancelled_run_ends_the_stream_with_the_cancelled_event(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        session = start(client, channels=["L", "R"], positions=["mlp"])
        assert wait_until(lambda: gate_factory.state["last"] is not None)
        client.post(f"/api/sessions/{session['session_id']}/cancel", headers=AUTH)
        events = parse_sse(
            client.get(f"/api/sessions/{session['session_id']}/events", headers=AUTH).text
        )
        assert types_of(events)[-1] == "session_cancelled"
        assert events[-1]["data"]["status"] == "cancelled"


# ---------------------------------------------------------------------------------
# the ring itself
# ---------------------------------------------------------------------------------


class TestProgressLog:
    def test_publish_is_ordered_numbered_and_readable(self) -> None:
        log = ProgressLog(capacity=8)
        first = log.publish("job_started", job="L@mlp")
        second = log.publish("job_done", job="L@mlp", spl=75.0)
        assert (first.seq, second.seq) == (1, 2)
        assert [event.type for event in log] == ["job_started", "job_done"]
        assert log.events(after=1)[0].data["spl"] == 75.0
        assert log.last_seq == 2 and len(log) == 2
        assert first.terminal is False

    def test_sse_frame_shape(self) -> None:
        event = ProgressLog().publish("job_done", job="L@mlp")
        frame = event.sse()
        assert frame.startswith("id: 1\nevent: job_done\ndata: {")
        assert frame.endswith("}\n\n")
        assert '"job":"L@mlp"' in frame

    def test_a_wait_returns_as_soon_as_there_is_something(self) -> None:
        log = ProgressLog()
        log.publish("session_started")
        slice_ = log.wait(0, timeout=0.5)
        assert [event.seq for event in slice_.events] == [1]
        assert slice_.timed_out is False and slice_.closed is False
        assert slice_.seq == 1

    def test_a_wait_times_out_instead_of_hanging(self) -> None:
        log = ProgressLog()
        started = time.monotonic()
        slice_ = log.wait(0, timeout=0.05)
        assert slice_.timed_out is True and slice_.events == ()
        assert slice_.seq == 0
        assert time.monotonic() - started < 1.0

    def test_close_wakes_a_waiting_reader(self) -> None:
        log = ProgressLog()
        outcome: list[Any] = []
        thread = threading.Thread(target=lambda: outcome.append(log.wait(0, timeout=5.0)))
        thread.start()
        time.sleep(0.05)
        log.close()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert outcome[0].closed is True
        assert log.closed is True

    def test_an_overrun_is_reported_to_a_client_far_enough_behind(self) -> None:
        log = ProgressLog(capacity=3)
        for index in range(6):
            log.publish("progress", index=index)
        assert len(log) == 3
        assert log.wait(5, timeout=0.1).truncated is False
        assert log.wait(0, timeout=0.1).truncated is True
        assert [event.seq for event in log.wait(0, timeout=0.1).events] == [4, 5, 6]

    def test_the_documented_event_types_are_the_ones_the_stream_can_carry(self) -> None:
        assert len(set(EVENT_TYPES)) == len(EVENT_TYPES)
        assert "session_started" in EVENT_TYPES and "stream_truncated" in EVENT_TYPES

    def test_the_ring_size_is_at_least_one(self) -> None:
        assert ProgressLog(capacity=0).capacity == 1
