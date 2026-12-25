"""``minirew`` command line: measure, summarise, solve trims, identify, smoke test.

The CLI is a thin, testable layer over the library: every subcommand calls one
function and prints either a table (for humans) or JSON (for the HTTP layer and for
scripts).  ``--backend fake`` makes every subcommand runnable with no hardware,
which is exactly what CI needs.

Three families of subcommands live here:

* the implemented measurement commands - ``devices``, ``measure``, ``summary``,
  ``trims``, ``delays``, ``merge``, ``identify``, ``smoke``, ``rig``, ``config``,
  ``version``;
* ``xml``, the Flex HT settings XML, four subcommands over the codec in
  :mod:`minirew.minidsp`: ``write`` turns a template preset plus an optimiser plan into a file
  the desktop app loads (``minirew.minidsp.config_write``), ``inspect`` prints one preset as a
  per-channel table of gains, delays, live PEQs and crossovers, ``diff`` prints the delta
  table between two of them (exit ``1`` when a value moved), and ``validate`` runs the schema
  and device-limit checks with a non-zero exit and a line/addr pointer per finding
  (``minirew.minidsp.inspection``);
* the scaffold stubs - ``serve``, ``optimize``, ``report`` - which parse their future
  options, print a ``not_implemented`` JSON error and exit
  :data:`NOT_IMPLEMENTED_EXIT`, so scripts and the web front end can be written
  against the final command surface today.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from . import __version__
from .audio_io import get_backend
from .config import AppConfig, load_config
from .delay import ARRIVAL_MODES, MeasuredIR, SubMerge, distance_from_positions, extract_delays
from .errors import ConfigError, MinirewError
from .fake import fake_backend_for
from .hardware_smoke import run_smoke
from .identify import IdentificationAssistant, IdentificationReview
from .logging import ENV_LOG_FORMAT, ENV_LOG_LEVEL, ENV_LOG_LEVEL_ALT, get_logger, setup_logging
from .merge import merge_measurements, merge_report
from .minidsp.config_write import WriteLimits, write_plan
from .minidsp.inspection import (
    DEFAULT_IGNORE,
    ValidationLimits,
    diff_files,
    inspect_file,
    validate_file,
)
from .rig import Rig, reference_rig
from .session import Job, MeasurementSession, MeasurementStore
from .signals import describe_sweep
from .spl import SPLReading, TrimLimits, solve_gain_trims
from .util import dumps, format_table

#: Exit code of a subcommand that is scaffolded but not implemented yet.
NOT_IMPLEMENTED_EXIT = 4

#: What ``xml diff`` suppresses unless told otherwise, for the help text.
DEFAULT_IGNORE_TEXT = ", ".join(DEFAULT_IGNORE)

#: Scaffold stubs and the promise each one makes (kept in sync with the epic).
STUB_COMMANDS: dict[str, str] = {
    "serve": "it will run the FastAPI control API (uvicorn) over the run store",
    "optimize": "it will generate the Flex HT biquads for a run against the target curve",
    "report": "it will render the per-run HTML/PDF report",
}


def _load_rig(path: str | None) -> Rig:
    """Load a rig file, or fall back to the built-in reference 5.2 rig.

    A ``--rig`` file is the measurement-only description of the room; ``--config``
    files additionally carry the target curve and the optimiser limits.
    """
    if not path:
        return reference_rig()
    return Rig.load(path)


def _emit(payload: Any, as_json: bool, text: str) -> int:
    if as_json:
        print(dumps(payload, indent=2))
    else:
        print(text)
    return 0


def _emit_as(payload: Any, as_json: bool, text: str, code: int) -> int:
    """Like :func:`_emit`, but the command chooses the exit code (diff, validate)."""
    if as_json:
        print(dumps(payload, indent=2))
    else:
        print(text)
    return code


# ---------------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------------


def cmd_devices(args: argparse.Namespace) -> int:
    backend = get_backend(args.backend)
    devices = backend.devices()
    rows = [
        [
            d.index,
            d.name,
            d.max_input_channels,
            d.max_output_channels,
            f"{d.default_samplerate:g}",
            d.umik_model or "",
        ]
        for d in devices
    ]
    text = format_table(["idx", "name", "in", "out", "rate", "umik"], rows, align="<^<>^")
    return _emit([d.to_json_dict() for d in devices], args.json, text)


def cmd_measure(args: argparse.Namespace) -> int:
    rig = _load_rig(args.rig)
    positions = None if not args.positions else args.positions
    session = MeasurementSession(
        rig,
        args.backend,
        root=args.root,
        run_id=args.resume or args.run_id,
        resume=bool(args.resume),
        channels=None if not args.channels else args.channels,
        positions=positions,
        level_dbfs=None if args.level is None else float(args.level),
        verbose=args.verbose,
    )
    log = get_logger("measure")
    log.info(
        "run %s: %d job(s) on rig %s (%s backend)",
        session.run_id,
        len(session.plan()),
        rig.name,
        args.backend,
    )
    if args.dry_run:
        rows = [
            [
                job.channel,
                job.position,
                describe_sweep(session.sweep_for(rig.channel(job.channel)), rig.samplerate),
            ]
            for job in session.plan()
        ]
        return _emit(
            {"run_id": session.run_id, "jobs": [job.id for job in session.plan()]},
            args.json,
            format_table(["channel", "position", "sweep"], rows) + f"\n\nrun id: {session.run_id}",
        )

    def progress(event: str, **info: Any) -> None:
        if event == "done":
            log.info("%s done: spl %s dB", info.get("job"), info.get("spl"))
        elif event == "failed":
            log.warning("%s failed: %s", info.get("job"), info.get("error"))
        elif event == "skipped":
            log.info("%s skipped: %s", info.get("job"), info.get("reason"))
        if args.json or args.quiet:
            return
        if event == "start":
            print(f"... {info.get('job')}", end=" ", flush=True)
        elif event == "done":
            print(f"spl {info.get('spl')} dB")
        elif event == "failed":
            print(f"FAILED: {info.get('error')}")
        elif event == "skipped":
            print(f"... {info.get('job')} skipped ({info.get('reason')})")

    session.progress = progress
    report = session.run()
    if not args.json and not args.quiet:
        print()
    text = f"{report.summary()}\n\n{report.table()}"
    if report.failed:
        text += "\n\nfailed jobs:\n" + "\n".join(
            f"  {job.id}: {job.error}" for job in report.failed
        )
        text += f"\n\nresume with: minirew measure --rig {args.rig or '<rig>'} --backend {args.backend} --resume {report.run_id}"
    _emit(report.to_json_dict(), args.json, text)
    return 0 if report.ok else 1


def _require_run(args: argparse.Namespace) -> tuple[MeasurementStore, Rig]:
    store = MeasurementStore.open(args.root, args.run_id)
    manifest = store.manifest()
    rig_data = manifest.get("rig")
    rig = Rig.from_mapping(rig_data) if rig_data else reference_rig()
    return store, rig


def _stored_measurements(store: MeasurementStore, rig: Rig) -> list[Any]:
    states = store.load_state()
    out = []
    for state in states.values():
        if state.status != "done":
            continue
        try:
            out.append(store.load_measurement(Job(state.channel, state.position)))
        except MinirewError:
            continue
    return out


def _pick_delay_position(measurements: list[Any], requested: str | None) -> str:
    """Which microphone position a delay plan is built from (one position per plan).

    Time alignment is a per-position job: the delays that make the speakers arrive together
    at the MLP are not the ones that do it 60 cm to the left.  With no ``--position`` the
    best-covered position wins, ties broken by the order the run measured them in.
    """
    counts: dict[str, int] = {}
    for measurement in measurements:
        counts[measurement.position] = counts.get(measurement.position, 0) + 1
    if requested:
        if requested not in counts:
            raise SystemExit(
                f"no measurements for position {requested!r}; this run has: {', '.join(counts)}"
            )
        return requested
    return max(counts, key=lambda name: (counts[name], -list(counts).index(name)))


def cmd_summary(args: argparse.Namespace) -> int:
    store, _ = _require_run(args)
    states = store.load_state()
    rows = []
    for state in states.values():
        row = [
            state.channel,
            state.position,
            state.status,
            str(state.attempts),
            state.play_level_dbfs or "",
        ]
        if state.status == "done":
            try:
                measurement = store.load_measurement(Job(state.channel, state.position))
                row += [
                    f"{measurement.spl.spl_db:.1f}",
                    f"{measurement.ir.arrival_ms:+.3f}",
                    measurement.spl.weighting.upper(),
                ]
            except MinirewError as exc:
                row += ["", "", f"unreadable: {exc}"]
        else:
            row += ["", "", state.error or ""]
        rows.append(row)
    text = format_table(
        ["channel", "position", "status", "tries", "level", "spl", "arrival ms", "wght"],
        rows,
        align="<<<<>><",
    )
    return _emit(
        {"run_id": args.run_id, "jobs": [s.to_json_dict() for s in states.values()]},
        args.json,
        text,
    )


def cmd_trims(args: argparse.Namespace) -> int:
    store, rig = _require_run(args)
    measurements = _stored_measurements(store, rig)
    if not measurements:
        print("no completed measurements in that run", file=sys.stderr)
        return 1
    readings: list[SPLReading] = []
    for measurement in measurements:
        reading = measurement.spl
        readings.append(reading)
    targets = {channel.name: channel.spl_target_db for channel in rig.enabled_channels}
    if args.target:
        for pair in args.target:
            name, _, value = pair.partition("=")
            if not value:
                raise SystemExit(f"--target expects name=db, got {pair!r}")
            targets[name] = float(value)
    plan = solve_gain_trims(
        readings,
        targets,
        limits=TrimLimits(min_db=args.min_trim, max_db=args.max_trim, step_db=args.step),
        center=not args.no_center,
    )
    text = f"{plan.summary()}\n\n{plan.table()}"
    if plan.warnings:
        text += "\n\nwarnings:\n" + "\n".join(f"  - {w}" for w in plan.warnings)
    return _emit(plan.to_json_dict(), args.json, text)


def cmd_delays(args: argparse.Namespace) -> int:
    """``minirew delays``: the REW time-alignment panel over a run's impulse responses."""
    store, rig = _require_run(args)
    measurements = _stored_measurements(store, rig)
    if not measurements:
        print("no completed measurements in that run", file=sys.stderr)
        return 1
    position = _pick_delay_position(measurements, args.position)
    specs = {channel.name: channel for channel in rig.enabled_channels}
    responses: list[MeasuredIR] = []
    expected_distances: dict[str, float] = {}
    mic = None
    with contextlib.suppress(MinirewError):
        mic = rig.position(position)
    for measurement in measurements:
        if measurement.position != position:
            continue
        spec = specs.get(measurement.channel)
        responses.append(
            MeasuredIR.from_impulse(
                measurement.channel,
                measurement.ir,
                band_hz=None if spec is None else spec.band_hz,
                output=None if spec is None else spec.output,
                role="satellite" if spec is None else spec.kind,
                group="" if spec is None else spec.group,
            )
        )
        if spec is not None and spec.position_m is not None and mic is not None:
            expected_distances[measurement.channel] = distance_from_positions(
                spec.position_m, mic.xyz_m
            )[0]
    if not responses:
        print(f"no measurements for position {position!r} in that run", file=sys.stderr)
        return 1
    sub_merge = None
    if args.sub_merged_offset is not None or args.sub_relative_delay:
        sub_merge = SubMerge(
            front=args.sub_front,
            rear=args.sub_rear,
            relative_delay_ms=args.sub_relative_delay,
            merged_offset_ms=args.sub_merged_offset,
        )
    plan = extract_delays(
        responses,
        reference=args.reference,
        mode=args.mode,
        threshold_db=args.threshold_db,
        energy_window_ms=args.energy_window_ms,
        offset_mode=args.offset_mode,
        headroom_ms=args.headroom_ms,
        sub_merge=sub_merge,
        expected_distances_m=expected_distances or None,
    )
    text = f"position {position}\n\n{plan.summary()}\n\n{plan.table()}"
    if plan.warnings:
        text += "\n\nwarnings:\n" + "\n".join(f"  - {w}" for w in plan.warnings)
    payload = plan.to_json_dict()
    payload["position"] = position
    payload["run_id"] = args.run_id
    payload["output_samples"] = plan.output_samples(rig.samplerate)
    return _emit(payload, args.json, text)


