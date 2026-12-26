"""Diff two stored measurements or two plans: the history view that finds the fault.

A list of sessions is only useful because two of them can be compared.  The question the web
console has to answer (``mini-pep.4``) is *"what changed between last month and today?"*, and
in a loudspeakers-and-rooms world that question has three kinds of answer, all of which show
up as a small set of numbers:

* **a speaker moved** - its arrival time and its level both shift, and the response is the
  same shape in the wrong place;
* **a driver is dying** (or an amp channel is) - the level drops and the top end goes first,
  so the level delta and the spectral deviation disagree;
* **the room changed** - a chair came back, a door closed: the deviation is broad and low.

So the diff reports *level*, *arrival* and *spectral deviation* per job, never one blended
score, and gives each job a verdict of ``same`` / ``drift`` / ``changed`` from the three
tolerances below.  Nothing here re-fits or re-smooths anything: the numbers come from the
files the measurement already wrote (``meta.json`` and the smoothed ``fr_1-6.csv``), which is
what makes a comparison of a run from last month honest - it is read the same way it was read
then.

Plans are diffed the same way, in their own vocabulary: which filters moved, which appeared,
which disappeared, and how the totals moved.  That is the difference between "the optimiser
gave me a different answer" and "the room needed a different answer".
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from .util import SOUND_SPEED_M_S, format_table

#: Smoothing band the spectral diff reads when the caller does not pick one (the plan's band too).
DEFAULT_BAND = "1/6"
#: Below these, a job is the same measurement again (within the noise of a repeat sweep).
LEVEL_TOLERANCE_DB = 1.0
DELAY_TOLERANCE_MS = 0.5
SPECTRAL_TOLERANCE_DB = 3.0
#: Above these, something is wrong rather than merely different: call it out.
LEVEL_BREAK_DB = 4.0
DELAY_BREAK_MS = 2.0
SPECTRAL_BREAK_DB = 8.0
#: The verdicts a diff row can carry, best to worst.
DIFF_VERDICTS = ("same", "drift", "changed", "missing")
#: How a UI colours them.
DIFF_VERDICT_KINDS = {"same": "ok", "drift": "warn", "changed": "bad", "missing": "warn"}
#: A plan filter counts as "the same filter" when its centre is within this fraction of its
#: frequency (or this many Hz, whichever is wider) and its gain moved by less than the tolerance.
FILTER_TOLERANCE_FRACTION = 0.05
FILTER_TOLERANCE_HZ = 3.0
FILTER_GAIN_TOLERANCE_DB = 0.5
#: Plan totals are compared with this slack (they are sums of rounded biquad gains).
PLAN_TOTAL_TOLERANCE_DB = 0.5


# ---------------------------------------------------------------------------------
# reading a run back
# ---------------------------------------------------------------------------------


def read_json(path: Path) -> dict[str, Any]:
    """A JSON object, or ``{}`` when the file is missing or broken (a diff degrades, never throws)."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def job_directories(run_dir: str | Path) -> list[Path]:
    """A run's per-job directories (the ones with a ``meta.json``)."""
    run_dir = Path(run_dir)
    return (
        sorted(
            path for path in run_dir.iterdir() if path.is_dir() and (path / "meta.json").is_file()
        )
        if run_dir.is_dir()
        else []
    )


def band_filename(band: str | None) -> str:
    """``1/6`` -> ``fr_1-6.csv`` (the name :meth:`minirew.session.MeasurementStore` writes)."""
    if not band:
        return "fr.csv"
    return f"fr_{str(band).replace('/', '-')}.csv"


def read_curve(path: Path) -> tuple[np.ndarray, np.ndarray] | None:
    """``(freqs, magnitude_db)`` from one of the run's response CSVs."""
    if not path.is_file():
        return None
    freqs: list[float] = []
    mags: list[float] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "freq", "Freq")):
            continue
        parts = [token for token in line.replace(",", " ").split() if token]
        if len(parts) < 2:
            continue
        try:
            freqs.append(float(parts[0]))
            mags.append(float(parts[1]))
        except ValueError:
            continue
    if len(freqs) < 3:
        return None
    order = np.argsort(np.asarray(freqs))
    return np.asarray(freqs)[order], np.asarray(mags)[order]


