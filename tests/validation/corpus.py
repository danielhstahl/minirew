"""The optimizer validation corpus: synthetic rooms, measured, planned, judged.

``mini-lu3.7``: give the optimiser a quality bar instead of vibes.  This module
turns the room models from :mod:`rooms` into a *corpus* - a fixed list of named,
seeded rooms - and provides the four things the ticket asks the suite to assert
per room and per channel:

1. **improvement floor** - the 1/6-octave-smoothed RMS error against the target
   must fall by at least ``IMPROVEMENT_FLOOR_DB`` (per channel class) after the
   plan is fitted; a regression past a floor is a real quality regression and the
   test fails the job.
2. **constraint compliance** - no filter outside the operator's bands/limits
   (frequency range, Q, per-filter gain, cut-only policy, filter count, summed
   boost/cut budgets) and no channel over its time budget.
3. **prediction honesty** - the plan is *applied to the fake world* (trims,
   delays and PEQ folded into the paths), the world is *re-measured*, and the
   actual post-EQ RMS error is compared to the error the fit *predicted*: within
   ``HONESTY_TOLERANCE_DB``.  A fitter that games its own smoothing or chases
   unfixable nulls shows up here first.
4. **runtime budget** - each channel's fit stays inside ``[optimizer]
   time_budget_s`` (plus a fixed scheduling margin) and a whole room's plan
   inside ``room_plan_budget_s``.

The same corpus doubles as the optimizer benchmark
(``scripts/benchmark/run_benchmarks.py`` feeds ``benchmark_rooms()`` into its
``optimiser_validation_corpus`` case), and the end-to-end Flex HT XML acceptance
test (``test_pipeline_flex_xml.py``) runs one room through the whole pipeline and
diffs the preset's PEQ/delay/gain content against the reference config.

Everything here is deterministic: room, seats, trims and filter sets are pure
functions of ``RoomSpec.seed``, so a floor stated as a number stays true between
machines.  The pipeline is the real one: ``run_measurement`` on the fake backend
-> ``plan_from_session`` (1/6-octave smoothing, SPL trims, crossovers, multi-sub
consolidation, delays, PEQ) - nothing is stubbed to make it cheap.
"""

from __future__ import annotations

import dataclasses
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:  # corpus is importable from pytest AND from scripts/
    sys.path.append(str(_HERE))  # append, never insert: must not shadow tests/conftest.py

from rooms import (  # noqa: E402
    SATELLITE_CHARACTER,
    SUB_CHARACTER,
    ChannelCharacter,
    build_channel_room,
    jitter_for_seat,
    room_transfer_function,
    synthetic_path,
)

from minirew.audio_io import PathSpec, SimulatedRoom  # noqa: E402
from minirew.config import AppConfig, load_config  # noqa: E402
from minirew.fake import fake_backend_for, rooms_for  # noqa: E402
from minirew.report import OptimizerPlan, PlanChannel, plan_from_session  # noqa: E402
from minirew.rig import Rig  # noqa: E402
from minirew.session import Job, RunReport, run_measurement  # noqa: E402
from minirew.transfer import TransferFunction  # noqa: E402

REPO = _HERE.parents[1]
#: The operator's reference config: target curve, [optimizer] limits, crossover plan.
REFERENCE_CONFIG = REPO / "configs" / "minirew.example.toml"
#: The vendored Flex HT preset a plan is written onto (the template the CLI takes).
REFERENCE_PRESET = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
#: Fixed plan stamp: plans in this corpus are byte-reproducible.
CORPUS_STAMP = "2026-12-25T12:00:00+00:00"


# =====================================================================================
# rooms
# =====================================================================================


@dataclass(frozen=True)
class RoomSpec:
    """One named synthetic room: a seed plus per-class acoustic characters."""

    name: str
    seed: int
    description: str
    satellite: ChannelCharacter = SATELLITE_CHARACTER
    sub: ChannelCharacter = SUB_CHARACTER


def _sat(**changes: Any) -> ChannelCharacter:
    return dataclasses.replace(SATELLITE_CHARACTER, **changes)


def _sub(**changes: Any) -> ChannelCharacter:
    return dataclasses.replace(SUB_CHARACTER, **changes)


