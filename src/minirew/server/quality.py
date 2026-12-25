"""The QC readout: what one sweep says, and what the operator should do about it.

A sweep is not "done" just because a job finished.  The web UI (``mini-pep.2``) has to say,
next to every row and *while the run is still going*, whether the capture is usable, and if
it is not, what to do about it: play it quieter, play it hotter, fix the trim, check the
cable.  That judgement is one function here rather than three (the SSE event, the run
journal and the plot endpoint all describe the same job), and it is deliberately the same
vocabulary the CLI prints in ``minirew summary``:

===========================  ==========================================================
``ok``                        measured, on target, above the noise floor
``clipped``                   the capture hit full scale - replay quieter
``low-snr``                   the sweep barely beat the room's noise floor - replay hotter
``no-signal``                 nothing came back at all - muted output, wrong wire, dead amp
``off-level``                 usable, but far from the channel's SPL target - trim it
``failed`` / ``skipped``      the job did not produce a measurement at all
===========================  ==========================================================

The thresholds are the rig's own (``min_snr_db``, ``clip_retry_step_db``) so the advice
matches what the measurement loop would have done by itself; the two invented here
(:data:`NO_SIGNAL_DBFS`, :data:`LEVEL_TOLERANCE_DB`) are stated below with their reasons.
"""

from __future__ import annotations

import contextlib
import csv
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..util import iso_now, slug, write_json

#: A capture quieter than this has no measurement in it: the fake backend's silent rooms and
#: a muted output both land around -120 dBFS, and a real room's own noise floor through a
#: deconvolution is rarely above -70.  -60 is comfortably below any working channel.
NO_SIGNAL_DBFS = -60.0
#: How far a measurement may sit from its SPL target before the readout calls it off-level.
#: 3 dB is the smallest level difference an ear reliably notices, so a bigger error is worth
#: a mention and a smaller one is not worth the noise.
LEVEL_TOLERANCE_DB = 3.0
#: Suggestions never leave the sweep level outside this window: below -40 dBFS a sweep is
#: inaudible over a room's noise, at 0 dBFS there is no headroom left for the DAC.
LEVEL_FLOOR_DBFS = -40.0
LEVEL_CEILING_DBFS = 0.0
#: The verdicts a job can carry, in legend order.
QC_VERDICTS = (
    "pending",
    "running",
    "ok",
    "clipped",
    "low-snr",
    "no-signal",
    "off-level",
    "failed",
    "skipped",
)
#: The QC table written next to a run's numbers, so a shell loop can read the verdicts
#: without asking the API (``minirew measure`` and the session runner both write it).
VERDICTS_FILE = "verdicts.json"
#: What a verification record calls itself, so a reader can tell it from a plan.
VERDICTS_SCHEMA = "minirew-qc/1"
#: Statuses that pass through to the verdict unchanged (no measurement to judge).
_STATUS_VERDICTS = {
    "pending": "pending",
    "running": "running",
    "failed": "failed",
    "skipped": "skipped",
}


@dataclass(frozen=True)
class QcThresholds:
    """The numbers the verdict is judged against (defaults: the reference rig's)."""

    min_snr_db: float = 20.0
    clip_retry_step_db: float = 6.0
    max_clip_retries: int = 2
    no_signal_dbfs: float = NO_SIGNAL_DBFS
    level_tolerance_db: float = LEVEL_TOLERANCE_DB
    level_floor_dbfs: float = LEVEL_FLOOR_DBFS
    level_ceiling_dbfs: float = LEVEL_CEILING_DBFS

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> QcThresholds:
        """Thresholds out of a rig document (a run manifest's ``rig`` mapping).

        Each field is coerced on its own and a nonsense value is skipped rather than
        inherited: a hand-edited manifest should cost the reader one default, not the
        whole readout.
        """
        if not data:
            return cls()
        values: dict[str, Any] = {}
        for name in cls.__dataclass_fields__:
            raw = data.get(name)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                values[name] = int(raw) if name == "max_clip_retries" else float(raw)
            except (TypeError, ValueError):
                continue
        return cls(**values)


def number(value: Any) -> float | None:
    """``float`` for anything that is a number, ``None`` for blanks and non-numbers."""
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
    except Exception:  # pragma: no cover - defensive: a stranger's CSV cell
        return None
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def verdict_for(
    *,
    status: str = "done",
    clipped: bool = False,
    peak_dbfs: float | None = None,
    snr_db: float | None = None,
    spl_db: float | None = None,
    target_db: float | None = None,
    thresholds: QcThresholds | None = None,
) -> str:
    """One word for whether this capture is usable (see the module docstring).

    Order matters and is the order of consequences: a clipped capture is invalid whatever
    its SNR, an absent signal has no SNR worth quoting, and only after those is a reading
    judged against the level target.
    """
    limits = thresholds or QcThresholds()
    if status in _STATUS_VERDICTS:
        return _STATUS_VERDICTS[status]
    if clipped:
        return "clipped"
    if peak_dbfs is None or peak_dbfs < limits.no_signal_dbfs:
        return "no-signal"
    if snr_db is not None and snr_db < limits.min_snr_db:
        return "low-snr"
    if (
        spl_db is not None
        and target_db is not None
        and abs(spl_db - target_db) > limits.level_tolerance_db
    ):
        return "off-level"
    return "ok"


