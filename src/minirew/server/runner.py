"""The session hub: one measurement at a time, its events in a ring, its journal on disk.

This module is the seam between a synchronous measurement loop
(:class:`~minirew.session.MeasurementSession`) and a request/response HTTP server.  Four
things it owns that no other module in the package does:

**The device lock.**  A measurement rig is half-duplex by nature - one output playing
while the microphone listens - so it can serve exactly one session at a time.
:meth:`SessionHub.start` takes the lock *before* answering ``POST /api/sessions``, so a
second caller gets a ``409 device_busy`` naming the session that holds the device instead
of a run that starts on top of another one and corrupts both captures.

**The worker thread.**  ``session.run()`` blocks for minutes; a request handler may not.
Each session runs on its own daemon thread, publishes into its own
:class:`~minirew.server.progress.ProgressLog`, and updates its :class:`SessionRecord` in
place.  The hub's bookkeeping is guarded by one lock; the per-session counters are written
only by that session's runner thread.

**Cancellation.**  The measurement loop is not preemptible, so cancel is cooperative: a
:class:`threading.Event` that the progress hook checks between jobs and that an injected
backend can check inside ``play_capture``.  Jobs the cancellation stopped are put back to
``pending`` in the journal, so resuming the same run id measures exactly what never ran.

**The journal as the API's memory.**  The run directory is the session - the same
``runs/<run-id>/`` that ``minirew summary --run-id`` reads - plus one extra file,
``api.json``, recording the profile, the kinds and the request the session was started
from.  Restart the server and the history is still there; the live event stream is
per-process and says so with one terminal event instead of pretending.
"""

from __future__ import annotations

import builtins
import contextlib
import copy
import csv
import json
import threading
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..audio_io import AudioBackend
from ..errors import MinirewError, SessionCancelled
from ..fake import backend_for
from ..logging import get_logger, log_with_fields
from ..rig import Rig
from ..session import MeasurementSession, MeasurementStore
from ..util import Duration, iso_now, slug
from .errors import ApiError
from .progress import ProgressLog
from .quality import QcThresholds, qc_from_event, qc_from_journal
from .store import ProfileStore, describe_file, resolve_inside, safe_name

#: What a session may be asked to measure (the ticket's ``measurement kinds``).
MEASUREMENT_KINDS: tuple[str, ...] = ("level", "sweep", "ir")
#: Used when the request names no kinds: the full chain, the workflow of record.
DEFAULT_KINDS: tuple[str, ...] = ("ir",)
#: Every status a session record can hold.
SESSION_STATUSES = (
    "queued",
    "running",
    "cancelling",
    "completed",
    "completed_with_errors",
    "failed",
    "cancelled",
    "interrupted",
)
#: Statuses that hold the audio device.
ACTIVE_STATUSES = ("queued", "running", "cancelling")
#: The API's own provenance file inside a run directory (never read by the measurement code).
API_RECORD = "api.json"
#: A level-only session plays a short probe instead of the rig's multi-second sweep: the
#: operator is watching a meter, and 8 s per channel for that is a bad UI.
LEVEL_PROBE_S = 2.0
#: Session-root artefacts the API publishes (the journal's own files).
ROOT_ARTIFACTS = (
    "manifest.json",
    "state.json",
    "summary.json",
    "summary.csv",
    "levels.csv",
    API_RECORD,
)
#: How the session's progress hook maps onto SSE event names.
JOB_EVENTS = {
    "start": "job_started",
    "done": "job_done",
    "failed": "job_failed",
    "skipped": "job_skipped",
}
#: Job events that carry a measurement, and so carry a QC verdict with it.
QC_EVENTS = {"job_done": "done", "job_failed": "failed", "job_skipped": "skipped"}

log = get_logger("server")

BackendFactory = Callable[[Rig, "RunContext"], AudioBackend]