def job_facts(run_dir: str | Path, *, band: str | None = DEFAULT_BAND) -> dict[str, dict[str, Any]]:
    """``{job_id: facts}`` for one run - everything the diff needs, read from disk.

    Facts are the measurement's own numbers (no re-analysis), plus the distance the arrival
    time implies: that is the number that catches a speaker that has been nudged.
    """
    run_dir = Path(run_dir)
    out: dict[str, dict[str, Any]] = {}
    for directory in job_directories(run_dir):
        meta = read_json(directory / "meta.json")
        impulse = meta.get("impulse") or {}
        spl = meta.get("spl") or {}
        samplerate = float(meta.get("samplerate") or 0.0) or None
        flight = impulse.get("flight_samples")
        arrival_ms = impulse.get("arrival_ms")
        distance_m = None
        if flight is not None and samplerate:
            distance_m = float(flight) / float(samplerate) * SOUND_SPEED_M_S
        elif arrival_ms is not None:
            distance_m = float(arrival_ms) / 1000.0 * SOUND_SPEED_M_S
        job_id = f"{meta.get('channel')}@{meta.get('position')}"
        curve = read_curve(directory / band_filename(band)) or read_curve(directory / "fr.csv")
        out[job_id] = {
            "job": job_id,
            "channel": meta.get("channel"),
            "position": meta.get("position"),
            "kind": meta.get("kind") or "",
            "group": meta.get("group") or "",
            "spl_db": _round(spl.get("spl_db")),
            "spl_target_db": _round(spl.get("target_db")),
            "spl_error_db": _round(spl.get("error_db")),
            "peak_dbfs": _round(impulse.get("peak_dbfs")),
            "noise_floor_dbfs": _round(impulse.get("noise_floor_dbfs")),
            "snr_db": _round(impulse.get("snr_db")),
            "arrival_ms": _round(arrival_ms, 4),
            "distance_m": None if distance_m is None else round(distance_m, 4),
            "play_level_dbfs": _round(meta.get("play_level_dbfs")),
            "clipped": bool(meta.get("clipped")),
            "warnings": list(meta.get("warnings") or []),
            "started_at": str(meta.get("started_at") or ""),
            "band_hz": None
            if curve is None
            else [round(float(curve[0][0]), 2), round(float(curve[-1][0]), 2)],
            "curve": curve,
        }
    return out


# ---------------------------------------------------------------------------------
# session diff
# ---------------------------------------------------------------------------------


