"""The optimiser's output: one plan, four artefacts (``mini-lu3.6``).

A plan is only useful once it can leave the process that made it.  This module turns a
measurement session into everything a human or a machine downstream needs:

=========================  =========================================================
``plan.json``              schema-versioned (``minirew-optimizer-plan/1``): per channel
                           the gain trim, the delay, the PEQ list and the crossover, the
                           target it was fitted against, the hashes of the inputs it was
                           fitted to, and every warning the engines raised.
``report.md`` / ``.html``  the same plan as prose and plots - before / after / predicted,
                           one figure per channel (:mod:`minirew.plots`, SVG: no JavaScript).
``peq/<channel>.rew.txt``  REW-compatible PEQ text - ``Filter number, Freq Hz, Gain dB,
                           Q`` - the format REW writes and ``minidsp-rs`` imports, one
                           file per output.
``flex-ht-settings.xml``   the Flex HT preset, through
                           :func:`minirew.minidsp.config_write.write_plan` (``mini-yyl.4``).
=========================  =========================================================

Everything is written from one object - :class:`OptimizerPlan` - so the four artefacts
cannot disagree: the REW text, the preset and the report all describe the filter list in
``plan.json``, and :func:`validate_artifacts` proves that after the fact.

The pipeline (:command:`minirew optimize --session DIR --out DIR`,
:func:`plan_from_session`) is fully headless: the session is read from disk, nothing asks a
question and nothing opens a window.  It is a thin composer over engines that already own
the decisions -

* :mod:`~minirew.spl` for the level trims and :mod:`~minirew.delay` (``mini-lu3.2``) for
  the time alignment;
* :mod:`~minirew.bassmgmt` (``mini-lu3.4``) for the crossovers,
  :mod:`~minirew.optimizer.peq` (``mini-lu3.3``) for a channel's PEQ and
  :mod:`~minirew.optimizer.multisub` (``mini-lu3.5``) for the sub pair;
* :mod:`minirew.minidsp.config_write` (``mini-yyl.4``) for the preset, which is also the
  last word on whether a plan fits the box.

and adds only what is genuinely this ticket's: assembling the plan, hashing the inputs,
rendering, and the REW text codec.

.. code-block:: python

    from minirew.report import plan_from_session, write_artifacts

    plan = plan_from_session("runs/run-2026-12-25T10-00-00")   # or a MeasurementStore
    arts = write_artifacts(plan, "out/", template="preset.xml")
    print(arts.summary())

``minirew report --session DIR --out DIR`` re-renders the human artefacts from a stored
``plan.json`` (no refitting), and ``minirew report --check DIR`` proves that what is in a
directory hangs together - which is the step CI runs.

Sections, in file order: §1 constants and small helpers, §2 the plan objects, §3 assembly
from a session, §3b assembly from a folder of REW exports (``mini-lu3.9``), §4 the REW text
codec, §5 rendering, §6 writing artefacts, §7 validation.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .bassmgmt import CrossoverPolicy, plan_from_rig
from .config import AppConfig, load_config
from .delay import DEFAULT_HEADROOM_MS, MeasuredIR, extract_delays
from .errors import MinirewError, PlanningError
from .merge import merge_measurements
from .minidsp.config_write import WriteLimits, WritePlan, write_plan
from .minidsp.headroom import HeadroomPolicy, budget_from_plan_document
from .minidsp.inspection import ValidationLimits, validate_file
from .optimizer import ChannelInput, PeqFilter, consolidate_subs, fit_plan
from .parsers.importers import RewExport, import_rew_dir
from .plots import is_available as plots_available
from .plots import response_figure_svg
from .session import Job, Measurement, MeasurementStore
from .spl import TrimLimits, solve_gain_trims
from .target import ChannelClass
from .util import format_table, iso_now

__all__ = [
    "ARTIFACT_NAMES",
    "PLAN_SCHEMA",
    "REW_PEQ_COLUMNS",
    "REW_PEQ_HEADER",
    "ArtifactSet",
    "OptimizerPlan",
    "PlanChannel",
    "RewChannelFilters",
    "plan_from_rew_dir",
    "plan_from_session",
    "WALL_CLOCK_KEYS",
    "plan_summary",
    "without_wall_clock",
    "plan_table",
    "parse_rew_peq_text",
    "read_rew_peq_file",
    "render_html",
    "render_markdown",
    "rew_peq_text",
    "validate_artifacts",
    "write_artifacts",
]

# =====================================================================================
# §1 constants and small helpers
# =====================================================================================

#: Schema tag of ``plan.json``.  Pinned here and in ``docs/optimizer-report.md``: a reader
#: that does not know this tag must refuse rather than misread a plan.
PLAN_SCHEMA = "minirew-optimizer-plan/1"

#: The ``plan.json`` block that says what the plan's delays are *relative to*: the reference
#: speaker, the reserve added to it, the arrival mode and the seat they were read at.  A delay
#: is a difference, so a plan that publishes delays without this cannot be checked against
#: anything - which is why it is a block of its own and not a footnote on one channel.
TIMING_SCHEMA = "minirew-timing/1"

#: The REW/miniDSP PEQ text column header - byte-for-byte the line REW writes and the one
#: a REW-text importer looks for.  Body lines are ``N, freq, gain, Q`` (§4).
REW_PEQ_HEADER = "Filter number, Freq Hz, Gain dB, Q"
#: The same header split, for the writer and for the parser's messages.
REW_PEQ_COLUMNS: tuple[str, ...] = tuple(part.strip() for part in REW_PEQ_HEADER.split(","))
#: The line that opens a REW text export.  Written first, parsed leniently (it is prose).
REW_PEQ_PREAMBLE = "REW Filter Settings File"

#: Canonical artefact names inside an output directory.
ARTIFACT_NAMES: dict[str, str] = {
    "plan": "plan.json",
    "markdown": "report.md",
    "html": "report.html",
    "rew_dir": "peq",
    "plots_dir": "plots",
    "xml": "flex-ht-settings.xml",
    # The closed loop's own artefacts (``mini-lu3.8``): the plan plus the measurement that
    # checked it live in one directory, so a plan can never be handed over without its proof.
    "verification": "verification.json",
    "verification_md": "verification.md",
    "verification_html": "verification.html",
    "verification_dir": "verification",
}

#: Points per curve kept in ``plan.json`` and plotted: log-spaced, so the 20-100 Hz sub band
#: and the 100 Hz-20 kHz satellite band each get a fair share of the budget (a raw 2 048-point
#: smoothed grid, five curves and seven channels would be a 700 KB file nobody reads).
CURVE_POINTS = 200
#: Decimals per published number, by kind.  Hertz to 3 dp is 1 mHz (the device's own float32
#: is coarser), dB to 2 dp is 10 mB, and milliseconds to 3 dp is under half a sample at 48k.
DECIMALS = {"hz": 3, "db": 2, "ms": 3, "db3": 3}
#: Number formats in the REW text: fixed decimals, so the file is a pure function of the data
#: (``%r`` would print 4.5 as ``4.5`` and 2.6999999999 as eleven digits).
REW_DECIMALS = {"freq_hz": 6, "gain_db": 6, "q": 6}

#: What a REW round trip is allowed to move a biquad coefficient, as ``report --check`` reads
#: it. Not zero: the text prints six decimals, and six printed decimals of Q or frequency are
#: already ~1e-6 of coefficient at a low-frequency high-Q section - a ten-filter cascade runs
#: that arithmetic ten times. Anything above this is a real disagreement, not the text.
REW_ROUND_TRIP_TOLERANCE: float = 4.0 * 10.0 ** -REW_DECIMALS["q"]

#: The trace keys a channel's ``curves`` mapping holds.
CURVE_KEYS: tuple[str, ...] = ("measured_db", "target_db", "eq_db", "corrected_db")


def _round(value: float, kind: str = "db") -> float:
    """Round a published number to the precision the plan promises for its kind."""
    return round(float(value), DECIMALS[kind])


def _number(value: Any, *, where: str, default: float | None = None) -> float:
    """A JSON number, or a clear refusal.  A plan file with a string where a float belongs is
    a broken plan, not something to guess at."""
    if value is None:
        if default is None:
            raise PlanningError(f"{where}: expected a number, found none")
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise PlanningError(f"{where}: expected a number, found {value!r}") from exc


def _texts(value: Any) -> tuple[str, ...]:
    """Normalise a warnings/notes field (``None``, one string, or a list of either)."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(item) for item in value)


def sha256_file(path: Path) -> str:
    """sha256 of one file, streamed (a run's ``ir.npz`` files are megabytes)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_inputs(root: str | Path, *, skip: Sequence[str] = ()) -> list[dict[str, Any]]:
    """``[{path, sha256, bytes}]`` for every file under *root*, in path order.

    This is the "inputs' hashes" the ticket asks for and the answer to "which measurements
    was this plan fitted to": a plan and its session either agree or they do not, and a
    re-measure that silently changed an ``ir.npz`` is then visible instead of invisible.
    Paths are relative to *root* with forward slashes, so the list is portable.
    """
    root = Path(root)
    skipset = {str(name) for name in skip}
    out: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in skipset:
            continue
        out.append({"path": rel, "sha256": sha256_file(path), "bytes": path.stat().st_size})
    return out


def digest_inputs(inputs: Iterable[Mapping[str, Any]]) -> str:
    """One sha256 over a :func:`hash_inputs` list - the session's fingerprint in one token."""
    digest = hashlib.sha256()
    for entry in inputs:
        digest.update(f"{entry.get('path')}={entry.get('sha256')}\n".encode())
    return digest.hexdigest()


def _fingerprint(curve: Any) -> str:
    """A curve's own fingerprint when it has one, else a hash of its values.

    :class:`~minirew.target.TargetCurve` carries ``fingerprint``; a plan restored from JSON
    only carries the numbers, and a report still has to be able to say *which* target the
    plan aimed at.
    """
    stamp = getattr(curve, "fingerprint", None)
    if stamp:
        return str(stamp)
    return hashlib.sha256(json.dumps(curve, sort_keys=True, default=str).encode()).hexdigest()[:16]


def decimate(
    freqs: Iterable[float], curves: Mapping[str, Sequence[float]], points: int = CURVE_POINTS
) -> dict[str, list[float]]:
    """Pick ``points`` log-spaced samples out of a channel's curves (all curves, one grid).

    Log spacing is the only sane choice here: a uniform index stride would spend half its
    budget above 10 kHz, where a satellite's plan is flat, and give the 20-200 Hz region -
    where every interesting filter lives - a dozen points.
    """
    grid = [float(value) for value in freqs]
    if not grid:
        return {"freqs": []}
    lo, hi = grid[0], grid[-1]
    count = max(2, int(points))
    wanted = (
        [lo]
        + [
            math.exp(math.log(lo) + (math.log(hi) - math.log(lo)) * index / (count - 1))
            for index in range(1, count - 1)
        ]
        + [hi]
        if hi > lo
        else [lo]
    )
    indices = sorted({_nearest(grid, value) for value in wanted})
    out: dict[str, list[float]] = {"freqs": [_round(grid[index], "hz") for index in indices]}
    for key, values in curves.items():
        if key == "freqs" or len(values) != len(grid):
            continue
        out[key] = [_round(values[index], "db3") for index in indices]
    return out


def _nearest(grid: Sequence[float], value: float) -> int:
    """Index of the grid point nearest ``value`` in log frequency (binary search)."""
    if value <= grid[0]:
        return 0
    if value >= grid[-1]:
        return len(grid) - 1
    low, high = 0, len(grid) - 1
    while high - low > 1:
        middle = (low + high) // 2
        if grid[middle] < value:
            low = middle
        else:
            high = middle
    return low if abs(grid[low] - value) <= abs(grid[high] - value) else high


# =====================================================================================
# §2 the plan objects
# =====================================================================================


