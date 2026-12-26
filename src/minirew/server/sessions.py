"""``/api/sessions`` - start a measurement, watch it, stop it, take its files.

The shapes the web UI (``mini-pep.2``) and the headless CLI (``mini-pep.6``) both code
against:

``POST /api/sessions``
    start one: ``{"profile": "ht52", "positions": ["mlp"], "channels": ["L"],
    "kinds": ["ir"]}``, or an inline ``"rig"`` object instead of a stored profile.
    ``202`` with the session record, or ``409 device_busy`` naming the session that has
    the device.
``GET /api/sessions/{id}``
    status plus the journal's per-job rows, the level table and the QC verdicts.
``GET /api/sessions/{id}/events``
    the SSE stream (``job_started`` / ``job_done`` / ``progress`` / a terminal event),
    replayable via ``Last-Event-ID`` and the only route that also takes ``?access_token``.
``POST /api/sessions/{id}/cancel``
    stop it cooperatively; jobs that never ran go back to ``pending`` so the same run id
    can be resumed.
``GET /api/sessions/{id}/artifacts`` / ``.../artifacts/{path}``
    what the run left on disk (``ir.npz``, ``fr.csv``, ``meta.json``, the summaries),
    filtered by the kinds the session was asked for, jailed to that run directory.

A session id *is* a run id, which is the point: ``GET /api/sessions/run-2026...`` and
``minirew summary --run-id run-2026...`` describe the same directory.

Auth is per-route here rather than router-wide so the SSE route can be the one place a
token may arrive as a query parameter (``EventSource`` cannot set headers).
"""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .auth import get_hub, require_token, require_token_for_stream
from .errors import ApiError
from .history import HistoryError
from .progress import ProgressLog
from .runner import MEASUREMENT_KINDS, SessionHub
from .store import media_type

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

#: Seconds an SSE generator waits in a worker thread per slice before sending a keepalive.
STREAM_WAIT_S = 1.0
#: Applied to every route in this module except the SSE stream.
AUTH = [Depends(require_token)]


class SessionRequest(BaseModel):
    """What ``POST /api/sessions`` accepts."""

    model_config = ConfigDict(extra="forbid")

    #: A stored profile name (see ``GET /api/profiles``); ``default`` is the built-in rig.
    profile: str | None = None
    #: Or the rig itself, validated exactly as a stored profile would be.
    rig: dict[str, Any] | None = None
    #: Mic positions to measure at (default: every position in the profile).
    positions: list[str] | None = None
    #: Channels to measure (default: every enabled channel).
    channels: list[str] | None = None
    #: What to measure: any of ``level``, ``sweep``, ``ir`` (default: ``["ir"]``).
    kinds: list[str] | None = Field(default=None, description=f"one of {MEASUREMENT_KINDS}")
    #: Override the profile's sweep play level (dBFS).
    level_dbfs: float | None = Field(default=None, ge=-60.0, le=0.0)
    #: Ask for a specific run id (a UI that wants its own naming); must be unused.
    run_id: str | None = None
    #: Resume an interrupted run with this id instead of starting a fresh one.
    resume: bool = False
    #: A stored mic calibration (``GET /api/history/calibration``) to measure through instead of
    #: the one the profile names.  The serial-numbered file is the difference between a reading
    #: and an SPL figure, so it belongs in the request that asks for the reading.
    calibration: str | None = None


@router.post("", status_code=202, summary="start a measurement session", dependencies=AUTH)
def start_session(body: SessionRequest, request: Request) -> dict[str, Any]:
    """Take the device and start a run; the measurement itself happens on a worker thread."""
    hub: SessionHub = get_hub(request)
    calibration_file: str | None = None
    if body.calibration:
        # Resolved here rather than in the hub: the store is the app's, the hub's job is the device.
        from .history import get_history

        try:
            calibration_file = str(
                get_history(request).file_path("calibration", str(body.calibration))
            )
        except HistoryError as exc:
            raise ApiError.not_found(
                f"stored calibration {body.calibration!r}", calibration=body.calibration
            ) from exc
    record = hub.start(
        profile=body.profile,
        rig=body.rig,
        positions=body.positions,
        channels=body.channels,
        kinds=body.kinds,
        level_dbfs=body.level_dbfs,
        run_id=body.run_id,
        resume=body.resume,
        request=body.model_dump(exclude_none=True),
        calibration_file=calibration_file,
    )
    return record.to_json_dict()


