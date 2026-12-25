#!/usr/bin/env python3
"""minirew benchmark harness (mini-me4.3).

Measures the DSP hot paths - log-sweep rendering, FFT deconvolution/IR at 48 kHz over
256k samples, fractional-octave smoothing, the SPL weighting/meter, a multi-position
merge and one end-to-end channel measurement - and writes a JSON report with **ns/op**
and **MB/s** per case.  Every case has a stable id, so a baseline recorded today is
comparable next month and on a different machine.

    .venv/bin/python scripts/benchmark/run_benchmarks.py --out benchmarks/last.json
    .venv/bin/python scripts/benchmark/run_benchmarks.py --list
    .venv/bin/python scripts/benchmark/run_benchmarks.py --case smoothing --reps 9

Comparison is *not* this script's job: ``scripts/benchmark/compare.py`` owns the
baseline, the diff table and the regression gate (``make bench`` runs both).  Nothing
here ever rewrites a baseline - re-baselining is an explicit, committed act.

Determinism
-----------
Every input is synthesised from ``SEED`` (see :class:`Work`): a log sweep plus a
handful of fixed reflections plus a fixed noise floor.  No case touches the wall clock,
so two runs on one machine differ by timing noise only - which is what the median of
``--reps`` is for.

The XML cases are the one input that is not synthesised: a Flex HT settings file is 690
elements of vendor-specific structure that no synthetic stand-in would reproduce, so they
read ``tests/fixtures/minidsp/Flex HTx-settings-2.xml`` - a real save, hash-pinned by
``tests/fixtures/expected.json`` and therefore a constant, not an input.  It is read once,
outside the timed section, and the plan those cases apply carries an explicit ``--stamp``
so nothing in them depends on the clock.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import numpy as np  # noqa: E402

from minirew.calibration import SPLCalibration, apply_weighting  # noqa: E402
from minirew.config import AppConfig  # noqa: E402
from minirew.delay import MeasuredIR, SubMerge, extract_delays  # noqa: E402
from minirew.fake import fake_backend_for  # noqa: E402
from minirew.impulse import (  # noqa: E402
    ImpulseOptions,
    deconvolve_full,
    measure_impulse_response,
)
from minirew.merge import align_for_merge, average_responses  # noqa: E402
from minirew.rig import reference_rig  # noqa: E402
from minirew.session import MeasurementSession  # noqa: E402
from minirew.signals import (  # noqa: E402
    SweepSpec,
    make_log_sweep,
    sweep_start_index,
)
from minirew.spl import measure_spl  # noqa: E402
from minirew.transfer import ir_to_transfer  # noqa: E402

SCHEMA = "minirew-bench/1"

#: Single source of randomness for every workload in this file.
SEED = 0x4D_49_4E_52  # "MINR"
SR = 48_000
#: The size of the FFT/IR workloads: 48 kHz, 256k samples (~5.46 s) per capture.
N_SAMPLES = 262_144
#: The sweep the workloads are built from: 5 s of 20 Hz-20 kHz plus its lead-in/tail.
SWEEP_SPEC = SweepSpec(fstart=20.0, fend=20_000.0, duration_s=5.0)
DEFAULT_REPS = 5

_REPO = _ROOT

#: The Flex HT preset the XML cases parse: a real desktop-app save, byte-pinned by
#: ``tests/fixtures/expected.json``, so it is a constant of the repo rather than input.
FLEX_PRESET = _REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
#: The write plan applied by the XML writer case, and the stamp that keeps it clock-free.
FLEX_PLAN = _REPO / "tests" / "golden" / "minidsp" / "plan.toml"
FLEX_PLAN_STAMP = datetime(2024, 6, 15, 9, 0, tzinfo=UTC)


class CaseUnavailable(RuntimeError):
    """Raised by a case whose subject is not in the tree (yet).

    The runner records such a case as ``skipped`` with the reason, so the case id is
    reserved in the report and the baseline long before the code it measures lands.
    """


# ---------------------------------------------------------------------------------
# Workloads: built once, reused by every case that needs them.
# ---------------------------------------------------------------------------------


def synthetic_room(
    spec: SweepSpec = SWEEP_SPEC,
    samplerate: int = SR,
    n_samples: int = N_SAMPLES,
    seed: int = SEED,
) -> tuple[np.ndarray, np.ndarray, int]:
    """A deterministic capture: ``spec`` played into a fixed 5-tap room plus noise.

    Returns ``(capture, sweep, lead)`` with the capture exactly ``n_samples`` long.
    The taps (ms, dB) are the room, the seeded white noise sits 72 dB below full scale,
    and the sweep starts at ``lead`` - the same convention the fake backend uses, so
    ``measure_impulse_response`` is fed what the CLI would feed it.
    """
    sweep = make_log_sweep(spec, samplerate)
    lead = sweep_start_index(spec, samplerate)
    rng = np.random.default_rng(seed)
    capture = rng.standard_normal(n_samples) * 10.0 ** (-72.0 / 20.0)
    for delay_ms, gain_db in ((0.0, 0.0), (3.1, -8.0), (9.4, -13.0), (21.8, -19.0), (47.5, -26.0)):
        start = lead + int(round(delay_ms * 1e-3 * samplerate))
        stop = min(start + sweep.size, n_samples)
        if start < n_samples:
            capture[start:stop] += sweep[: stop - start] * 10.0 ** (gain_db / 20.0)
    return capture, sweep, lead


class Work:
    """Shared inputs, built on demand so a filtered run only pays for what it runs."""

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    def _once(self, key: str, build: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = build()
        return self._cache[key]

    @property
    def capture(self) -> np.ndarray:
        return self._once("capture", lambda: synthetic_room()[0])

    @property
    def flex_preset(self) -> bytes:
        """The reference Flex HT preset, read once and reused (see the module docstring)."""

        def build() -> bytes:
            if not FLEX_PRESET.exists():
                raise CaseUnavailable(f"no Flex HT preset at {FLEX_PRESET.relative_to(_REPO)}")
            return FLEX_PRESET.read_bytes()

        return self._once("flex_preset", build)

    @property
    def sweep_pair(self) -> tuple[np.ndarray, np.ndarray, int]:
        return self._once("room", synthetic_room)

    @property
    def ir_options(self) -> ImpulseOptions:
        band = (SWEEP_SPEC.low_hz, min(SWEEP_SPEC.high_hz, SR / 2.0 * 0.98))
        return self._once("iropts", lambda: ImpulseOptions(band_hz=band))

    @property
    def ir(self) -> Any:
        capture, sweep, lead = self.sweep_pair

        def build() -> Any:
            return measure_impulse_response(
                capture,
                sweep,
                SR,
                options=self.ir_options,
                sweep_start=lead,
                noise_floor_samples=lead,
            )

        return self._once("ir", build)

    @property
    def transfer(self) -> Any:
        return self._once("tf", lambda: ir_to_transfer(self.ir.h, SR))

    @property
    def rig(self) -> Any:
        return self._once("rig", reference_rig)

    @property
    def session(self) -> Any:
        rig = self.rig
        backend = fake_backend_for(rig)

        def build() -> Any:
            return MeasurementSession(
                rig,
                backend,
                root=tempfile.mkdtemp(prefix="minirew-bench-"),
                run_id="bench",
            )

        return self._once("session", build)

    @property
    def spl_calibration(self) -> SPLCalibration:
        return self._once("cal", lambda: SPLCalibration.for_backend("fake"))

    @property
    def target_curve(self) -> Any:
        """The shipped house target curve, i.e. what ``minirew eq fit`` aims at by default."""
        return self._once("target", lambda: AppConfig().target.resolve())

    @property
    def validation_corpus(self) -> list[dict[str, Any]]:
        """The mini-lu3.7 validation corpus: every room's fit-ready curves, built once."""
        return self._once("validation_corpus", lambda: _validation_corpus().benchmark_work())