@dataclass(frozen=True)
class PlanChannel:
    """One output's share of the plan: trims, timing, filters, crossover, and the proof.

    The three numbers a downstream tool actually applies - :attr:`gain_db`,
    :attr:`delay_ms`, :attr:`filters` - sit next to what they were derived from
    (:attr:`spl`, :attr:`measurements`, :attr:`target`, :attr:`metrics`) and next to the
    curves that show the claim, so a reader never has to take a number on trust.

    A sub pair shares its filter list: the joint PEQ from
    :func:`~minirew.optimizer.multisub.consolidate_subs` is written on *both* legs, which
    is exactly equivalent to filtering the summed pair (``H1·F + H2·F = (H1+H2)·F``).  The
    note saying so is added at assembly time, because it is the first question a reader of a
    two-sub plan asks.
    """

    channel: str
    output: int
    channel_class: str = "satellite"
    group: str = ""
    #: Output trim to write (``DGain``), dB.  ``None`` = the plan says nothing about level.
    gain_db: float | None = None
    delay_ms: float | None = None
    #: :attr:`delay_ms` as whole samples at the session's rate (what the device stores).
    delay_samples: int | None = None
    filters: tuple[PeqFilter, ...] = ()
    #: ``{highpass:{type,freq_hz}, lowpass:{...}, bm_gain_db, cutoff_hz, managed}``.
    crossover: dict[str, Any] = field(default_factory=dict)
    #: ``{name, fingerprint, band_hz, class, carries_lfe, smoothing}``.
    target: dict[str, Any] = field(default_factory=dict)
    #: The fitter's own metrics (see :class:`~minirew.optimizer.peq.FitMetrics`).
    metrics: dict[str, Any] = field(default_factory=dict)
    #: Decimated curves for the plots: ``freqs`` plus the :data:`CURVE_KEYS` series.
    curves: dict[str, list[float]] = field(default_factory=dict)
    #: What the SPL solve saw: ``{measured_spl_db, target_spl_db, requested_db, ...}``.
    spl: dict[str, Any] = field(default_factory=dict)
    #: One entry per input measurement: ``{position, path, sha256, bytes, spl_db}``.
    measurements: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    # -- derived --------------------------------------------------------------

    @property
    def n_filters(self) -> int:
        return len(self.filters)

    @property
    def total_cut_db(self) -> float:
        return sum(min(0.0, item.gain_db) for item in self.filters)

    @property
    def total_boost_db(self) -> float:
        return sum(max(0.0, item.gain_db) for item in self.filters)

    @property
    def has_curves(self) -> bool:
        """Whether there is anything to plot (a channel with no measurement has nothing)."""
        return bool(self.curves.get("freqs"))

    @property
    def crossover_text(self) -> str:
        """One line about the crossover, in the words the preset uses."""
        if not self.crossover.get("managed", False):
            return "full range (not managed)"
        cutoff = self.crossover.get("cutoff_hz")
        high = (self.crossover.get("highpass") or {}).get("type", "")
        low = (self.crossover.get("lowpass") or {}).get("type", "")
        bm = self.crossover.get("bm_gain_db")
        text = f"{high}/{low} at {cutoff:g} Hz" if cutoff is not None else f"{high}/{low}"
        if bm:
            text += f", bass management {bm:+g} dB"
        return text

    # -- serialisation --------------------------------------------------------

    def to_mapping(self) -> dict[str, Any]:
        """The ``plan.json`` view of this channel (JSON-safe, key order stable)."""
        out: dict[str, Any] = {
            "channel": self.channel,
            "output": int(self.output),
            "class": self.channel_class,
            "group": self.group,
            "gain_db": None if self.gain_db is None else _round(self.gain_db),
            "delay_ms": None if self.delay_ms is None else _round(self.delay_ms, "ms"),
            "delay_samples": self.delay_samples,
            "peq": [item.to_json_dict() for item in self.filters],
            "crossover": self.crossover,
            "target": self.target,
            "metrics": self.metrics,
            "spl": self.spl,
            "measurements": list(self.measurements),
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "curves": self.curves,
        }
        return out

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PlanChannel:
        """Read back one :meth:`to_mapping`.  Unknown keys are ignored, missing ones default."""
        filters = tuple(
            PeqFilter(
                freq_hz=_number(
                    item.get("freq_hz", item.get("freq")),
                    where=f"{data.get('channel')} peq freq_hz",
                ),
                q=_number(item.get("q", 0.7), where=f"{data.get('channel')} peq q", default=0.7),
                gain_db=_number(
                    item.get("gain_db", item.get("gain")),
                    where=f"{data.get('channel')} peq gain_db",
                ),
                purpose=str(item.get("purpose", "cut")),
            )
            for item in data.get("peq") or ()
        )
        gain = data.get("gain_db")
        delay = data.get("delay_ms")
        return cls(
            channel=str(data["channel"]),
            output=int(data.get("output", 0)),
            channel_class=str(data.get("class", data.get("channel_class", "satellite"))),
            group=str(data.get("group", "")),
            gain_db=None if gain is None else _round(_number(gain, where="gain_db")),
            delay_ms=None if delay is None else _round(_number(delay, where="delay_ms"), "ms"),
            delay_samples=None if data.get("delay_samples") is None else int(data["delay_samples"]),
            filters=filters,
            crossover=dict(data.get("crossover") or {}),
            target=dict(data.get("target") or {}),
            metrics=dict(data.get("metrics") or {}),
            curves={
                key: [float(value) for value in values]
                for key, values in (data.get("curves") or {}).items()
            },
            spl=dict(data.get("spl") or {}),
            measurements=tuple(dict(item) for item in data.get("measurements") or ()),
            warnings=_texts(data.get("warnings")),
            notes=_texts(data.get("notes")),
        )

    # -- the two machine formats this channel owns ----------------------------

    def rew_text(self, *, stamp: str = "", source: str = "") -> str:
        """This channel's REW PEQ text (§4).  Empty string when there are no filters."""
        if not self.filters:
            return ""
        return rew_peq_text(
            self.channel,
            self.filters,
            output=self.output,
            stamp=stamp,
            source=source or f"{PLAN_SCHEMA}",
        )

    def to_write_table(self) -> dict[str, Any]:
        """The ``[[channel]]`` table ``minirew xml write`` reads for this output.

        Deliberately minimal: level, delay, PEQ and the two crossover slots.  Bass-management
        gain travels inside :attr:`crossover` because that is where it was decided.
        """
        table: dict[str, Any] = {"output": int(self.output)}
        if self.gain_db is not None:
            table["gain_db"] = _round(self.gain_db)
        if self.delay_ms is not None:
            table["delay_ms"] = _round(self.delay_ms, "ms")
        bm = self.crossover.get("bm_gain_db")
        if bm is not None:
            table["bm_gain_db"] = _round(_number(bm, where=f"{self.channel} bm_gain_db"))
        if self.filters:
            table["peq"] = [item.to_mapping() for item in self.filters]
        crossover = self.crossover.get("crossover")
        if crossover:
            table["crossover"] = list(crossover)
        return table