def cmd_merge(args: argparse.Namespace) -> int:
    store, _ = _require_run(args)
    measurements = _stored_measurements(store, rig=reference_rig())
    by_channel: dict[str, list[Any]] = {}
    for measurement in measurements:
        by_channel.setdefault(measurement.channel, []).append(measurement)
    merged = [
        merge_measurements(items, method=args.method, align=args.align, smoothing=args.smoothing)
        for items in by_channel.values()
    ]
    text = merge_report(merged)
    for item in merged:
        text += f"\n\n{item.summary()}"
    return _emit([m.to_json_dict() for m in merged], args.json, text)


def cmd_identify(args: argparse.Namespace) -> int:
    rig = _load_rig(args.rig)
    assistant = IdentificationAssistant(
        rig,
        args.backend,
        positions=None if not args.positions else args.positions,
        channels=None if not args.channels else args.channels,
        probe_level_dbfs=args.level,
    )
    report = assistant.run()
    text = f"{report.summary()}\n\n{report.table()}"
    if report.suggestions:
        text += "\n\nsuggestions:\n" + "\n".join(f"  - {s}" for s in report.suggestions)

    # Confirm/reassign pass.  With no --confirm this is the proposal only; whatever the
    # operator confirms is what --apply/--write-rig stores in the rig file.
    review = IdentificationReview(report, rig)
    for item in args.confirm or []:
        output, _, speaker = str(item).partition("=")
        review.confirm(int(output), speaker or None)
    mapping = None
    if args.apply or args.write_rig:
        # Anything the operator did not touch is accepted as proposed.
        for pending_output in list(review.pending()):
            review.confirm(pending_output)
        mapping = review.apply()
        text += "\n\n" + review.table() + "\n\n" + review.summary()
        if args.write_rig:
            text += f"\nrig written to {rig.save(args.write_rig)}"
    payload = report.to_json_dict()
    payload["review"] = {
        "lines": [line.to_json_dict() for line in review.lines()],
        "mapping": mapping,
    }
    return _emit(payload, args.json, text)


