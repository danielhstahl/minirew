"""Acoustic timing: a chirp before and after every sweep (ADR 0005 §2).

A deconvolved sweep tells you *what* arrived, and - because the sweep started where the
playback buffer says it started - it tells you *when* only if the playback->capture offset
is the same for every measurement in the run. That assumption is the whole of the old
``alignment='self'``, and it is exactly what breaks when a USB renegotiates, a block aligns
differently, or a device is reopened between two channels: the offset changes, and because
delays are differences of arrivals, an offset that varies between channels is an error
nothing downstream can undo.

The fix is to measure the offset instead of assuming it. Every measurement is wrapped in a
short broadband chirp played from one speaker - the **timing reference**, left by default:

```text
playback:   [ chirp ][ gap ][ ...... sweep ...... ][ gap ][ chirp ]
capture:      ^ arrival                           ^ arrival
              |<---------- separation ---------->|
```

The leading chirp gives the offset for *this* sweep, to a fraction of the matched-filter
lobe. The trailing chirp costs nothing extra and does two more jobs:

* **the transport check** - the separation between the two chirps is known exactly, because
  both were placed by us in the same playback buffer. If the captured separation is short by
  500 samples, 500 samples went missing between the two ends of the sweep. A drop inside a
  sweep does not merely shift the timing, it *compresses* it: the deconvolution still finds
  the arrival, so the whole phase of the response is quietly wrong while the magnitude looks
  fine.
* **the clock read** - the same shortfall expressed as ppm is the difference between the two
  clocks. Reported, not corrected: a full-duplex stream (see :mod:`minirew.audio_io`) should
  make it zero, so a non-zero number is a diagnosis of the machine rather than a constant to
  fold into the results.

Detection is the subtle part, and it is a trap: a log sweep correlates with a short chirp
template by *more* than the chirp's own autocorrelation peak, because the sweep is longer
and usually louder. "Take the biggest correlation" therefore returns the middle of the
sweep. So the pair is found as a pair - a candidate is only believed if the matched filter
is strong there **and** exactly one separation later - which the sweep cannot fake, because
the separation is longer than the sweep itself.

This module deliberately knows nothing about speakers, rigs or devices: it plans a playback
buffer, finds two chirps in a capture, and says what the result implies. Turning an anchor
into a delay is :mod:`minirew.delay`'s job.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.ndimage import maximum_filter1d

from .errors import CaptureError, PlanningError
from .impulse import arrival_uncertainty_ms, matched_filter
from .util import db_to_lin, format_table, lin_to_db, parabolic_vertex, seconds_to_samples

__all__ = [
    "DEFAULT_LEAD_GAP_S",
    "DEFAULT_MAX_LATENCY_S",
    "DEFAULT_MIN_SNR_DB",
    "DEFAULT_TRAIL_GAP_S",
    "DEFAULT_TRAIL_WINDOW_MS",
    "DROP_TOLERANCE_SAMPLES",
    "TimingAnchor",
    "TimingLayout",
    "anchor_table",
    "detect_anchor",
    "place_playback",
    "plan_layout",
    "summarize_anchors",
]

#: Silence between the leading chirp and the sweep, seconds.  Long enough for the room's
#: response to the chirp to fall well below the chirp itself: the matched filter does not
#: need a silent room, only a room that has stopped ringing loudly enough that the sweep's
#: first arrival is sitting in the chirp's own tail.
DEFAULT_LEAD_GAP_S = 0.05

#: Silence between the end of the sweep and the trailing chirp, seconds.  This one has to
#: outlast the impulse response that will be cut out of the sweep, or the trailing chirp
#: lands inside the ringing of the sweep it is meant to time.
DEFAULT_TRAIL_GAP_S = 0.40

#: How far to look for the leading chirp, seconds.  Real playback->capture offsets are tens
#: of milliseconds; two seconds is generous enough for a stream that started late.
DEFAULT_MAX_LATENCY_S = 2.0

#: How far either side of the expected position to look for the trailing chirp, ms.
DEFAULT_TRAIL_WINDOW_MS = 50.0

#: A chirp this far above the correlation's own floor, locally, is believed.
DEFAULT_MIN_SNR_DB = 12.0

#: Separations this far from the expected chirp separation are not reported as drops.
DROP_TOLERANCE_SAMPLES = 2.0

#: Window used for the local noise floor of a peak, and the guard band around the peak that
#: is left out of it.  The floor has to be local: the correlation of a whole sweep with the
#: chirp template is not noise, and a median over the whole capture measures it and then
#: calls a perfectly good chirp weak.
FLOOR_RADIUS_MS = 25.0
PEAK_GUARD_MS = 5.0


# ---------------------------------------------------------------------------------
# The playback plan
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TimingLayout:
    """Where the chirps and the sweep sit inside one playback buffer.

    Every position is derived from the four input lengths, so a capture can be checked
    against the plan exactly - which is what makes the transport check possible at all.
    """

    chirp_samples: int
    lead_gap_samples: int
    sweep_samples: int
    tail_gap_samples: int

    @property
    def chirp_at(self) -> int:
        """Sample the leading chirp starts at (0: it leads)."""
        return 0

    @property
    def sweep_at(self) -> int:
        return int(self.chirp_samples + self.lead_gap_samples)

    @property
    def trailing_at(self) -> int:
        return int(self.sweep_at + self.sweep_samples + self.tail_gap_samples)

    @property
    def chirp_separation_samples(self) -> int:
        """What the captured separation *must* be, because we placed both chirps ourselves."""
        return int(self.trailing_at - self.chirp_at)

    @property
    def total_samples(self) -> int:
        return int(self.trailing_at + self.chirp_samples)

    def at(self, samplerate: int) -> dict[str, float]:
        """The layout in milliseconds, for reports."""
        fs = float(int(samplerate))
        return {
            "sweep_at_ms": 1000.0 * self.sweep_at / fs,
            "trailing_at_ms": 1000.0 * self.trailing_at / fs,
            "total_ms": 1000.0 * self.total_samples / fs,
        }

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "chirp_samples": self.chirp_samples,
            "lead_gap_samples": self.lead_gap_samples,
            "sweep_samples": self.sweep_samples,
            "tail_gap_samples": self.tail_gap_samples,
            "sweep_at": self.sweep_at,
            "trailing_at": self.trailing_at,
            "chirp_separation_samples": self.chirp_separation_samples,
            "total_samples": self.total_samples,
        }

    def __str__(self) -> str:
        return (
            f"layout: chirp {self.chirp_samples} + gap {self.lead_gap_samples}"
            f" + sweep {self.sweep_samples} + gap {self.tail_gap_samples}"
            f" + chirp {self.chirp_samples} = {self.total_samples} samples"
        )


def plan_layout(
    *,
    chirp_samples: int,
    sweep_samples: int,
    samplerate: int,
    lead_gap_s: float = DEFAULT_LEAD_GAP_S,
    tail_gap_s: float = DEFAULT_TRAIL_GAP_S,
) -> TimingLayout:
    """Lay out one chirp-sweep-chirp buffer."""
    fs = int(samplerate)
    if fs <= 0:
        raise PlanningError(f"samplerate must be positive, got {samplerate}")
    if chirp_samples < 4 or sweep_samples < 16:
        raise PlanningError(
            f"nothing to time: {chirp_samples} chirp and {sweep_samples} sweep samples"
        )
    if lead_gap_s < 0 or tail_gap_s < 0:
        raise PlanningError("the chirp gaps cannot be negative")
    return TimingLayout(
        chirp_samples=int(chirp_samples),
        lead_gap_samples=seconds_to_samples(float(lead_gap_s), fs),
        sweep_samples=int(sweep_samples),
        tail_gap_samples=seconds_to_samples(float(tail_gap_s), fs),
    )


def place_playback(
    chirp: np.ndarray,
    sweep: np.ndarray,
    layout: TimingLayout,
    *,
    sweep_output: int,
    chirp_output: int | None = None,
    output_channels: int = 1,
) -> np.ndarray:
    """Build the ``(samples, channels)`` buffer for one timed measurement.

    The chirp goes out of ``chirp_output`` - the reference speaker - and the sweep out of
    ``sweep_output``, which may be the same output when the reference speaker is the one
    being measured.  Both are placed in the *same* buffer, so one stream call plays the
    whole thing and the two chirps share a clock with the sweep they time.
    """
    chirp_samples = np.asarray(chirp, dtype=float).reshape(-1)
    sweep_samples = np.asarray(sweep, dtype=float).reshape(-1)
    if chirp_samples.size != layout.chirp_samples:
        raise PlanningError(
            f"the chirp has {chirp_samples.size} samples but the layout reserves"
            f" {layout.chirp_samples}"
        )
    if sweep_samples.size != layout.sweep_samples:
        raise PlanningError(
            f"the sweep has {sweep_samples.size} samples but the layout reserves"
            f" {layout.sweep_samples}"
        )
    reference = int(sweep_output if chirp_output is None else chirp_output)
    channels = max(1, int(output_channels))
    if not 0 <= int(sweep_output) < channels:
        raise PlanningError(f"sweep output {sweep_output} is not one of {channels} channels")
    if not 0 <= reference < channels:
        raise PlanningError(
            f"chirp output {reference} is not one of {channels} channels: the capture would"
            " never hear the timing reference"
        )
    out = np.zeros((layout.total_samples, channels), dtype=float)
    out[layout.chirp_at : layout.chirp_at + chirp_samples.size, reference] += chirp_samples
    out[layout.sweep_at : layout.sweep_at + sweep_samples.size, int(sweep_output)] += sweep_samples
    out[layout.trailing_at : layout.trailing_at + chirp_samples.size, reference] += chirp_samples
    return out


# ---------------------------------------------------------------------------------
# The anchor
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TimingAnchor:
    """What two chirps said about one capture.

    :attr:`sweep_start` is the number the rest of the pipeline wants: where the sweep begins
    *in the capture*, so the deconvolution is anchored on a measured arrival instead of an
    assumed one.
    """

    samplerate: int
    #: Sub-sample capture index where the leading chirp arrived.
    lead_arrival: float
    #: ``lead_arrival + layout.sweep_at``: the sweep's own start in the capture.
    sweep_start: float
    #: ``sweep_start - layout.sweep_at``: this measurement's playback->capture offset.
    latency_samples: float
    #: The trailing chirp's arrival, or None when there was nothing to check against.
    trail_arrival: float | None = None
    #: Measured minus expected chirp separation, in samples (negative = samples went missing).
    dropped_samples: float = 0.0
    #: The same shortfall as a clock difference, parts per million.
    clock_ppm: float = 0.0
    #: Peak over the local correlation floor, dB, for each chirp.
    snr_db: float = 0.0
    trail_snr_db: float | None = None
    #: First-order timing uncertainty of :attr:`sweep_start`, ms.
    uncertainty_ms: float | None = None
    #: Which timing signal was detected.
    kind: str = "chirp"
    #: ``pair`` when both chirps were found, ``lead`` when only the leading one was.
    mode: str = "pair"
    #: Anything the operator has to know before trusting this anchor.
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def latency_ms(self) -> float:
        return 1000.0 * self.latency_samples / float(self.samplerate)

    @property
    def dropped_ms(self) -> float:
        return 1000.0 * self.dropped_samples / float(self.samplerate)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "mode": self.mode,
            "lead_arrival_sample": round(self.lead_arrival, 4),
            "sweep_start_sample": round(self.sweep_start, 4),
            "latency_ms": round(self.latency_ms, 5),
            "trail_arrival_sample": None
            if self.trail_arrival is None
            else round(self.trail_arrival, 4),
            "dropped_samples": round(self.dropped_samples, 3),
            "clock_ppm": round(self.clock_ppm, 3),
            "snr_db": round(self.snr_db, 2),
            "trail_snr_db": None if self.trail_snr_db is None else round(self.trail_snr_db, 2),
            "uncertainty_ms": None
            if self.uncertainty_ms is None
            else round(self.uncertainty_ms, 5),
            "problems": list(self.problems),
        }

    def __str__(self) -> str:
        trail = "transport unchecked" if self.trail_arrival is None else "chirps ok"
        plus_minus = 0.0 if self.uncertainty_ms is None else self.uncertainty_ms
        return (
            f"anchor {self.sweep_start:.3f} samples (latency {self.latency_ms:.3f} ms,"
            f" +-{plus_minus:.4f} ms) SNR {self.snr_db:.1f} dB, {trail}"
            + (f", {len(self.problems)} problem(s)" if self.problems else "")
        )


def _chirp_bandwidth(template: np.ndarray, samplerate: int) -> float:
    """The band the chirp actually occupies, from its own spectrum.

    The caller knows the band it *asked* for; the uncertainty needs the band that arrived,
    and measuring the template keeps the number honest when a rig renders something narrower.
    """
    spectrum = np.abs(np.fft.rfft(np.asarray(template, dtype=float)))
    if not np.any(spectrum):
        raise PlanningError("the timing chirp is silent")
    freqs = np.fft.rfftfreq(max(2 * (spectrum.size - 1), 2), 1.0 / int(samplerate))
    keep = spectrum >= 0.05 * float(np.max(spectrum))
    return max(float(freqs[keep][-1] - freqs[keep][0]), 1.0)


def _refine(magnitude: np.ndarray, index: int) -> float:
    """Sub-sample position of the peak of ``magnitude`` at ``index``."""
    index = int(index)
    left = float(magnitude[index - 1]) if index > 0 else 0.0
    right = float(magnitude[index + 1]) if index + 1 < magnitude.size else 0.0
    return float(index) + parabolic_vertex(left, float(magnitude[index]), right)


def _peak_snr_db(magnitude: np.ndarray, index: int, *, samplerate: int) -> float:
    """How far a peak stands above the correlation's own floor beside it.

    "Beside it" matters. The correlation of a whole sweep with the chirp template is large
    and would swamp a global median, so the floor is the median within
    :data:`FLOOR_RADIUS_MS` of the peak with :data:`PEAK_GUARD_MS` around it excluded.
    """
    radius = max(64, seconds_to_samples(FLOOR_RADIUS_MS / 1000.0, samplerate))
    guard = max(8, seconds_to_samples(PEAK_GUARD_MS / 1000.0, samplerate))
    low = max(0, index - radius)
    high = min(magnitude.size, index + radius)
    segment = np.concatenate(
        [magnitude[low : max(low, index - guard)], magnitude[min(high, index + guard) : high]]
    )
    if segment.size < 32:
        segment = magnitude
    floor = max(float(np.median(segment)), 1e-15)
    return float(lin_to_db(max(float(magnitude[index]), 1e-15)) - lin_to_db(floor))


def detect_anchor(
    capture: np.ndarray,
    *,
    chirp: np.ndarray,
    layout: TimingLayout,
    samplerate: int,
    bandwidth_hz: float | None = None,
    min_snr_db: float = DEFAULT_MIN_SNR_DB,
    max_latency_s: float = DEFAULT_MAX_LATENCY_S,
    trail_window_ms: float = DEFAULT_TRAIL_WINDOW_MS,
    kind: str = "chirp",
) -> TimingAnchor:
    """Find the chirps in a capture and say what they imply about the sweep.

    ``chirp`` is the exact array that was played
    (:meth:`~minirew.signals.TimingChirp.render`), so the matched filter is a copy of the
    transmitted signal and each peak is its autocorrelation.

    Normally both chirps are found and returned as a pair. When the capture is too short to
    hold a pair at all - a truncated tail, the common real case - the leading chirp alone is
    returned with a problem on it: its timing is still good, only the transport check is
    lost. Raises :class:`~minirew.errors.CaptureError` when not even that much is there.
    """
    fs = int(samplerate)
    if fs <= 0:
        raise PlanningError(f"samplerate must be positive, got {samplerate}")
    cap = np.asarray(capture, dtype=float).reshape(-1)
    template = np.asarray(chirp, dtype=float).reshape(-1)
    if cap.size == 0:
        raise CaptureError("empty capture; no timing chirp in it")
    if template.size == 0:
        raise CaptureError("empty timing chirp")
    if cap.size < template.size:
        raise CaptureError(
            f"capture ({cap.size} samples) is shorter than the timing chirp ({template.size})"
        )
    if bandwidth_hz is not None and bandwidth_hz <= 0:
        raise PlanningError(f"bandwidth_hz must be positive, got {bandwidth_hz}")
    if max_latency_s <= 0:
        raise PlanningError(f"max_latency_s must be positive, got {max_latency_s}")
    if trail_window_ms < 0:
        raise PlanningError(f"trail_window_ms cannot be negative, got {trail_window_ms}")

    correlation = np.abs(matched_filter(cap, template))
    if correlation.size == 0 or not np.any(correlation):
        raise CaptureError("the timing chirp matched nothing; the capture is silent")

    separation = layout.chirp_separation_samples
    window = seconds_to_samples(float(trail_window_ms) / 1000.0, fs)
    latency_limit = seconds_to_samples(float(max_latency_s), fs)
    problems: list[str] = []
    mode = "pair"

    if separation + template.size > cap.size + window:
        # The trailing chirp cannot be in this capture at all: fall back to the leading one.
        mode = "lead"
        limit = min(correlation.size, latency_limit + 1)
        candidate = int(np.argmax(correlation[:limit]))
        problems.append(
            "the capture ended before the trailing chirp, so the dropped-sample check was"
            " skipped: lengthen the capture tail"
        )
    else:
        partners = maximum_filter1d(correlation, size=2 * window + 1, mode="constant", cval=0.0)
        shifted = np.zeros_like(correlation)
        shifted[: correlation.size - separation] = partners[separation:]
        score = np.minimum(correlation, shifted)
        # A candidate is only usable if its partner could still be inside the capture, with
        # the trail window of slack: a capture that *dropped* samples has its trailing chirp
        # earlier than the separation says, and that is exactly the case to keep findable.
        limit = min(
            correlation.size,
            cap.size - template.size - separation + window + 1,
            latency_limit + 1,
        )
        candidate = int(np.argmax(score[:limit]))

    lead = _refine(correlation, candidate)
    lead_snr = _peak_snr_db(correlation, candidate, samplerate=fs)
    if lead_snr < float(min_snr_db):
        raise CaptureError(
            f"no timing chirp found: the best candidate was only {lead_snr:.1f} dB above the"
            f" correlation's own floor there (minimum {float(min_snr_db):.1f} dB). Nothing was"
            " played out of the reference speaker, the reference is muted, or the capture is"
            " all noise."
        )

    latency = lead - layout.chirp_at
    sweep_start = lead + layout.sweep_at
    trail: float | None = None
    trail_snr: float | None = None
    dropped = 0.0
    ppm = 0.0
    if mode == "pair":
        low = max(0, candidate + separation - window)
        high = min(correlation.size, candidate + separation + window + 1)
        partner = int(np.argmax(correlation[low:high])) + low
        trail = _refine(correlation, partner)
        trail_snr = _peak_snr_db(correlation, partner, samplerate=fs)
        dropped = float(trail - lead) - separation
        ppm = 1e6 * dropped / max(separation, 1)
        if trail_snr < float(min_snr_db):
            problems.append(
                f"the trailing chirp is only {trail_snr:.1f} dB above the floor beside it, so"
                " the transport check is weak"
            )
        elif abs(dropped) > DROP_TOLERANCE_SAMPLES:
            direction = "dropped" if dropped < 0 else "duplicated"
            problems.append(
                f"the capture {direction} {abs(dropped):.0f} samples"
                f" ({abs(dropped) * 1000.0 / fs:.2f} ms, {abs(ppm):.0f} ppm) between the two"
                " chirps: the sweep spans them, so its timing is compressed and the"
                " measurement is not usable"
            )

    bandwidth = bandwidth_hz if bandwidth_hz is not None else _chirp_bandwidth(template, fs)
    uncertainty = arrival_uncertainty_ms(bandwidth, snr_linear=db_to_lin(max(lead_snr, 0.0)))
    return TimingAnchor(
        samplerate=fs,
        lead_arrival=lead,
        sweep_start=sweep_start,
        latency_samples=latency,
        trail_arrival=trail,
        dropped_samples=dropped,
        clock_ppm=ppm,
        snr_db=lead_snr,
        trail_snr_db=trail_snr,
        uncertainty_ms=uncertainty,
        kind=kind,
        mode=mode,
        problems=tuple(problems),
    )


# ---------------------------------------------------------------------------------
# Across a run
# ---------------------------------------------------------------------------------


def summarize_anchors(anchors: Sequence[tuple[str, TimingAnchor]]) -> dict[str, Any]:
    """How steady the timing was across a run, and what that says.

    A single anchor says whether *this* sweep was timed. The spread of latency over a whole
    run answers the question the old ``alignment='self'`` had to assume the answer to - *is
    the playback->capture offset the same for every measurement?* - and a run whose anchors
    jitter by milliseconds is telling you the offset was never a constant, whatever any
    individual sweep looked like.
    """
    if not anchors:
        raise PlanningError("no anchors to summarise")
    named = [(str(name), anchor) for name, anchor in anchors]
    latencies = [anchor.latency_ms for _, anchor in named]
    spread = max(latencies) - min(latencies)
    problems = sorted(f"{name}: {problem}" for name, anchor in named for problem in anchor.problems)
    return {
        "measurements": len(named),
        "anchored": len(named),
        "latency_ms_min": round(min(latencies), 5),
        "latency_ms_max": round(max(latencies), 5),
        "latency_spread_ms": round(spread, 5),
        "worst_snr_channel": min(named, key=lambda item: item[1].snr_db)[0],
        "worst_snr_db": round(min(anchor.snr_db for _, anchor in named), 2),
        "unchecked": [name for name, anchor in named if anchor.trail_arrival is None],
        "dropped_measurements": [
            name for name, anchor in named if abs(anchor.dropped_samples) > DROP_TOLERANCE_SAMPLES
        ],
        "max_clock_ppm": round(max(abs(anchor.clock_ppm) for _, anchor in named), 3),
        "problems": problems,
        "stable": spread <= 1.0 and not problems,
    }


def anchor_table(anchors: Sequence[tuple[str, TimingAnchor]]) -> str:
    """The per-channel anchor table the CLI prints."""
    rows = [
        [
            name,
            f"{anchor.sweep_start:.3f}",
            f"{anchor.latency_ms:+.4f}",
            f"{anchor.snr_db:.1f}",
            "" if anchor.uncertainty_ms is None else f"{anchor.uncertainty_ms:.4f}",
            f"{anchor.dropped_samples:+.0f}" if anchor.dropped_samples else "",
            f"{anchor.clock_ppm:+.0f}" if anchor.clock_ppm else "",
            "ok" if anchor.ok else "check",
        ]
        for name, anchor in anchors
    ]
    return format_table(
        ["channel", "sweep/start", "latency/ms", "SNR/dB", "+/-ms", "drop", "ppm", ""],
        rows,
        align="<<>><>><<<>>>",
    )