def compare_sessions(
    left: str | Path,
    right: str | Path,
    *,
    band: str | None = DEFAULT_BAND,
    fmin_hz: float | None = None,
    fmax_hz: float | None = None,
    level_tolerance_db: float = LEVEL_TOLERANCE_DB,
    delay_tolerance_ms: float = DELAY_TOLERANCE_MS,
    spectral_tolerance_db: float = SPECTRAL_TOLERANCE_DB,
) -> dict[str, Any]:
    """Compare two measurement sessions (``left`` is the older one by convention).

    Per job that is three deltas - level, arrival, spectral deviation - and one verdict.  The
    spectral deviation is ``right - left`` on the *common* frequency range of the two smoothed
    curves, so a sweep that was played with a different band or a different top end is
    compared where both have data instead of where only one does.
    """
    left_facts = job_facts(left, band=band)
    right_facts = job_facts(right, band=band)
    common = sorted(set(left_facts) & set(right_facts))
    rows: list[dict[str, Any]] = []
    for job in common:
        before, after = left_facts[job], right_facts[job]
        row: dict[str, Any] = {
            "job": job,
            "channel": after["channel"],
            "position": after["position"],
            "kind": after["kind"] or before["kind"],
            "level_left_db": before["spl_db"],
            "level_right_db": after["spl_db"],
            "level_delta_db": _delta(after["spl_db"], before["spl_db"]),
            "arrival_left_ms": before["arrival_ms"],
            "arrival_right_ms": after["arrival_ms"],
            "arrival_delta_ms": _delta(after["arrival_ms"], before["arrival_ms"]),
            "distance_left_m": before["distance_m"],
            "distance_right_m": after["distance_m"],
            "distance_delta_m": _delta(after["distance_m"], before["distance_m"]),
            "snr_left_db": before["snr_db"],
            "snr_right_db": after["snr_db"],
            "snr_delta_db": _delta(after["snr_db"], before["snr_db"]),
            "clipped_left": before["clipped"],
            "clipped_right": after["clipped"],
        }
        row.update(
            _spectral(
                before.get("curve"),
                after.get("curve"),
                fmin_hz=fmin_hz,
                fmax_hz=fmax_hz,
            )
        )
        row["verdict"] = _job_verdict(
            row,
            level_tolerance_db,
            delay_tolerance_ms,
            spectral_tolerance_db,
        )
        row["verdict_kind"] = DIFF_VERDICT_KINDS.get(str(row["verdict"]), "")
        row["reasons"] = _reasons(
            row, level_tolerance_db, delay_tolerance_ms, spectral_tolerance_db
        )
        rows.append(row)
    for job in sorted(set(left_facts) ^ set(right_facts)):
        side = left_facts.get(job) or right_facts.get(job) or {}
        rows.append(
            {
                "job": job,
                "channel": side.get("channel"),
                "position": side.get("position"),
                "kind": side.get("kind") or "",
                "level_left_db": (left_facts.get(job) or {}).get("spl_db"),
                "level_right_db": (right_facts.get(job) or {}).get("spl_db"),
                "level_delta_db": None,
                "arrival_left_ms": (left_facts.get(job) or {}).get("arrival_ms"),
                "arrival_right_ms": (right_facts.get(job) or {}).get("arrival_ms"),
                "arrival_delta_ms": None,
                "spectral_rms_diff_db": None,
                "only_in": "left" if job in left_facts else "right",
                "verdict": "missing",
                "verdict_kind": DIFF_VERDICT_KINDS["missing"],
                "reasons": [
                    f"{job} was measured in "
                    + ("the older session only" if job in left_facts else "the newer session only")
                    + "; the two runs do not cover the same outputs"
                ],
            }
        )
    rows.sort(
        key=lambda row: (-abs(float(row.get("spectral_rms_diff_db") or 0.0)), str(row["job"]))
    )
    summary = _session_summary(rows)
    return {
        "kind": "session",
        "left": _name(left),
        "right": _name(right),
        "band": band,
        "tolerances": {
            "level_db": float(level_tolerance_db),
            "delay_ms": float(delay_tolerance_ms),
            "spectral_db": float(spectral_tolerance_db),
        },
        "jobs": len(rows),
        "common_jobs": len(common),
        "only_in_left": sorted(set(left_facts) - set(right_facts)),
        "only_in_right": sorted(set(right_facts) - set(left_facts)),
        "rows": rows,
        "summary": summary,
    }