def cmd_smoke(args: argparse.Namespace) -> int:
    rig = _load_rig(args.rig)
    backend: Any = args.backend
    if args.self_test or args.backend == "fake":
        backend = fake_backend_for(rig)
    report = run_smoke(
        backend=backend,
        rig=rig,
        output_device=args.output,
        input_device=args.input,
        level_dbfs=args.level,
        channels=None if not args.channels else args.channels,
        quick_sweep=not args.full_sweep,
    )
    text = f"{report.summary()}\n\n{report.table()}"
    if report.latency_ms is not None:
        text += f"\n\nsuggested rig file entry: input_latency_correction_s = {report.latency_ms / 1000.0:.6f}"
    failures = [check for check in report.checks if not check.ok and not check.skipped]
    skipped = [check for check in report.checks if check.skipped]
    verdict = "FAIL" if failures else ("SKIP" if len(skipped) == len(report.checks) else "PASS")
    text += f"\n\n{verdict}: smoke test on {report.backend or 'no backend'}"
    if failures:
        text += " - " + "; ".join(f"{c.name}: {c.detail}" for c in failures)
    elif skipped:
        text += f" - {len(skipped)} check(s) skipped: " + "; ".join(
            f"{c.name} ({c.detail})" for c in skipped
        )
    _emit(report.to_json_dict(), args.json, text)
    return 0 if report.ok else 1