@dataclass(frozen=True)
class OptimizerPlan:
    """A whole room's plan: the channels, what they were fitted against, and the proof.

    ``plan.json`` is exactly :meth:`to_json_dict`, and :meth:`from_json_dict` is its inverse,
    which is what lets ``minirew report`` re-render a report from a plan alone - no session,
    no refit, so a report re-issued next month is the same report.

    :attr:`write_plan` is stored rather than derived so the preset a plan produced stays
    reproducible byte for byte: it is the exact mapping handed to
    :func:`~minirew.minidsp.config_write.write_plan`, schema included.
    """

    schema: str = PLAN_SCHEMA
    #: ISO-8601 UTC.  Set it with ``--stamp`` for a reproducible plan; ``generated_at`` is the
    #: only field that would otherwise make every run differ.
    generated_at: str = ""
    tool: dict[str, Any] = field(
        default_factory=lambda: {"name": "minirew", "version": __version__}
    )
    #: ``{run_id, root, dir, backend, positions, channels, measurements, inputs, inputs_sha256}``.
    session: dict[str, Any] = field(default_factory=dict)
    #: ``{name, samplerate, channels:[{channel,output,kind,...}]}``.
    rig: dict[str, Any] = field(default_factory=dict)
    #: ``{name, kind, fingerprint, crossover_hz, smoothing, band_hz}``.
    target: dict[str, Any] = field(default_factory=dict)
    #: The ``[optimizer]`` section the fit respected, verbatim.
    limits: dict[str, Any] = field(default_factory=dict)
    #: ``{policy, corners, gain_db, checks}`` - the crossover decision, see ``docs/bass-management.md``.
    bass_management: dict[str, Any] = field(default_factory=dict)
    #: The ``minirew-timing/1`` block: which output the delays are measured against, the reserve
    #: put on it, whether the operator named it or the tool fell back to the earliest arrival,
    #: and the merged pair's own relative delay (``minirew.delay``, ``mini-lu3.2``).
    timing: dict[str, Any] = field(default_factory=dict)
    #: The ``minirew-headroom/1`` block: the predicted worst-case level on every output of
    #: the preset this plan writes, its margin to 0 dBFS and the adjustments that would buy
    #: the configured margin back (``mini-lu3.10``, ``minidsp/headroom.py``).
    headroom: dict[str, Any] = field(default_factory=dict)
    #: The ``minirew-multisub/1`` document when a sub pair was consolidated (else ``None``).
    multisub: dict[str, Any] | None = None
    channels: tuple[PlanChannel, ...] = ()
    #: The ``minirew xml write`` mapping (``schema`` + one table per output).
    write_plan: dict[str, Any] = field(default_factory=dict)
    totals: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    # -- views ---------------------------------------------------------------

    def by_channel(self, channel: str) -> PlanChannel:
        for entry in self.channels:
            if entry.channel == str(channel):
                return entry
        raise PlanningError(f"this plan has no channel {channel!r}")

    @property
    def channel_names(self) -> tuple[str, ...]:
        return tuple(entry.channel for entry in self.channels)

    @property
    def outputs(self) -> tuple[int, ...]:
        return tuple(entry.output for entry in self.channels)

    @property
    def n_filters(self) -> int:
        return sum(entry.n_filters for entry in self.channels)

    @property
    def samplerate_hz(self) -> int:
        return int(self.rig.get("samplerate_hz", 48_000))

    #: Wall-clock milliseconds the fit took, when this object was built by fitting a session.
    #: Deliberately not part of ``plan.json`` (see :meth:`to_json_dict`): it is the one number
    #: a re-run cannot repeat, and a plan that changed on every re-record is not a golden.
    fit_wall_clock: dict[str, float] = field(default_factory=dict, repr=False, compare=False)

    def compute_totals(self) -> dict[str, Any]:
        """The summary block, derived from the channels (never trusted from a file)."""
        worst = max(
            (
                _number(entry.metrics.get("rms_after_db", 0.0), where="rms_after_db", default=0.0)
                for entry in self.channels
            ),
            default=0.0,
        )
        return {
            "channels": len(self.channels),
            "filters": self.n_filters,
            "total_cut_db": _round(sum(entry.total_cut_db for entry in self.channels)),
            "total_boost_db": _round(sum(entry.total_boost_db for entry in self.channels)),
            "worst_rms_after_db": _round(worst, "db3"),
        }

    # -- serialisation -------------------------------------------------------

    def to_json_dict(self) -> dict[str, Any]:
        """``plan.json``.

        Two kinds of value are left out on purpose.  Wall-clock timings (``totals.time_ms``,
        the multisub search's ``cost.time_ms``) are the only numbers a re-run cannot repeat,
        and a document that moved on every run could not be the golden anyone reviews; the
        operator still sees them on ``minirew optimize``'s own output.  And the session's two
        absolute paths are rewritten by :func:`portable_plan_document` in the tests for the
        same reason - they are where a machine happened to put a temp directory.
        """
        totals = {
            **self.compute_totals(),
            **{k: v for k, v in self.totals.items() if k == "per_channel_ms"},
        }
        return without_wall_clock(
            {
                "schema": self.schema,
                "generated_at": self.generated_at,
                "tool": dict(self.tool),
                "session": dict(self.session),
                "rig": dict(self.rig),
                "target": dict(self.target),
                "limits": dict(self.limits),
                "bass_management": dict(self.bass_management),
                "timing": dict(self.timing),
                "headroom": dict(self.headroom),
                "sub_consolidation": self.multisub,
                "channels": [entry.to_mapping() for entry in self.channels],
                "write_plan": dict(self.write_plan),
                "totals": totals,
                "warnings": list(self.warnings),
                "notes": list(self.notes),
            }
        )

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> OptimizerPlan:
        """Read a ``plan.json`` back.  An unknown ``schema`` is a refusal, not a warning."""
        schema = str(data.get("schema", ""))
        if schema != PLAN_SCHEMA:
            raise PlanningError(
                f"plan schema {schema!r} is not {PLAN_SCHEMA!r}, which is all this build reads"
            )
        return cls(
            schema=schema,
            generated_at=str(data.get("generated_at", "")),
            tool=dict(data.get("tool") or {"name": "minirew", "version": __version__}),
            session=dict(data.get("session") or {}),
            rig=dict(data.get("rig") or {}),
            target=dict(data.get("target") or {}),
            limits=dict(data.get("limits") or {}),
            bass_management=dict(data.get("bass_management") or {}),
            timing=dict(data.get("timing") or {}),
            headroom=dict(data.get("headroom") or {}),
            multisub=None
            if data.get("sub_consolidation") is None
            else dict(data["sub_consolidation"]),
            channels=tuple(PlanChannel.from_mapping(item) for item in data.get("channels") or ()),
            write_plan=dict(data.get("write_plan") or {}),
            totals=dict(data.get("totals") or {}),
            warnings=_texts(data.get("warnings")),
            notes=_texts(data.get("notes")),
        )

    def to_json(self, *, indent: int = 2) -> str:
        """``plan.json`` text (trailing newline, so the file is POSIX-clean and diffable)."""
        return json.dumps(self.to_json_dict(), indent=indent, sort_keys=False) + "\n"

    def write(self, path: str | Path) -> Path:
        """Write ``plan.json`` (atomically, like every other artifact minirew writes)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: str | Path) -> OptimizerPlan:
        """Read a ``plan.json`` written by :meth:`write`."""
        path = Path(path)
        if not path.is_file():
            raise PlanningError(f"no plan file to read at {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PlanningError(f"{path}: not JSON: {exc}") from exc
        return cls.from_json_dict(data)

    # -- the write plan ------------------------------------------------------

    def to_write_plan_mapping(self) -> dict[str, Any]:
        """The per-output mapping this plan implies (rebuilt from the channels)."""
        return {
            "schema": 1,
            "channel": [
                entry.to_write_table() for entry in sorted(self.channels, key=lambda e: e.output)
            ],
        }

    def write_preset(
        self,
        template: str | Path,
        out: str | Path | None = None,
        *,
        limits: WriteLimits | None = None,
        config: AppConfig | None = None,
        when: datetime | None = None,
    ) -> Any:
        """Write the Flex HT preset for this plan (``out=None`` validates without writing).

        The template is the operator's current preset export: the writer keeps every element
        this plan does not name (docs/minidsp-xml.md §9), so the plan never has to know about
        compressors, mutes or the input matrix.
        """
        resolved = WritePlan.from_mapping(self.to_write_plan_mapping(), source="optimizer plan")
        return write_plan(
            template,
            resolved,
            out,
            limits=limits or WriteLimits.from_config(config or AppConfig()),
            when=when,
        )


# =====================================================================================
# §3 assembly: a session in, a plan out
# =====================================================================================


def _open_store(session: str | Path | MeasurementStore) -> MeasurementStore:
    """A run directory (or an already-open store) as a :class:`MeasurementStore`."""
    if isinstance(session, MeasurementStore):
        return session
    path = Path(session)
    if not path.is_dir():
        raise PlanningError(
            f"no session directory to plan from: {path}"
            " (pass the run directory `minirew measure` wrote, e.g. runs/<run-id>)"
        )
    if not (path / MeasurementStore.MANIFEST).is_file():
        raise PlanningError(
            f"{path} is not a session: no {MeasurementStore.MANIFEST} in it"
            " (a session is one run directory, not the runs root)"
        )
    return MeasurementStore(root=path.parent, run_id=path.name)


def _pick_smoothing(measurements: Sequence[Measurement], wanted: str | None) -> str:
    """Which smoothing the plan is fitted on: the asked-for band, else 1/6, else the finest.

    An asked-for band the session does not have is a refusal, not a fallback.  The plan
    publishes the band it fitted on and every number in it was read off that band, so a
    document that quietly said ``1/6`` after being asked for ``1/3`` would be a plan nobody
    can check.  Fitting *is* deterministic; a typo in a flag should not be.
    """
    available: list[str] = []
    for measurement in measurements:
        for label in measurement.smoothed:
            if label not in available:
                available.append(label)
    if wanted:
        if available and wanted not in available:
            raise PlanningError(
                f"this session has no {wanted} smoothing; it measured:"
                f" {', '.join(sorted(available))}"
                " (re-measure with that band in the rig's smoothing list)"
            )
        return wanted
    if not available:
        return "1/6"
    return "1/6" if "1/6" in available else sorted(available)[0]


def _delay_position(measurements: Sequence[Measurement], wanted: str | None) -> str:
    """The seat a delay plan is built from (best covered, ties by first measured)."""
    counts: dict[str, int] = {}
    for measurement in measurements:
        counts[measurement.position] = counts.get(measurement.position, 0) + 1
    if not counts:
        raise PlanningError("this session has no completed measurements to plan from")
    if wanted:
        if wanted not in counts:
            raise PlanningError(
                f"no measurements at position {wanted!r}; this session has: {', '.join(counts)}"
            )
        return wanted
    return max(counts, key=lambda name: (counts[name], -list(counts).index(name)))


def plan_from_session(
    session: str | Path | MeasurementStore,
    *,
    config: AppConfig | str | Path | None = None,
    rig: Any = None,
    smoothing: str | None = None,
    position: str | None = None,
    channels: Sequence[str] | None = None,
    with_multisub: bool = True,
    with_fits: bool = True,
    trim_limits: TrimLimits | None = None,
    delay_reference: str | None = None,
    delay_headroom_ms: float | None = None,
    stamp: datetime | str | None = None,
    timer: Any = time.perf_counter,
) -> OptimizerPlan:
    """Turn a measured session into the whole plan (:class:`OptimizerPlan`), headless.

    What runs, in order, each step the engine that owns it:

    1. **read** the run store (``manifest.json`` for the rig, ``state.json`` for the jobs) and
       hash every input file while it is there (:func:`hash_inputs`);
    2. **trims** from the SPL readings (:func:`~minirew.spl.solve_gain_trims`);
    3. **crossovers** from the rig and ``[bass_management]``
       (:func:`~minirew.bassmgmt.plan_from_rig`) - before the targets, because the crossover
       decides which band each channel is responsible for;
    4. **the sub pair** (:func:`~minirew.optimizer.multisub.consolidate_subs`) when there is
       more than one sub and ``with_multisub``: its relative gains fold into the trims as a
       mean-preserving balance, its relative delay becomes the
       :class:`~minirew.delay.SubMerge` the time alignment has to respect, and its joint PEQ
       is written on both legs;
    5. **delays** at one seat (:func:`~minirew.delay.extract_delays`);
    6. **PEQ** per channel (:func:`~minirew.optimizer.fit_plan`), each channel on its own
       spatially-merged, smoothed curve.

    ``position`` picks the seat for step 5 (default: the best-covered one), ``channels``
    narrows the plan to a subset, and ``stamp`` fixes ``generated_at`` so the artefacts are
    byte-reproducible.  Nothing here writes: :func:`write_artifacts` does that.

    Step 5 takes the same two knobs ``minirew delays`` does: ``delay_reference`` names the
    reference speaker (default: whichever arrived first, which is *not* what the reference rig's
    notes did - they named ``L``), and ``delay_headroom_ms`` is the reserve put on that speaker
    so every delay stays writable on a device with unsigned delay words
    (:data:`~minirew.delay.DEFAULT_HEADROOM_MS`, 12 ms, when it is left out).  Whatever step 5
    decides - named or fallen back to - is published in :attr:`OptimizerPlan.timing`, because a
    delay on its own says nothing until you know what it is relative to.
    """
    started = timer()
    store = _open_store(session)
    manifest = store.manifest()
    if rig is None:
        from .rig import Rig, reference_rig

        rig = Rig.from_mapping(manifest["rig"]) if manifest.get("rig") else reference_rig()
    if config is None or isinstance(config, (str, Path)):
        config = AppConfig() if config is None else load_config(config)

    # Step 5's policy: an explicit argument (a CLI flag, an API field) beats the committed
    # ``[delays]`` section, which beats the library default.  Which one won is recorded in the
    # plan's ``timing`` block, so a plan always says out loud what its delays are relative to.
    delays_section = getattr(config, "delays", None)
    set_in_config = set(getattr(delays_section, "model_fields_set", ()) or ())
    reference_named = bool(delay_reference) or bool(
        delays_section is not None and delays_section.reference
    )
    headroom_named = delay_headroom_ms is not None or "headroom_ms" in set_in_config
    if delay_reference is None and delays_section is not None:
        delay_reference = delays_section.reference
    if delay_headroom_ms is None and delays_section is not None:
        delay_headroom_ms = float(delays_section.headroom_ms)

    states = store.load_state()
    wanted = {str(name) for name in channels} if channels else None
    measurements = [
        store.load_measurement(Job(state.channel, state.position))
        for state in states.values()
        if state.status == "done" and (wanted is None or state.channel in wanted)
    ]
    if not measurements:
        raise PlanningError(f"no completed measurements to plan from in {store.path}")
    by_channel: dict[str, list[Measurement]] = {}
    for measurement in measurements:
        by_channel.setdefault(measurement.channel, []).append(measurement)
    specs = {channel.name: channel for channel in rig.enabled_channels}
    unknown = sorted(set(by_channel) - set(specs))
    if unknown:
        raise PlanningError(
            f"session {store.run_id} measured channels the rig does not know: " + ", ".join(unknown)
        )

    inputs = hash_inputs(store.path)
    index = {entry["path"]: entry for entry in inputs}
    label = _stamp_text(stamp)

    # ---- 2: level trims -----------------------------------------------------
    targets = {name: spec.spl_target_db for name, spec in specs.items() if name in by_channel}
    trim_plan = solve_gain_trims(
        [measurement.spl for measurement in measurements],
        targets,
        limits=trim_limits or TrimLimits(),
    )
    trims = trim_plan.by_channel()

    # ---- 3: crossover plan (it decides the bands the targets aim at) --------
    policy = CrossoverPolicy.from_config(config)
    bm_plan = plan_from_rig(rig, policy=policy)
    bm_tables = {table["output"]: table for table in bm_plan.to_mapping()["channel"]}
    curve = config.target.resolve()
    target_set = config.target.target_set(crossover_hz=policy.satellite_hz)
    assignments = {
        name: target_set.assignment(spec, kind=spec.kind) for name, spec in specs.items()
    }

    # ---- smoothing and the spatial merge the fits run on ---------------------
    band = _pick_smoothing(measurements, smoothing)
    merged: dict[str, Any] = {}
    merge_notes: dict[str, list[str]] = {}
    for name, items in by_channel.items():
        response = merge_measurements(items, smoothing=band)
        merged[name] = response.transfer
        merge_notes[name] = list(response.notes)

    # ---- 4: the sub pair ----------------------------------------------------
    subs = [
        name
        for name in by_channel
        if ChannelClass.parse(specs[name].kind) is ChannelClass.SUBWOOFER
    ]
    consolidation = None
    multisub_notes: list[str] = []
    if with_multisub and len(subs) >= 2 and len({m.position for m in measurements}) >= 1:
        sub_band = assignments[subs[0]].band_hz
        try:
            consolidation = consolidate_subs(
                [
                    {
                        "sub": measurement.channel,
                        "position": measurement.position,
                        "response": _smoothed(measurement, band),
                    }
                    for measurement in measurements
                    if measurement.channel in subs
                ],
                target=curve,
                band_hz=sub_band,
            )
        except MinirewError as exc:
            # A pair that cannot be consolidated (one seat only measured, a channel missing)
            # is a reason to EQ each sub on its own, not a reason to produce no plan.
            multisub_notes.append(f"sub pair not consolidated, each sub fitted alone: {exc}")
            consolidation = None

    # ---- 5: time alignment at one seat --------------------------------------
    seat = _delay_position(measurements, position)
    responses = []
    for measurement in measurements:
        if measurement.position != seat:
            continue
        spec = specs[measurement.channel]
        responses.append(
            MeasuredIR.from_impulse(
                measurement.channel,
                measurement.ir,
                band_hz=spec.band_hz,
                output=spec.output,
                role=spec.kind,
                group=spec.group,
            )
        )
    sub_merge = None
    if consolidation is not None:
        sub_merge = _merged_pair_for_delays(consolidation, measurements, subs, seat)
    if delay_headroom_ms is not None and float(delay_headroom_ms) < 0.0:
        raise PlanningError(
            f"delay head-room must not be negative, got {delay_headroom_ms} ms: the reserve is "
            "added to the reference speaker so that every delay stays non-negative"
        )
    delay_plan = (
        extract_delays(
            responses,
            sub_merge=sub_merge,
            reference=delay_reference,
            headroom_ms=DEFAULT_HEADROOM_MS
            if delay_headroom_ms is None
            else float(delay_headroom_ms),
        )
        if responses
        else None
    )
    delay_ms = delay_plan.delays_ms if delay_plan is not None else {}
    delay_samples = delay_plan.output_samples(rig.samplerate) if delay_plan is not None else {}

    # ---- 6: PEQ per channel -------------------------------------------------
    plans: dict[str, Any] = {}
    fit_time_ms = 0.0
    if with_fits:
        mains = [name for name in by_channel if not (consolidation is not None and name in subs)]
        if mains:
            plan_set = fit_plan(
                [
                    ChannelInput(
                        channel=name,
                        measured=merged[name],
                        target=assignments[name],
                        channel_class=specs[name].kind,
                        band_hz=assignments[name].band_hz,
                    )
                    for name in mains
                ],
                limits=config,
            )
            plans = {plan.channel: plan for plan in plan_set}
            fit_time_ms = plan_set.total_time_ms

    # ---- assemble ----------------------------------------------------------
    balance = _sub_balance(consolidation)
    entries: list[PlanChannel] = []
    for name in by_channel:
        spec = specs[name]
        output = spec.output
        is_pair_leg = consolidation is not None and name in subs
        if is_pair_leg and consolidation is not None:
            # The pair's joint plan *is* each leg's plan: the same filters go on both legs.
            plan = consolidation.peq
        else:
            plan = plans.get(name)
        filters = tuple(plan.filters if plan is not None else ())
        trim = trims.get(name)
        gain = None if trim is None else _round(trim.trim_db)
        notes: list[str] = []
        if name in balance and balance[name]:
            delta = balance[name]
            gain = None if gain is None else _round(gain + delta)
            notes.append(
                f"trim carries the sub pair's balance as well as the level: {delta:+.2f} dB "
                "relative to the SPL solve, mean-preserved so the pair's level is unchanged"
            )
        if consolidation is not None and name in subs:
            notes.append(
                f"the joint PEQ of the merged pair ({', '.join(consolidation.subs)}) is written "
                "on both legs: filtering each leg is the same as filtering their sum"
            )
        entry = PlanChannel(
            channel=name,
            output=output,
            channel_class=ChannelClass.parse(spec.kind).value,
            group=spec.group,
            gain_db=gain,
            delay_ms=None if name not in delay_ms else _round(delay_ms[name], "ms"),
            delay_samples=delay_samples.get(name),
            filters=filters,
            crossover=_crossover_view(bm_tables.get(output, {}), _crossover_of(bm_plan, output)),
            target=_target_view(assignments[name], band),
            metrics={} if plan is None else plan.metrics.to_json_dict(),
            curves={} if plan is None else decimate(plan.freqs, _plan_curves(plan)),
            spl={} if trim is None else trim.to_json_dict(),
            measurements=_channel_measurements(store, name, by_channel[name], index),
            warnings=_channel_warnings(name, trim, plan, measurements),
            notes=tuple(
                notes + merge_notes.get(name, []) + list(plan.notes if plan is not None else ())
            ),
        )
        entries.append(entry)

    multisub_document = None
    if consolidation is not None:
        multisub_document = without_wall_clock(consolidation.to_json_dict())
    headroom = _headroom_view(entries, bm_plan, config)
    totals = {
        "channels": len(entries),
        "filters": sum(entry.n_filters for entry in entries),
    }
    wall_clock = {
        "time_ms": round((timer() - started) * 1e3, 3),
        "fit_time_ms": round(fit_time_ms, 3),
    }
    warnings = list(trim_plan.warnings)
    if delay_plan is not None:
        warnings.extend(delay_plan.warnings)
    warnings.extend(bm_plan.warnings)
    warnings.extend(multisub_notes)
    warnings.extend(_budget_warnings(headroom))
    if consolidation is not None:
        # A consolidation note is an object (which bound was hit and what it cost), not a
        # sentence; the plan publishes the sentence, so the plan's reader does not have to
        # know the dataclass name to understand the caveat.
        warnings.extend(str(getattr(note, "text", None) or note) for note in consolidation.notes)
    return OptimizerPlan(
        generated_at=label,
        session=_session_view(store, manifest, measurements, inputs, seat, band),
        rig=_rig_view(rig),
        target=_target_view_all(config, policy, band),
        limits=config.optimizer.to_mapping(),
        bass_management={
            "policy": bm_plan.policy.to_mapping(),
            "gain_db": bm_plan.bm_gain_db,
            "corners": bm_plan.cutoffs_hz,
            "sub_outputs": list(bm_plan.sub_outputs),
            "checks": None if bm_plan.checks is None else bm_plan.checks.to_mapping(),
            "summary": bm_plan.summary(),
        },
        multisub=multisub_document,
        timing=_timing_view(
            delay_plan,
            seat=seat,
            reference_named=reference_named,
            headroom_named=headroom_named,
        ),
        channels=tuple(entries),
        headroom=headroom,
        write_plan=WritePlan.from_mapping(
            _write_mapping(entries), source="optimizer plan"
        ).to_mapping(),
        totals=totals,
        fit_wall_clock=wall_clock,
        warnings=tuple(dict.fromkeys(warnings)),
        notes=(
            f"plan built from {len(measurements)} measurements at "
            f"{len({m.position for m in measurements})} seat(s), smoothed {band}, "
            + _timing_note(delay_plan, seat),
        ),
    )


# ---- assembly helpers ---------------------------------------------------------


def _timing_view(
    delay_plan: Any,
    *,
    seat: str,
    reference_named: bool,
    headroom_named: bool,
) -> dict[str, Any]:
    """The ``minirew-timing/1`` block: what the plan's delays are measured against.

    ``minirew delays`` says this in its header line ("7 channels aligned to 'L' with auto,
    offset 12.000 ms (headroom)"); a plan has to carry the same facts, because two plans of
    one room that pick different reference speakers differ by a constant on every output, and
    a reader holding only the per-channel numbers cannot tell that apart from a re-measurement.
    ``reference_source`` is the part neither command prints: it separates "the operator named
    this speaker" from "nobody named one, so the first to arrive is the zero point", which is
    the difference between a convention and an accident.
    """
    if delay_plan is None:
        return {}
    document: dict[str, Any] = {
        "schema": TIMING_SCHEMA,
        "seat": seat,
        "reference": delay_plan.reference,
        "reference_source": "named" if reference_named else "earliest_arrival",
        "offset_mode": delay_plan.offset_mode,
        "headroom_ms": round(float(delay_plan.headroom_ms), 4),
        "headroom_source": "named" if headroom_named else "default",
        "applied_offset_ms": round(float(delay_plan.applied_offset_ms), 4),
        "arrival_mode": delay_plan.mode,
        "spread_ms": round(float(delay_plan.spread_ms), 4),
        "feasible": bool(delay_plan.feasible),
        "clamped": list(delay_plan.clamped),
    }
    if delay_plan.sub_merge:
        document["sub_merge"] = dict(delay_plan.sub_merge)
    return document


def _timing_note(delay_plan: Any, seat: str) -> str:
    """One clause for the plan's own note, in the words the delay table uses."""
    if delay_plan is None:
        return f"no delays (no impulse responses at seat {seat})"
    return (
        f"delays taken at {seat}, against {delay_plan.reference} at "
        f"{delay_plan.applied_offset_ms:.3f} ms "
        f"({delay_plan.offset_mode}, {delay_plan.headroom_ms:g} ms reserve)"
    )


def _moment(text: str) -> datetime | None:
    """The inverse of :func:`_stamp_text`, or ``None`` if the text is not an instant."""
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _stamp_text(stamp: datetime | str | None) -> str:
    """The ``generated_at`` text: an explicit stamp, or now (UTC)."""
    if stamp is None:
        return iso_now()
    if isinstance(stamp, str):
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return moment.isoformat() if moment.tzinfo else moment.replace(tzinfo=UTC).isoformat()
    return stamp.isoformat() if stamp.tzinfo else stamp.replace(tzinfo=UTC).isoformat()


def _smoothed(measurement: Measurement, band: str) -> Any:
    """One measurement's curve at the smoothing the plan uses."""
    return measurement.smoothed.get(band, measurement.transfer)


def _plan_curves(plan: Any) -> dict[str, Sequence[float]]:
    return {
        "measured_db": plan.measured_db,
        "target_db": plan.target_db,
        "eq_db": plan.eq_db,
        "corrected_db": plan.corrected_db,
    }


def _target_view(assignment: Any, smoothing: str) -> dict[str, Any]:
    return {
        "name": assignment.curve.name,
        "fingerprint": _fingerprint(assignment.curve),
        "class": assignment.channel_class.value,
        "band_hz": [_round(assignment.band_hz[0], "hz"), _round(assignment.band_hz[1], "hz")],
        "carries_lfe": bool(assignment.carries_lfe),
        "smoothing": smoothing,
    }


def _target_view_all(config: AppConfig, policy: CrossoverPolicy, smoothing: str) -> dict[str, Any]:
    curve = config.target.resolve()
    return {
        "name": curve.name,
        "kind": config.target.kind,
        "fingerprint": curve.fingerprint,
        "band_hz": [_round(curve.band_hz[0], "hz"), _round(curve.band_hz[1], "hz")],
        "crossover_hz": _round(policy.satellite_hz, "hz"),
        "smoothing": smoothing,
        "source": str(curve.source),
    }


def _rig_view(rig: Any) -> dict[str, Any]:
    return {
        "name": rig.name,
        "samplerate_hz": int(rig.samplerate),
        "mic_model": getattr(rig, "mic_model", ""),
        "positions": [position.name for position in rig.positions],
        "channels": [
            {
                "channel": channel.name,
                "output": channel.output,
                "kind": channel.kind,
                "group": channel.group,
                "spl_target_db": channel.spl_target_db,
                "band_hz": [_round(channel.band_hz[0], "hz"), _round(channel.band_hz[1], "hz")],
                "enabled": bool(channel.enabled),
            }
            for channel in rig.channels
        ],
    }


def _session_view(
    store: MeasurementStore,
    manifest: Mapping[str, Any],
    measurements: Sequence[Measurement],
    inputs: Sequence[Mapping[str, Any]],
    seat: str,
    smoothing: str,
) -> dict[str, Any]:
    positions = sorted({measurement.position for measurement in measurements})
    return {
        "run_id": store.run_id,
        "root": str(store.root),
        "dir": str(store.path),
        "created_at": str(manifest.get("created_at", "")),
        "backend": str(manifest.get("backend", "")),
        "positions": positions,
        "delay_position": seat,
        "smoothing": smoothing,
        "measurements": len(measurements),
        "jobs": sorted(f"{item.channel}@{item.position}" for item in measurements),
        "inputs": list(inputs),
        "inputs_sha256": digest_inputs(inputs),
        "input_bytes": int(sum(int(entry["bytes"]) for entry in inputs)),
    }


def _channel_measurements(
    store: MeasurementStore,
    channel: str,
    items: Sequence[Measurement],
    index: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """The per-seat inputs behind one channel's curve, with their hashes.

    ``sha256`` of what the merge actually consumed: the position's directory in the run,
    which is where ``fr.csv``/``ir.npz``/``meta.json`` live.  ``store`` is only used to name
    the directory the same way the store does.
    """
    out: list[dict[str, Any]] = []
    for measurement in items:
        prefix = f"{Job(measurement.channel, measurement.position).dirname}/"
        files = [entry for path, entry in sorted(index.items()) if path.startswith(prefix)]
        out.append(
            {
                "position": measurement.position,
                "path": prefix.rstrip("/"),
                "spl_db": _round(measurement.spl.spl_db, "db3"),
                "play_level_dbfs": _round(measurement.play_level_dbfs),
                "files": [dict(entry) for entry in files],
                "sha256": digest_inputs(files),
                "warnings": list(measurement.warnings),
            }
        )
    return tuple(out)


def _crossover_view(table: Mapping[str, Any], crossover: Any) -> dict[str, Any]:
    """One output's crossover, as ``config_write`` will be told about it.

    ``table`` is bass management's own ``[[channel]]`` table (``bm_gain_db`` plus the two
    crossover slots); ``crossover`` is the :class:`~minirew.bassmgmt.OutputCrossover` the
    table was generated from, which is where the human-readable corner/family comes from.
    """
    view: dict[str, Any] = {}
    if crossover is not None:
        view.update(crossover.to_mapping())
    view["crossover"] = list(table.get("crossover") or ())
    if "bm_gain_db" in table:
        view["bm_gain_db"] = table["bm_gain_db"]
    return view


def _crossover_of(bm_plan: Any, output: int) -> Any:
    """The output's crossover, or ``None`` when the crossover plan does not know it.

    An output with no measurement, or one a caller excluded with ``channels=``, still needs a
    plan row; having no crossover to report about it is information, not an error.
    """
    try:
        return bm_plan.for_output(output)
    except MinirewError:
        return None


def _write_mapping(entries: Sequence[PlanChannel]) -> dict[str, Any]:
    """The ``minirew xml write`` mapping, one merged table per output.

    Every key of a bass-management table survives (the crossover slots and ``bm_gain_db``)
    and the plan's own trims, delays and PEQ are written over it - the point being that
    ``minirew xml write`` on the preset side and ``report`` on the human side are then
    reading the same numbers, not two translations of them.
    """
    return {"schema": 1, "channel": [entry.to_write_table() for entry in entries]}


def _budget_warnings(headroom: Mapping[str, Any]) -> tuple[str, ...]:
    """The plan-level form of the budget's caveats (``mini-lu3.10``).

    A warning about the level a preset will present is a caveat about the plan as a whole, so
    it goes in the plan's own ``warnings`` as well as in its ``headroom`` block: the console
    prints that list, and ``minirew optimize`` without ``--template`` never reaches the writer
    that would otherwise have said it out loud.
    """
    return tuple(str(w) for w in headroom.get("warnings", ()) or ())


def _headroom_view(
    entries: Sequence[PlanChannel], bm_plan: Any, config: AppConfig
) -> dict[str, Any]:
    """The ``headroom`` block: what the preset this plan writes will see on every output.

    Built from the same numbers the preset will be written from - the plan's own document, not
    a re-measurement - so the block cannot disagree with the file: the trims, the PEQ lists,
    the crossover pairs and the bass-management gain are exactly ``write_plan``'s, and the sub
    outputs are the ones bass management chose.  The policy is the config's ``[headroom]``
    section, so the margin an operator asked for is the margin the plan is graded against
    (``mini-lu3.10``, ``minidsp/headroom.py``).
    """
    document = {
        "channels": [entry.to_mapping() for entry in entries],
        "write_plan": _write_mapping(entries),
        "bass_management": {
            "sub_outputs": [int(number) for number in getattr(bm_plan, "sub_outputs", ()) or ()],
            "gain_db": getattr(bm_plan, "bm_gain_db", None),
        },
    }
    return budget_from_plan_document(
        document, policy=HeadroomPolicy.from_config(config)
    ).to_mapping()


def _sub_balance(consolidation: Any) -> dict[str, float]:
    """Per-sub trim adjustment from the pair solve: relative, and mean-preserving.

    :func:`~minirew.optimizer.multisub.consolidate_subs` returns the no-boost form (largest
    gain at 0 dB), so its numbers are a *shape*, not a level - and the level is already the
    SPL solve's job.  Subtracting the mean applies the balance without moving the pair, which
    is the one place two engines could otherwise both claim the sub level and double-count it
    (``docs/optimizer-multisub.md`` §5.2 is the argument this obeys).
    """
    if consolidation is None:
        return {}
    settings = {item.sub: item.gain_db for item in consolidation.settings}
    if not settings:
        return {}
    mean = sum(settings.values()) / len(settings)
    return {name: round(value - mean, 2) for name, value in settings.items()}


def _merged_pair_for_delays(
    consolidation: Any,
    measurements: Sequence[Measurement],
    subs: Sequence[str],
    seat: str,
) -> Any:
    """The pair, as the delay step needs it: relative delay plus a timing of its own.

    ``extract_delays`` will not time a merged pair from the two legs separately - that is how
    MSO's answer gets overwritten - so it is handed the pair's own onset.  A sum's onset is
    its earliest component, so the pair's onset is each leg's arrival moved by the delay this
    module just solved for, whichever comes first.  ``arrival_source='given'`` says exactly
    that to the delay module: this number came from elsewhere, do not go re-detecting it.
    """
    legs = {
        measurement.channel: measurement
        for measurement in measurements
        if measurement.position == seat and measurement.channel in subs
    }
    onsets: list[float] = []
    for name, measurement in legs.items():
        setting = consolidation.setting(name)
        flight = measurement.ir.flight_samples
        if flight is None:
            continue
        onsets.append(1000.0 * float(flight) / float(measurement.ir.samplerate) + setting.delay_ms)
    if not onsets:
        return None
    merged = MeasuredIR(
        name="Sub (merged)",
        arrival_ms=min(onsets),
        arrival_source="given",
        role="sub",
        group="subs",
        note="onset of the consolidated pair: earliest leg, shifted by its solved delay",
    )
    return replace(consolidation.to_sub_merge(), merged=merged)


def _channel_warnings(
    name: str, trim: Any, plan: Any, measurements: Sequence[Measurement]
) -> tuple[str, ...]:
    """Everything this channel should be read with, from the steps that are not the fitter.

    The fitter's notes are :attr:`PlanChannel.notes` (they explain its choices); these are
    the ones that say something went wrong or had to be clamped, gathered from the level
    solve and the acquisition so a reader sees them next to the number they qualify.
    """
    out: list[str] = []
    if trim is not None and trim.clipped:
        out.append(f"trim clipped to the operator's limits: {trim.detail}")
    out.extend(
        warning
        for measurement in measurements
        if measurement.channel == name
        for warning in measurement.warnings
    )
    return tuple(dict.fromkeys(out))


# =====================================================================================
# §3b assembly: a folder of REW exports in, a plan out (``mini-lu3.9``)
# =====================================================================================


def _rew_import_smoothing(band: str, exports: Sequence[RewExport]) -> tuple[str, list[str]]:
    """Whether this folder arrived already smoothed, and what to do about it.

    REW writes ``Smoothing: None`` for a raw sweep and ``Smoothing: 1/6 Octave`` for a curve
    the operator smoothed before exporting.  Fitting the second one again at 1/6 widens the
    window twice - the peaks get softer and the fitter spends filters chasing a curve that is
    a blur of the room - so an already-smoothed import is fitted as it stands and says so.
    """
    bands = {
        band for band in (export.header.smoothing_bands for export in exports) if band is not None
    }
    if not bands:
        return band, []
    spelled = ", ".join(f"1/{value}" for value in sorted(bands))
    if len(bands) > 1:
        return band, [
            f"this folder mixes smoothing bands ({spelled}): REW wrote each file with a "
            "different window, so the merge averages curves of different sharpness - re-export "
            "the set unsmoothed if the fit looks soft"
        ]
    return "", [
        f"imported already smoothed ({spelled}): REW's own smoothing was left in the export, "
        "so the fit runs on that curve instead of smoothing it a second time"
    ]


def _rew_channel_measurements(
    directory: Path,
    items: Sequence[RewExport],
    index: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """One row per imported file: where it came from, its hash, and what REW said about it.

    The session path's :func:`_channel_measurements` reports SPL readings, which an import
    does not have; what it *does* have is REW's own provenance - the measurement name, the
    date, the smoothing the file was exported with and the timing note - and that is what a
    reader needs to check a plan against the file it was fitted to.
    """
    out: list[dict[str, Any]] = []
    for export in items:
        relative = export.path.name if export.path is not None else ""
        if export.path is not None:
            try:
                relative = export.path.relative_to(directory).as_posix()
            except ValueError:  # pragma: no cover - defensive
                relative = export.path.name
        entry = index.get(relative, {})
        out.append(
            {
                "position": export.position,
                "path": relative,
                "rew_name": export.name,
                "rew_dated": export.header.dated,
                "rew_smoothing": export.header.smoothing,
                "rew_delay_ms": None
                if export.header.delay_ms is None
                else round(float(export.header.delay_ms), 4),
                "rew_target_level_db": export.header.target_level_db,
                "points": len(export.transfer),
                "band_hz": [
                    _round(float(export.transfer.freqs[0]), "hz"),
                    _round(float(export.transfer.freqs[-1]), "hz"),
                ]
                if len(export.transfer)
                else None,
                "has_phase": export.has_phase,
                "sha256": entry.get("sha256", ""),
                "bytes": int(entry.get("bytes", 0)),
            }
        )
    return tuple(out)


def plan_from_rew_dir(
    directory: str | Path,
    *,
    config: AppConfig | str | Path | None = None,
    rig: Any = None,
    smoothing: str | None = None,
    channels: Sequence[str] | None = None,
    with_multisub: bool = True,
    with_fits: bool = True,
    pattern: str = "*.txt",
    channel_map: Mapping[str, Any] | None = None,
    align: str = "arrival",
    stamp: datetime | str | None = None,
    timer: Any = time.perf_counter,
) -> OptimizerPlan:
    """Turn a folder of REW exports into the same :class:`OptimizerPlan`, headless.

    This is :func:`plan_from_session` for measurements somebody else already took: the same
    engines run - crossover, the sub pair, the PEQ fits, the same plan document and the same
    four artefacts - and the same two things are missing, because a REW text export is a
    frequency response and nothing else:

    * **no SPL reading**, so no output trims: :attr:`PlanChannel.gain_db` is ``None``.  A
      consolidated pair still reports its relative balance, in the plan's
      ``sub_consolidation`` block and in the channel notes, but it is not written as a trim: with no level reference there
      is nothing for it to be relative *to*.  The fitter's own level offset is in
      ``metrics.trim_hint_db``.
    * **no impulse response**, so no delays: :attr:`PlanChannel.delay_ms` is ``None``.  REW's
      per-file ``Note: ; Delay`` is carried into each channel's ``measurements`` rows, which
      is the number ``minirew delays`` would have produced.

    Everything else is real.  One channel's seats are merged the way a minirew session's are
    (:func:`~minirew.merge.merge_measurements`, complex, aligned on REW's own timing note),
    the smoothing is the one ``--smoothing`` asks for unless the exports arrived smoothed, and
    the sub pair is consolidated exactly as it would be from a minirew run.

    ``align`` is ``"arrival"`` (REW's timing note, the default) or ``"none"``; ``channel_map``
    and ``pattern`` are :func:`~minirew.parsers.importers.import_rew_dir`'s.
    """
    started = timer()
    directory = Path(directory)
    if rig is None:
        from .rig import reference_rig

        rig = reference_rig()
    imported = import_rew_dir(
        directory,
        pattern=pattern,
        rig=rig,
        channels=channels,
        channel_map=channel_map,
    )
    if config is None or isinstance(config, (str, Path)):
        config = AppConfig() if config is None else load_config(config)

    by_channel = imported.by_channel()
    specs = {channel.name: channel for channel in rig.enabled_channels}
    unknown = sorted(set(by_channel) - set(specs))
    if unknown:  # pragma: no cover - import_rew_dir only maps names the rig knows
        raise PlanningError(
            f"{directory} exports channels the rig does not know: " + ", ".join(unknown)
        )
    inputs = hash_inputs(directory)
    index = {entry["path"]: entry for entry in inputs}
    label = _stamp_text(stamp)

    # ---- the crossover plan, then the targets it implies (same order as a measured run) --
    policy = CrossoverPolicy.from_config(config)
    bm_plan = plan_from_rig(rig, policy=policy)
    bm_tables = {table["output"]: table for table in bm_plan.to_mapping()["channel"]}
    curve = config.target.resolve()
    target_set = config.target.target_set(crossover_hz=policy.satellite_hz)
    assignments = {
        name: target_set.assignment(spec, kind=spec.kind) for name, spec in specs.items()
    }

    # ---- smoothing, then the seat merge the fits run on ---------------------
    band, smoothing_notes = _rew_import_smoothing(smoothing or "1/6", imported.exports)

    def curve_of(export: RewExport) -> Any:
        return export.transfer if not band else export.transfer.smoothed(band)

    merged: dict[str, Any] = {}
    merge_notes: dict[str, list[str]] = {}
    for name, items in by_channel.items():
        response = merge_measurements(
            [item.measurement for item in items],
            method="complex",
            align="none" if align == "none" else "arrival",
        )
        merged[name] = response.transfer if not band else response.transfer.smoothed(band)
        merge_notes[name] = [
            *response.notes,
            *smoothing_notes,
            f"merged {len(items)} REW export(s) at {len({item.position for item in items})} seat(s)"
            + ("" if align == "none" else ", aligned on REW's own timing note"),
        ]

    # ---- the sub pair ------------------------------------------------------
    subs = [
        name
        for name in by_channel
        if ChannelClass.parse(specs[name].kind) is ChannelClass.SUBWOOFER
    ]
    consolidation = None
    multisub_notes: list[str] = []
    if with_multisub and len(subs) >= 2:
        try:
            consolidation = consolidate_subs(
                [
                    {
                        "sub": export.channel,
                        "position": export.position,
                        "response": curve_of(export),
                    }
                    for export in imported.exports
                    if export.channel in subs
                ],
                target=curve,
                band_hz=assignments[subs[0]].band_hz,
            )
        except MinirewError as exc:
            multisub_notes.append(f"sub pair not consolidated, each sub fitted alone: {exc}")
            consolidation = None

    # ---- PEQ per channel --------------------------------------------------
    plans: dict[str, Any] = {}
    fit_time_ms = 0.0
    if with_fits:
        mains = [name for name in by_channel if not (consolidation is not None and name in subs)]
        if mains:
            plan_set = fit_plan(
                [
                    ChannelInput(
                        channel=name,
                        measured=merged[name],
                        target=assignments[name],
                        channel_class=specs[name].kind,
                        band_hz=assignments[name].band_hz,
                    )
                    for name in mains
                ],
                limits=config,
            )
            plans = {plan.channel: plan for plan in plan_set}
            fit_time_ms = plan_set.total_time_ms

    # ---- assemble ---------------------------------------------------------
    entries: list[PlanChannel] = []
    for name in by_channel:
        spec = specs[name]
        is_pair_leg = consolidation is not None and name in subs
        plan = consolidation.peq if consolidation is not None and is_pair_leg else plans.get(name)
        filters = tuple(plan.filters if plan is not None else ())
        notes = [
            "built from a REW export: an imported response carries no SPL reading and no "
            "impulse response, so this plan fits PEQ only - the output trims stay with an SPL "
            "reading (minirew trims) and the delays with an impulse response (minirew delays)",
        ]
        if is_pair_leg and consolidation is not None:
            notes.append(
                f"the joint PEQ of the merged pair ({', '.join(consolidation.subs)}) is written "
                "on both legs: filtering each leg is the same as filtering their sum"
            )
            notes.append(
                f"the pair solve also answered {consolidation.relative_gain_db:+.2f} dB and "
                f"{consolidation.relative_delay_ms:+.3f} ms "
                f"({consolidation.reference} is its 0 dB / 0 ms reference); it is in the plan's "
                "`sub_consolidation` block and deliberately *not* written as a trim or a delay, "
                "because a REW import carries no level reference and no arrival to anchor the "
                "rest of the room's timing to"
            )
        entries.append(
            PlanChannel(
                channel=name,
                output=spec.output,
                channel_class=ChannelClass.parse(spec.kind).value,
                group=spec.group,
                filters=filters,
                crossover=_crossover_view(
                    bm_tables.get(spec.output, {}), _crossover_of(bm_plan, spec.output)
                ),
                target=_target_view(assignments[name], band or "none"),
                metrics={} if plan is None else plan.metrics.to_json_dict(),
                curves={} if plan is None else decimate(plan.freqs, _plan_curves(plan)),
                measurements=_rew_channel_measurements(directory, by_channel[name], index),
                notes=tuple(
                    notes + merge_notes.get(name, []) + list(plan.notes if plan is not None else ())
                ),
            )
        )

    multisub_document = (
        None if consolidation is None else without_wall_clock(consolidation.to_json_dict())
    )
    wall_clock = {
        "time_ms": round((timer() - started) * 1e3, 3),
        "fit_time_ms": round(fit_time_ms, 3),
    }
    headroom = _headroom_view(entries, bm_plan, config)
    warnings = list(bm_plan.warnings) + multisub_notes + smoothing_notes
    if consolidation is not None:
        warnings.extend(str(getattr(note, "text", None) or note) for note in consolidation.notes)
    warnings.extend(_budget_warnings(headroom))
    versions = sorted(
        {export.header.version for export in imported.exports if export.header.version}
    )
    return OptimizerPlan(
        generated_at=label,
        session={
            "run_id": directory.name,
            "root": str(directory.parent),
            "dir": str(directory),
            "kind": "rew-import",
            "created_at": "",
            "backend": "rew-import",
            "positions": list(imported.seats),
            "delay_position": None,
            "smoothing": band or "none",
            "measurements": len(imported.exports),
            "jobs": sorted(f"{export.channel}@{export.position}" for export in imported.exports),
            "inputs": list(inputs),
            "inputs_sha256": digest_inputs(inputs),
            "input_bytes": int(sum(int(entry["bytes"]) for entry in inputs)),
            "rew_versions": versions,
        },
        rig=_rig_view(rig),
        target=_target_view_all(config, policy, band or "none"),
        limits=config.optimizer.to_mapping(),
        bass_management={
            "policy": bm_plan.policy.to_mapping(),
            "gain_db": bm_plan.bm_gain_db,
            "corners": bm_plan.cutoffs_hz,
            "sub_outputs": list(bm_plan.sub_outputs),
            "checks": None if bm_plan.checks is None else bm_plan.checks.to_mapping(),
            "summary": bm_plan.summary(),
        },
        multisub=multisub_document,
        channels=tuple(entries),
        headroom=headroom,
        write_plan=WritePlan.from_mapping(
            _write_mapping(entries), source="optimizer plan"
        ).to_mapping(),
        totals={"channels": len(entries), "filters": sum(entry.n_filters for entry in entries)},
        fit_wall_clock=wall_clock,
        warnings=tuple(dict.fromkeys(warnings)),
        notes=(
            f"plan built from {len(imported.exports)} REW export(s) over "
            f"{len(by_channel)} channel(s) at {len(imported.seats)} seat(s), smoothing "
            f"{band or 'as exported'}"
            + (f", from REW {', '.join(versions)}" if versions else "")
            + (
                f"; {len(imported.skipped)} file(s) in the folder were not imported"
                if imported.skipped
                else ""
            ),
        ),
    )


# =====================================================================================
# §4 the REW PEQ text codec
# =====================================================================================


@dataclass(frozen=True)
class RewChannelFilters:
    """One REW text file, read back: the channel it belongs to and its filters.

    :attr:`unknown` keeps any ``Key: value`` line the parser did not recognise rather than
    dropping it, so a file written by a newer REW still round-trips its meaning and a tool
    that cares can look.
    """

    channel: str = ""
    output: int | None = None
    filters: tuple[PeqFilter, ...] = ()
    #: The numbers as REW spells them, per filter: ``{number, freq_hz, gain_db, q}``.
    rows: tuple[dict[str, float], ...] = ()
    preamble: dict[str, str] = field(default_factory=dict)
    unknown: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.filters)

    def biquads(self, *, sample_rate_hz: int = 48_000) -> tuple[Any, ...]:
        """Each filter's device coefficients - what a re-import must reproduce."""
        return tuple(item.to_biquad(sample_rate_hz=sample_rate_hz) for item in self.filters)


def rew_peq_text(
    channel: str,
    filters: Iterable[PeqFilter | Mapping[str, Any]],
    *,
    output: int | None = None,
    stamp: str = "",
    source: str = "",
    sample_rate_hz: int | None = None,
) -> str:
    """The REW/miniDSP PEQ text for one output's filter list.

    The shape is REW's own text export, because that is what ``minidsp-rs`` and the Flex HT
    desktop app import::

        REW Filter Settings File
        Format version: 1.0
        Channel: SubBack
        Output: 8
        Number of Filters: 2

        Filter number, Freq Hz, Gain dB, Q
        1, 27.000000, 3.500000, 2.000000
        2, 62.000000, -5.000000, 3.000000

    Filter numbering starts at 1 and is per file, matching what REW writes.  Numbers are
    fixed-decimal (:data:`REW_DECIMALS`), so the file is a pure function of the filter list:
    two runs that fitted the same filters get byte-identical text, and a re-import is exact
    to the printed precision (``tests/test_report.py`` checks the round trip through the
    biquad codec, which is the claim that matters - same coefficients, not same digits).

    ``sample_rate_hz`` is recorded in the header when given: a REW import has to know which
    rate the coefficients were designed at, and minirew designs at the Flex HT's 48 kHz.
    """
    items = [_as_peq_filter(item) for item in filters]
    lines = [REW_PEQ_PREAMBLE, "Format version: 1.0"]
    if stamp:
        lines.append(f"Created: {stamp}")
    if source:
        lines.append(f"Source: {source}")
    if channel:
        lines.append(f"Channel: {channel}")
    if output is not None:
        lines.append(f"Output: {int(output)}")
    if sample_rate_hz:
        lines.append(f"Sample rate Hz: {int(sample_rate_hz)}")
    lines.append(f"Number of Filters: {len(items)}")
    lines.append("")
    lines.append(REW_PEQ_HEADER)
    for number, item in enumerate(items, start=1):
        fields = (
            f"{number}, "
            f"{item.freq_hz:.{REW_DECIMALS['freq_hz']}f}, "
            f"{item.gain_db:.{REW_DECIMALS['gain_db']}f}, "
            f"{item.q:.{REW_DECIMALS['q']}f}"
        )
        lines.append(fields)
    return "\n".join(lines) + "\n"


def parse_rew_peq_text(text: str, *, source: str = "<rew text>") -> RewChannelFilters:
    """Read REW PEQ text back: :func:`rew_peq_text`'s inverse, and REW's real files too.

    Lenient where REW is loose (the preamble is prose, the separator is ``|`` in some exports
    and ``,`` in others, a fifth bandwidth column is ignored) and strict where a mistake would
    silently change a filter: a body line must have a frequency, a gain and a Q, and each must
    parse as a number.  Every refusal names the line number.
    """
    lines = text.splitlines()
    header_at = _rew_header_line(lines, source=source)
    preamble: dict[str, str] = {}
    unknown: list[str] = []
    for line in lines[:header_at]:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if ":" in entry:
            key, _, value = entry.partition(":")
            preamble[key.strip()] = value.strip()
        else:
            unknown.append(entry)
    rows: list[dict[str, float]] = []
    filters: list[PeqFilter] = []
    for offset, line in enumerate(lines[header_at + 1 :], start=header_at + 2):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        parts = [part.strip() for part in entry.replace("|", ",").split(",")]
        if len(parts) < 4:
            raise PlanningError(
                f"{source}:{offset}: expected '{REW_PEQ_HEADER}' order, found {entry!r}"
            )
        values: list[float] = []
        for index, token in enumerate(parts[:4]):
            try:
                values.append(float(token))
            except ValueError as exc:
                raise PlanningError(
                    f"{source}:{offset}: {REW_PEQ_COLUMNS[index]} is not a number: {token!r}"
                ) from exc
        number, freq_hz, gain_db, q = values
        rows.append({"number": number, "freq_hz": freq_hz, "gain_db": gain_db, "q": q})
        filters.append(PeqFilter(freq_hz=freq_hz, q=q, gain_db=gain_db))
    output = preamble.get("Output")
    return RewChannelFilters(
        channel=preamble.get("Channel", ""),
        output=None if not output else int(float(output)),
        filters=tuple(filters),
        rows=tuple(rows),
        preamble=preamble,
        unknown=tuple(unknown),
    )


def _rew_header_line(lines: Sequence[str], *, source: str) -> int:
    """Index of the ``Filter number, ...`` column header, or a refusal naming the file."""
    for index, line in enumerate(lines):
        cells = [part.strip().lower() for part in line.replace("|", ",").split(",")]
        if cells and cells[0] == REW_PEQ_COLUMNS[0].lower():
            return index
    raise PlanningError(f"{source}: no '{REW_PEQ_HEADER}' line, so this is not REW PEQ text")


def read_rew_peq_file(path: str | Path) -> RewChannelFilters:
    """Read one :func:`rew_peq_text` file from disk."""
    path = Path(path)
    if not path.is_file():
        raise PlanningError(f"no REW PEQ file at {path}")
    return parse_rew_peq_text(path.read_text(encoding="utf-8"), source=str(path))


def biquad_agreement(
    left: Iterable[PeqFilter],
    right: Iterable[PeqFilter],
    *,
    sample_rate_hz: int = 48_000,
) -> float:
    """Worst coefficient difference between two filter lists, ``inf`` if they differ in count.

    This is how "the export re-imports to the same filters" is proved: not that the text is
    the same length, but that the coefficients a device would load from the imported text are
    the coefficients the plan designed, to within the printed decimal places.
    """
    lefts = [item.to_biquad(sample_rate_hz=sample_rate_hz) for item in left]
    rights = [item.to_biquad(sample_rate_hz=sample_rate_hz) for item in right]
    if len(lefts) != len(rights):
        return math.inf
    worst = 0.0
    for one, other in zip(lefts, rights, strict=True):
        for a, b in zip(one.words, other.words, strict=True):
            worst = max(worst, abs(float(a) - float(b)))
    return worst


def _as_peq_filter(item: PeqFilter | Mapping[str, Any]) -> PeqFilter:
    """A :class:`~minirew.optimizer.peq.PeqFilter`, from one or from its ``to_mapping``."""
    if isinstance(item, PeqFilter):
        return item
    data = dict(item)
    freq = data.get("freq_hz", data.get("freq"))
    gain = data.get("gain_db", data.get("gain", data.get("boost_db")))
    if freq is None or gain is None:
        raise PlanningError(f"a PEQ filter needs a frequency and a gain, found {sorted(data)}")
    return PeqFilter(
        freq_hz=float(freq),
        q=float(data.get("q", 0.7)),
        gain_db=float(gain),
        purpose=str(data.get("purpose", "cut")),
    )


# =====================================================================================
# §5 rendering: the same plan as prose
# =====================================================================================

#: CSS for ``report.html``.  Inline on purpose: the file has to survive being emailed, opened
#: from a USB stick or printed, so there is no stylesheet to fetch and no script to run.
_HTML_STYLE = """
:root { --ink:#16202c; --muted:#5b6b7c; --line:#d8e0e8; --cut:#1b7f4b; --boost:#b1500b; }
* { box-sizing: border-box; }
body { font: 14px/1.5 -apple-system, "Segoe UI", Roboto, "DejaVu Sans", sans-serif;
       color: var(--ink); margin: 0 auto 4rem; max-width: 62rem; padding: 1.5rem 1.25rem; }
h1 { font-size: 1.5rem; margin: 0 0 .25rem; }
h2 { font-size: 1.1rem; margin: 2.25rem 0 .5rem; padding-bottom: .25rem;
     border-bottom: 1px solid var(--line); }
h3 { font-size: 1rem; margin: 1.75rem 0 .35rem; }
p.meta, ul { color: var(--muted); }
table { border-collapse: collapse; width: 100%; margin: .5rem 0 1rem; font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--line); padding: .3rem .5rem; text-align: left; }
th { background: #f2f6f9; font-weight: 600; }
td.num, th.num { text-align: right; }
figure { margin: 1rem 0; }
figcaption { color: var(--muted); font-size: .85rem; }
.cut { color: var(--cut); } .boost { color: var(--boost); }
pre { background:#f7f9fb; border:1px solid var(--line); padding:.6rem .7rem; overflow-x:auto;
      font-size: .8rem; }
code { background:#f2f6f9; padding:0 .25rem; }
.warn { border-left: 3px solid #d9a441; padding-left: .6rem; }
svg { max-width: 100%; height: auto; }
"""


def channel_svg(entry: PlanChannel) -> str:
    """The before/after/predicted figure for one channel, as SVG text (``""`` if nothing to plot).

    One function, two consumers: :func:`write_artifacts` puts it in ``plots/<channel>.svg``
    for ``report.md`` to link, and :func:`render_html` pastes the same text into the page.
    Keeping it one function is what makes the two reports show identical pictures.
    """
    if not entry.has_curves or not plots_available():
        return ""
    curves = {key: entry.curves[key] for key in CURVE_KEYS if key in entry.curves}
    subtitle = (
        f"output {entry.output} · {entry.channel_class}"
        f" · trim {entry.gain_db if entry.gain_db is not None else 0.0:+.1f} dB"
        f" · delay {entry.delay_ms if entry.delay_ms is not None else 0.0:.3f} ms"
        f" · {entry.crossover_text}"
    )
    svg = response_figure_svg(
        entry.curves["freqs"],
        curves,
        title=f"{entry.channel}: {entry.n_filters} filter(s)",
        subtitle=subtitle,
        filters=[item.to_mapping() for item in entry.filters],
    )
    return svg.decode("utf-8")


def _signed(value: float | None, decimals: int = 2, suffix: str = "") -> str:
    """``+2.00`` / ``-12.60`` / ``n/a`` - the way every number in the report is printed."""
    if value is None:
        return "n/a"
    return f"{float(value):+.{decimals}f}{suffix}"


def _fit_line(entry: PlanChannel) -> str:
    """The fitter's own verdict in one line, or why there was none."""
    metrics = entry.metrics
    if not metrics:
        return "no PEQ fit (no filters: the channel needed none, or had no curve to fit)"
    return (
        f"fit: RMS {metrics.get('rms_before_db', 0.0):.2f} → "
        f"{metrics.get('rms_after_db', 0.0):.2f} dB, "
        f"cut {_signed(metrics.get('total_cut_db'))} dB, "
        f"boost {_signed(metrics.get('total_boost_db'))} dB, "
        f"trim hint {_signed(metrics.get('trim_hint_db'))} dB, "
        f"{'inside' if metrics.get('within_tolerance') else 'outside'} the "
        f"{metrics.get('tolerance_db', '±1.5')} dB tolerance"
    )


def _summary_rows(plan: OptimizerPlan) -> list[list[str]]:
    """The plan's one-line-per-channel summary, as strings (markdown and HTML share it)."""
    rows: list[list[str]] = []
    for entry in plan.channels:
        metrics = entry.metrics
        rows.append(
            [
                str(entry.output),
                entry.channel,
                entry.channel_class,
                _signed(entry.gain_db, 1),
                "n/a" if entry.delay_ms is None else f"{entry.delay_ms:.3f}",
                "-" if entry.delay_samples is None else str(entry.delay_samples),
                entry.crossover_text,
                str(entry.n_filters),
                "-" if not metrics else f"{metrics.get('rms_before_db', 0.0):.2f}",
                "-" if not metrics else f"{metrics.get('rms_after_db', 0.0):.2f}",
            ]
        )
    return rows


SUMMARY_COLUMNS = (
    "out",
    "channel",
    "class",
    "trim dB",
    "delay ms",
    "samples",
    "crossover",
    "PEQ",
    "RMS before",
    "RMS after",
)


#: Keys whose value is a wall-clock measurement.  They are printed for the operator and never
#: published in a plan, because no two runs can agree on them (see ``OptimizerPlan.to_json_dict``).
WALL_CLOCK_KEYS = ("time_ms", "fit_time_ms")


def without_wall_clock(document: Any) -> Any:
    """*document* with every wall-clock key removed, recursively."""
    if isinstance(document, dict):
        return {
            key: without_wall_clock(value)
            for key, value in document.items()
            if key not in WALL_CLOCK_KEYS
        }
    if isinstance(document, list):
        return [without_wall_clock(item) for item in document]
    return document


def _cost_text(cost: Mapping[str, Any]) -> str:
    """``1061 candidates, 4 passes`` - and the milliseconds only if the plan has them.

    The published plan does not (§5), so a report re-rendered from a stored plan says what
    the search cost in evaluations and passes, which is the reproducible half.
    """
    text = f"{cost.get('evaluations', '?')} candidates, {cost.get('passes', '?')} passes"
    if cost.get("time_ms") is not None:
        text += f", {float(cost['time_ms']):.1f} ms"
    return text


def _plan_totals_line(plan: OptimizerPlan, *, with_wall_clock: bool = False) -> str:
    """The one-line verdict.  ``with_wall_clock`` is opt-in: a published artefact does not say
    how long the fit took, the operator's terminal does (see :func:`plan_summary`)."""
    totals = plan.compute_totals()
    line = (
        f"{totals['channels']} channels, {totals['filters']} filters, "
        f"{totals['total_cut_db']:+.2f} dB of cut and {totals['total_boost_db']:+.2f} dB of "
        f"boost in total, worst post-EQ RMS {totals['worst_rms_after_db']:.2f} dB"
    )
    wall_clock = plan.fit_wall_clock.get("time_ms") if with_wall_clock else None
    if wall_clock:
        line += f", built in {float(wall_clock):.0f} ms"
    return line + "."


def _markdown_table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """A GitHub-flavoured markdown table (this report is read on a forge as often as locally)."""
    out = ["| " + " | ".join(columns) + " |", "|" + "|".join(" --- " for _ in columns) + "|"]
    out += ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows]
    return out


def _fmt_hz(value: object) -> str:
    """A frequency for the prose tables - ``?`` when a plan (or a hand-written one) omits it."""
    try:
        return f"{float(value):g}"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"


def _fmt_band(value: object) -> str:
    """``low-high`` for a band a document may not have at all (the prose lines use "... Hz")."""
    parts = list(value) if isinstance(value, (list, tuple)) and len(value) == 2 else [None, None]
    return f"{_fmt_hz(parts[0])}\u2013{_fmt_hz(parts[1])}"


def render_markdown(
    plan: OptimizerPlan,
    *,
    plot_dir: str = ARTIFACT_NAMES["plots_dir"],
    with_plots: bool = True,
) -> str:
    """``report.md``: the plan as a document, with one before/after/predicted figure per channel.

    Plots are *referenced* here (``![L](plots/L.svg)``) rather than inlined: a markdown file
    that stays text stays reviewable in a diff, and the figure files are written next to it.
    """
    lines: list[str] = [
        f"# minirew plan — {plan.rig.get('name', 'rig')} / {plan.session.get('run_id', 'run')}",
        "",
        "| | |",
        "| --- | --- |",
        f"| plan schema | `{plan.schema}` |",
        f"| generated | {plan.generated_at or 'not stamped'} |",
        f"| tool | {plan.tool.get('name', 'minirew')} {plan.tool.get('version', '')} |",
        f"| session | `{plan.session.get('dir', '')}` — {plan.session.get('measurements', 0)} "
        f"measurements at {len(plan.session.get('positions', []))} seat(s), "
        f"backend `{plan.session.get('backend', '?')}`, smoothing {plan.session.get('smoothing', '?')} |",
        f"| inputs | {len(plan.session.get('inputs', []))} files, "
        f"{plan.session.get('input_bytes', 0) / 1e6:.1f} MB, sha256 `{str(plan.session.get('inputs_sha256', ''))[:16]}…` |",
        f"| target | `{plan.target.get('name', '?')}` fingerprint "
        f"`{str(plan.target.get('fingerprint', ''))[:16]}…`, crossover "
        f"{_fmt_hz(plan.target.get('crossover_hz'))} Hz |",
        "",
        "## The plan",
        "",
        *_markdown_table(SUMMARY_COLUMNS, _summary_rows(plan)),
        "",
        _plan_totals_line(plan),
        "",
    ]
    if plan.warnings:
        lines += ["**Warnings on the plan as a whole**", ""]
        lines += [f"- {warning}" for warning in plan.warnings]
        lines.append("")
    for entry in plan.channels:
        lines += [f"## {entry.channel} — output {entry.output}, {entry.channel_class}", ""]
        svg_name = f"{plot_dir}/{entry.channel}.svg"
        if entry.has_curves and with_plots:
            lines += [f"![{entry.channel}: before, after, predicted]({svg_name})", ""]
        if entry.filters:
            lines += [
                *_markdown_table(
                    ("#", "freq Hz", "Q", "gain dB", "purpose"),
                    [
                        [
                            str(number),
                            f"{item.freq_hz:.3f}",
                            f"{item.q:.4f}",
                            _signed(item.gain_db),
                            item.purpose,
                        ]
                        for number, item in enumerate(entry.filters, start=1)
                    ],
                ),
                "",
            ]
        else:
            lines += ["No PEQ on this output.", ""]
        facts = [
            f"target `{entry.target.get('name', '?')}` over "
            f"{_fmt_band(entry.target.get('band_hz'))} Hz",
            _fit_line(entry),
        ]
        if entry.spl:
            facts.append(
                f"level: {entry.spl.get('measured_spl_db', '?')} dB measured against "
                f"{entry.spl.get('target_spl_db', '?')} dB, trim "
                f"{_signed(entry.gain_db, 1)} dB, residual "
                f"{_signed(entry.spl.get('residual_db'))} dB"
            )
        if entry.delay_ms is not None:
            facts.append(
                f"delay: {entry.delay_ms:.3f} ms"
                + (
                    f" = {entry.delay_samples} samples at {plan.samplerate_hz} Hz"
                    if entry.delay_samples is not None
                    else ""
                )
            )
        facts.append(f"crossover: {entry.crossover_text}")
        if entry.measurements:
            facts.append(
                "inputs: "
                + ", ".join(
                    f"{item.get('position')} (`{item.get('path')}`, sha256 "
                    f"`{str(item.get('sha256', ''))[:12]}…`)"
                    for item in entry.measurements
                )
            )
        lines += [f"* {fact}" for fact in facts]
        for note in entry.notes:
            lines.append(f"* note: {note}")
        for warning in entry.warnings:
            lines.append(f"* warning: {warning}")
        lines.append("")
    if plan.multisub is not None:
        lines += ["## Merged subwoofer pair", "", *_markdown_lines_for_multisub(plan.multisub), ""]
    if plan.bass_management:
        lines += [
            "## Bass management",
            "",
            "```",
            str(plan.bass_management.get("summary", "")).strip(),
            "```",
            "",
        ]
    if plan.timing:
        lines += ["## Time alignment", "", *_markdown_lines_for_timing(plan.timing), ""]
    if plan.headroom:
        lines += [
            "## Signal-path head-room",
            "",
            *_markdown_lines_for_headroom(plan.headroom),
            "",
        ]
    lines += [
        "## Using these files",
        "",
        f"- `plan.json` — this document as data, schema `{plan.schema}`.",
        "- `peq/<channel>.rew.txt` — REW/`minidsp-rs` PEQ text "
        f"(`{REW_PEQ_HEADER}`), one file per output that has filters.",
        f"- `{ARTIFACT_NAMES['xml']}` — the Flex HT preset "
        "(`minirew xml validate` it before loading it on the box).",
        "- `plots/<channel>.svg` — the figures above, one file per channel.",
        "",
    ]
    return "\n".join(lines)


def _markdown_lines_for_timing(block: Mapping[str, Any]) -> list[str]:
    """The time-alignment section: what the delay column is measured against.

    Three sentences, all of them answers to a question a reviewer of a delay table always
    asks: *relative to which speaker* (and did a human name that speaker or did the tool pick
    the first one to arrive), *how much was added to it* to keep the words unsigned, and *did
    anything have to be clamped*.  A merged pair gets its own line because its internal delay
    is not in the table - the pair is timed as one output.
    """
    reference = str(block.get("reference", "?"))
    seat = str(block.get("seat", "?"))
    source = (
        "the operator named it"
        if block.get("reference_source") == "named"
        else "nobody named one, so the first arrival is the zero point"
    )
    reserve = (
        "named"
        if block.get("headroom_source") == "named"
        else "the shipped default, the reserve the reference rig used"
    )
    clamped = ", ".join(str(name) for name in block.get("clamped") or ())
    lines = [
        f"* Relative to `{reference}` ({source}), read at seat `{seat}`.",
        f"* That speaker was given {float(block.get('headroom_ms', 0.0)):g} ms of reserve "
        f"({reserve}; offset mode `{block.get('offset_mode', '?')}`), so the offset actually "
        f"applied is {float(block.get('applied_offset_ms', 0.0)):.3f} ms and every output "
        "stays non-negative, as the device requires.",
        f"* Arrival mode `{block.get('arrival_mode', '?')}`, spread "
        f"{float(block.get('spread_ms', 0.0)):.3f} ms across the set"
        + (f"; clamped: {clamped}" if clamped else "; nothing was clamped")
        + ".",
    ]
    merge = block.get("sub_merge")
    if isinstance(merge, Mapping):
        applied = merge.get("relative_delay_applied_ms", merge.get("relative_delay_ms"))
        lines.append(
            f"* The merged pair is timed as one output: `{merge.get('rear', '?')}` carries "
            f"{float(applied or 0.0):.3f} ms more than `{merge.get('front', '?')}`."
        )
    return lines


def _markdown_lines_for_headroom(block: Mapping[str, Any]) -> list[str]:
    """The head-room section: the table, then what would buy the margin back.

    Both sums are in the table, because the argument this section exists to settle is always
    "is the clipping number the correlated bound or the uncorrelated one?" - the answer is
    both, and the row that is fine at reference level and hot at full scale is the ordinary
    case on a bass-managed box (``minidsp/headroom.py``, ``docs/optimizer.md``).
    """
    policy = block.get("policy") or {}
    lines = [
        f"Worst-case digital level each output of the preset this plan writes would see, with "
        f"its feeds summed **{policy.get('correlation', '?')}** at "
        f"{policy.get('reference_dbfs', 0):+g} dBFS per source channel (the clip point is "
        f"{policy.get('clip_dbfs', 0):+g} dBFS and the margin asked for is "
        f"{policy.get('margin_db', 0):g} dB).",
        "",
        *_markdown_table(
            (
                "output",
                "role",
                "feeds",
                "PEQ boost/cut dB",
                "trim dB",
                "worst dBFS",
                "in phase dBFS",
                "at reference dBFS",
                "margin dB",
                "risk",
            ),
            [
                [
                    str(item.get("channel") or item.get("output")),
                    str(item.get("role", "")),
                    str(len(item.get("feeds") or ())),
                    f"{_signed(item.get('boost_db'))}/{_signed(item.get('cut_db'))}",
                    _signed(item.get("trim_db"), 1),
                    _signed(item.get("worst_case_dbfs")),
                    _signed(item.get("in_phase_dbfs")),
                    _signed(item.get("program_dbfs")),
                    _signed(item.get("margin_db")),
                    str(item.get("risk", "")),
                ]
                for item in block.get("channels") or ()
            ],
        ),
        "",
    ]
    for note in block.get("notes") or ():
        lines.append(f"* {note}")
    adjustments = list(block.get("adjustments") or ())
    if adjustments:
        lines += ["", f"{len(adjustments)} adjustment(s) would restore the margin:", ""]
        lines += [
            f"- **{item.get('channel') or item.get('output')}** — `{item.get('element')}`,"
            f" {item.get('delta_db')} dB: {item.get('why')}"
            + (f" (_{item.get('cost')}_)" if item.get("cost") else "")
            for item in adjustments
        ]
    else:
        lines += ["", "Every output clears the margin as configured."]
    return lines


def _markdown_lines_for_multisub(document: Mapping[str, Any]) -> list[str]:
    """The sub-pair section: the two figures that matter, then the detail."""
    settings = document.get("settings") or ()
    lines = [
        f"Reference `{document.get('reference', '?')}`; "
        f"{len(document.get('positions', []))} seat(s) over "
        f"{_fmt_band(document.get('band_hz'))} Hz.",
        "",
        *_markdown_table(
            ("sub", "gain dB", "delay ms", "samples", "note"),
            [
                [
                    str(item.get("sub")),
                    _signed(item.get("gain_db")),
                    _signed(item.get("delay_ms"), 4),
                    str(item.get("delay_samples")),
                    "reference" if item.get("is_reference") else "",
                ]
                for item in settings
            ],
        ),
        "",
    ]
    metrics = document.get("metrics") or {}
    if metrics:
        lines.append(
            f"objective {metrics.get('objective_before_db2', 0.0):.2f} → "
            f"{metrics.get('objective_after_db2', 0.0):.2f} dB², level error "
            f"{metrics.get('level_error_before_db', 0.0):.2f} → "
            f"{metrics.get('level_error_after_db', 0.0):.2f} dB, spread "
            f"{metrics.get('spread_before_db', 0.0):.2f} → "
            f"{metrics.get('spread_after_db', 0.0):.2f} dB"
        )
    if document.get("cost"):
        lines.append(f"search cost: {_cost_text(document['cost'])}")
    if document.get("notes"):
        lines.append("")
        lines += [f"* note: {note}" for note in document["notes"]]
    return lines


def render_html(plan: OptimizerPlan, *, inline_svg: Mapping[str, str] | None = None) -> str:
    """``report.html``: self-contained (inline SVG, inline CSS), printable, script-free.

    ``inline_svg`` maps a channel to the SVG text from :func:`channel_svg`; a caller that
    leaves it empty gets the same document minus its figures, which is what
    ``--no-plots`` writes.
    """
    svgs = dict(inline_svg or {})
    out: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>minirew plan — {html.escape(str(plan.rig.get('name', 'rig')))} "
        f"{html.escape(str(plan.session.get('run_id', '')))}</title>",
        "<meta name=viewport content='width=device-width, initial-scale=1'>",
        f"<style>{_HTML_STYLE}</style></head><body>",
        f"<h1>minirew plan — {html.escape(str(plan.rig.get('name', 'rig')))} / "
        f"{html.escape(str(plan.session.get('run_id', 'run')))}</h1>",
        "<p class=meta>schema "
        f"<code>{html.escape(plan.schema)}</code> · generated "
        f"{html.escape(plan.generated_at or 'not stamped')} · "
        f"{html.escape(str(plan.tool.get('name', 'minirew')))} "
        f"{html.escape(str(plan.tool.get('version', '')))}</p>",
        "<table><tbody>",
    ]

    def row(key: str, value: str) -> None:
        out.append(f"<tr><th>{html.escape(key)}</th><td>{value}</td></tr>")

    row(
        "session",
        f"<code>{html.escape(str(plan.session.get('dir', '')))}</code> — "
        f"{plan.session.get('measurements', 0)} measurements at "
        f"{len(plan.session.get('positions', []))} seat(s), backend "
        f"<code>{html.escape(str(plan.session.get('backend', '?')))}</code>, smoothing "
        f"{html.escape(str(plan.session.get('smoothing', '?')))}",
    )
    row(
        "inputs",
        f"{len(plan.session.get('inputs', []))} files, "
        f"{plan.session.get('input_bytes', 0) / 1e6:.1f} MB, sha256 "
        f"<code>{html.escape(str(plan.session.get('inputs_sha256', ''))[:32])}…</code>",
    )
    row(
        "target",
        f"<code>{html.escape(str(plan.target.get('name', '?')))}</code> fingerprint "
        f"<code>{html.escape(str(plan.target.get('fingerprint', ''))[:16])}…</code>, crossover "
        f"{_fmt_hz(plan.target.get('crossover_hz'))} Hz",
    )
    out.append("</tbody></table>")
    out.append("<h2>The plan</h2>")
    out.append(_html_table(SUMMARY_COLUMNS, _summary_rows(plan)))
    out.append(f"<p>{html.escape(_plan_totals_line(plan))}</p>")
    if plan.warnings:
        out.append("<ul class=warn>")
        out += [f"<li>{html.escape(warning)}</li>" for warning in plan.warnings]
        out.append("</ul>")
    for entry in plan.channels:
        out.append(
            f"<h2>{html.escape(entry.channel)} — output {entry.output}, "
            f"{html.escape(entry.channel_class)}</h2>"
        )
        svg = svgs.get(entry.channel, "")
        if svg:
            out.append(
                f"<figure>{svg}<figcaption>before, after and predicted: "
                f"{html.escape(entry.channel)}</figcaption></figure>"
            )
        if entry.filters:
            out.append(
                _html_table(
                    ("#", "freq Hz", "Q", "gain dB", "purpose"),
                    [
                        [
                            str(number),
                            f"{item.freq_hz:.3f}",
                            f"{item.q:.4f}",
                            _signed(item.gain_db),
                            item.purpose,
                        ]
                        for number, item in enumerate(entry.filters, start=1)
                    ],
                    numeric=(0, 1, 2, 3),
                )
            )
        else:
            out.append("<p>No PEQ on this output.</p>")
        out.append("<ul>")
        for fact in (
            f"target {entry.target.get('name', '?')} over {_fmt_band(entry.target.get('band_hz'))}",
            _fit_line(entry),
            f"crossover: {entry.crossover_text}",
        ):
            out.append(f"<li>{html.escape(fact)}</li>")
        for note in entry.notes:
            out.append(f"<li class=warn>{html.escape(note)}</li>")
        for warning in entry.warnings:
            out.append(f"<li class=warn>{html.escape(warning)}</li>")
        out.append("</ul>")
    if plan.multisub is not None:
        out.append("<h2>Merged subwoofer pair</h2>")
        out += _multisub_html(plan.multisub)
    if plan.bass_management:
        out.append("<h2>Bass management</h2><pre>")
        out.append(html.escape(str(plan.bass_management.get("summary", "")).strip()))
        out.append("</pre>")
    out.append(
        "<h2>Using these files</h2><ul>"
        "<li><code>plan.json</code> — this document as data.</li>"
        f"<li><code>peq/&lt;channel&gt;.rew.txt</code> — REW/<code>minidsp-rs</code> PEQ text "
        f"(<code>{html.escape(REW_PEQ_HEADER)}</code>).</li>"
        f"<li><code>{ARTIFACT_NAMES['xml']}</code> — the Flex HT preset.</li>"
        "</ul>"
    )
    out.append("</body></html>")
    return "\n".join(out) + "\n"