def suggestion_for(
    verdict: str,
    *,
    level_dbfs: float | None = None,
    error_db: float | None = None,
    thresholds: QcThresholds | None = None,
) -> tuple[str, float | None]:
    """``(advice, suggested play level dBFS)`` for a verdict - the retry the UI offers.

    The level suggestions are the rig's own clip-retry step, applied in the direction the
    problem points: quieter when the capture clipped, hotter when it did not arrive or
    drowned in noise.  ``None`` means "there is no level that fixes this".
    """
    limits = thresholds or QcThresholds()
    step = float(limits.clip_retry_step_db)
    level = number(level_dbfs)
    quieter = _clamped(level, -step, limits)
    hotter = _clamped(level, +step, limits)
    if verdict == "clipped":
        note = f"replay {step:g} dB quieter"
        if level is None or quieter is None:  # pragma: no cover - a job with no play level
            return note, None
        if abs(quieter - level) < 1e-9:
            return note + f" (already at the {limits.level_floor_dbfs:g} dBFS floor)", quieter
        return note + f" (play at {quieter:g} dBFS)", quieter
    if verdict == "no-signal":
        return (
            "nothing measured: is the output unmuted and wired to this speaker?"
            + ("" if hotter is None else f" - or retry hotter, at {hotter:g} dBFS"),
            hotter,
        )
    if verdict == "low-snr":
        return (
            "the sweep is barely above the noise floor: quiet the room, close the window,"
            + ("" if hotter is None else f" or retry at {hotter:g} dBFS"),
            hotter,
        )
    if verdict == "off-level":
        trim = "" if error_db is None else f"{-error_db:+.1f} dB"
        return (f"trim this channel at the Flex HT ({trim}) and re-measure", None)
    if verdict == "failed":
        return "read the error, then check the cable and the output routing and retry", None
    if verdict == "skipped":
        return "this output is not present on the backend - check the rig's output number", None
    return "", None


def qc_row(
    *,
    job: str,
    channel: str = "",
    position: str = "",
    status: str = "done",
    spl_db: float | None = None,
    target_db: float | None = None,
    peak_dbfs: float | None = None,
    snr_db: float | None = None,
    arrival_ms: float | None = None,
    noise_floor_dbfs: float | None = None,
    clipped: bool = False,
    clip_retries: int = 0,
    play_level_dbfs: float | None = None,
    warnings: list[str] | None = None,
    error: str | None = None,
    thresholds: QcThresholds | None = None,
) -> dict[str, Any]:
    """One job's QC row: the numbers, the verdict and the advice, in API vocabulary.

    This is what ``GET /api/sessions/{id}`` returns in ``qc``, and what the SSE
    ``job_done`` event carries, so a live row and a re-read row are the same shape.
    """
    limits = thresholds or QcThresholds()
    error_db = None if spl_db is None or target_db is None else round(spl_db - target_db, 2)
    verdict = verdict_for(
        status=status,
        clipped=clipped,
        peak_dbfs=peak_dbfs,
        snr_db=snr_db,
        spl_db=spl_db,
        target_db=target_db,
        thresholds=limits,
    )
    note, suggested_level = suggestion_for(
        verdict,
        level_dbfs=play_level_dbfs,
        error_db=error_db,
        thresholds=limits,
    )
    return {
        "job": job,
        "channel": channel,
        "position": position,
        "status": status,
        "verdict": verdict,
        "note": note,
        "suggested_level_dbfs": suggested_level,
        "spl_db": spl_db,
        "target_db": target_db,
        "error_db": error_db,
        "peak_dbfs": peak_dbfs,
        "snr_db": snr_db,
        "arrival_ms": arrival_ms,
        "noise_floor_dbfs": noise_floor_dbfs,
        "clipped": bool(clipped),
        "clip_retries": int(clip_retries or 0),
        "play_level_dbfs": play_level_dbfs,
        "warnings": list(warnings or []),
        "error": error,
    }