def cmd_rig(args: argparse.Namespace) -> int:
    rig = _load_rig(args.rig)
    if args.out:
        rig.save(args.out)
        print(f"wrote {args.out}")
        return 0
    rows = [
        [
            c.name,
            c.output,
            c.kind,
            f"{c.spl_target_db:g}",
            f"{c.band_hz[0]:g}-{c.band_hz[1]:g}",
            ",".join(f"{v:g}" for v in (c.position_m or ())),
            "yes" if c.enabled else "",
        ]
        for c in rig.channels
    ]
    positions = [[p.name, ",".join(f"{v:g}" for v in p.xyz_m), p.note] for p in rig.positions]
    text = (
        f"{rig.summary()}\n\n"
        + format_table(
            ["channel", "out", "kind", "target", "band Hz", "position (x,y,z)", "on"],
            rows,
            align="^^^<<<<",
        )
        + "\n\n"
        + format_table(["mic position", "xyz (m)", "note"], positions)
    )
    return _emit(rig.to_json_dict(), args.json, text)


def cmd_version(args: argparse.Namespace) -> int:
    return _emit({"version": __version__}, args.json, f"minirew {__version__}")


def cmd_config(args: argparse.Namespace) -> int:
    """Print (or write) the resolved configuration - defaults, file or ``--config``."""
    config = load_config(args.config)
    fmt = (args.format or ("json" if args.json else "toml")).lower()
    if args.out:
        path = config.save(args.out, fmt=fmt)
        return _emit({"config": str(path), "format": fmt}, args.json, f"wrote {path}")
    text = config.dumps(fmt)
    if args.json or fmt == "json":
        print(text, end="" if text.endswith("\n") else "\n")
        return 0
    print(text, end="" if text.endswith("\n") else "\n")
    return 0


