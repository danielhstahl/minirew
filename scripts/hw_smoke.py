#!/usr/bin/env python3
"""Hardware smoke test entry point (thin wrapper over ``minirew.hardware_smoke``).

The logic lives in the package so it is unit-tested; this script only exists so CI
and the runbook can call it as a script:

    scripts/hw_smoke.py --self-test                     # fake backend, always runs
    scripts/hw_smoke.py --backend alsa --input UMIK-2 --output "Flex HT"
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running straight from a checkout, without an editable install.
_SRC = Path(__file__).resolve().parents[1] / "src"
if "minirew" not in sys.modules and (_SRC / "minirew").is_dir():
    sys.path.insert(0, str(_SRC))

from minirew.fake import fake_backend_for  # noqa: E402
from minirew.hardware_smoke import run_smoke  # noqa: E402
from minirew.rig import Rig, reference_rig  # noqa: E402
from minirew.util import dumps  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="UMIK-2 + miniDSP Flex HT smoke test")
    parser.add_argument(
        "--backend", default="fake", choices=["fake", "alsa"], help="audio backend to test"
    )
    parser.add_argument(
        "--rig", help="rig file (.toml/.json); default is the built-in reference rig"
    )
    parser.add_argument("--input", help="capture device name or index")
    parser.add_argument("--output", help="playback device name or index")
    parser.add_argument("--channels", nargs="*", help="only probe these channels")
    parser.add_argument("--level", type=float, default=-20.0, help="probe sweep level in dBFS")
    parser.add_argument("--full-sweep", action="store_true", help="use the rig's long sweeps")
    parser.add_argument(
        "--self-test", action="store_true", help="force the simulated rig (CI mode)"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    rig: Rig = Rig.load(args.rig) if args.rig else reference_rig()
    backend = fake_backend_for(rig) if args.self_test or args.backend == "fake" else args.backend
    report = run_smoke(
        backend=backend,
        rig=rig,
        output_device=args.output,
        input_device=args.input,
        level_dbfs=args.level,
        channels=args.channels,
        quick_sweep=not args.full_sweep,
    )
    if args.json:
        print(dumps(report.to_json_dict(), indent=2))
    else:
        print(report.summary())
        print()
        print(report.table())
        if report.latency_ms is not None:
            print(
                f"\nsuggested rig file entry: input_latency_correction_s = {report.latency_ms / 1000.0:.6f}"
            )
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