def qc_from_measurement(meta: Mapping[str, Any], *, thresholds: QcThresholds | None = None) -> dict:
    """QC row for a stored job out of its ``meta.json`` (see :func:`minirew.session`)."""
    spl = meta.get("spl") or {}
    impulse = meta.get("impulse") or {}
    return qc_row(
        job=f"{meta.get('channel', '')}@{meta.get('position', '')}",
        channel=str(meta.get("channel", "")),
        position=str(meta.get("position", "")),
        status="done",
        spl_db=number(spl.get("spl_db")),
        target_db=number(spl.get("target_db")),
        peak_dbfs=number(impulse.get("peak_dbfs")),
        snr_db=number(impulse.get("snr_db")),
        arrival_ms=number(impulse.get("arrival_ms")),
        noise_floor_dbfs=number(impulse.get("noise_floor_dbfs")),
        clipped=bool(meta.get("clipped")),
        clip_retries=int(meta.get("clip_retries") or 0),
        play_level_dbfs=number(meta.get("play_level_dbfs")),
        warnings=[str(w) for w in (meta.get("warnings") or [])],
        thresholds=thresholds,
    )


def qc_from_event(
    info: Mapping[str, Any],
    *,
    thresholds: QcThresholds | None = None,
    status: str = "done",
) -> dict:
    """QC row for a live job, out of the fields a ``job_done``/``job_failed`` event carries.

    :func:`minirew.session` publishes the numbers; this turns them into the verdict, so the
    UI does not have a second copy of the rules to drift away from.
    """
    return qc_row(
        job=str(info.get("job") or ""),
        channel=str(info.get("channel") or _channel_of(str(info.get("job") or ""))),
        position=str(info.get("position") or _position_of(str(info.get("job") or ""))),
        status=status,
        spl_db=number(info.get("spl")),
        target_db=number(info.get("target_db")),
        peak_dbfs=number(info.get("peak_dbfs")),
        snr_db=number(info.get("snr_db")),
        arrival_ms=number(info.get("arrival_ms")),
        noise_floor_dbfs=number(info.get("noise_floor_dbfs")),
        clipped=bool(info.get("clipped")),
        clip_retries=int(info.get("retries") or info.get("clip_retries") or 0),
        play_level_dbfs=number(info.get("level_dbfs")),
        warnings=[str(w) for w in (info.get("warnings") or [])],
        error=None if info.get("error") is None else str(info.get("error")),
        thresholds=thresholds,
    )


def qc_from_journal(
    state: Mapping[str, Any],
    *,
    meta: Mapping[str, Any] | None = None,
    level: Mapping[str, Any] | None = None,
    thresholds: QcThresholds | None = None,
) -> dict:
    """QC row for a job the journal knows about, preferring its ``meta.json``.

    A finished run has a ``meta.json`` per job (written as each job completes, which is why
    a run that died half-way still reads back); a run that never got that far has
    ``levels.csv`` at best, and a job that never ran has only its journal row.
    """
    if meta:
        row = qc_from_measurement(meta, thresholds=thresholds)
        row["job"] = str(state.get("id") or row["job"])
        row["kind"] = str(state.get("kind") or meta.get("kind") or "")
        row["artifacts"] = list(state.get("artifacts") or [])
        if not row["warnings"] and state.get("warnings"):
            # An older journal kept the warnings on the job row instead of the measurement.
            row["warnings"] = [str(w) for w in state["warnings"]]
        return row
    row = qc_row(
        job=str(state.get("id") or ""),
        channel=str(state.get("channel") or ""),
        position=str(state.get("position") or ""),
        status=str(state.get("status") or "pending"),
        spl_db=number((level or {}).get("spl_db")),
        target_db=number((level or {}).get("target_db")),
        peak_dbfs=number((level or {}).get("peak_dbfs")),
        snr_db=number((level or {}).get("snr_db")),
        arrival_ms=number((level or {}).get("arrival_ms")),
        clipped=bool(number((level or {}).get("clipped"))),
        clip_retries=int(number((level or {}).get("clip_retries")) or 0),
        play_level_dbfs=number(state.get("play_level_dbfs")),
        warnings=[str(w) for w in (state.get("warnings") or [])],
        error=None if state.get("error") is None else str(state.get("error")),
        thresholds=thresholds,
    )
    row["kind"] = str(state.get("kind") or "")
    row["artifacts"] = list(state.get("artifacts") or [])
    return row


def levels_rows(store: Any) -> list[dict[str, Any]]:
    """One run's ``levels.csv`` as rows (``[]`` before the meter has said anything)."""
    path = Path(store.path) / "levels.csv"
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return [{key: _cell(value) for key, value in row.items()} for row in csv.DictReader(handle)]