# ---------------------------------------------------------------------------------
# xml: the Flex HT settings file (write today, inspect/diff/validate in mini-yyl.5)
# ---------------------------------------------------------------------------------


def _plan_stamp(text: str | None) -> datetime | None:
    """Parse ``--stamp``: an ISO-8601 date-time to write into ``<lastsaved>``.

    Writing a preset is a versioned act - the file is the thing you keep - so the stamp has
    to be pickable for the output to be reproducible.  A naive time is UTC, the one
    timezone ``<lastsaved>`` is documented in (docs/minidsp-xml.md §1).
    """
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ConfigError(
            f"--stamp {text!r} is not an ISO-8601 date-time, e.g. 2024-06-14T14:30:24Z"
        ) from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def cmd_xml_write(args: argparse.Namespace) -> int:
    """``minirew xml write``: template + optimiser plan -> a preset the device will load.

    Every refusal is a :class:`~minirew.errors.SettingsPlanError` (or its
    :class:`~minirew.errors.HeadroomExceededError`) and ``main`` turns those into one line
    on stderr with exit 2, so a plan that would clip, does not fit, or is out of the
    configured ranges fails with a message instead of a bad preset.
    """
    if not args.out and not args.dry_run:
        raise ConfigError("xml write needs --out (or --dry-run to validate without writing)")
    limits = WriteLimits.from_config(load_config(args.config))
    if args.truncate_peq:
        limits = replace(limits, keep_strongest_on_overflow=True)
    report = write_plan(
        args.template,
        args.plan,
        None if args.dry_run else args.out,
        limits=limits,
        when=_plan_stamp(args.stamp),
    )
    payload = report.to_mapping()
    if args.dry_run:
        payload["dry_run"] = True
    return _emit(payload, args.json, report.summary())


def cmd_xml_inspect(args: argparse.Namespace) -> int:
    """``minirew xml inspect``: per-output gains, delays, live PEQs and crossovers.

    The numbers are the codec's: the gains and delays come from the ``hex`` words, and a
    PEQ slot's ``freq``/``Q``/``gain`` come from its coefficients whenever the metadata is
    decoration (``type="adv"``, the MSO imports - docs §6.3).  ``--json`` carries all of it,
    including the slots that are bypassed, so a script does not have to parse a table.
    """
    report = inspect_file(args.path)
    return _emit(report.to_mapping(), args.json, report.text())


def cmd_xml_diff(args: argparse.Namespace) -> int:
    """``minirew xml diff``: the per-output delta table between two presets.

    Values, not bytes: the sign-of-zero padding the desktop app leaves in unused coefficient
    words is reported as a text-only difference and does not change the exit code, because
    §3 makes it not a change.  Exits ``1`` when a value moved, ``diff(1)``-style, and
    ``--ignore`` re-states what is suppressed (``none`` shows everything).
    """
    report = diff_files(args.before, args.after, ignore=args.ignore)
    code = report.exit_code(strict=args.strict)
    return _emit_as(
        report.to_mapping(),
        args.json,
        report.text(show_ignored=args.show_ignored),
        code,
    )


def cmd_xml_validate(args: argparse.Namespace) -> int:
    """``minirew xml validate``: the schema and the device limits, with pointers.

    Every finding names the element, its ``addr`` and its line, and a file the reader cannot
    even parse is one finding with a line in it rather than a traceback.  The exit code is
    non-zero when anything failed: 1 for a preset that is not loadable, ``--strict`` makes
    the warnings (a status word outside the observed vocabulary, a meter that is not zero)
    fail it too.  ``-c`` additionally checks the preset against the operator's own
    ``[optimizer]`` ranges, the same ones ``minirew xml write`` refuses a plan with.
    """
    limits = None if not args.config else ValidationLimits.from_config(load_config(args.config))
    report = validate_file(args.path, limits=limits)
    return _emit_as(
        report.to_mapping(),
        args.json,
        report.text(strict=args.strict),
        report.exit_code(strict=args.strict),
    )