def _spectral(
    left: tuple[np.ndarray, np.ndarray] | None,
    right: tuple[np.ndarray, np.ndarray] | None,
    *,
    fmin_hz: float | None,
    fmax_hz: float | None,
) -> dict[str, Any]:
    """RMS / peak of ``right - left`` over the frequencies both cover."""
    if left is None or right is None:
        return {
            "spectral_rms_diff_db": None,
            "spectral_max_diff_db": None,
            "spectral_max_diff_hz": None,
            "spectral_mean_offset_db": None,
            "compared_hz": None,
        }
    low = max(float(left[0][0]), float(right[0][0]))
    high = min(float(left[0][-1]), float(right[0][-1]))
    if fmin_hz:
        low = max(low, float(fmin_hz))
    if fmax_hz:
        high = min(high, float(fmax_hz))
    if not high > low:
        return {
            "spectral_rms_diff_db": None,
            "spectral_max_diff_db": None,
            "spectral_max_diff_hz": None,
            "spectral_mean_offset_db": None,
            "compared_hz": None,
        }
    grid = np.geomspace(low, high, 512)
    before = np.interp(grid, left[0], left[1])
    after = np.interp(grid, right[0], right[1])
    difference = after - before
    worst = int(np.argmax(np.abs(difference)))
    return {
        "spectral_rms_diff_db": round(float(np.sqrt(np.mean(difference**2))), 3),
        "spectral_max_diff_db": round(float(abs(difference[worst])), 3),
        "spectral_max_diff_hz": round(float(grid[worst]), 1),
        "spectral_mean_offset_db": round(float(np.mean(difference)), 3),
        "compared_hz": [round(low, 1), round(high, 1)],
    }


def _job_verdict(row: dict[str, Any], level_db: float, delay_ms: float, spectral_db: float) -> str:
    level, delay, spectral = (
        _magnitude(row.get("level_delta_db")),
        _magnitude(row.get("arrival_delta_ms")),
        _magnitude(row.get("spectral_rms_diff_db")),
    )
    if level >= LEVEL_BREAK_DB or delay >= DELAY_BREAK_MS or spectral >= SPECTRAL_BREAK_DB:
        return "changed"
    if level > level_db or delay > delay_ms or spectral > spectral_db:
        return "drift"
    return "same"


def _reasons(
    row: dict[str, Any], level_db: float, delay_ms: float, spectral_db: float
) -> list[str]:
    """Which of the three numbers tripped, in words (a verdict nobody can act on is noise)."""
    out: list[str] = []
    level = row.get("level_delta_db")
    delay = row.get("arrival_delta_ms")
    spectral = row.get("spectral_rms_diff_db")
    if level is not None and abs(level) > level_db:
        out.append(f"level {level:+.1f} dB")
    if delay is not None and abs(delay) > delay_ms:
        out.append(f"arrival {delay:+.2f} ms ({_metres(delay)})")
    if spectral is not None and abs(spectral) > spectral_db:
        peak = row.get("spectral_max_diff_hz")
        out.append(
            f"response {spectral:+.1f} dB rms"
            + (f", worst at {peak:g} Hz" if peak is not None else "")
        )
    if row.get("clipped_right") and not row.get("clipped_left"):
        out.append("clipped this time")
    return out


def _metres(delta_ms: float) -> str:
    """An arrival-time shift in centimetres of path length - the number to go and check."""
    metres = float(delta_ms) / 1000.0 * SOUND_SPEED_M_S
    return f"{metres * 100.0:+.0f} cm of path"


def _session_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = dict.fromkeys(DIFF_VERDICTS, 0)
    for row in rows:
        verdict = str(row.get("verdict") or "same")
        counts[verdict] = counts.get(verdict, 0) + 1
    worst = rows[0] if rows else {}
    overall = "same"
    for verdict in ("changed", "drift", "missing", "same"):
        if counts.get(verdict):
            overall = verdict
            break
    levels = [abs(row["level_delta_db"]) for row in rows if row.get("level_delta_db") is not None]
    return {
        "verdict": overall,
        "verdict_kind": DIFF_VERDICT_KINDS.get(overall, ""),
        "counts": counts,
        "only_in_left": sum(1 for row in rows if row.get("only_in") == "left"),
        "only_in_right": sum(1 for row in rows if row.get("only_in") == "right"),
        "worst_job": worst.get("job"),
        "worst_spectral_rms_diff_db": worst.get("spectral_rms_diff_db"),
        "max_level_delta_db": round(max(levels), 3) if levels else None,
    }