def qc_rows_for(store: Any, thresholds: QcThresholds | None = None) -> list[dict[str, Any]]:
    """One QC row per job of a run directory, read from what is on disk.

    Shared by :meth:`minirew.server.runner.SessionHub.qc` and ``minirew quality-checks``
    (``mini-pep.6``) so a verdict cannot depend on which side was asked.  Prefer each job's
    ``meta.json`` - it is written as that job finishes, so a run that died half-way still
    reads back - then fall back to ``levels.csv``, then to the bare journal row for a job
    that never got measured.
    """
    limits = thresholds or QcThresholds.from_mapping(store.manifest().get("rig"))
    by_job = {str(row.get("job")): row for row in levels_rows(store)}
    rows: list[dict[str, Any]] = []
    for state in store.load_state().values():
        meta: dict[str, Any] | None = None
        meta_path = Path(store.path) / slug(state.id) / "meta.json"
        if meta_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
        rows.append(
            qc_from_journal(
                state.to_json_dict(),
                meta=meta,
                level=by_job.get(state.id),
                thresholds=limits,
            )
        )
    return rows


def _cell(value: Any) -> Any:
    """A CSV cell as a number when it is one, a string when it is not, ``None`` when blank."""
    text = "" if value is None else str(value)
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return text


#: The verdicts that mean "this measurement is usable", whatever the operator's own
#: ``--allow`` list adds.  ``pending``/``running`` are deliberately absent: a QC gate that
#: passes on a job that has not been measured is not a gate.
OK_VERDICTS = ("ok",)


def qc_summary(
    rows: Iterable[Mapping[str, Any]], *, allowed: Iterable[str] = OK_VERDICTS
) -> dict[str, Any]:
    """One block that says whether a run passed QC, and which jobs said otherwise.

    This is the exit code of :func:`minirew.cli.cmd_quality_checks` and the ``ok`` field of
    ``GET /api/quality-checks``, in one place so the CLI and the API cannot disagree about
    what "passed" means.  ``allowed`` is the operator's own exemption list
    (``--allow off-level`` when a sub is deliberately trim-limited).
    """
    counts: dict[str, int] = {}
    bad: list[dict[str, Any]] = []
    allow = {str(v) for v in allowed} | set(OK_VERDICTS)
    for row in rows:
        verdict = str(row.get("verdict") or "unknown")
        counts[verdict] = counts.get(verdict, 0) + 1
        if verdict not in allow:
            bad.append(
                {
                    "job": row.get("job"),
                    "channel": row.get("channel"),
                    "position": row.get("position"),
                    "verdict": verdict,
                    "note": row.get("note") or row.get("error") or "",
                }
            )
    return {"counts": counts, "ok": not bad, "failed": bad, "allowed": sorted(allow)}


def verdicts_payload(
    run_id: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    thresholds: QcThresholds | None = None,
) -> dict[str, Any]:
    """The QC table as a document (``verdicts.json``): rows, thresholds and the verdict."""
    materialised = list(rows)
    return {
        "schema": VERDICTS_SCHEMA,
        "run_id": run_id,
        "generated_at": iso_now(),
        "ok": qc_summary(materialised)["ok"],
        "thresholds": asdict(thresholds or QcThresholds()),
        "count": len(materialised),
        "checks": materialised,
    }


def write_verdicts(
    directory: str | Path,
    run_id: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    thresholds: QcThresholds | None = None,
) -> Path:
    """Write ``<run>/verdicts.json`` (the QC table, next to ``summary.json``)."""
    path = Path(directory) / VERDICTS_FILE
    return write_json(path, verdicts_payload(run_id, rows, thresholds=thresholds))


def read_verdicts(directory: str | Path) -> dict[str, Any] | None:
    """A run's stored ``verdicts.json``, or ``None`` when it has none (never raises)."""
    path = Path(directory) / VERDICTS_FILE
    if not path.is_file():
        return None
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    return None


def _clamped(level: float | None, delta_db: float, limits: QcThresholds) -> float | None:
    """``level + delta_db``, kept inside the usable play-level window (``None`` if no level)."""
    if level is None:
        return None
    return round(
        min(
            max(float(level) + float(delta_db), limits.level_floor_dbfs), limits.level_ceiling_dbfs
        ),
        2,
    )


def _channel_of(job_id: str) -> str:
    return job_id.partition("@")[0]


def _position_of(job_id: str) -> str:
    _, _, rest = job_id.partition("@")
    return rest


__all__ = [
    "OK_VERDICTS",
    "VERDICTS_FILE",
    "VERDICTS_SCHEMA",
    "LEVEL_CEILING_DBFS",
    "LEVEL_FLOOR_DBFS",
    "LEVEL_TOLERANCE_DB",
    "NO_SIGNAL_DBFS",
    "QC_VERDICTS",
    "QcThresholds",
    "levels_rows",
    "number",
    "qc_from_event",
    "qc_from_journal",
    "qc_from_measurement",
    "qc_row",
    "qc_rows_for",
    "qc_summary",
    "read_verdicts",
    "suggestion_for",
    "verdict_for",
    "verdicts_payload",
    "write_verdicts",
]