# ---------------------------------------------------------------------------------
# Scaffold stubs (serve / optimize / report)
# ---------------------------------------------------------------------------------


def cmd_not_implemented(args: argparse.Namespace) -> int:
    """Scaffolded command body: one JSON error on stdout, exit :data:`NOT_IMPLEMENTED_EXIT`.

    Every stub goes through here, so the contract is uniform: the payload parses as
    JSON on stdout, the exit code is stable, and the message says what the finished
    command will do.  Options already parsed are echoed back so a caller can check it
    wired its flags before the real command exists.
    """
    name = str(args.command)
    payload: dict[str, Any] = {
        "error": "not_implemented",
        "command": f"minirew {name}",
        "message": f"minirew {name} is scaffolded but not implemented yet: {STUB_COMMANDS[name]}",
        "exit_code": NOT_IMPLEMENTED_EXIT,
    }
    options = {
        key: value
        for key, value in vars(args).items()
        if key
        not in {
            "func",
            "command",
            "json",
            "backend",
            "verbose",
            "config",
            "log_level",
            "log_format",
        }
        and value is not None
    }
    if options:
        payload["options"] = options
    if getattr(args, "config", None):
        payload["config"] = str(args.config)
    print(dumps(payload, indent=2))
    return NOT_IMPLEMENTED_EXIT