# ---------------------------------------------------------------------------------
# Cases.  A case returns ``(detail, bytes_touched)``: the detail string goes in the
# report so a table reader can see *what* was measured, the byte count feeds MB/s.
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One measured operation.

    ``id`` is the stable key of the report and of the baseline: renaming it is a
    re-baselining event, adding one is fine (compare.py reports it as new).
    """

    id: str
    label: str
    op: str
    run: Callable[[Work], tuple[str, int]]
    #: Filled in by the ticket that lands the code this case measures.
    lands_with: str = ""


def _c_sweep(work: Work) -> tuple[str, int]:
    sweep = make_log_sweep(SWEEP_SPEC, SR)
    return f"{sweep.size} samples", sweep.nbytes


def _c_deconvolve_fft(work: Work) -> tuple[str, int]:
    capture, sweep, lead = work.sweep_pair
    h = deconvolve_full(capture, sweep[lead:], SR, start=0.0, band_hz=work.ir_options.band_hz)
    return f"{capture.size} in -> {h.size} out", capture.nbytes + h.nbytes


def _c_ir(work: Work) -> tuple[str, int]:
    capture, sweep, lead = work.sweep_pair
    ir = measure_impulse_response(
        capture,
        sweep,
        SR,
        options=work.ir_options,
        sweep_start=lead,
        noise_floor_samples=lead,
    )
    return f"{capture.size} in -> {ir.h.size} out", capture.nbytes + ir.h.nbytes


def _c_delays(work: Work) -> tuple[str, int]:
    """One REW time-alignment pass over a whole 7-channel run."""
    ir = work.ir
    band = work.ir_options.band_hz
    channels = {
        name: MeasuredIR.from_impulse(name, ir, band_hz=band)
        for name in ("L", "R", "C", "SL", "SR", "SubFront", "SubBack")
    }
    plan = extract_delays(
        channels,
        reference="L",
        mode="threshold",  # force the envelope pickers; auto would trust the anchor
        sub_merge=SubMerge(merged_offset_ms=-10.6613, relative_delay_ms=11.78),
    )
    touched = sum(len(channels) * ir.h.nbytes for _ in (0, 1))
    return f"{len(plan.channels)} channels, spread {plan.spread_ms:.3f} ms", touched


def _c_transfer(work: Work) -> tuple[str, int]:
    tf = ir_to_transfer(work.ir.h, SR)
    return f"{len(tf)} bins", work.ir.h.nbytes + tf.magnitude_db.nbytes


def _smoother(work: Work, fraction: str) -> tuple[str, int]:
    tf = work.transfer
    out = tf.smoothed(fraction)
    return f"{len(out)} bins at 1/{fraction.split('/')[-1]} octave", tf.magnitude_db.nbytes * 2


def _c_smooth_sixth(work: Work) -> tuple[str, int]:
    return _smoother(work, "1/6")


def _c_smooth_third(work: Work) -> tuple[str, int]:
    return _smoother(work, "1/3")


def _c_weighting(work: Work) -> tuple[str, int]:
    x = work.capture
    weighted = apply_weighting(x, SR, "c")
    return f"C-weighted {x.size} samples", x.nbytes + weighted.nbytes


def _c_spl(work: Work) -> tuple[str, int]:
    x = work.capture
    reading = measure_spl(x, SR, work.spl_calibration, weighting="c")
    return f"{reading.spl_db:.1f} dB(C)", x.nbytes


def _c_merge(work: Work) -> tuple[str, int]:
    tf = work.transfer
    responses = [tf, tf.smoothed("1/6"), tf, tf]
    merged = average_responses(
        align_for_merge(responses, mode="arrival", delays_s=[0.0] * len(responses)),
        method="complex",
    )
    return f"{len(responses)} responses -> {len(merged)} bins", tf.magnitude_db.nbytes * len(
        responses
    )


def _c_measure_channel(work: Work) -> tuple[str, int]:
    rig = work.rig
    channel = rig.channel("L")
    position = rig.position("mlp")
    m = work.session.measure_channel(channel, position)
    return f"{channel.name}/{position.name}, spl {m.spl.spl_db:.1f} dB", 0


def _require(module_names: Sequence[str], *, what: str, ticket: str) -> Any:
    """Import the first module that exists, or explain which one has to land."""
    for name in module_names:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    raise CaseUnavailable(
        f"{what} is not in the tree yet (candidates: {', '.join(module_names)}); "
        f"this case fills in with {ticket}"
    )


def _c_peq(work: Work) -> tuple[str, int]:
    """One constrained PEQ fit of the synthetic room against the house target curve.

    The whole mini-lu3.3 hot path: 1/6-octave smoothing, candidate detection, the greedy
    selection loop and the joint refinement, timed as one fit of one channel. The detail
    carries what the fit *spent* - filters, refinement iterations, cost evaluations and the
    RMS it bought - so a change that gets faster by fitting less is visible as what it is
    instead of hiding inside a smaller ns/op.
    """
    optimizer = _require(
        ("minirew.optimizer", "minirew.peq"), what="the PEQ optimiser", ticket="mini-lu3.3"
    )
    tf = work.transfer
    plan = optimizer.fit_peq("L", tf, work.target_curve)
    metrics = plan.metrics
    return (
        f"{metrics.n_filters} filters, {metrics.iterations} iterations, "
        f"{metrics.evaluations} cost evals, "
        f"{metrics.rms_before_db:.2f}->{metrics.rms_after_db:.2f} dB RMS",
        tf.magnitude_db.nbytes + tf.freqs.nbytes,
    )


VALIDATION_CORPUS = _REPO / "tests" / "validation"


def _validation_corpus() -> Any:
    """Import ``tests/validation/corpus.py`` (scripts/ and tests/ are not packages).

    Same file the acceptance suite runs on, so the benchmark and the quality floors
    (``mini-lu3.7``) measure the identical corpus - one room list, one seed set.
    """
    path = VALIDATION_CORPUS / "corpus.py"
    if not path.is_file():
        raise CaseUnavailable(f"no validation corpus at {path.relative_to(_REPO)}")
    spec = importlib.util.spec_from_file_location("minirew_validation_corpus", path)
    if spec is None or spec.loader is None:
        raise CaseUnavailable(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _c_corpus(work: Work) -> tuple[str, int]:
    """One pass of the PEQ optimiser over the validation corpus (``mini-lu3.7``).

    Five synthetic rooms x two channel classes: each curve is the room model itself (no
    microphone), fitted against the reference config's own target assignment. The case
    is the optimiser's quality workload, not just one curve; the detail prints the
    filter count and the aggregate RMS before/after so a change that buys speed by
    fitting less shows up as what it is.
    """
    optimizer = _require(
        ("minirew.optimizer", "minirew.peq"), what="the PEQ optimiser", ticket="mini-lu3.3"
    )
    items = work.validation_corpus
    plans = [optimizer.fit_peq(item["label"], item["measured"], item["target"]) for item in items]
    n = max(1, len(plans))
    before = math.sqrt(sum(p.metrics.rms_before_db**2 for p in plans) / n)
    after = math.sqrt(sum(p.metrics.rms_after_db**2 for p in plans) / n)
    rooms = len({item["room"] for item in items})
    nbytes = sum(
        item["measured"].magnitude_db.nbytes + item["measured"].freqs.nbytes for item in items
    )
    return (
        f"{len(items)} curves from {rooms} rooms -> {sum(p.metrics.n_filters for p in plans)} "
        f"filters, aggregate rms {before:.2f}->{after:.2f} dB",
        nbytes,
    )


def _c_flex_xml(work: Work) -> tuple[str, int]:
    """Flex HT settings XML: read a real 690-element preset, then write it back.

    The whole read/write contract of ``config_io`` in one operation - every element kept
    verbatim, ``serialize`` expected to reproduce the file byte for byte, which is what
    the check below asserts rather than hopes.
    """
    config_io = _require(
        ("minirew.minidsp.config_io",), what="the Flex HT XML reader", ticket="mini-yyl.2"
    )
    data = work.flex_preset
    config = config_io.loads(data, source="benchmark")
    rendered = config.serialize()
    if rendered != data:
        raise AssertionError("Flex HT preset round-trip is not byte-exact")
    return f"{config.element_count} elements, {len(data)} bytes read and written", 2 * len(data)


def _c_flex_plan(work: Work) -> tuple[str, int]:
    """Apply the golden write plan to a fresh parse of the template (the ``xml write`` path).

    Parse, plan, design every filter it asks for, write the elements, re-serialise - the
    subject of ``mini-yyl.4``, with the plan's stamp pinned so no run sees a different
    ``<lastsaved>``.
    """
    config_io = _require(
        ("minirew.minidsp.config_io",), what="the Flex HT XML reader", ticket="mini-yyl.2"
    )
    config_write = _require(
        ("minirew.minidsp.config_write",), what="the Flex HT XML writer", ticket="mini-yyl.4"
    )
    if not FLEX_PLAN.exists():
        raise CaseUnavailable(f"no write plan at {FLEX_PLAN.relative_to(_REPO)}")
    plan = config_write.load_plan(FLEX_PLAN)
    config = config_io.loads(work.flex_preset, source="benchmark")
    report = config_write.apply_plan(config, plan, when=FLEX_PLAN_STAMP)
    return (
        f"{len(report.changes)} elements written, {report.bytes_written} bytes rendered",
        report.bytes_written,
    )


CASES: tuple[Case, ...] = (
    Case(
        id="sweep_generate_48k_256k",
        label="log-sweep generation (48k, 256k)",
        op="one 5 s log sweep rendered at 48 kHz",
        run=_c_sweep,
    ),
    Case(
        id="fft_deconvolve_48k_256k",
        label="FFT deconvolution (48k, 256k)",
        op="one rfft-domain deconvolution of a 256k capture",
        run=_c_deconvolve_fft,
    ),
    Case(
        id="ir_measure_48k_256k",
        label="impulse response (48k, 256k)",
        op="clip check + alignment + deconvolution + window",
        run=_c_ir,
    ),
    Case(
        id="delay_align_7_channels",
        label="time alignment, 7 channels",
        op="IR starts + distances + levels + merged-sub rule for one run",
        run=_c_delays,
    ),
    Case(
        id="transfer_function_48k_256k",
        label="impulse -> transfer function",
        op="one IR to magnitude/phase grid",
        run=_c_transfer,
    ),
    Case(
        id="smooth_sixth_octave",
        label="1/6-octave smoothing",
        op="one fractional-octave smoothing pass over the band",
        run=_c_smooth_sixth,
    ),
    Case(
        id="smooth_third_octave",
        label="1/3-octave smoothing",
        op="one fractional-octave smoothing pass over the band",
        run=_c_smooth_third,
    ),
    Case(
        id="spl_c_weighting_48k_256k",
        label="C-weighting filter (48k, 256k)",
        op="one weighting FIR over a 256k capture",
        run=_c_weighting,
    ),
    Case(
        id="spl_reading_48k_256k",
        label="SPL reading (slow, C)",
        op="one full SPL reading of a 256k capture",
        run=_c_spl,
    ),
    Case(
        id="merge_4_positions",
        label="4-position merge",
        op="align + complex-average four responses",
        run=_c_merge,
    ),
    Case(
        id="measure_channel_end_to_end",
        label="end-to-end channel measurement",
        op="play, capture, IR, transfer, SPL for one channel (fake backend)",
        run=_c_measure_channel,
    ),
    Case(
        id="peq_optimiser_iteration",
        label="PEQ optimiser iteration",
        op="one constrained PEQ fit of one measured channel (greedy selection + refinement)",
        run=_c_peq,
    ),
    Case(
        id="optimiser_validation_corpus",
        label="PEQ optimiser: validation corpus",
        op="one fit per curve of the mini-lu3.7 synthetic-room corpus (5 rooms, 10 curves)",
        run=_c_corpus,
    ),
    Case(
        id="flex_xml_parse_write_per_config",
        label="Flex HT XML parse + write per config",
        op="read a real 690-element preset and write it back byte for byte",
        run=_c_flex_xml,
    ),
    Case(
        id="flex_xml_plan_write",
        label="Flex HT XML plan write",
        op="parse a preset, apply the golden write plan (10 filters designed), re-serialise",
        run=_c_flex_plan,
    ),
)


def case_by_id(case_id: str) -> Case:
    for case in CASES:
        if case.id == case_id:
            return case
    raise KeyError(f"no benchmark case {case_id!r}; try --list")


def select_cases(only: Sequence[str] = ()) -> list[Case]:
    """Cases to run: all of them, or the ones whose id/label matches a filter term."""
    if not only:
        return list(CASES)
    terms = [t.lower() for t in only]
    picked = [c for c in CASES if any(t in c.id.lower() or t in c.label.lower() for t in terms)]
    if not picked:
        raise KeyError(f"no case matches {', '.join(only)}; try --list")
    return picked


# ---------------------------------------------------------------------------------
# Running and reporting
# ---------------------------------------------------------------------------------


def run_case(case: Case, work: Work, reps: int) -> dict[str, Any]:
    """Time one case; warm it up first so FFT plans and import costs are not timed."""
    base: dict[str, Any] = {
        "id": case.id,
        "label": case.label,
        "op": case.op,
        "reps": reps,
        "status": "ok",
    }
    if case.lands_with:
        base["lands_with"] = case.lands_with
    try:
        detail, nbytes = case.run(work)
    except CaseUnavailable as exc:
        return {**base, "status": "skipped", "reason": str(exc), "ns_per_op": None}

    timings: list[int] = []
    for _ in range(max(1, reps)):
        start = time.perf_counter_ns()
        detail, nbytes = case.run(work)
        timings.append(time.perf_counter_ns() - start)
    median = float(statistics.median(timings))
    ns = int(round(median))
    row: dict[str, Any] = {
        **base,
        "detail": detail,
        "ns_per_op": ns,
        "ns_min": int(min(timings)),
        "ns_max": int(max(timings)),
        "ns_stdev": int(round(statistics.pstdev(timings))) if len(timings) > 1 else 0,
        "bytes_per_op": int(nbytes),
        "mb_per_s": round(nbytes / (ns * 1e-9) / 1e6, 1) if ns > 0 and nbytes else None,
    }
    return row


def build_report(reps: int = DEFAULT_REPS, only: Sequence[str] = ()) -> dict[str, Any]:
    work = Work()
    cases = select_cases(only)
    return {
        "schema": SCHEMA,
        "meta": {
            "seed": SEED,
            "samplerate": SR,
            "n_samples": N_SAMPLES,
            "reps": max(1, reps),
            "python": sys.version.split()[0],
            "numpy": np.__version__,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor() or platform.machine(),
        },
        "cases": {c.id: run_case(c, work, reps) for c in cases},
    }


def humanize_ns(ns: float) -> str:
    """`1234` -> `1.234 us`; big enough for ms, small enough to read at a glance."""
    for unit, scale in (("ns", 1), ("us", 1e3), ("ms", 1e6), ("s", 1e9)):
        if ns < scale * 1e3 or unit == "s":
            return f"{ns / scale:.3f} {unit}" if scale > 1 else f"{ns:.0f} ns"
    return f"{ns:.0f} ns"  # pragma: no cover


def format_table(report: dict[str, Any]) -> list[str]:
    """A fixed-width table: one row per case, ns/op and MB/s."""
    header = ("case", "ns/op", "ns/op (human)", "MB/s", "detail")
    rows: list[list[str]] = [list(header)]
    for case in report["cases"].values():
        if case.get("status") != "ok":
            rows.append([case["id"], "-", "-", "-", f"SKIPPED: {case.get('reason', '')}"])
            continue
        mb = case.get("mb_per_s")
        rows.append(
            [
                case["id"],
                f"{case['ns_per_op']:,}",
                humanize_ns(case["ns_per_op"]),
                "-" if mb is None else f"{mb:,.1f}",
                case.get("detail", ""),
            ]
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    return ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="minirew benchmark harness")
    parser.add_argument("--reps", type=int, default=DEFAULT_REPS, help="timed repetitions per case")
    parser.add_argument("--out", default="", help="write the JSON report here")
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        metavar="TERM",
        help="only run cases whose id/label contains TERM (repeatable)",
    )
    parser.add_argument("--list", action="store_true", help="list the case ids and exit")
    parser.add_argument("--json", action="store_true", help="print the JSON report on stdout")
    # Accepted so an old muscle memory gets a pointer instead of a bare argparse error.
    parser.add_argument("--compare", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--update-baseline", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.compare or args.update_baseline:
        print(
            "run_benchmarks.py no longer compares: use scripts/benchmark/compare.py\n"
            "  make bench          -> run_benchmarks.py + compare.py --compare\n"
            "  make bench-update   -> run_benchmarks.py + compare.py --update",
            file=sys.stderr,
        )
        return 2

    if args.list:
        for case in CASES:
            note = f"  [reserved: {case.lands_with}]" if case.lands_with else ""
            print(f"{case.id:34s} {case.label}{note}")
        return 0

    report = build_report(reps=max(1, args.reps), only=args.cases or ())
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", "utf-8")
        print(f"wrote {args.out}")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("\n".join(format_table(report)))
    skipped = [c for c in report["cases"].values() if c.get("status") != "ok"]
    if skipped:
        print(f"\n{len(skipped)} case(s) skipped (subject not in the tree yet); see compare.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
