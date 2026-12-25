"""``GET /api/sessions/{id}/plots/{job}`` - the numbers behind a job's two plots.

The web UI (``mini-pep.2``) has to show a measurement the moment its sweep finishes, on a
phone, with no build step and no plotting library.  Two options were on the table:

* render the curves server-side as SVG (the report already does that in
  :mod:`minirew.plots`), or
* send the **arrays** and let the browser draw them on a ``<canvas>``.

The arrays won: an ``<img>`` cannot carry a bearer token, so SVG would have meant either a
second auth path or a fetch-then-blob dance for every redraw; the arrays are a few tens of
kilobytes, they zoom and re-smooth without another request, and the same payload feeds the
"was that sweep garbage?" verdict in the row itself.  matplotlib is never imported here.

Two decisions inside the payload are worth naming:

* **decimation keeps the extremes**.  A raw transfer function has one point per FFT bin -
  about 960 per octave - and naive every-Nth decimation happily steps over the narrow notch
  that is the whole reason for looking.  Each output bin therefore contributes its minimum
  *and* its maximum, which is how a 1/3-octave-smoothed 20 Hz to 20 kHz curve still arrives
  with its room modes intact.
* **the impulse response arrives as an envelope in dB**.  Plotting raw IR samples needs a
  thousand points to look like anything and hides the thing you look for (where the energy
  is, and whether the pre-arrival window is clean); a max-magnitude-per-bin envelope in dB
  relative to the peak shows the arrival, the reverb tail and any post-sweep spike at a
  fraction of the points.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, Query, Request

from ..errors import MinirewError
from ..session import Job, MeasurementStore
from ..transfer import TransferFunction
from .auth import get_hub, require_token
from .errors import ApiError
from .quality import QcThresholds, qc_from_measurement
from .runner import SessionHub

router = APIRouter(prefix="/api/sessions", tags=["sessions"], dependencies=[Depends(require_token)])

#: Points per curve by default: enough for a phone-width plot to be smooth, small enough
#: that a results page full of them is a few tens of kilobytes.
PLOT_POINTS = 900
#: The ``?points=`` ceiling, so a client cannot ask for the whole 9 600-bin curve by name.
PLOT_POINTS_MAX = 5_000
#: The IR envelope never claims to be quieter than this (matplotlib would call it -inf).
IR_FLOOR_DB = -120.0


@router.get("/{session_id}/plots/{job}", summary="one job's plot data (magnitude + IR)")
def job_plots(
    session_id: str,
    request: Request,
    job: str,
    smoothing: str | None = Query(
        None, description="smoothing label ('1/6'), or 'none' for the raw curve"
    ),
    points: int = Query(
        PLOT_POINTS, ge=16, le=PLOT_POINTS_MAX, description="at most this many points per curve"
    ),
) -> dict[str, Any]:
    """Magnitude + impulse response for one finished job, decimated for display."""
    hub: SessionHub = get_hub(request)
    hub.get(session_id)
    store = hub.store(session_id)
    spec = Job.from_id(job)
    # loaded for the side effect: a job with no artefacts is a 404, not an empty plot
    load(store, spec, session_id=session_id)
    rig = _manifest_rig(store)
    thresholds = QcThresholds.from_mapping(rig)
    payload = job_plot_payload(
        store, spec, smoothing=smoothing, points=points, thresholds=thresholds
    )
    payload["artifacts"] = [
        row for row in hub.artifacts(session_id, job=spec.id) if "/" in str(row.get("path", ""))
    ]
    payload["plots_url"] = f"/api/sessions/{session_id}/plots/{spec.id}"
    return payload


def load(store: MeasurementStore, job: Job, *, session_id: str = "") -> Any:
    """A job's stored measurement, or a 404 that says why the file is not there."""
    try:
        return store.load_measurement(job)
    except (MinirewError, OSError, KeyError, FileNotFoundError) as exc:
        raise ApiError.not_found(
            f"no measurement for {job.id} in session {session_id or store.run_id}"
            " (a job has plot data only once it measured something)",
            job=job.id,
            session_id=store.run_id,
            reason=str(exc),
        ) from exc


def job_plot_payload(
    store: MeasurementStore,
    job: Job,
    *,
    smoothing: str | None = None,
    points: int = PLOT_POINTS,
    thresholds: QcThresholds | None = None,
) -> dict[str, Any]:
    """The payload for one job (see the module docstring for the shape).

    Split out from the route because the UI's table needs the same QC row without the
    curves, and because a test of the decimation wants a real measurement in hand.
    """
    measurement = load(store, job)
    label, curve = _curve(measurement, smoothing)
    freqs, dbs = decimate(
        np.asarray(curve.freqs, dtype=float), np.asarray(curve.magnitude_db, dtype=float), points
    )
    impulse = measurement.ir
    t_ms, ir_db = ir_envelope(impulse.h, int(impulse.samplerate), points)
    meta = measurement.to_json_dict()
    return {
        "session_id": store.run_id,
        "job": job.id,
        "channel": job.channel,
        "position": job.position,
        "samplerate": int(measurement.samplerate),
        "kind": measurement.kind,
        "group": measurement.group,
        "sweep": measurement.sweep,
        "smoothing": label,
        "smoothis": sorted(measurement.smoothed),
        "magnitude": {
            "freqs": _round(freqs, 4),
            "db": _round(dbs, 3),
            "band_hz": [float(curve.freqs[0]), float(curve.freqs[-1])] if len(curve) else None,
            "points": int(len(freqs)),
        },
        "ir": {
            "t_ms": _round(t_ms, 4),
            "db": _round(ir_db, 2),
            "peak_dbfs": round(impulse.peak_dbfs, 3),
            "arrival_ms": round(impulse.arrival_ms, 4),
            "onset_ms": round(impulse.onset_ms, 4) if hasattr(impulse, "onset_ms") else None,
            "noise_floor_dbfs": None
            if impulse.noise_floor_dbfs is None
            else round(float(impulse.noise_floor_dbfs), 2),
            "samples": int(impulse.h.size),
            "length_ms": round(1000.0 * float(impulse.h.size) / float(impulse.samplerate), 3),
        },
        "qc": qc_from_measurement(meta, thresholds=thresholds),
        "warnings": list(measurement.warnings),
        "play_level_dbfs": measurement.play_level_dbfs,
    }