def session_diff_table(diff: dict[str, Any], *, only_changed: bool = False) -> str:
    """The CLI/console text table for a session diff (worst first, like the JSON rows)."""
    rows = [
        [
            str(row.get("job") or ""),
            _num(row.get("level_delta_db"), signed=True),
            _num(row.get("arrival_delta_ms"), digits=2, signed=True),
            _num(row.get("spectral_rms_diff_db"), digits=1, signed=True),
            str(row.get("verdict") or ""),
            "; ".join(row.get("reasons") or []),
        ]
        for row in diff.get("rows") or []
        if not only_changed or str(row.get("verdict") or "same") != "same"
    ]
    if not rows:
        return "no jobs in common between the two sessions"
    return format_table(
        ["job", "level dB", "arrival ms", "response dB", "verdict", "why"],
        rows,
        align="<<><<<",
    )


# ---------------------------------------------------------------------------------
# plan diff
# ---------------------------------------------------------------------------------


def compare_plans(
    left: str | Path | dict[str, Any],
    right: str | Path | dict[str, Any],
    *,
    freq_tolerance_fraction: float = FILTER_TOLERANCE_FRACTION,
    freq_tolerance_hz: float = FILTER_TOLERANCE_HZ,
    gain_tolerance_db: float = FILTER_GAIN_TOLERANCE_DB,
) -> dict[str, Any]:
    """Compare two ``plan.json`` documents (paths or parsed documents).

    Filters are matched by centre frequency (within ``freq_tolerance_*``), so a filter that
    moved 2 Hz is reported as *moved* rather than as one removed and one added - which is the
    difference between a re-plan that is a real change of plan and one that is the optimiser
    rounding a different way.
    """
    left_doc = _plan_document(left)
    right_doc = _plan_document(right)
    left_channels = _channels_by_name(left_doc)
    right_channels = _channels_by_name(right_doc)
    names = sorted(set(left_channels) | set(right_channels))
    rows: list[dict[str, Any]] = []
    for name in names:
        before = left_channels.get(name) or {}
        after = right_channels.get(name) or {}
        filters = _diff_filters(
            before.get("peq") or [],
            after.get("peq") or [],
            fraction=freq_tolerance_fraction,
            floor_hz=freq_tolerance_hz,
            gain_tolerance_db=gain_tolerance_db,
        )
        row = {
            "channel": name,
            "output": after.get("output", before.get("output")),
            "class": after.get("class") or before.get("class"),
            "in_left": bool(before),
            "in_right": bool(after),
            "filters_left": len(before.get("peq") or []),
            "filters_right": len(after.get("peq") or []),
            "gain_left_db": _round(before.get("gain_db")),
            "gain_right_db": _round(after.get("gain_db")),
            "gain_delta_db": _delta(after.get("gain_db"), before.get("gain_db")),
            "delay_left_ms": _round(before.get("delay_ms"), 4),
            "delay_right_ms": _round(after.get("delay_ms"), 4),
            "delay_delta_ms": _delta(after.get("delay_ms"), before.get("delay_ms")),
            "cut_left_db": _round(_cut(before)),
            "cut_right_db": _round(_cut(after)),
            "filters": filters,
            "rms_after_left_db": _round((before.get("metrics") or {}).get("rms_after_db")),
            "rms_after_right_db": _round((after.get("metrics") or {}).get("rms_after_db")),
            "rms_after_delta_db": _delta(
                (after.get("metrics") or {}).get("rms_after_db"),
                (before.get("metrics") or {}).get("rms_after_db"),
            ),
        }
        reshaped = any(str(item.get("change") or "") in ("added", "removed") for item in filters)
        if not (before and after):
            row["verdict"] = "missing"
        elif reshaped:
            # A filter that appeared or vanished is a different plan, not the same plan nudged:
            # the slot budget moved, and whatever re-measuring it would produce is unknown.
            row["verdict"] = "changed"
        elif _plan_channel_same(row, gain_tolerance_db, filters):
            row["verdict"] = "same"
        elif (
            _magnitude(row.get("delay_delta_ms")) > 1.0
            or _magnitude(row.get("gain_delta_db")) > 2.0
        ):
            row["verdict"] = "changed"
        else:
            row["verdict"] = "drift"
        row["verdict_kind"] = DIFF_VERDICT_KINDS.get(str(row["verdict"]), "")
        rows.append(row)
    totals = {
        "left": dict(left_doc.get("totals") or {}),
        "right": dict(right_doc.get("totals") or {}),
        "delta": {
            "filters": int((right_doc.get("totals") or {}).get("filters", 0) or 0)
            - int((left_doc.get("totals") or {}).get("filters", 0) or 0),
            "total_cut_db": _delta(
                (right_doc.get("totals") or {}).get("total_cut_db"),
                (left_doc.get("totals") or {}).get("total_cut_db"),
            ),
            "total_boost_db": _delta(
                (right_doc.get("totals") or {}).get("total_boost_db"),
                (left_doc.get("totals") or {}).get("total_boost_db"),
            ),
            "worst_rms_after_db": _delta(
                (right_doc.get("totals") or {}).get("worst_rms_after_db"),
                (left_doc.get("totals") or {}).get("worst_rms_after_db"),
            ),
        },
    }
    counts = dict.fromkeys(DIFF_VERDICTS, 0)
    for row in rows:
        counts[str(row["verdict"])] = counts.get(str(row["verdict"]), 0) + 1
    overall = "same"
    for verdict in ("changed", "drift", "missing", "same"):
        if counts.get(verdict):
            overall = verdict
            break
    return {
        "kind": "plan",
        "left": str(left_doc.get("plan_id") or _name(left)),
        "right": str(right_doc.get("plan_id") or _name(right)),
        "left_session": (left_doc.get("session") or {}).get("run_id"),
        "right_session": (right_doc.get("session") or {}).get("run_id"),
        "inputs_same": bool(
            (left_doc.get("session") or {}).get("inputs_sha256")
            == (right_doc.get("session") or {}).get("inputs_sha256")
        ),
        "tolerances": {
            "filter_frequency_fraction": float(freq_tolerance_fraction),
            "filter_frequency_hz": float(freq_tolerance_hz),
            "filter_gain_db": float(gain_tolerance_db),
        },
        "channels": len(rows),
        "rows": rows,
        "totals": totals,
        "summary": {
            "verdict": overall,
            "verdict_kind": DIFF_VERDICT_KINDS.get(overall, ""),
            "counts": counts,
            "filters_changed": sum(
                1
                for row in rows
                for item in row["filters"]
                if str(item.get("change") or "") != "same"
            ),
        },
    }


