#!/usr/bin/env python3
"""minirew benchmark harness (ticket mini-7ys.7).

Measures the parts of the pipeline that actually cost time - sweep rendering,
deconvolution, transfer function + smoothing, the SPL weighting filters, the merge,
and one full end-to-end channel measurement against the simulated rig - and writes a
JSON report.  ``--compare`` checks the run against the stored baseline and fails on a
big regression, so "faster iteration" stays true instead of becoming a wish.

Run it with the project interpreter:

    .venv/bin/python scripts/benchmark/run_benchmarks.py --out bench.json
    .venv/bin/python scripts/benchmark/run_benchmarks.py --compare
    .venv/bin/python scripts/benchmark/run_benchmarks.py --update-baseline

Timings are the median of ``--reps`` repetitions on one machine; a CI box is noisier
than a laptop, hence the deliberately generous default tolerance (see ``bench.sh``).
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import numpy as np  # noqa: E402

from minirew.calibration import SPLCalibration, apply_weighting  # noqa: E402
from minirew.fake import fake_backend_for  # noqa: E402
from minirew.impulse import ImpulseOptions, measure_impulse_response  # noqa: E402
from minirew.merge import align_for_merge, average_responses  # noqa: E402
from minirew.rig import reference_rig  # noqa: E402
from minirew.session import MeasurementSession  # noqa: E402
from minirew.signals import SweepSpec, make_log_sweep, place_in_channels, sweep_start_index  # noqa: E402
from minirew.spl import measure_spl  # noqa: E402
from minirew.transfer import ir_to_transfer  # noqa: E402

SR = 48_000
BASELINE = Path(__file__).resolve().parent / "baselines.json"


# ---------------------------------------------------------------------------------
# Cases.  Each returns a short "what it did" string so the report is readable.
# ---------------------------------------------------------------------------------


class Cases:
    """Holds the shared inputs so cases measure work, not setup."""

    def __init__(self) -> None:
        self.rig = reference_rig()
        self.backend = fake_backend_for(self.rig)
        self.channel = self.rig.channel("L")
        self.position = self.rig.position("mlp")
        self.spec = self.rig.sweep_for(self.channel)
        self.sweep = make_log_sweep(self.spec, SR)
        self.lead = sweep_start_index(self.spec, SR)
        self.capture = self.backend.play_capture(
            place_in_channels(
                self.sweep, self.rig.output_channel_count(), self.channel.output_index
            ),
            samplerate=SR,
            input_channels=1,
            tail_s=self.spec.trailing_silence_s,
            context={"position": self.position.name, "channel": self.channel.name},
        )
        self.mic = self.capture.capsule("left")
        self.ir = measure_impulse_response(
            self.mic,
            self.sweep,
            SR,
            options=ImpulseOptions(band_hz=(self.spec.low_hz, self.spec.high_hz)),
            sweep_start=self.lead,
            noise_floor_samples=self.lead,
        )
        self.transfer = ir_to_transfer(self.ir.h, SR)
        self.session = MeasurementSession(
            self.rig, self.backend, root=tempfile.mkdtemp(prefix="minirew-bench-"), run_id="bench"
        )

    def sweep_generate(self) -> str:
        spec = SweepSpec(fstart=20.0, fend=20_000.0, duration_s=6.0)
        return f"{make_log_sweep(spec, SR).size} samples"

    def deconvolve(self) -> str:
        ir = measure_impulse_response(
            self.mic,
            self.sweep,
            SR,
            options=ImpulseOptions(band_hz=(self.spec.low_hz, self.spec.high_hz)),
            sweep_start=self.lead,
            noise_floor_samples=self.lead,
        )
        return f"{self.mic.size} samples -> {ir.h.size}"

    def transfer_function(self) -> str:
        tf = ir_to_transfer(self.ir.h, SR)
        return f"{len(tf)} bins"

    def smoothing(self) -> str:
        smoothed = self.transfer.smoothed(3)
        return f"{len(smoothed)} bins at 1/3 octave"

    def spl_weighting(self) -> str:
        apply_weighting(self.mic, SR, "c")
        return f"C-weighted {self.mic.size} samples"

    def spl_meter(self) -> str:
        reading = measure_spl(self.mic, SR, SPLCalibration.for_backend("fake"), weighting="c")
        return f"{reading.spl_db:.1f} dB"

    def merge(self) -> str:
        responses = [self.transfer, self.transfer.smoothed(3), self.transfer, self.transfer]
        merged = average_responses(
            align_for_merge(responses, mode="arrival", delays_s=[0.0] * len(responses)),
            method="complex",
        )
        return f"{len(responses)} responses -> {len(merged)} bins"

    def measure_channel(self) -> str:
        measurement = self.session.measure_channel(self.channel, self.position)
        return f"spl {measurement.spl.spl_db:.1f} dB"


CASES: dict[str, tuple[str, str]] = {
    "sweep_generate": ("sweep generation", "samples/s"),
    "deconvolve": ("deconvolution", "capture samples/s"),
    "transfer_function": ("impulse -> transfer function", "bins/s"),
    "smoothing": ("1/3-octave smoothing", "bins/s"),
    "spl_weighting": ("C-weighting filter", "samples/s"),
    "spl_meter": ("full SPL reading", "reads/s"),
    "merge": ("4-response merge", "merges/s"),
    "measure_channel": ("end-to-end channel measurement", "channels/s"),
}


def run_case(cases: Cases, name: str, reps: int) -> dict[str, Any]:
    fn: Callable[[], str] = getattr(cases, name)
    timings: list[float] = []
    detail = ""
    for _ in range(reps):
        start = time.perf_counter()
        detail = fn()
        timings.append((time.perf_counter() - start) * 1000.0)
    median = float(statistics.median(timings))
    return {
        "label": CASES[name][0],
        "unit": CASES[name][1],
        "ms_median": round(median, 3),
        "ms_min": round(min(timings), 3),
        "ms_max": round(max(timings), 3),
        "reps": reps,
        "detail": detail,
    }


def build_report(reps: int) -> dict[str, Any]:
    cases = Cases()
    return {
        "meta": {
            "python": sys.version.split()[0],
            "numpy": np.__version__,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "reps": reps,
        },
        "cases": {name: run_case(cases, name, reps) for name in CASES},
    }


def compare(report: dict[str, Any], baseline: dict[str, Any], tolerance: float) -> list[str]:
    """Return 'label: current ms vs baseline ms (+x%)' for every case over tolerance."""
    problems: list[str] = []
    old = baseline.get("cases", {})
    for name, case in report["cases"].items():
        reference = old.get(name, {}).get("ms_median")
        if reference is None:
            problems.append(f"{case['label']}: no baseline entry (run --update-baseline)")
            continue
        change = case["ms_median"] / float(reference) - 1.0
        if change > tolerance:
            problems.append(
                f"{case['label']}: {case['ms_median']:.2f} ms vs baseline {float(reference):.2f} ms "
                f"({100 * change:+.0f} %, limit {100 * tolerance:.0f} %)"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="minirew benchmarks")
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--out", default="", help="write the JSON report here")
    parser.add_argument(
        "--compare", action="store_true", help="fail on a regression vs the baseline"
    )
    parser.add_argument(
        "--update-baseline", action="store_true", help="store this run as the baseline"
    )
    parser.add_argument(
        "--tolerance", type=float, default=0.5, help="allowed slowdown, e.g. 0.5 = 50 percent"
    )
    args = parser.parse_args(argv)

    report = build_report(max(1, int(args.reps)))
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    if args.update_baseline:
        BASELINE.write_text(text + "\n", encoding="utf-8")
        print(f"baseline updated: {BASELINE}")
    if args.compare:
        if not BASELINE.is_file():
            print(f"no baseline at {BASELINE}; run --update-baseline first", file=sys.stderr)
            return 2
        problems = compare(report, json.loads(BASELINE.read_text(encoding="utf-8")), args.tolerance)
        if problems:
            print("benchmark regression:", file=sys.stderr)
            for line in problems:
                print(f"  - {line}", file=sys.stderr)
            return 1

    rows = [
        [
            case["label"],
            f"{case['ms_median']:.2f}",
            f"{case['ms_min']:.2f}",
            f"{case['ms_max']:.2f}",
            case["detail"],
        ]
        for case in report["cases"].values()
    ]
    width = [
        max(len(str(r[i])) for r in [*rows, h])
        for i, h in enumerate(["case", "ms", "best", "worst", "detail"])
    ]
    print(
        "  ".join(
            h.ljust(w)
            for h, w in zip(["case", "ms", "best", "worst", "detail"], width, strict=True)
        )
    )
    for row in rows:
        print("  ".join(str(v).ljust(w) for v, w in zip(row, width, strict=True)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