#: The corpus. Every room is colourful enough that a correct plan moves the error
#: a lot; if a room ever measures *too* clean the floors below are the canary.
ROOMS: tuple[RoomSpec, ...] = (
    RoomSpec(
        name="treated-square",
        seed=601,
        description="a treated rectangular room: moderate modes, four broad wiggles, one reflection comb",
    ),
    RoomSpec(
        name="concrete-boom",
        seed=733,
        description="bare concrete: dense low-end modes, strong booms, deep sub reflections",
        satellite=_sat(n_modes=5, mode_band=(70.0, 260.0), wiggle_gain_db=(6.0, 10.0)),
        sub=_sub(
            n_modes=5, mode_band=(22.0, 95.0), wiggle_gain_db=(6.0, 10.0), null_depth_db=(7.0, 9.0)
        ),
    ),
    RoomSpec(
        name="long-low-ceiling",
        seed=877,
        description="long room with a low ceiling: modes packed at the bottom, fat mid wiggles",
        satellite=_sat(mode_band=(80.0, 240.0), n_modes=4),
        sub=_sub(mode_band=(20.0, 90.0), n_modes=5),
    ),
    RoomSpec(
        name="nearfield-desk",
        seed=1013,
        description="nearfield on a desk: hard early reflection high in band, strong wiggles",
        satellite=_sat(
            null_band=(320.0, 520.0), null_depth_db=(9.0, 12.0), wiggle_gain_db=(6.0, 10.0)
        ),
        sub=_sub(null_band=(55.0, 100.0), null_depth_db=(7.0, 9.0)),
    ),
    RoomSpec(
        name="open-lounge",
        seed=1187,
        description="open plan lounge: broad soft colouration, no single deep problem",
        satellite=_sat(n_wiggles=3, wiggle_band=(200.0, 3600.0), wiggle_gain_db=(5.0, 9.0)),
        sub=_sub(null_depth_db=(6.0, 9.0)),
    ),
)

ROOM_NAMES: tuple[str, ...] = tuple(room.name for room in ROOMS)


def room_by_name(name: str) -> RoomSpec:
    for room in ROOMS:
        if room.name == name:
            return room
    raise KeyError(f"no corpus room {name!r}; the corpus is: {', '.join(ROOM_NAMES)}")


# =====================================================================================
# the floors (the ticket's "quality bar instead of vibes")
# =====================================================================================

#: Minimum RMS-error improvement per channel class, dB.  Set at roughly 60 % of
#: the worst channel the corpus produces today (sat 0.50, sub 0.66 dB on the
#: calibration run) - a plan that stops being useful trips these, a merely
#: suboptimal one does not.  A regression on *any* channel of *any* room fails
#: the suite, which is the acceptance bar the ticket names.
IMPROVEMENT_FLOOR_DB: dict[str, float] = {"satellite": 0.3, "subwoofer": 0.3}

#: Predicted-vs-actual post-EQ RMS tolerance, dB.  The plan is applied to the
#: world and re-measured; the measured-after error must sit this close to what
#: the fit said it would be.  Looser than the improvement floors because it
#: covers measurement-chain effects (noise, smoothing, arrival re-locking), not
#: just the fit; the calibration run's worst delta is 1.6 dB.
HONESTY_TOLERANCE_DB: dict[str, float] = {"satellite": 2.5, "subwoofer": 2.0}

#: Anti-vacuity guard: a corpus room whose channels measured *flat* would pass
#: every floor by doing nothing.  Each channel class must show at least this
#: much pre-plan RMS error for the corpus to be worth running.
MIN_PRE_PLAN_RMS_DB: dict[str, float] = {"satellite": 2.5, "subwoofer": 1.5}

#: Scheduling slack added to ``[optimizer] time_budget_s`` when judging a
#: channel's fit time (the fitter itself degrades before its own deadline).
TIME_MARGIN_S: float = 0.75


def room_plan_budget_s(n_channels: int) -> float:
    """Wall-clock budget for planning one corpus room (measured ~1.5 s here)."""
    return 6.0 + 2.5 * n_channels


# =====================================================================================
# building the world
# =====================================================================================


def reference_config() -> AppConfig:
    """The operator's reference config (the shipped ``configs/minirew.example.toml``)."""
    return load_config(REFERENCE_CONFIG)


def corpus_rig(
    config: AppConfig, *, positions: Sequence[tuple[str, tuple[float, float, float]]] = ()
) -> Rig:
    """The reference config's 5.2 rig with the corpus seats (two by default).

    Two seats because the plan's spatial merge, the delay solve and the sub
    consolidation all need more than one measuring position to be honest.
    """
    seats = list(positions) or [("mlp", (0.0, 0.0, 1.1)), ("seat-2", (0.5, 0.3, 1.1))]
    return config.to_rig(
        positions=[{"name": name, "xyz_m": list(xyz)} for name, xyz in seats],
        ir_length_s=0.4,
    )