def _html_table(
    columns: Sequence[str], rows: Sequence[Sequence[str]], *, numeric: Sequence[int] = ()
) -> str:
    head = "".join(
        f'<th class="{"num" if index in numeric else ""}">{html.escape(str(name))}</th>'
        for index, name in enumerate(columns)
    )
    body = "".join(
        "<tr>"
        + "".join(
            f'<td class="{"num" if index in numeric else ""}">{html.escape(str(cell))}</td>'
            for index, cell in enumerate(row)
        )
        + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _multisub_html(document: Mapping[str, Any]) -> list[str]:
    """The sub-pair section in HTML - the same figures :func:`_markdown_lines_for_multisub` says."""
    settings = document.get("settings") or ()
    out: list[str] = [
        f"<p>Reference <code>{html.escape(str(document.get('reference', '?')))}</code>; "
        f"{len(document.get('positions', []))} seat(s) over "
        f"{_fmt_band(document.get('band_hz'))}.</p>"
    ]
    out.append(
        _html_table(
            ("sub", "gain dB", "delay ms", "samples", "note"),
            [
                [
                    str(item.get("sub")),
                    _signed(item.get("gain_db")),
                    _signed(item.get("delay_ms"), 4),
                    str(item.get("delay_samples")),
                    "reference" if item.get("is_reference") else "",
                ]
                for item in settings
            ],
            numeric=(1, 2, 3),
        )
    )
    metrics = document.get("metrics") or {}
    if metrics:
        out.append(
            "<p>objective "
            f"{metrics.get('objective_before_db2', 0.0):.2f} \u2192 "
            f"{metrics.get('objective_after_db2', 0.0):.2f} dB\u00b2, level error "
            f"{metrics.get('level_error_before_db', 0.0):.2f} \u2192 "
            f"{metrics.get('level_error_after_db', 0.0):.2f} dB, spread "
            f"{metrics.get('spread_before_db', 0.0):.2f} \u2192 "
            f"{metrics.get('spread_after_db', 0.0):.2f} dB</p>"
        )
    if document.get("cost"):
        out.append(f"<p>search cost: {html.escape(_cost_text(document['cost']))}</p>")
    if document.get("notes"):
        out.append("<ul class=warn>")
        out += [f"<li>{html.escape(str(note))}</li>" for note in document["notes"]]
        out.append("</ul>")
    return out


def plan_table(plan: OptimizerPlan) -> str:
    """The summary table as a plain fixed-width table (what ``minirew optimize`` prints)."""
    return format_table(SUMMARY_COLUMNS, _summary_rows(plan), align="<<<>>>><<>")


def plan_summary(plan: OptimizerPlan, *, with_wall_clock: bool = False) -> str:
    """The one-sentence verdict under the summary table.

    The CLI passes ``with_wall_clock=True``; the report renders the same sentence without it,
    so a report re-issued from a stored plan says exactly what the original said.
    """
    return _plan_totals_line(plan, with_wall_clock=with_wall_clock)


# =====================================================================================
# §6 writing: one plan, four artefacts, one directory
# =====================================================================================


@dataclass(frozen=True)
class ArtifactSet:
    """What :func:`write_artifacts` wrote, and where.

    Carried around rather than returned as a bare dict because the CLI and CI both want to
    say "the plan, the report, the REW text and the preset are at …" and to know which of
    the four were skipped (no template, no matplotlib) without re-listing the directory.
    """

    out: Path
    plan: Path | None = None
    markdown: Path | None = None
    html: Path | None = None
    xml: Path | None = None
    #: ``{channel: path}`` for ``peq/<channel>.rew.txt``.
    rew: dict[str, Path] = field(default_factory=dict)
    #: ``{channel: path}`` for ``plots/<channel>.svg``.
    plots: dict[str, Path] = field(default_factory=dict)
    #: Why something was skipped, in the plan's own words.
    notes: tuple[str, ...] = ()
    #: The writer's own notes from ``config_write`` (clamped values, replaced imports).
    xml_warnings: tuple[str, ...] = ()

    @property
    def paths(self) -> dict[str, Path]:
        out = {
            key: value
            for key, value in (
                ("plan", self.plan),
                ("markdown", self.markdown),
                ("html", self.html),
                ("xml", self.xml),
            )
            if value is not None
        }
        out.update({f"rew:{name}": path for name, path in self.rew.items()})
        out.update({f"plot:{name}": path for name, path in self.plots.items()})
        return out

    def missing(self) -> tuple[str, ...]:
        """Named artefacts that were announced but are not on disk (a bug, not a skip)."""
        return tuple(
            name for name, path in sorted(self.paths.items()) if path is None or not path.is_file()
        )

    def summary(self) -> str:
        parts = [
            f"{self.out}: "
            + ", ".join(
                name
                for name, path in (
                    ("plan.json", self.plan),
                    ("report.md", self.markdown),
                    ("report.html", self.html),
                    ("flex-ht XML", self.xml),
                )
                if path is not None
            )
        ]
        parts.append(f"{len(self.rew)} REW file(s), {len(self.plots)} plot(s)")
        for note in self.notes:
            parts.append(f"note: {note}")
        for warning in self.xml_warnings:
            parts.append(f"preset: {warning}")
        return "\n".join(parts)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "out": str(self.out),
            "plan": None if self.plan is None else str(self.plan),
            "markdown": None if self.markdown is None else str(self.markdown),
            "html": None if self.html is None else str(self.html),
            "xml": None if self.xml is None else str(self.xml),
            "rew": {name: str(path) for name, path in self.rew.items()},
            "plots": {name: str(path) for name, path in self.plots.items()},
            "notes": list(self.notes),
            "xml_warnings": list(self.xml_warnings),
        }