def resolve_kinds(values: Iterable[str] | None) -> tuple[str, ...]:
    """Normalise the requested measurement kinds into the canonical order."""
    if values is None:
        return DEFAULT_KINDS
    requested: set[str] = set()
    for value in values:
        text = str(value).strip().lower()
        if not text:
            continue
        if text == "all":
            requested.update(MEASUREMENT_KINDS)
            continue
        if text not in MEASUREMENT_KINDS:
            raise ApiError.bad_request(
                f"unknown measurement kind {text!r}; expected one of"
                f" {', '.join(MEASUREMENT_KINDS)} (or 'all')"
            )
        requested.add(text)
    if not requested:
        return DEFAULT_KINDS
    return tuple(kind for kind in MEASUREMENT_KINDS if kind in requested)


def publishes(name: str, kinds: Sequence[str]) -> bool:
    """Does a per-job artefact called ``name`` belong in this session's artefact list?"""
    if name == "meta.json":
        return True
    if name == "ir.npz":
        return "ir" in kinds
    if name.startswith("fr"):
        return "sweep" in kinds or "ir" in kinds
    return False


@dataclass
class RunContext:
    """What a backend factory gets: enough to name a run and to honour a cancel.

    A backend that talks to real hardware only needs the rig.  A test double - or a
    backend that wants to abort promptly instead of finishing an 8 s capture first - polls
    :attr:`cancel` inside ``play_capture``.
    """

    session_id: str
    run_id: str
    root: Path
    kinds: tuple[str, ...] = DEFAULT_KINDS
    cancel: threading.Event = field(default_factory=threading.Event)
    publish: Callable[..., Any] = field(default_factory=lambda: lambda *a, **k: None)


@dataclass
class SessionRecord:
    """The API's view of one session (what ``GET /api/sessions/{id}`` prints)."""

    session_id: str
    run_id: str
    profile: str
    rig_name: str
    backend: str
    kinds: tuple[str, ...] = DEFAULT_KINDS
    positions: tuple[str, ...] = ()
    channels: tuple[str, ...] = ()
    status: str = "queued"
    created_at: str = field(default_factory=iso_now)
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    jobs_total: int = 0
    jobs_done: int = 0
    duration_s: float = 0.0
    #: The request body that started it, echoed back so a UI can re-run a session.
    request: dict[str, Any] = field(default_factory=dict)
    #: Set when the record was rebuilt from a run directory instead of a live run.
    on_disk: bool = False

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def percent(self) -> int:
        if not self.jobs_total:
            return 0
        return int(round(100.0 * self.jobs_done / self.jobs_total))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "status": self.status,
            "active": self.active,
            "profile": self.profile,
            "rig_name": self.rig_name,
            "backend": self.backend,
            "kinds": list(self.kinds),
            "positions": list(self.positions),
            "channels": list(self.channels),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": round(self.duration_s, 3),
            "error": self.error,
            "counts": dict(self.counts),
            "jobs_total": self.jobs_total,
            "jobs_done": self.jobs_done,
            "percent": self.percent,
            "on_disk": self.on_disk,
            "request": dict(self.request),
            "events_url": f"/api/sessions/{self.session_id}/events",
            "artifacts_url": f"/api/sessions/{self.session_id}/artifacts",
        }