def _mix(*values: int) -> int:
    """Deterministic seed mixing (small, stable, hash-like)."""
    acc = 0x59_A3_BE_EF
    for value in values:
        acc = (acc * 1_000_003 + int(value) + 0x9E_37_79_B9) & 0x7FFF_FFFF
    return acc


def channel_seed(spec: RoomSpec, output: int) -> int:
    """The room of one channel is a function of (room, output) only - seat-stable."""
    return _mix(spec.seed, output * 7919)


def seat_seed(spec: RoomSpec, output: int, position_index: int) -> int:
    return _mix(spec.seed, output * 7919, position_index + 1)


def synthetic_rooms_for(spec: RoomSpec, rig: Rig) -> dict[str, SimulatedRoom]:
    """The fake world's rooms with the synthetic chain folded into every path.

    Each output gets its own seeded channel room (own corner, own modes, own
    reflection); each seat gets the room's factors with the jitter from
    :func:`rooms.jitter_for_seat`.  Gains/delays stay the rig's so SPL and delay
    extraction still have real geometry to recover.
    """
    rooms = rooms_for(rig, seed=spec.seed)
    kind_by_output = {channel.output_index: channel.kind for channel in rig.channels}
    positions = {position.name: index for index, position in enumerate(rig.positions)}
    for name, room in rooms.items():
        seat_index = positions.get(name, 0)
        for key, path in list(room.paths.items()):
            output, mic = key
            kind = kind_by_output.get(output)
            character = spec.sub if kind == "sub" else spec.satellite
            channel_room = build_channel_room(
                np.random.default_rng(channel_seed(spec, output)), character
            )
            seat_room = jitter_for_seat(
                channel_room, np.random.default_rng(seat_seed(spec, output, seat_index))
            )
            room.paths[key] = synthetic_path(
                path,
                seat_room,
                samplerate=rig.samplerate,
                seed=_mix(spec.seed, output, seat_index, mic + 1),
            )
    return rooms


def measure_room(
    spec: RoomSpec, rig: Rig, root: Path, *, rooms: dict[str, SimulatedRoom] | None = None
) -> RunReport:
    """Measure every channel at every seat of ``rig`` on the synthetic world."""
    backend = fake_backend_for(
        rig, rooms=synthetic_rooms_for(spec, rig) if rooms is None else rooms
    )
    report = run_measurement(rig, backend, root=root, run_id=f"corpus-{spec.name}")
    if not report.ok:
        raise AssertionError(f"corpus room {spec.name!r} did not measure cleanly: {report.counts}")
    return report


def plan_room(store: Any, *, config: AppConfig, rig: Rig) -> OptimizerPlan:
    """smooth -> optimise: the full plan pipeline on a measured session."""
    return plan_from_session(store, config=config, rig=rig, stamp=CORPUS_STAMP)


# =====================================================================================
# 1: improvement floor
# =====================================================================================


def improvement(entry: PlanChannel) -> float:
    """How much 1/6-oct RMS error the plan removed for this channel, dB."""
    metrics = entry.metrics or {}
    return float(metrics.get("improvement_db", 0.0))


# =====================================================================================
# 2: constraint compliance
# =====================================================================================