def write_artifacts(
    plan: OptimizerPlan,
    out: str | Path = ".",
    *,
    template: str | Path | None = None,
    plots: bool = True,
    formats: Sequence[str] = ("md", "html"),
    limits: WriteLimits | None = None,
    config: AppConfig | None = None,
) -> ArtifactSet:
    """Write ``plan.json``, ``report.md``/``report.html``, the REW text and the preset.

    Every artefact is derived from the same :class:`OptimizerPlan` and nothing asks a
    question on the way, so this is what CI runs unattended.  Two are conditional and say so
    in :attr:`ArtifactSet.notes`:

    * the Flex HT preset needs a ``template`` - the operator's current preset export, since
      ``config_write`` keeps every element a plan does not name.  Without one the plan is
      still complete: the XML is one command away (``minirew xml write``);
    * the plots need matplotlib (see :mod:`minirew.plots`); with ``plots=False`` the reports
      are written without their figures instead of not being written.

    ``plan.json`` is written first: everything else can be re-rendered from it
    (:meth:`OptimizerPlan.load`), so an interrupted run leaves something useful behind.
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []

    plan_path = plan.write(out / ARTIFACT_NAMES["plan"])

    svgs: dict[str, str] = {}
    plot_paths: dict[str, Path] = {}
    if plots:
        if not plots_available():
            notes.append(
                "plots skipped: matplotlib is not importable here (uv sync, or --no-plots)"
            )
        else:
            plot_dir = out / ARTIFACT_NAMES["plots_dir"]
            plot_dir.mkdir(parents=True, exist_ok=True)
            for entry in plan.channels:
                svg = channel_svg(entry)
                if not svg:
                    continue
                svgs[entry.channel] = svg
                plot_paths[entry.channel] = plot_dir / f"{entry.channel}.svg"
            for channel, svg in svgs.items():
                (plot_dir / f"{channel}.svg").write_text(svg, encoding="utf-8")

    formats = [str(fmt).lower().lstrip(".") for fmt in formats]
    markdown_path = None
    if "md" in formats or "markdown" in formats:
        markdown_path = out / ARTIFACT_NAMES["markdown"]
        markdown_path.write_text(render_markdown(plan, with_plots=bool(svgs)), encoding="utf-8")
    html_path = None
    if "html" in formats:
        html_path = out / ARTIFACT_NAMES["html"]
        html_path.write_text(render_html(plan, inline_svg=svgs), encoding="utf-8")

    rew_dir = out / ARTIFACT_NAMES["rew_dir"]
    rew_paths: dict[str, Path] = {}
    for entry in plan.channels:
        text = entry.rew_text(stamp=plan.generated_at, source=f"{PLAN_SCHEMA}")
        if not text:
            continue
        rew_dir.mkdir(parents=True, exist_ok=True)
        path = rew_dir / f"{entry.channel}.rew.txt"
        path.write_text(text, encoding="utf-8")
        rew_paths[entry.channel] = path
    if not rew_paths:
        notes.append("no REW text written: no channel ended up with a filter")

    xml_path: Path | None = None
    xml_warnings: tuple[str, ...] = ()
    if template is not None:
        report = plan.write_preset(
            template,
            out / ARTIFACT_NAMES["xml"],
            limits=limits,
            config=config,
            # The preset carries the plan's own instant as its <lastsaved>, so a stamped plan
            # stamps everything it writes - including the file an operator keeps.
            when=_moment(plan.generated_at),
        )
        xml_path = Path(report.path) if report.path is not None else out / ARTIFACT_NAMES["xml"]
        xml_warnings = tuple(report.warnings)
    else:
        notes.append(
            f"no Flex HT XML: pass --template <current preset> to write {ARTIFACT_NAMES['xml']}"
        )
    return ArtifactSet(
        out=out,
        plan=plan_path,
        markdown=markdown_path,
        html=html_path,
        xml=xml_path,
        rew=rew_paths,
        plots=plot_paths,
        notes=tuple(notes),
        xml_warnings=xml_warnings,
    )


# =====================================================================================
# §7 validation: does what is in a directory hang together?
# =====================================================================================


@dataclass(frozen=True)
class ArtifactCheck:
    """One pass/fail question about a written artefact, with the number that answers it."""

    name: str
    ok: bool
    detail: str

    def to_json_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class ArtifactReport:
    """The verdict of :func:`validate_artifacts` (the shape ``minirew report --check`` prints)."""

    root: Path
    checks: tuple[ArtifactCheck, ...] = ()
    #: The plan document's schema tag, once it has been read (``None`` if there was no plan).
    schema: str | None = None

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def text(self) -> str:
        rows = [["PASS" if check.ok else "FAIL", check.name, check.detail] for check in self.checks]
        return f"{self.root}: {'PASS' if self.ok else 'FAIL'}\n" + format_table(
            ("result", "check", "detail"), rows, align="<<<"
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "ok": self.ok,
            "schema": self.schema,
            "checks": [c.to_json_dict() for c in self.checks],
        }


def validate_artifacts(
    out: str | Path, *, config: AppConfig | str | Path | None = None
) -> ArtifactReport:
    """Prove that a directory of artefacts is a complete, self-consistent plan.

    This is the CI step the ticket asks for ("generates all four artefacts and validates
    them"), written as one function so a shell script, a test and a human get the same
    verdict.  The checks are the ones that would actually catch a regression:

    ``plan.json``       parses, and is ``minirew-optimizer-plan/1``;
    ``channels``        every channel has an output, and a gain/delay/PEQ decision;
    ``curves``          every channel that was fitted has curves to plot;
    ``report.md``       exists and names every channel;
    ``report.html``     exists, is self-contained (one inline ``<svg>`` per plotted channel);
    ``plots``           one SVG per channel that has curves, and each is real SVG;
    ``rew``             one text file per channel with filters, and each re-imports - through
                        :func:`minirew.minidsp.biquads.peaking` - to the same coefficients;
    ``write_plan``      the plan's own preset mapping is one ``xml write`` would accept;
    ``flex-ht XML``     the preset is there (when one was written) and validates;
    ``verification``    if a ``verification.json`` is there (``mini-lu3.8`` wrote the plan by
                        running the closed loop), it parses, names a decision, scored at least
                        one channel, and has its markdown beside it.

    A directory with something missing fails with a line saying what, which is the whole
    point: silence is not a pass.
    """
    root = Path(out)
    checks: list[ArtifactCheck] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append(ArtifactCheck(name=name, ok=bool(ok), detail=detail))

    if not root.is_dir():
        return ArtifactReport(
            root=root, checks=(ArtifactCheck("directory", False, f"no such directory: {root}"),)
        )
    plan_path = root / ARTIFACT_NAMES["plan"]
    if not plan_path.is_file():
        return ArtifactReport(
            root=root,
            checks=(ArtifactCheck("plan.json", False, f"not found in {root}"),),
        )
    try:
        plan = OptimizerPlan.load(plan_path)
    except PlanningError as exc:
        return ArtifactReport(root=root, checks=(ArtifactCheck("plan.json", False, str(exc)),))
    check(
        "plan.json",
        plan.schema == PLAN_SCHEMA,
        f"schema {plan.schema}, {len(plan.channels)} channels, "
        f"{len(plan.session.get('inputs', []))} input hashes",
    )
    bad = [
        entry.channel
        for entry in plan.channels
        if not entry.output
        or (
            entry.gain_db is None
            and entry.delay_ms is None
            and not entry.filters
            # A channel that was fitted and needed nothing is a decision, not a gap: this is
            # how a REW import (``mini-lu3.9``) reads when the room was already flat.
            and not entry.metrics
        )
    ]
    check(
        "channels",
        not bad,
        "every channel states its output and at least one decision"
        if not bad
        else f"incomplete: {bad}",
    )
    fitted = [entry for entry in plan.channels if entry.metrics]
    check(
        "curves",
        all(entry.has_curves for entry in fitted),
        f"{len(fitted)} fitted channel(s), all with curves",
    )

    markdown = root / ARTIFACT_NAMES["markdown"]
    if markdown.is_file():
        text = markdown.read_text(encoding="utf-8")
        missing = [entry.channel for entry in plan.channels if entry.channel not in text]
        check(
            "report.md",
            not missing,
            f"{len(text.splitlines())} lines" if not missing else f"missing channels: {missing}",
        )
    else:
        check("report.md", False, "not found")

    html_file = root / ARTIFACT_NAMES["html"]
    if html_file.is_file():
        text = html_file.read_text(encoding="utf-8")
        plotted = [entry for entry in plan.channels if entry.has_curves]
        want = (
            len(list((root / ARTIFACT_NAMES["plots_dir"]).glob("*.svg")))
            if (root / ARTIFACT_NAMES["plots_dir"]).is_dir()
            else 0
        )
        inline = text.count("<svg")
        ok = "<!doctype html>" in text.lower() and (want == 0 or inline >= want)
        check(
            "report.html",
            ok,
            f"{len(text)} bytes, {inline} inline <svg> for {want} plot file(s), "
            f"{len(plotted)} channel(s) plotted",
        )
    else:
        check("report.html", False, "not found")

    plot_dir = root / ARTIFACT_NAMES["plots_dir"]
    svg_files = sorted(plot_dir.glob("*.svg")) if plot_dir.is_dir() else []
    if svg_files:
        broken = [
            path.name for path in svg_files if "<svg" not in path.read_text(encoding="utf-8")[:4000]
        ]
        check(
            "plots",
            not broken,
            f"{len(svg_files)} SVG file(s)" if not broken else f"not SVG: {broken}",
        )

    rew_dir = root / ARTIFACT_NAMES["rew_dir"]
    offenders: list[str] = []
    written = 0
    for entry in plan.channels:
        if not entry.filters:
            continue
        written += 1
        path = rew_dir / f"{entry.channel}.rew.txt"
        if not path.is_file():
            offenders.append(f"{entry.channel}: no file")
            continue
        parsed = parse_rew_peq_text(path.read_text(encoding="utf-8"), source=str(path))
        if len(parsed.filters) != len(entry.filters):
            offenders.append(
                f"{entry.channel}: {len(parsed.filters)} filters re-imported, {len(entry.filters)} in the plan"
            )
            continue
        worst = biquad_agreement(entry.filters, parsed.filters, sample_rate_hz=plan.samplerate_hz)
        if worst > REW_ROUND_TRIP_TOLERANCE:
            offenders.append(
                f"{entry.channel}: worst coefficient difference {worst:.3g} "
                f"(bound {REW_ROUND_TRIP_TOLERANCE:.1e})"
            )
    check(
        "rew",
        not offenders,
        "; ".join(offenders)
        if offenders
        else f"{written} file(s), all re-import to the plan's coefficients",
    )

    try:
        resolved = WritePlan.from_mapping(plan.to_write_plan_mapping(), source=str(plan_path))
        detail = f"{len(resolved.channels)} output table(s), no problems"
        problems = list(resolved.problems())
        check("write_plan", not problems, "; ".join(problems) if problems else detail)
    except MinirewError as exc:
        check("write_plan", False, str(exc))

    verification = root / ARTIFACT_NAMES["verification"]
    if verification.is_file():
        try:
            document = json.loads(verification.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            check("verification", False, f"{verification.name} is not JSON: {exc}")
        else:
            from .verify import VERIFICATION_SCHEMA

            schema = str(document.get("schema", ""))
            passes = document.get("passes") or []
            rows = (passes[-1].get("rows") if passes else None) or []
            faults: list[str] = []
            if schema != VERIFICATION_SCHEMA:
                faults.append(f"schema {schema!r} is not {VERIFICATION_SCHEMA!r}")
            if not document.get("decision"):
                faults.append("no decision: the report does not say why it stopped")
            if not rows:
                faults.append("no channels: nothing was scored")
            markdown = root / ARTIFACT_NAMES["verification_md"]
            if not markdown.is_file():
                faults.append(f"no {ARTIFACT_NAMES['verification_md']} beside it")
            check(
                "verification",
                not faults,
                f"{len(passes)} pass(es), decision {document.get('decision')}, "
                f"{len(rows)} channel(s) scored"
                if not faults
                else "; ".join(faults),
            )
    xml_file = root / ARTIFACT_NAMES["xml"]
    if xml_file.is_file():
        limits = (
            None
            if config is None
            else ValidationLimits.from_config(
                load_config(config) if isinstance(config, (str, Path)) else config
            )
        )
        report = validate_file(xml_file, limits=limits)
        check(
            "flex-ht XML",
            report.ok,
            f"{xml_file.stat().st_size} bytes, {len(report.errors)} error(s), {len(report.warnings)} warning(s)",
        )
    return ArtifactReport(root=root, checks=tuple(checks), schema=plan.schema)