def _plan_document(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    if isinstance(source, dict):
        return source
    path = Path(source)
    document = read_json(path if path.is_file() else path / "plan.json")
    if not document:
        raise ValueError(f"no plan.json to compare at {path}")
    return document


def _channels_by_name(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(entry.get("channel")): entry
        for entry in document.get("channels") or []
        if entry.get("channel")
    }


def _cut(channel: dict[str, Any]) -> float:
    return sum(abs(float(item.get("gain_db") or 0.0)) for item in channel.get("peq") or [])


def _diff_filters(
    left: list[dict[str, Any]],
    right: list[dict[str, Any]],
    *,
    fraction: float,
    floor_hz: float,
    gain_tolerance_db: float,
) -> list[dict[str, Any]]:
    """Match each left filter to its nearest right counterpart and describe the difference."""
    remaining = list(right)
    out: list[dict[str, Any]] = []
    for item in left:
        freq = float(item.get("freq_hz") or 0.0)
        tolerance = max(floor_hz, freq * fraction)
        best = None
        best_gap = math.inf
        for candidate in remaining:
            gap = abs(float(candidate.get("freq_hz") or 0.0) - freq)
            if gap <= tolerance and gap < best_gap:
                best, best_gap = candidate, gap
        if best is None:
            out.append(
                {
                    "change": "removed",
                    "freq_hz": round(freq, 2),
                    "gain_left_db": _round(item.get("gain_db")),
                    "gain_right_db": None,
                    "gain_delta_db": None,
                }
            )
            continue
        remaining.remove(best)
        gain_left = _round(item.get("gain_db"))
        gain_right = _round(best.get("gain_db"))
        delta = _delta(best.get("gain_db"), item.get("gain_db"))
        moved = abs(float(best.get("freq_hz") or 0.0) - freq)
        changed = delta is None or abs(delta) > gain_tolerance_db
        out.append(
            {
                "change": "changed" if changed else "same",
                "freq_left_hz": round(freq, 2),
                "freq_right_hz": round(float(best.get("freq_hz") or 0.0), 2),
                "freq_delta_hz": round(float(moved), 2),
                "freq_delta_pct": round(100.0 * moved / freq, 1) if freq else None,
                "gain_left_db": gain_left,
                "gain_right_db": gain_right,
                "gain_delta_db": delta,
                "q_left": _round(item.get("q"), 3),
                "q_right": _round(best.get("q"), 3),
            }
        )
    for extra in remaining:
        out.append(
            {
                "change": "added",
                "freq_hz": _round(extra.get("freq_hz"), 2),
                "gain_left_db": None,
                "gain_right_db": _round(extra.get("gain_db")),
                "gain_delta_db": None,
            }
        )
    out.sort(key=lambda row: float(row.get("freq_hz") or row.get("freq_left_hz") or 0.0))
    return out


def _plan_channel_same(
    row: dict[str, Any], gain_tolerance_db: float, filters: list[dict[str, Any]]
) -> bool:
    if any(str(item.get("change") or "") in ("added", "removed") for item in filters):
        return False
    # A filter whose own gain moved past the tolerance is a change to the channel even when the
    # channel's trim did not move: "same trim" is not "same plan".
    if any(str(item.get("change") or "") == "changed" for item in filters):
        return False
    if _magnitude(row.get("gain_delta_db")) > gain_tolerance_db:
        return False
    return _magnitude(row.get("delay_delta_ms")) <= 0.25


def plan_diff_table(diff: dict[str, Any]) -> str:
    """The CLI text table for a plan diff."""
    rows = [
        [
            str(row.get("channel") or ""),
            f"{row.get('filters_left', 0)}->{row.get('filters_right', 0)}",
            _num(row.get("gain_delta_db"), signed=True),
            _num(row.get("delay_delta_ms"), digits=2, signed=True),
            _num(row.get("rms_after_delta_db"), digits=2, signed=True),
            str(row.get("verdict") or ""),
        ]
        for row in diff.get("rows") or []
    ]
    if not rows:
        return "neither plan has a channel to compare"
    return format_table(
        ["channel", "filters", "gain dB", "delay ms", "rms after dB", "verdict"],
        rows,
        align="<<<<<>",
    )


# ---------------------------------------------------------------------------------
# small numbers helpers
# ---------------------------------------------------------------------------------


def _round(value: Any, digits: int = 3) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _delta(after: Any, before: Any, digits: int = 3) -> float | None:
    left, right = _round(before, digits), _round(after, digits)
    if left is None or right is None:
        return None
    return round(right - left, digits)


def _magnitude(value: Any) -> float:
    """``abs(float(value))`` with ``None`` and junk reading as zero (a diff has no time to fail)."""
    try:
        return abs(float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _num(value: Any, *, digits: int = 1, signed: bool = False) -> str:
    if value is None:
        return "-"
    number = float(value)
    text = f"{number:.{digits}f}"
    return ("+" + text) if signed and number >= 0 else text


def _name(source: Any) -> str:
    """The name of a thing on disk (a run id, a plan directory) for the diff's own header."""
    if isinstance(source, dict):
        return str(source.get("plan_id") or source.get("run_id") or "plan")
    return Path(str(source)).name