def constraint_violations(plan: OptimizerPlan, limits: AppConfig | None = None) -> list[str]:
    """Every way a plan steps outside the operator's declared limits (empty = clean).

    Reads the plan back against ``[optimizer]`` rather than trusting the fitter's
    own bookkeeping: the point is that the shipped bounds hold in the output, no
    matter which engine (or consolidation) produced it.
    """
    opt = (limits or reference_config()).optimizer
    problems: list[str] = []
    for entry in plan.channels:
        where = entry.channel
        filters = entry.filters
        if len(filters) > int(opt.max_filters_per_output):
            problems.append(f"{where}: {len(filters)} filters, limit {opt.max_filters_per_output}")
        boost = 0.0
        cut = 0.0
        for f in filters:
            if not opt.min_frequency_hz - 1e-9 <= f.freq_hz <= opt.max_frequency_hz + 1e-9:
                problems.append(
                    f"{where}: filter at {f.freq_hz:g} Hz outside {opt.min_frequency_hz:g}..{opt.max_frequency_hz:g} Hz"
                )
            if not opt.min_q - 1e-9 <= f.q <= opt.max_q + 1e-9:
                problems.append(f"{where}: filter Q {f.q:g} outside {opt.min_q:g}..{opt.max_q:g}")
            if not opt.min_gain_db - 1e-9 <= f.gain_db <= opt.max_gain_db + 1e-9:
                problems.append(
                    f"{where}: filter gain {f.gain_db:g} dB outside {opt.min_gain_db:g}..{opt.max_gain_db:g} dB"
                )
            if opt.cut_only and f.gain_db > 1e-6:
                problems.append(f"{where}: +{f.gain_db:g} dB filter while the policy is cut-only")
            if (
                not math.isfinite(f.freq_hz)
                or not math.isfinite(f.gain_db)
                or not math.isfinite(f.q)
            ):
                problems.append(f"{where}: non-finite filter")
            boost += max(0.0, f.gain_db)
            cut += min(0.0, f.gain_db)
        if boost > opt.max_total_gain_db + 1e-6:
            problems.append(
                f"{where}: summed boost {boost:.2f} dB over budget {opt.max_total_gain_db:g} dB"
            )
        if -cut > opt.max_total_cut_db + 1e-6:
            problems.append(
                f"{where}: summed cut {-cut:.2f} dB over budget {opt.max_total_cut_db:g} dB"
            )
    return problems


# =====================================================================================
# 3: prediction honesty - apply the plan to the world and re-measure
# =====================================================================================