class SessionHub:
    """Registry, device lock and thread owner for measurement sessions."""

    def __init__(
        self,
        *,
        runs_dir: str | Path,
        profiles: ProfileStore,
        backend_factory: BackendFactory | str | None = None,
        max_events: int = 512,
        backend: str = "fake",
    ) -> None:
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.profiles = profiles
        self.max_events = int(max_events)
        self.backend_name = backend
        self.backend_factory: BackendFactory | str = (
            "fake" if backend_factory is None else backend_factory
        )
        self._records: dict[str, SessionRecord] = {}
        self._logs: dict[str, ProgressLog] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._options: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._active: str | None = None

    # -- device lock --------------------------------------------------------

    @property
    def active_session(self) -> str | None:
        with self._lock:
            return self._active

    def _acquire_device(self, session_id: str) -> None:
        with self._lock:
            if self._active is not None and self._active != session_id:
                busy = self._records.get(self._active)
                status = busy.status if busy else "running"
                raise ApiError(
                    409,
                    "device_busy",
                    f"the audio device is in use by session {self._active} ({status});"
                    " one measurement runs at a time",
                    details={
                        "active_session": self._active,
                        "active_status": status,
                        "cancel_url": f"/api/sessions/{self._active}/cancel",
                    },
                )
            self._active = session_id

    def _release_device(self, session_id: str) -> None:
        with self._lock:
            if self._active == session_id:
                self._active = None

    # -- registry -----------------------------------------------------------

    def rows(self) -> builtins.list[dict[str, Any]]:
        """Live sessions plus the runs on disk this process has not loaded yet.

        Named ``rows``, not ``list``: a method called ``list`` would shadow the builtin in
        this class's own annotations, which mypy rightly objects to.
        """
        with self._lock:
            records = list(self._records.values())
        known = {record.session_id for record in records}
        for directory in _run_directories(self.runs_dir):
            if directory.name in known:
                continue
            rebuilt = self._from_disk(directory)
            if rebuilt is not None:
                records.append(rebuilt)
        return [record.to_json_dict() for record in sorted(records, key=lambda r: r.created_at)]

    def get(self, session_id: str) -> SessionRecord:
        """The record for a session id (in memory first, then from the run directory)."""
        name = safe_name(session_id, what="session id")
        with self._lock:
            record = self._records.get(name)
        if record is not None:
            return record
        rebuilt = self._from_disk(self.runs_dir / name)
        if rebuilt is None:
            raise ApiError.not_found(f"session {session_id!r}", session_id=session_id)
        with self._lock:
            return self._records.setdefault(name, rebuilt)

    def events(self, session_id: str) -> ProgressLog:
        """The session's event log (a closed, terminal-only log for a run from disk)."""
        with self._lock:
            events = self._logs.get(session_id)
        if events is not None:
            return events
        record = self.get(session_id)
        replay = ProgressLog(capacity=8)
        replay.publish(
            _terminal_event(record.status),
            session_id=record.session_id,
            status=record.status,
            counts=dict(record.counts),
            replayed=True,
            note="the event log lives in the process that ran the session; the journal is"
            " on the session resource",
        )
        replay.close()
        return replay

    def cancel(self, session_id: str) -> SessionRecord:
        """Ask a queued/running session to stop; the runner finishes the current job."""
        record = self.get(session_id)
        with self._lock:
            cancel = self._cancels.get(session_id)
        if cancel is None or record.status not in ACTIVE_STATUSES:
            raise ApiError(
                409,
                "session_not_running",
                f"session {session_id} is {record.status}; only a queued or running"
                " session can be cancelled",
                details={"status": record.status},
            )
        record.status = "cancelling"
        cancel.set()
        log_with_fields(log, "info", "session cancel requested", session_id=session_id)
        return record

    # -- starting -----------------------------------------------------------

    def start(
        self,
        *,
        profile: str | None = None,
        rig: dict[str, Any] | None = None,
        positions: Sequence[str] | None = None,
        channels: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        level_dbfs: float | None = None,
        run_id: str | None = None,
        resume: bool = False,
        request: dict[str, Any] | None = None,
    ) -> SessionRecord:
        """Validate the request, take the device, start the run thread, return the record."""
        resolved_kinds = resolve_kinds(kinds)
        base_rig = self._rig_for(profile, rig)
        selected_channels = base_rig.select_channels(None if not channels else list(channels))
        selected_positions = base_rig.select_positions(None if not positions else list(positions))
        session_id = self._new_session_id(run_id)
        record = SessionRecord(
            session_id=session_id,
            run_id=session_id,
            profile=str(profile or "inline"),
            rig_name=base_rig.name,
            backend=self.backend_name,
            kinds=resolved_kinds,
            positions=tuple(position.name for position in selected_positions),
            channels=tuple(channel.name for channel in selected_channels),
            request=dict(request or {}),
        )
        self._acquire_device(session_id)
        cancel = threading.Event()
        options: dict[str, Any] = {
            "rig": base_rig,
            "positions": None if not positions else list(positions),
            "channels": None if not channels else list(channels),
            "level_dbfs": None if level_dbfs is None else float(level_dbfs),
            "resume": bool(resume),
            "kinds": resolved_kinds,
        }
        with self._lock:
            self._records[session_id] = record
            self._logs[session_id] = ProgressLog(self.max_events)
            self._cancels[session_id] = cancel
            self._options[session_id] = options
        try:
            self._write_record(record)
        except OSError as exc:  # pragma: no cover - a read-only store is a deployment bug
            self._release_device(session_id)
            raise ApiError(500, "store_unwritable", f"cannot write the run store: {exc}") from exc
        thread = threading.Thread(
            target=self._run, args=(session_id, cancel), name=f"minirew-session-{session_id}"
        )
        thread.daemon = True
        with self._lock:
            self._threads[session_id] = thread
        thread.start()
        return record

    def wait(self, session_id: str, timeout: float = 60.0) -> SessionRecord:
        """Join a session's thread (what the tests use instead of sleeping)."""
        with self._lock:
            thread = self._threads.get(session_id)
        if thread is not None:
            thread.join(timeout)
        return self.get(session_id)

    # -- artefacts ----------------------------------------------------------

    def probe_devices(self) -> list[dict[str, Any]]:
        """Ask a freshly opened backend what devices it sees, then close it again.

        ``GET /api/devices``: with the fake backend this is the simulated UMIK-2 and Flex
        HT; with ``--backend alsa`` it is ``sounddevice.query_devices()`` over the real
        card, which is how an operator finds the names to put in a profile.
        """
        context = RunContext(session_id="probe", run_id="probe", root=self.runs_dir)
        backend = self._make_backend(self.profiles.get("default"), context)
        try:
            return [device.to_json_dict() for device in backend.devices()]
        finally:
            with contextlib.suppress(Exception):
                backend.close()

    def store(self, session_id: str) -> MeasurementStore:
        return MeasurementStore.open(self.runs_dir, safe_name(session_id, what="session id"))

    def artifacts(
        self, session_id: str, *, job: str | None = None, kind: str | None = None
    ) -> list[dict[str, Any]]:
        """Every published file of a session, as ``{path, url, size_bytes, media_type}``."""
        record = self.get(session_id)
        kinds = record.kinds if kind is None else resolve_kinds([kind])
        store = self.store(session_id)
        rows: list[dict[str, Any]] = []
        for name in ROOT_ARTIFACTS:
            if (store.path / name).is_file():
                rows.append(self._artifact_row(session_id, store.path, name))
        job_ids = {slug(state.id): state.id for state in store.load_state().values()}
        for directory in sorted(path for path in store.path.iterdir() if path.is_dir()):
            job_id = job_ids.get(directory.name, directory.name)
            if job is not None and job_id != job:
                continue
            for path in sorted(directory.iterdir()):
                if not path.is_file() or not publishes(path.name, kinds):
                    continue
                rows.append(
                    self._artifact_row(
                        session_id,
                        store.path,
                        f"{directory.name}/{path.name}",
                        job=job_id,
                    )
                )
        return rows

    def artifact_path(self, session_id: str, relative: str) -> Path:
        """One artefact's path, jailed to the session directory (404 when it is not there)."""
        self.get(session_id)
        path = resolve_inside(self.runs_dir / safe_name(session_id, what="session id"), relative)
        if not path.is_file():
            raise ApiError.not_found(f"artefact {relative!r} in session {session_id}")
        return path

    def levels(self, session_id: str) -> list[dict[str, Any]]:
        """The per-job level rows (``levels.csv``); empty until the run has produced some."""
        path = self.store(session_id).path / "levels.csv"
        if not path.is_file():
            return []
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            return [{key: _number_or_text(value) for key, value in row.items()} for row in reader]

    def qc(self, session_id: str) -> list[dict[str, Any]]:
        """One QC row per job: the numbers, the verdict and the advice (see :mod:`.quality`).

        Prefer each job's ``meta.json`` - it is written as that job finishes, so a run that
        died half-way still reads back - and fall back to ``levels.csv``, then to the bare
        journal row for a job that never got measured.
        """
        store = self.store(session_id)
        thresholds = QcThresholds.from_mapping(store.manifest().get("rig"))
        by_job = {str(row.get("job")): row for row in self.levels(session_id)}
        rows: list[dict[str, Any]] = []
        for state in store.load_state().values():
            meta: dict[str, Any] | None = None
            meta_path = store.path / slug(state.id) / "meta.json"
            if meta_path.is_file():
                with contextlib.suppress(OSError, json.JSONDecodeError):
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
            rows.append(
                qc_from_journal(
                    state.to_json_dict(),
                    meta=meta,
                    level=by_job.get(state.id),
                    thresholds=thresholds,
                )
            )
        return rows

    def jobs(self, session_id: str) -> list[dict[str, Any]]:
        """The journal's per-job states (status, attempts, warnings, artefact names)."""
        states = self.store(session_id).load_state()
        return [state.to_json_dict() for state in states.values()]

    # -- internals ----------------------------------------------------------

    def _rig_for(self, profile: str | None, rig: dict[str, Any] | None) -> Rig:
        """The rig to measure with: an inline rig object, or a stored profile by name."""
        if rig is not None:
            return self.profiles.validate_mapping("inline", rig)
        return self.profiles.get(profile or "default")

    def _new_session_id(self, requested: str | None) -> str:
        if requested:
            name = safe_name(requested, what="run id")
            if name in self._records or (self.runs_dir / name).exists():
                raise ApiError.conflict(
                    f"session {name!r} already exists (start a new id, or resume it)",
                    session_id=name,
                    resume=True,
                )
            return name
        stamp = iso_now().replace("-", "").replace(":", "").replace("T", "-").replace("+", "Z")[:15]
        candidate = f"run-{stamp}-{uuid.uuid4().hex[:3]}"
        while (self.runs_dir / candidate).exists() or candidate in self._records:
            candidate = f"run-{stamp}-{uuid.uuid4().hex[:3]}"
        return candidate

    def _from_disk(self, directory: Path) -> SessionRecord | None:
        """Rebuild a record from a run directory (after a restart, or for a CLI run)."""
        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        api: dict[str, Any] = {}
        api_path = directory / API_RECORD
        if api_path.is_file():
            try:
                api = json.loads(api_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                api = {}
        states = MeasurementStore.open(directory.parent, directory.name).load_state()
        counts: dict[str, int] = {}
        for state in states.values():
            counts[state.status] = counts.get(state.status, 0) + 1
        rig_data = manifest.get("rig") or {}
        return SessionRecord(
            session_id=directory.name,
            run_id=directory.name,
            profile=str(api.get("profile", "unknown")),
            rig_name=str(rig_data.get("name", "")),
            backend=str(manifest.get("backend", "")),
            kinds=tuple(api.get("kinds", DEFAULT_KINDS)),
            positions=tuple(manifest.get("requested_positions", ())),
            channels=tuple(manifest.get("requested_channels", ())),
            status=_disk_status(counts),
            created_at=str(manifest.get("created_at") or api.get("created_at") or ""),
            started_at=api.get("started_at"),
            finished_at=api.get("finished_at"),
            counts=counts,
            jobs_total=len(states),
            jobs_done=counts.get("done", 0) + counts.get("skipped", 0),
            duration_s=float(api.get("duration_s", 0.0) or 0.0),
            error=None,
            request=dict(api.get("request") or {}),
            on_disk=True,
        )

    def _write_record(self, record: SessionRecord) -> None:
        """Write ``api.json`` into the run directory before the run touches it.

        Deliberately a separate file from ``manifest.json``: the measurement code owns the
        manifest (and a test owns its schema), while this is the API's own bookkeeping -
        the profile name, the kinds and the request body verbatim.
        """
        directory = self.runs_dir / record.run_id
        directory.mkdir(parents=True, exist_ok=True)
        _write_json(
            directory / API_RECORD,
            {
                "session_id": record.session_id,
                "profile": record.profile,
                "kinds": list(record.kinds),
                "created_at": record.created_at,
                "request": record.request,
                "backend": self.backend_name,
            },
        )

    def _make_backend(self, rig: Rig, context: RunContext) -> AudioBackend:
        if isinstance(self.backend_factory, str):
            return backend_for(self.backend_factory, rig)
        return self.backend_factory(rig, context)

    def _artifact_row(
        self, session_id: str, base: Path, relative: str, *, job: str | None = None
    ) -> dict[str, Any]:
        """One artefact row: where it is, what it is, and how to ask for it.

        ``job`` is the journal's job id (``L@mlp``) rather than the directory name it was
        slugged into (``l-mlp``): clients filter on the id they saw in the session resource.
        """
        row = describe_file(base, base / relative)
        row["url"] = f"/api/sessions/{session_id}/artifacts/{row['path']}"
        row["session_id"] = session_id
        if job is None and "/" not in row["path"]:
            return row  # a session-root file belongs to the run, not to one job
        row["job"] = job if job is not None else row["path"].split("/", 1)[0]
        return row

    # -- the worker thread --------------------------------------------------

    def _run(self, session_id: str, cancel: threading.Event) -> None:
        """Run one session to the end: publish, record, and never let a thread die loudly."""
        record = self._records[session_id]
        events = self._logs[session_id]
        options = self._options[session_id]
        timer = Duration.start()
        terminal = "session_failed"
        try:
            rig = rig_for_kinds(options["rig"], options["kinds"])
            context = RunContext(
                session_id=session_id,
                run_id=record.run_id,
                root=self.runs_dir,
                kinds=options["kinds"],
                cancel=cancel,
                publish=lambda *a, **k: events.publish(*a, **k),
            )
            backend = self._make_backend(rig, context)
            record.status = "running"
            record.started_at = iso_now()
            session = MeasurementSession(
                rig,
                backend,
                root=self.runs_dir,
                run_id=record.run_id,
                resume=bool(options["resume"]),
                channels=options["channels"],
                positions=options["positions"],
                level_dbfs=options["level_dbfs"],
                progress=progress_hook(record, events, session_id, cancel, rig=rig),
            )
            jobs = session.plan()
            record.jobs_total = len(jobs)
            events.publish(
                "session_started",
                session_id=session_id,
                run_id=record.run_id,
                jobs=[job.id for job in jobs],
                jobs_total=len(jobs),
                kinds=list(record.kinds),
                backend=str(session.backend_name),
                profile=record.profile,
            )
            log_with_fields(log, "info", "session started", session_id=session_id, jobs=len(jobs))
            report = session.run()
            record.counts = dict(report.counts)
            record.jobs_done = report.counts.get("done", 0) + report.counts.get("skipped", 0)
            if cancel.is_set():
                reset_cancelled_jobs(session.store)
                record.counts = _journal_counts(session.store)
                record.jobs_done = 0
                record.status = "cancelled"
                terminal = "session_cancelled"
            elif report.ok:
                record.status = "completed"
                terminal = "session_completed"
            elif record.jobs_done:
                record.status = "completed_with_errors"
                terminal = "session_completed_with_errors"
            else:
                record.status = "failed"
            record.error = _failure_note(report)
            write_levels_csv(session.store, report)
            events.publish(
                terminal,
                session_id=session_id,
                status=record.status,
                counts=dict(record.counts),
                duration_s=round(timer.seconds, 3),
                ok=report.ok and not cancel.is_set(),
                warnings=list(report.warnings),
                error=record.error,
            )
            log_with_fields(
                log,
                "info",
                f"session {record.status}",
                session_id=session_id,
                status=record.status,
                counts=dict(record.counts),
                duration_s=round(timer.seconds, 3),
            )
        except SessionCancelled as exc:
            # The cancel hook is checked in the progress callback, which the session calls
            # *outside* its per-job try, so a cancel can also leave run() this way. Same
            # verdict, and the journal says what it really holds instead of a bare count.
            record.status = "cancelled"
            if session is not None:
                reset_cancelled_jobs(session.store)
                record.counts = _journal_counts(session.store)
            events.publish(
                "session_cancelled",
                session_id=session_id,
                status="cancelled",
                counts=dict(record.counts),
                error=str(exc),
            )
        except (MinirewError, OSError) as exc:
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            log.error("session %s failed: %s", session_id, exc, exc_info=True)
            events.publish(
                "session_failed",
                session_id=session_id,
                status="failed",
                error=record.error,
                counts=dict(record.counts),
            )
        except Exception as exc:  # noqa: BLE001 - the thread must end, not scream
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            log.error("session %s crashed: %s", session_id, exc, exc_info=True)
            events.publish(
                "session_failed",
                session_id=session_id,
                status="failed",
                error=record.error,
                counts=dict(record.counts),
            )
        finally:
            record.duration_s = timer.seconds
            record.finished_at = iso_now()
            _finish_record(self.runs_dir / record.run_id, record, timer.seconds)
            events.close()
            self._release_device(session_id)


# ---------------------------------------------------------------------------------
# module helpers (pure enough to unit-test on their own)
# ---------------------------------------------------------------------------------


def progress_hook(
    record: SessionRecord,
    events: ProgressLog,
    session_id: str,
    cancel: threading.Event,
    *,
    rig: Rig | None = None,
) -> Callable[..., None]:
    """The hook handed to ``MeasurementSession``: republish, count, and honour cancel.

    Raising :class:`~minirew.errors.SessionCancelled` here is what stops the loop: the
    session catches per-job failures itself, so every remaining job fails immediately
    without touching the audio path, and the journal is repaired afterwards.

    Each finished job also gets its QC verdict attached (``qc`` on the event) - the same
    sentence :func:`minirew.server.quality` writes for the journal, so the row a browser
    paints while the sweep is running and the row it paints after a refresh cannot disagree.
    ``rig`` supplies the thresholds (``min_snr_db``, ``clip_retry_step_db``) the judgement uses.
    """
    thresholds = QcThresholds.from_mapping(None if rig is None else rig.to_json_dict())

    def progress(event: str, **info: Any) -> None:
        if cancel.is_set():
            raise SessionCancelled("cancelled through the control API")
        name = JOB_EVENTS.get(str(event), str(event))
        if name in QC_EVENTS:
            info = dict(info)
            info["qc"] = qc_from_event(info, thresholds=thresholds, status=QC_EVENTS[name])
        events.publish(name, session_id=session_id, **info)
        if name in ("job_done", "job_failed", "job_skipped"):
            record.jobs_done += 1
            events.publish(
                "progress",
                session_id=session_id,
                job=info.get("job"),
                jobs_done=record.jobs_done,
                jobs_total=record.jobs_total,
                percent=record.percent,
            )

    return progress


def _terminal_event(status: str) -> str:
    return {
        "completed": "session_completed",
        "completed_with_errors": "session_completed_with_errors",
        "failed": "session_failed",
        "cancelled": "session_cancelled",
        "interrupted": "session_failed",
    }.get(status, "session_completed")


def _disk_status(counts: dict[str, int]) -> str:
    """The status a run directory implies (no live process to ask)."""
    total = sum(counts.values())
    if total == 0:
        return "interrupted"
    failed = counts.get("failed", 0)
    if counts.get("pending", 0) or counts.get("running", 0):
        return "interrupted"
    if failed and failed == total:
        return "failed"
    return "completed_with_errors" if failed else "completed"


def _run_directories(root: Path) -> list[Path]:
    """Run directories under ``root`` (those that carry a manifest)."""
    if not root.is_dir():
        return []
    return [
        path
        for path in sorted(root.iterdir())
        if path.is_dir() and (path / "manifest.json").is_file()
    ]


def _journal_counts(store: MeasurementStore) -> dict[str, int]:
    """Status counts read back from the journal (what a cancelled run actually holds)."""
    counts: dict[str, int] = {}
    for state in store.load_state().values():
        counts[state.status] = counts.get(state.status, 0) + 1
    return counts


def reset_cancelled_jobs(store: MeasurementStore) -> None:
    """Make the journal honest after a cancel, so a resume re-measures exactly what never ran.

    Two shapes have to be repaired: the jobs the cancel failed (the session's progress hook
    raises for every job after the first), and the job that was in flight when the cancel
    arrived - the measurement loop leaves that one at ``running``, because it is not
    preemptible. Both become ``pending``: that is what they mean now, and what ``resume``
    expects to find.
    """
    states = store.load_state()
    changed = False
    for state in states.values():
        cancelled = state.status == "failed" and "SessionCancelled" in (state.error or "")
        interrupted = state.status == "running"
        if cancelled or interrupted:
            state.status = "pending"
            state.error = None
            state.updated_at = iso_now()
            changed = True
    if changed:
        store.save_state(states)


def _failure_note(report: Any) -> str | None:
    """One line naming everything that failed (the journal carries the details)."""
    notes = [f"{job.id}: {job.error}" for job in report.failed if job.error]
    return "; ".join(notes) or None


def write_levels_csv(store: MeasurementStore, report: Any) -> None:
    """``levels.csv``: one row per job - what the SPL meter said, and what went wrong."""
    columns = [
        "job",
        "channel",
        "group",
        "position",
        "status",
        "spl_db",
        "target_db",
        "error_db",
        "peak_dbfs",
        "arrival_ms",
        "snr_db",
        "clipped",
        "clip_retries",
        "notes",
    ]
    with (store.path / "levels.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for measurement in report.measurements:
            spl = measurement.spl
            writer.writerow(
                [
                    measurement.job.id,
                    measurement.channel,
                    measurement.group or "",
                    measurement.position,
                    "done",
                    f"{spl.spl_db:.2f}",
                    "" if spl.target_db is None else f"{spl.target_db:.2f}",
                    "" if spl.error_db is None else f"{spl.error_db:+.2f}",
                    f"{measurement.ir.peak_dbfs:.2f}",
                    f"{measurement.ir.arrival_ms:.4f}",
                    "" if measurement.ir.snr_db is None else f"{measurement.ir.snr_db:.2f}",
                    int(measurement.clipped),
                    measurement.clip_retries,
                    "; ".join(measurement.warnings),
                ]
            )
        for state in report.jobs:
            if state.status == "done":
                continue
            writer.writerow(
                [
                    state.id,
                    state.channel,
                    state.group or "",
                    state.position,
                    state.status,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    state.error or "",
                ]
            )


def rig_for_kinds(rig: Rig, kinds: Sequence[str]) -> Rig:
    """The rig to run with: a short probe sweep when the session only wants levels."""
    if "ir" in kinds or "sweep" in kinds:
        return rig
    probe = copy.deepcopy(rig)
    for channel in probe.channels:
        spec = channel.default_sweep()
        channel.sweep = replace(spec, duration_s=min(float(spec.duration_s), LEVEL_PROBE_S))
    probe.validate()
    return probe


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


def _finish_record(directory: Path, record: SessionRecord, duration_s: float) -> None:
    """Add the finished run's timing to ``api.json`` (provenance, not live state)."""
    path = directory / API_RECORD
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except json.JSONDecodeError:
        payload = {}
    payload.update(
        {
            "status": record.status,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "duration_s": round(duration_s, 3),
            "counts": dict(record.counts),
            "error": record.error,
        }
    )
    _write_json(path, payload)


def _number_or_text(value: Any) -> Any:
    """CSV cells are strings; turn the numeric ones back into numbers for the JSON body."""
    text = "" if value is None else str(value)
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return text


__all__ = [
    "ACTIVE_STATUSES",
    "API_RECORD",
    "DEFAULT_KINDS",
    "JOB_EVENTS",
    "LEVEL_PROBE_S",
    "MEASUREMENT_KINDS",
    "QC_EVENTS",
    "ROOT_ARTIFACTS",
    "SESSION_STATUSES",
    "BackendFactory",
    "RunContext",
    "SessionHub",
    "SessionRecord",
    "progress_hook",
    "publishes",
    "reset_cancelled_jobs",
    "rig_for_kinds",
    "resolve_kinds",
    "write_levels_csv",
]