@router.get("", summary="list sessions", dependencies=AUTH)
def list_sessions(request: Request) -> dict[str, Any]:
    """Every session this server knows about, including runs found on disk."""
    hub: SessionHub = get_hub(request)
    return {
        "sessions": hub.rows(),
        "active_session": hub.active_session,
        "runs_dir": str(hub.runs_dir),
    }


@router.get("/{session_id}", summary="one session, with its journal", dependencies=AUTH)
def get_session(session_id: str, request: Request) -> dict[str, Any]:
    hub: SessionHub = get_hub(request)
    record = hub.get(session_id)
    return {
        **record.to_json_dict(),
        "jobs": hub.jobs(session_id),
        "levels": hub.levels(session_id),
        # The QC table the console renders: one row per job with its verdict and advice.
        # A client that only wants one job's curves asks /api/sessions/{id}/plots/{job}.
        "qc": hub.qc(session_id),
    }


@router.post(
    "/{session_id}/cancel",
    status_code=202,
    summary="cancel a running session",
    dependencies=AUTH,
)
def cancel_session(session_id: str, request: Request) -> dict[str, Any]:
    """Ask the run to stop between jobs (``409`` when it is not running)."""
    hub: SessionHub = get_hub(request)
    return hub.cancel(session_id).to_json_dict()


@router.get("/{session_id}/events", summary="SSE progress stream")
async def session_events(
    request: Request,
    session_id: str,
    _token: str | None = Depends(require_token_for_stream),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """The session's progress as ``text/event-stream``, replayable from ``Last-Event-ID``."""
    hub: SessionHub = get_hub(request)
    events: ProgressLog = hub.events(session_id)
    after = _int_or_none(last_event_id) or 0

    async def stream() -> AsyncIterator[str]:
        seq = after
        # Tell a browser EventSource to retry quickly; the 3 s default is a sluggish UI.
        yield "retry: 1000\n\n"
        while True:
            slice_ = await anyio.to_thread.run_sync(
                functools.partial(events.wait, seq, STREAM_WAIT_S)
            )
            if slice_.truncated:
                oldest = slice_.events[0].seq if slice_.events else slice_.last_seq
                seq = max(oldest - 1, 0)
                yield (
                    f"id: {seq}\nevent: stream_truncated\n"
                    f'data: {{"note": "events were dropped, re-read GET'
                    f' /api/sessions/{session_id}"}}\n\n'
                )
            for event in slice_.events:
                seq = event.seq
                yield event.sse()
                if event.terminal:
                    return
            if slice_.closed:
                return
            if not slice_.events:
                yield ": keepalive\n\n"
            if await request.is_disconnected():
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Session-Id": session_id,
        },
    )


@router.get("/{session_id}/artifacts", summary="list a session's artefacts", dependencies=AUTH)
def session_artifacts(
    session_id: str,
    request: Request,
    job: str | None = Query(None, description="only this job id, e.g. L@mlp"),
    kind: str | None = Query(None, description=f"only this measurement kind: {MEASUREMENT_KINDS}"),
) -> dict[str, Any]:
    hub: SessionHub = get_hub(request)
    rows = hub.artifacts(session_id, job=job, kind=kind)
    return {
        "session_id": session_id,
        "kinds": list(hub.get(session_id).kinds),
        "count": len(rows),
        "artifacts": rows,
    }


@router.get(
    "/{session_id}/artifacts/{path:path}",
    summary="download one artefact",
    dependencies=AUTH,
)
def session_artifact(
    session_id: str,
    path: str,
    request: Request,
    download: bool = Query(False, description="send it as a file attachment"),
) -> FileResponse:
    """One file from the run directory, jailed inside it (``..`` and absolute paths are 400)."""
    hub: SessionHub = get_hub(request)
    file = hub.artifact_path(session_id, path)
    headers = {"Content-Disposition": f'attachment; filename="{file.name}"'} if download else None
    return FileResponse(file, media_type=media_type(file), headers=headers)


def _int_or_none(text: str | None) -> int | None:
    try:
        return None if text is None else int(str(text))
    except ValueError:
        return None


__all__ = ["AUTH", "STREAM_WAIT_S", "SessionRequest", "router"]