def _peq_fir(filters: Sequence[Any], *, samplerate: int, n: int = 4096) -> np.ndarray | None:
    """Impulse response of a plan channel's PEQ chain (truncated to ``n`` taps)."""
    if not filters:
        return None
    grid = np.fft.rfftfreq(n, d=1.0 / samplerate)
    z = np.exp(-2j * np.pi * grid / samplerate)
    h = np.ones(grid.size, dtype=complex)
    for f in filters:
        section = f.to_biquad(sample_rate_hz=samplerate)
        b = section.numerator
        a = section.denominator
        h *= (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
    return np.fft.irfft(h, n)


def apply_plan_to_rooms(
    rooms: Mapping[str, SimulatedRoom], plan: OptimizerPlan, *, samplerate: int
) -> dict[str, SimulatedRoom]:
    """A copy of ``rooms`` with the plan in the path: PEQ FIR, trim, integer delay.

    That is exactly what the Flex HT would do with the plan - peaking biquads, an
    output gain word and a whole-sample delay - so re-measuring through the
    result is an honest "what the device would then measure".
    """
    # plan channels speak 1-based device outputs; room path keys are zero-based
    # playback indices (rig.ChannelSpec.output_index == output - 1).
    by_output = {entry.output - 1: entry for entry in plan.channels}
    reference = min(
        (entry.delay_samples for entry in plan.channels if entry.delay_samples is not None),
        default=0,
    )
    fir_cache: dict[int, np.ndarray | None] = {}
    result: dict[str, SimulatedRoom] = {}
    for name, room in rooms.items():
        new_paths: dict[tuple[int, int], PathSpec] = {}
        for key, path in room.paths.items():
            output, _mic = key
            entry = by_output.get(output)
            taps = np.asarray(path.impulse(samplerate), dtype=float)
            if entry is not None:
                if output not in fir_cache:
                    fir_cache[output] = _peq_fir(entry.filters, samplerate=samplerate)
                fir = fir_cache[output]
                if fir is not None:
                    taps = np.convolve(taps, fir)
                if entry.gain_db is not None:
                    taps = taps * 10.0 ** (float(entry.gain_db) / 20.0)
                if entry.delay_samples is not None:
                    extra = int(entry.delay_samples) - int(reference)
                    if extra > 0:
                        taps = np.concatenate([np.zeros(extra), taps])
            new_paths[key] = PathSpec(
                delay_samples=float(path.delay_samples), gain_db=0.0, taps=taps
            )
        result[name] = SimulatedRoom(
            new_paths,
            samplerate=room.samplerate,
            noise_floor_dbfs=room.noise_floor_dbfs,
            capture_latency_samples=room.capture_latency_samples,
            full_scale_pa_rms=room.full_scale_pa_rms,
            seed=room.seed,
            name=room.name,
            output_bands=room.output_bands,
        )
    return result


def _complex_sum(entries: Sequence[TransferFunction]) -> TransferFunction:
    """Acoustic *mean* of legs (magnitude+phase transfer functions).

    The multi-sub consolidation treats the pair as one virtual sub at the mean of
    its legs' responses (the halving is a constant level offset the trim absorbs),
    so the world re-measurement compares against the same convention.
    """
    if len(entries) == 1:
        return entries[0]
    grid = entries[0].freqs
    total = np.zeros(grid.size, dtype=complex)
    for tf in entries:
        mag = 10.0 ** (np.asarray(tf.magnitude_db) / 20.0)
        phase = np.radians(
            np.asarray(tf.phase_deg if tf.phase_deg is not None else np.zeros_like(mag))
        )
        total += mag * np.exp(1j * phase)
    total /= float(len(entries))
    return TransferFunction(
        freqs=grid,
        magnitude_db=20.0 * np.log10(np.maximum(np.abs(total), 1e-12)),
        phase_deg=np.degrees(np.angle(total)),
        samplerate=entries[0].samplerate,
    )


def actual_post_eq_error_db(
    store: Any,
    *,
    entry: PlanChannel,
    legs: Sequence[str],
    config: AppConfig,
    rig: Rig,
    smoothing: str = "1/6",
    published_gain_db: float | None = None,
    shape_only: bool = False,
) -> float:
    """Measured post-EQ 1/6-oct RMS error for one plan channel, dB.

    ``legs`` names the channels whose responses sum into what this entry's
    filters shape: itself for a normal channel, both sub outputs for a leg of a
    consolidated pair (the joint PEQ shapes the *sum*).  The store must be the
    one written by re-measuring the world *with the plan applied*
    (:func:`apply_plan_to_rooms`).  The aim is the same curve the fitter aimed
    at - the assignment target shifted by its own trim hint - shifted by the
    plan's published gain, because the re-measured world already has that gain
    in its path: predicted and actual then score the same quantity, and any
    leftover difference is exactly the optimism this test hunts.
    """
    from minirew.bassmgmt import CrossoverPolicy  # local: keeps import order honest
    from minirew.merge import merge_measurements

    policy = CrossoverPolicy.from_config(config)
    target_set = config.target.target_set(crossover_hz=policy.satellite_hz)
    specs = {channel.name: channel for channel in rig.channels}
    assignment = target_set.assignment(specs[legs[0]], kind=specs[legs[0]].kind)

    states = store.load_state()
    positions = sorted({state.position for state in states.values() if state.status == "done"})
    merged_legs: list[TransferFunction] = []
    for leg in legs:
        items = [
            store.load_measurement(Job(leg, position))
            for position in positions
            if any(
                state.channel == leg and state.position == position and state.status == "done"
                for state in states.values()
            )
        ]
        # the same spatial merge the plan was fitted on: arrival-aligned complex mean
        merged_legs.append(merge_measurements(items, smoothing=None).transfer)
    merged = _complex_sum(merged_legs)
    smoothed = merged.smoothed(smoothing)

    band = (entry.metrics or {}).get("band_hz") or assignment.band_hz
    low, high = float(band[0]), float(band[1])
    trim_hint = float((entry.metrics or {}).get("trim_hint_db", 0.0))
    if published_gain_db is not None:
        published_gain = float(published_gain_db)
    else:
        published_gain = float(entry.gain_db) if entry.gain_db is not None else 0.0
    grid = smoothed.freqs
    aim = np.asarray(assignment.curve.on_grid(grid).magnitude_db) + trim_hint + published_gain
    sel = (grid >= low) & (grid <= high)
    curve = np.asarray(smoothed.magnitude_db)[sel]
    aim = aim[sel]
    if shape_only:
        # the multi-sub score is shape-only (absolute level is the trim's business:
        # docs/optimizer-multisub.md Sec 2), so the honest re-measurement removes
        # each curve's own band mean instead of trusting the level bookkeeping.
        curve = curve - float(np.mean(curve))
        aim = aim - float(np.mean(aim))
    residual = curve - aim
    return float(np.sqrt(np.mean(np.square(residual))))


def honesty_report(
    plan: OptimizerPlan,
    *,
    after_store: Any,
    config: AppConfig,
    rig: Rig,
) -> list[dict[str, Any]]:
    """Per plan channel: predicted (fit) vs actual (re-measured) post-EQ RMS."""
    sub_pairs = _sub_pair(plan)
    gain_by_channel = {entry.channel: entry.gain_db for entry in plan.channels}
    rows: list[dict[str, Any]] = []
    for entry in plan.channels:
        legs = sub_pairs.get(entry.channel, (entry.channel,))
        leg_gains = [float(g) for g in (gain_by_channel.get(leg) for leg in legs) if g is not None]
        mean_gain = sum(leg_gains) / len(leg_gains) if leg_gains else None
        actual = actual_post_eq_error_db(
            after_store,
            entry=entry,
            legs=list(legs),
            config=config,
            rig=rig,
            published_gain_db=mean_gain,
            shape_only=len(legs) > 1,
        )
        predicted = float((entry.metrics or {}).get("rms_after_db", float("nan")))
        rows.append(
            {
                "channel": entry.channel,
                "class": entry.channel_class,
                "predicted_db": predicted,
                "actual_db": actual,
                "delta_db": actual - predicted,
            }
        )
    return rows


def _sub_pair(plan: OptimizerPlan) -> dict[str, tuple[str, ...]]:
    """Map every sub leg to the pair of channels whose acoustic sum it shares."""
    subs = tuple(entry.channel for entry in plan.channels if entry.channel_class == "subwoofer")
    if len(subs) < 2 or plan.multisub is None:
        return {}
    return dict.fromkeys(subs, subs)


# =====================================================================================
# 4: runtime budget
# =====================================================================================


def runtime_findings(plan: OptimizerPlan, limits: AppConfig | None = None) -> list[str]:
    """Every way the plan busted its time budget (empty = inside budget)."""
    opt = (limits or reference_config()).optimizer
    budget_ms = (float(opt.time_budget_s) + TIME_MARGIN_S) * 1e3
    problems: list[str] = []
    for entry in plan.channels:
        time_ms = float((entry.metrics or {}).get("time_ms", 0.0))
        if time_ms > budget_ms:
            problems.append(
                f"{entry.channel}: fit took {time_ms:.0f} ms, budget {budget_ms:.0f} ms"
            )
    wall_ms = float((plan.fit_wall_clock or {}).get("time_ms", 0.0))
    room_budget_ms = room_plan_budget_s(len(plan.channels)) * 1e3
    if wall_ms > room_budget_ms:
        problems.append(
            f"plan wall clock {wall_ms:.0f} ms over the room budget {room_budget_ms:.0f} ms"
        )
    return problems


# =====================================================================================
# benchmark feed
# =====================================================================================


def benchmark_work(
    rooms: Sequence[RoomSpec] = ROOMS,
    *,
    config: AppConfig | None = None,
    rig: Rig | None = None,
) -> list[dict[str, Any]]:
    """The corpus as pure curves: what a *benchmark* of the optimiser needs.

    For each room: one satellite curve and one sub curve (the room model itself,
    no microphone required) plus the target assignment each is fitted against -
    i.e. exactly the inputs one :func:`~minirew.optimizer.peq.fit_peq` call
    consumes.  The benchmark fits these directly; the acceptance tests measure a
    microphone signal instead (the difference is the measurement chain, not the
    optimiser).
    """
    from minirew.bassmgmt import CrossoverPolicy

    cfg = config or reference_config()
    the_rig = rig or corpus_rig(cfg)
    policy = CrossoverPolicy.from_config(cfg)
    target_set = cfg.target.target_set(crossover_hz=policy.satellite_hz)
    satellite_spec = next(c for c in the_rig.channels if c.kind != "sub")
    sub_spec = next(c for c in the_rig.channels if c.kind == "sub")

    work: list[dict[str, Any]] = []
    for spec in rooms:
        for label, character, channel_spec in (
            ("sat", spec.satellite, satellite_spec),
            ("sub", spec.sub, sub_spec),
        ):
            room = build_channel_room(
                np.random.default_rng(channel_seed(spec, channel_spec.output_index)), character
            )
            measured = room_transfer_function(room)
            work.append(
                {
                    "room": spec.name,
                    "label": f"{spec.name}/{label}",
                    "measured": measured,
                    "target": target_set.assignment(channel_spec, kind=channel_spec.kind),
                }
            )
    return work


__all__ = [
    "CORPUS_STAMP",
    "HONESTY_TOLERANCE_DB",
    "IMPROVEMENT_FLOOR_DB",
    "REFERENCE_CONFIG",
    "REFERENCE_PRESET",
    "ROOMS",
    "ROOM_NAMES",
    "RoomSpec",
    "actual_post_eq_error_db",
    "apply_plan_to_rooms",
    "benchmark_work",
    "channel_seed",
    "constraint_violations",
    "corpus_rig",
    "honesty_report",
    "improvement",
    "measure_room",
    "plan_room",
    "reference_config",
    "room_by_name",
    "room_plan_budget_s",
    "runtime_findings",
    "synthetic_rooms_for",
]