# ---------------------------------------------------------------------------------
# the array work
# ---------------------------------------------------------------------------------


def decimate(
    x: np.ndarray, y: np.ndarray, points: int = PLOT_POINTS
) -> tuple[np.ndarray, np.ndarray]:
    """Shrink a curve to ~``points`` samples, keeping every bin's min and max.

    ``x`` must be monotonic (it is: frequency bins); the output keeps its first and last
    point exactly so the plot's axis ends are the data's ends.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    total = int(min(x.size, y.size))
    if total == 0:
        return x[:0].copy(), y[:0].copy()
    wanted = max(16, int(points))
    if total <= wanted:
        return x[:total].copy(), y[:total].copy()
    # Half as many bins as the budget (less one for the guaranteed last point), because each
    # bin contributes its minimum *and* its maximum - which is the whole point of the
    # exercise (a notch is one sample wide).
    bins = max(2, (wanted - 1) // 2)
    edges = np.linspace(0, total, bins + 1).astype(int)
    picked: list[int] = [0, total - 1]
    for start, stop in zip(edges[:-1], edges[1:], strict=True):
        stop = max(int(stop), int(start) + 1)
        block = y[start:stop]
        picked.append(int(start + int(np.argmin(block))))
        picked.append(int(start + int(np.argmax(block))))
    index = sorted({int(i) for i in picked})
    return x[index], y[index]


def ir_envelope(
    h: np.ndarray, samplerate: int, points: int = PLOT_POINTS
) -> tuple[np.ndarray, np.ndarray]:
    """``(t_ms, dB relative to peak)`` envelope of an impulse response.

    One point per bin, from the bin's largest magnitude, so a spike cannot be stepped over;
    the floor is :data:`IR_FLOOR_DB` because log(0) is not a number a browser can plot.
    """
    h = np.asarray(h, dtype=float).reshape(-1)
    n = int(h.size)
    if n == 0 or samplerate <= 0:
        return np.zeros(0), np.zeros(0)
    bins = max(16, min(int(points), n))
    edges = np.linspace(0, n, bins + 1).astype(int)
    db = np.empty(bins)
    t_ms = np.empty(bins)
    peak = float(np.max(np.abs(h))) or 1.0
    for k, (start, stop) in enumerate(zip(edges[:-1], edges[1:], strict=True)):
        stop = max(int(stop), int(start) + 1)
        block = np.abs(h[start:stop])
        value = float(block.max()) if block.size else 0.0
        db[k] = max(20.0 * np.log10(max(value, 1e-12) / peak), IR_FLOOR_DB)
        t_ms[k] = 1000.0 * (int(start) + 0.5 * (int(stop) - int(start))) / float(samplerate)
    return t_ms, db


# ---------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------


def _curve(measurement: Any, smoothing: str | None) -> tuple[str | None, TransferFunction]:
    """The curve to plot, and the label it was smoothed with.

    No ``smoothing`` asked for means "whatever the rig recorded first" (the rig's own list is
    ordered coarse-to-fine, and ``1/12`` is not the interesting one); ``none``/``raw`` asks
    for the unsmoothed curve, which is what a suspect measurement deserves.
    """
    smoothed: dict[str, TransferFunction] = dict(measurement.smoothed or {})
    wanted = str(smoothing or "").strip()
    if wanted.lower() in ("none", "raw", "off", ""):
        if wanted:
            return None, measurement.transfer
        if smoothed:
            label = sorted(smoothed)[0]
            return label, smoothed[label]
        return None, measurement.transfer
    if wanted in smoothed:
        return wanted, smoothed[wanted]
    normalised = wanted.replace("-", "/")
    if normalised in smoothed:
        return normalised, smoothed[normalised]
    raise ApiError.bad_request(
        f"this job has no {wanted!r} smoothing",
        job=measurement.job.id,
        known=sorted(smoothed) + ["none"],
    )


def _manifest_rig(store: MeasurementStore) -> dict[str, Any]:
    """The rig document the run was measured with (the QC thresholds live in it)."""
    try:
        manifest = store.manifest()
    except (MinirewError, OSError, ValueError):  # pragma: no cover - unreadable manifest
        return {}
    rig = manifest.get("rig")
    return dict(rig) if isinstance(rig, dict) else {}


def _round(values: np.ndarray, digits: int) -> list[float]:
    """Round to a few digits: JSON is the wire format and full precision is noise."""
    return [round(float(v), digits) for v in values]


__all__ = [
    "IR_FLOOR_DB",
    "PLOT_POINTS",
    "PLOT_POINTS_MAX",
    "decimate",
    "ir_envelope",
    "job_plot_payload",
    "load",
    "router",
]