# ---------------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="minirew", description="REW-style measurement for a UMIK-2 + miniDSP Flex HT"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--backend", default="fake", help="audio backend: fake (default, no hardware) or alsa"
    )
    parser.add_argument(
        "-c",
        "--config",
        help="config file (.toml/.yaml/.json); default is $MINIREW_CONFIG, ./minirew.toml or built-in defaults",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="log level for stderr: CRITICAL, ERROR, WARNING, INFO, DEBUG (default: WARNING)",
    )
    parser.add_argument(
        "--log-format",
        default=None,
        choices=["text", "json"],
        help="log format on stderr (default: text, or $MINIREW_LOG_FORMAT)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="extra progress output")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", help="list audio devices")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("measure", help="run a measurement session")
    p.add_argument("--rig", help="rig file (.toml or .json); default is the built-in 5.2 rig")
    p.add_argument("--root", default="runs", help="run root directory (default: runs)")
    p.add_argument("--run-id", dest="run_id", help="name for this run (default: timestamped)")
    p.add_argument("--resume", help="resume an existing run id")
    p.add_argument("--channels", nargs="*", help="subset of channels (default: all enabled)")
    p.add_argument("--positions", nargs="*", help="subset of mic positions (default: all)")
    p.add_argument("--level", type=float, help="override the sweep play level in dBFS")
    p.add_argument("--dry-run", action="store_true", help="print the job plan and exit")
    p.add_argument("-q", "--quiet", action="store_true", help="no per-job progress")
    p.set_defaults(func=cmd_measure)

    p = sub.add_parser("summary", help="show what a run contains")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", required=True)
    p.set_defaults(func=cmd_summary)

    p = sub.add_parser("trims", help="solve output gain trims from a run's SPL readings")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--target", action="append", help="override a target, e.g. --target SubFront=78")
    p.add_argument("--min-trim", type=float, default=-40.0)
    p.add_argument("--max-trim", type=float, default=15.0)
    p.add_argument("--step", type=float, default=0.5)
    p.add_argument(
        "--no-center", action="store_true", help="do not shift the solution to fit the device range"
    )
    p.set_defaults(func=cmd_trims)

    p = sub.add_parser("merge", help="merge a run's per-position measurements")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--method", default="complex", choices=["complex", "energy", "median"])
    p.add_argument("--align", default="arrival", choices=["arrival", "none"])
    p.add_argument("--smoothing", default=None, help="also smooth the merged curve, e.g. 1/6")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser(
        "delays",
        help="time-align a run's impulse responses into per-output delays (REW parity)",
    )
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", required=True)
    p.add_argument("--position", help="microphone position to align for (default: best covered)")
    p.add_argument("--reference", help="reference speaker (default: the earliest arrival)")
    p.add_argument("--mode", default="auto", choices=list(ARRIVAL_MODES))
    p.add_argument("--threshold-db", type=float, default=20.0)
    p.add_argument("--energy-window-ms", type=float, default=2.0)
    p.add_argument(
        "--offset-mode",
        default="headroom",
        choices=["headroom", "tight"],
        help="how relative delays become positive device delays",
    )
    p.add_argument(
        "--headroom-ms",
        type=float,
        default=12.0,
        help="delay reserved for the reference speaker (default 12, the reference rig's)",
    )
    p.add_argument("--sub-front", default="SubFront", help="front sub output name")
    p.add_argument("--sub-rear", default="SubBack", help="rear sub output name")
    p.add_argument(
        "--sub-merged-offset",
        type=float,
        default=None,
        help="offset (ms) of the merged sub pair vs the reference, after the subs were merged",
    )
    p.add_argument(
        "--sub-relative-delay",
        type=float,
        default=0.0,
        help="sub-to-sub delay (ms, rear minus front) e.g. the one MSO solved for",
    )
    p.set_defaults(func=cmd_delays)

    p = sub.add_parser("identify", help="work out which output drives which speaker")
    p.add_argument("--rig")
    p.add_argument(
        "--positions", nargs="*", help="mic positions to probe from (default: all in the rig)"
    )
    p.add_argument("--channels", nargs="*", help="subset of outputs to probe")
    p.add_argument("--level", type=float, default=-18.0, help="probe level in dBFS")
    p.add_argument(
        "--confirm",
        action="append",
        metavar="OUTPUT[=SPEAKER]",
        help="accept the proposal for OUTPUT, or move it to SPEAKER (repeatable)",
    )
    p.add_argument("--apply", action="store_true", help="apply the reviewed mapping to the rig")
    p.add_argument("--write-rig", metavar="PATH", help="apply the mapping and save the rig to PATH")
    p.set_defaults(func=cmd_identify)

    p = sub.add_parser("smoke", help="hardware smoke test (UMIK-2 + Flex HT)")
    p.add_argument("--rig")
    p.add_argument("--input", help="capture device name or index")
    p.add_argument("--output", help="playback device name or index")
    p.add_argument("--channels", nargs="*", help="only probe these channels")
    p.add_argument("--level", type=float, default=-20.0, help="probe sweep level in dBFS")
    p.add_argument(
        "--full-sweep", action="store_true", help="use the rig's long sweeps instead of a quick one"
    )
    p.add_argument("--self-test", action="store_true", help="force the fake backend (what CI runs)")
    p.set_defaults(func=cmd_smoke)

    p = sub.add_parser("rig", help="show or write a rig definition")
    p.add_argument("--rig", help="rig file to show")
    p.add_argument("--out", help="write the (default) rig to this path")
    p.set_defaults(func=cmd_rig)

    p = sub.add_parser("config", help="show or write the resolved configuration")
    p.add_argument(
        "--format",
        choices=["toml", "yaml", "json"],
        help="output format (default: toml, or json with --json)",
    )
    p.add_argument("--out", help="write the config to this path instead of stdout")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser(
        "xml",
        help="Flex HT settings XML: write a config from a plan, inspect, diff and validate one",
    )
    xml_sub = p.add_subparsers(dest="xml_command", required=True)
    w = xml_sub.add_parser(
        "write",
        help="write a settings XML from a template preset plus an optimiser plan",
    )
    w.add_argument(
        "--template",
        required=True,
        help="Flex HT settings XML to copy the untouched half from (labels, status words,"
        " meters, mixer cells)",
    )
    w.add_argument(
        "--plan",
        required=True,
        help="write plan (.toml/.yaml/.json): per-output gains, delays, PEQ list and"
        " bass management",
    )
    w.add_argument("--out", help="settings XML to write (omit it with --dry-run)")
    w.add_argument(
        "--dry-run", action="store_true", help="check and report the plan, write no file"
    )
    w.add_argument(
        "--stamp",
        metavar="ISO-8601",
        help="date-time to write into <lastsaved> instead of now, for a reproducible file",
    )
    w.add_argument(
        "--truncate-peq",
        action="store_true",
        help="a plan with more PEQ filters than an output has slots is normally refused;"
        " this keeps the strongest ones and warns about the rest",
    )
    w.set_defaults(func=cmd_xml_write)

    i = xml_sub.add_parser(
        "inspect",
        help="per-channel table of gains, delays, applied PEQs (freq/Q/gain/type) and crossovers",
    )
    i.add_argument("path", help="Flex HT settings XML to read")
    i.set_defaults(func=cmd_xml_inspect)

    d = xml_sub.add_parser(
        "diff",
        help="per-channel delta table between two presets (exit 1 when a value differs)",
    )
    d.add_argument("before", help="the older settings XML")
    d.add_argument("after", help="the newer settings XML")
    d.add_argument(
        "--ignore",
        action="append",
        metavar="CLASS|NAME|ADDR-RANGE",
        help="also suppress these rows: a class (timestamp, meters, status, mixer, polarity,"
        " peq, crossover, gain, delay, encoding), an element name or glob (BM_BPF_*), or a"
        f" word-address range (784-823); repeatable or comma-separated, added to the"
        f" default ({DEFAULT_IGNORE_TEXT}), and 'none' ignores nothing",
    )
    d.add_argument(
        "--show-ignored",
        action="store_true",
        help="print the suppressed rows too, marked with the token that suppressed them",
    )
    d.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero for text-only differences (sign-of-zero padding) as well",
    )
    d.set_defaults(func=cmd_xml_diff)

    v = xml_sub.add_parser(
        "validate",
        help="schema and device-limit checks; non-zero exit, with name/addr/line per finding",
    )
    v.add_argument("path", help="Flex HT settings XML to check")
    v.add_argument(
        "--strict",
        action="store_true",
        help="warnings (a status word outside the observed set, a non-zero meter, ...) fail too",
    )
    v.set_defaults(func=cmd_xml_validate)

    # --- scaffold stubs: real option surface, not-implemented bodies ------------
    p = sub.add_parser("serve", help="serve the HTTP control API (not implemented yet)")
    p.add_argument("--host", default="127.0.0.1", help="bind address")
    p.add_argument("--port", type=int, default=8080, help="bind port")
    p.add_argument("--root", default="runs", help="run store to serve")
    p.add_argument("--dev", action="store_true", help="reload on source changes")
    p.set_defaults(func=cmd_not_implemented)

    p = sub.add_parser("optimize", help="generate Flex HT biquads (not implemented yet)")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", help="run to optimise from (required once it works)")
    p.add_argument("--target", help="target curve override (file or preset name)")
    p.add_argument("--max-filters", type=int, help="override optimizer.max_filters_per_output")
    p.add_argument("--out", help="write the generated filter set to this path")
    p.set_defaults(func=cmd_not_implemented)

    p = sub.add_parser("report", help="render a run report (not implemented yet)")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id", help="run to report on (required once it works)")
    p.add_argument("--format", default="html", choices=["html", "pdf", "md"])
    p.add_argument("--out", help="write the report to this path")
    p.set_defaults(func=cmd_not_implemented)

    p = sub.add_parser("version", help="print the version")
    p.set_defaults(func=cmd_version)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Logging is configured before any command runs, so a failure path can still log.
    # A broken config file must not stop ``--help`` or a command that does not need it;
    # the command that reads the config reports the full message.
    config: AppConfig | None = None
    with contextlib.suppress(MinirewError):
        config = load_config(getattr(args, "config", None))
    # Precedence: --log-level beats -v, which beats the environment (CI sets
    # PIPELINE_LOG_LEVEL), which beats the config file, which beats the library
    # default (WARNING - a quiet run is a clean run).
    env_level = os.environ.get(ENV_LOG_LEVEL) or os.environ.get(ENV_LOG_LEVEL_ALT)
    if args.log_level:
        level: str | None = args.log_level
    elif args.verbose:
        level = "INFO"
    elif env_level:
        level = env_level
    else:
        level = None if config is None else config.logging.level
    setup_logging(
        level,
        fmt=args.log_format
        or (None if config is None else config.logging.format)
        or os.environ.get(ENV_LOG_FORMAT),
        force=True,
    )
    log = get_logger("cli")
    log.debug("minirew %s %s", __version__, " ".join(argv or sys.argv[1:]))
    try:
        return int(args.func(args))
    except MinirewError as exc:
        print(f"minirew: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"minirew: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
