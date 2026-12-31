"""``minirew`` command line: measure, summarise, solve trims, identify, optimise, report.

The CLI is a thin, testable layer over the library: every subcommand calls one
function and prints either a table (for humans) or JSON (for the HTTP layer and for
scripts).  ``--backend fake`` makes every subcommand runnable with no hardware,
which is exactly what CI needs.

**Every remote operation has a CLI spelling** (``mini-pep.6``): pass ``--remote
http://host:port`` (or set ``$MINIREW_REMOTE``, with ``$MINIREW_API_TOKEN`` for the bearer
token) and the same command becomes a thin client over :mod:`minirew.server` instead of
touching local audio - same options where they mean the same thing, same JSON shape where a
script should not have to care, non-zero exit when the *result* failed.  The commands with a
remote spelling are ``version``, ``devices``, ``audio list|probe``, ``measure``, ``sessions``,
``summary``, ``profiles``, ``quality-checks``, ``fetch``, ``optimize``, ``report`` and
``verify``; the rest (``trims``, ``delays``, ``merge``, ``identify``, ``xml``, ...) are local
analysis of a run directory, and ``minirew fetch`` is how a remote run gets one.

Five families of subcommands live here:

* the implemented measurement commands - ``devices``, ``audio``, ``measure``, ``sessions``,
  ``summary``, ``quality-checks``, ``trims``, ``delays``, ``merge``, ``identify``, ``smoke``,
  ``rig``, ``config``, ``doctor``, ``version``;
* ``xml``, the Flex HT settings XML, four subcommands over the codec in
  :mod:`minirew.minidsp`: ``write`` turns a template preset plus an optimiser plan into a file
  the desktop app loads (``minirew.minidsp.config_write``), ``inspect`` prints one preset as a
  per-channel table of gains, delays, live PEQs and crossovers, ``diff`` prints the delta
  table between two of them (exit ``1`` when a value moved), and ``validate`` runs the schema
  and device-limit checks with a non-zero exit and a line/addr pointer per finding
  (``minirew.minidsp.inspection``);
* ``device``, the live control path (``minirew.device``, ``mini-yyl.6`` / ADR 0004): ``probe``
  classifies what the minidsp-rs daemon has attached - a Flex HTx (``32 / 115``, this repo's rig)
  is matched by upstream as it is, a Flex HT (``31 / 113``) is ``Generic`` and needs
  ``--force-kind flexhtx``, and either is worth knowing before a session is planned around it - and
  ``push`` renders a write plan as the ``POST /devices/{i}/config`` bodies that would carry it.
  Nothing is written: ``--apply`` refuses until the hardware checklist of ADR 0004 has been run,
  so a live write is a decision with a name, not a flag a user can reach by mistake;
* ``optimize`` and ``report``, the optimiser's output (``minirew.report``, ``mini-lu3.6``):
  ``optimize`` turns a measurement session into ``plan.json`` plus the markdown/HTML report,
  the REW PEQ text and - given a template preset - the Flex HT XML, fully headless;
  ``report`` re-renders those from a stored plan or validates a directory of them
  (``--check``), which is the step CI runs;
* ``serve``, the remote control API (``minirew.server``, ``mini-pep.1``): it hosts the REST +
  SSE control surface over the run store with bearer-token auth, and it is the one command
  that imports fastapi/uvicorn - lazily, so every other command stays fast and hardware- and
  web-framework-free.  ``minirew.remote`` is the other half of the same story: the client the
  ``--remote`` flag drives, which needs neither.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .audio_io import get_backend
from .compare import compare_plans, compare_sessions, plan_diff_table, session_diff_table
from .config import AppConfig, load_config
from .delay import ARRIVAL_MODES, MeasuredIR, SubMerge, distance_from_positions, extract_delays
from .device import (
    DEFAULT_DAEMON_SOCKET,
    ENV_DAEMON_URL,
    WRITES_ENABLED,
    DaemonClient,
    apply_push,
    probe,
    push_for_command,
    resolve_daemon_url,
)
from .device_control import (
    apply_control,
    build_master_change,
    build_preset_select,
    build_source_select,
    read_status,
)
from .errors import ConfigError, DeviceWriteGated, MinirewError
from .fake import fake_backend_for
from .hardware_smoke import kernel_card_names, run_smoke, unlisted_kernel_cards
from .history import RetentionPolicy
from .identify import IdentificationAssistant, IdentificationReview
from .kinds import cli_kinds, rig_for_kinds
from .logging import ENV_LOG_FORMAT, ENV_LOG_LEVEL, ENV_LOG_LEVEL_ALT, get_logger, setup_logging
from .merge import merge_measurements, merge_report
from .minidsp import config_io
from .minidsp.config_write import WriteLimits, write_plan
from .minidsp.headroom import replace_policy
from .minidsp.inspection import (
    DEFAULT_IGNORE,
    ValidationLimits,
    diff_files,
    inspect_file,
    validate_file,
)
from .remote import (
    RemoteClient,
    RemoteError,
    remote_url_of,
    timeout_of,
    token_of,
)
from .report import (
    ARTIFACT_NAMES,
    OptimizerPlan,
    plan_from_rew_dir,
    plan_from_session,
    plan_summary,
    plan_table,
    validate_artifacts,
    write_artifacts,
)
from .rig import Rig, reference_rig
from .session import Job, MeasurementSession, MeasurementStore
from .setup_checks import (
    CHECK_NAMES,
    DoctorContext,
    check_summaries,
    describe_config_source,
    resolve_config,
    run_checks,
    unknown_checks,
)
from .signals import describe_sweep
from .spl import SPLReading, TrimLimits, solve_gain_trims
from .util import dumps, format_table, read_json
from .verify import (
    DEFAULT_SMOOTHING,
    BackendReMeasurer,
    FakeWorldReMeasurer,
    SessionReMeasurer,
    VerifyOptions,
    verify_session,
)

#: Exit code of a subcommand that is scaffolded but not implemented yet.
NOT_IMPLEMENTED_EXIT = 4
#: Exit code of a command whose *result* failed a gate: failed jobs, a QC verdict that is
#: not ``ok``, a verification that came back ``worse``.  Distinct from ``2``, which means the
#: command itself refused (bad option, unreachable server, a plan that would clip), because a
#: calibration loop wants to tell "the room is wrong" from "I typed it wrong".
RESULT_FAILED_EXIT = 1
#: Exit code of a command that refused to act: a bad option, an unreachable server, or a
#: deliberate policy refusal such as ADR 0004's write gate.  It was already what ``main``
#: returned for a :class:`~minirew.errors.MinirewError`; naming it is so that the device
#: commands can refuse *with a payload to show* rather than raising past the handler.
RESULT_REFUSED_EXIT = 2

#: What ``xml diff`` suppresses unless told otherwise, for the help text.
DEFAULT_IGNORE_TEXT = ", ".join(DEFAULT_IGNORE)

#: Commands that run against *this* box even when ``--remote``/``$MINIREW_REMOTE`` names a
#: server, because the question they answer is about the machine they were typed on.
#: ``doctor`` is the only one: it audits the local install, the local sound card and the
#: local store, and probes the named control API as one of its checks rather than becoming
#: a client of it.
LOCAL_ALWAYS: frozenset[str] = frozenset({"doctor"})
#: How many seconds a doctor probe waits - the daemon, the control API and the hook script
#: each get this, so ``doctor`` stays a reflex rather than a timeout parade.
DOCTOR_TIMEOUT_S = 5.0

#: Scaffold stubs and the promise each one makes (kept in sync with the epic).
#: Nothing is scaffolded right now: ``report``, ``xml`` and ``optimize`` graduated in
#: ``mini-lu3.6``/``mini-yyl.4``/``mini-yyl.5`` and ``serve`` in ``mini-pep.1``.  The stub
#: machinery below stays - ``cmd_not_implemented`` is how the next scaffolded command lands,
#: and a caller that tries a stub still gets parseable JSON and a stable exit code.
STUB_COMMANDS: dict[str, str] = {}


def rig_from_config(args: argparse.Namespace) -> Rig | None:
    """The rig the operator's config file describes, or ``None`` if there is no config file.

    This is what makes one file the truth instead of two: ``[audio]``/``[mic]``/``[layout]`` in
    ``minirew.toml`` already describe the box and the speakers, and the server has always resolved
    its rig that way (``server/app.py``). So when a command is not given ``--rig``, it measures the
    room the config names rather than the built-in 5.2 rig - which is what a ``minirew config``
    that says ``UMIK1`` and an ``audio list`` that says ``UMIK-2`` used to look like. A rig file
    still wins the moment it is named, and with no files at all the reference rig keeps a bare
    checkout measurable.
    """
    config = getattr(args, "resolved_config", None)
    if config is None:
        config = load_config(getattr(args, "config", None))
    if config is None or getattr(config, "source_path", None) is None:
        return None
    return config.to_rig()


def _load_rig(path: str | None, args: argparse.Namespace | None = None) -> Rig:
    """Load a rig file, else the rig the config describes, else the built-in reference 5.2 rig.

    A ``--rig`` file is the measurement-only description of the room; the config file adds the
    target curve and the optimiser limits on top of the same device and layout information.
    """
    if path:
        return Rig.load(path)
    if args is not None:
        bridged = rig_from_config(args)
        if bridged is not None:
            return bridged
    return reference_rig()


def profile_directory(root: str | Path) -> Path:
    """Where named profiles live: ``<root>/profiles``, the API's own layout.

    ``minirew serve`` keeps its profiles in exactly this directory (see
    :attr:`minirew.server.settings.ServerSettings.profiles_dir`), so a profile saved by one
    side is readable by the other - which is what lets ``minirew measure --profile home`` and
    ``minirew measure --remote ... --profile home`` mean the same room.
    """
    return Path(root) / "profiles"


def _profile_rig(name: str, root: str | Path) -> Rig:
    """``--profile NAME``: the stored rig ``<root>/profiles/NAME.json`` (``default`` is built in)."""
    text = str(name).strip()
    if not text or text == "default":
        return reference_rig()
    path = profile_directory(root) / f"{text}.json"
    if not path.is_file():
        known = sorted(p.stem for p in profile_directory(root).glob("*.json"))
        raise ConfigError(
            f"no profile {text!r} in {profile_directory(root)}"
            + (f" (stored: {', '.join(known)})" if known else " (no profiles stored yet)")
            + "; `minirew profiles save FILE` stores one"
        )
    return Rig.load(path)


def rig_from_args(args: argparse.Namespace) -> Rig:
    """The rig a command measures with: ``--profile NAME`` beats ``--rig FILE`` beats built-in."""
    profile = getattr(args, "profile", None)
    if profile:
        return _profile_rig(profile, getattr(args, "root", "runs"))
    return _load_rig(getattr(args, "rig", None), args)


def backend_of(args: argparse.Namespace) -> str:
    """The backend name a command runs on, for callers that skipped :func:`main`.

    ``main`` fills this in from the config file; ``build_parser().parse_args()`` users (tests,
    embedding code) get the historical ``fake`` default instead of an ``AttributeError``.
    """
    return str(getattr(args, "backend", None) or "fake")


def channels_from_args(args: argparse.Namespace) -> list[str] | None:
    """``--channel L --channel C`` (the ticket's singular spelling) and ``--channels L C``.

    Both spellings fill one list, because a script written against either must keep working;
    an empty result is ``None`` so the command measures everything enabled.
    """
    names: list[str] = []
    for value in (
        *(getattr(args, "channels", None) or []),
        *(getattr(args, "channel", None) or []),
    ):
        text = str(value).strip()
        if text and text not in names:
            names.append(text)
    return names or None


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
    backend = get_backend(backend_of(args))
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
    # Say which world this is. Listing two `(fake)` devices on a box with a UMIK plugged in is only
    # confusing if you do not know the listing was taken from the simulated rig at all.
    text = f"backend: {backend_of(args)} ({len(devices)} device(s))\n\n{text}"
    # And say what the backend refused to show. This listing is a straight pass-through of what
    # PortAudio enumerated, so a card the kernel bound can be absent from it with nothing on screen
    # to explain why - which is where "my DAC is dead" comes from.
    # Only meaningful about a real card: the simulated backend never lists the machine's cards,
    # so on `--backend fake` every real card would look "missing".
    missing = (
        [] if backend_of(args) == "fake" else unlisted_kernel_cards(devices, kernel_card_names())
    )
    if missing:
        text += (
            "\n\nnote: "
            + str(len(missing))
            + " kernel card(s) the kernel bound but this backend did not list: "
            + ", ".join(missing)
            + ". PortAudio drops a device whose PCM it cannot open, silently. Name whoever has"
            " it (`sudo fuser -v /dev/snd/*`); a holder running as you is a session audio server"
            " - see docs/deployment.md 6.2 for masking it on a measurement box."
        )
    return _emit([d.to_json_dict() for d in devices], args.json, text)


def cmd_measure(args: argparse.Namespace) -> int:
    rig = rig_from_args(args)
    kinds = cli_kinds(args.kinds)
    # A level-only session plays the short probe sweep instead of the rig's long one - the
    # same rule the API applies, shared through minirew.kinds.
    rig = rig_for_kinds(rig, kinds)
    positions = None if not args.positions else args.positions
    session = MeasurementSession(
        rig,
        backend_of(args),
        root=args.root,
        run_id=args.resume or args.run_id,
        resume=bool(args.resume),
        channels=channels_from_args(args),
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
        backend_of(args),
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
            {
                "run_id": session.run_id,
                "kinds": list(kinds),
                "jobs": [job.id for job in session.plan()],
            },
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
        text += f"\n\nresume with: minirew measure --rig {args.rig or '<rig>'} --backend {backend_of(args)} --resume {report.run_id}"
    payload = report.to_json_dict()
    payload["kinds"] = list(kinds)
    # The QC verdicts of the run that just finished, on disk as verdicts.json and in the
    # answer: this is what `--fail-on-qc` (and a shell loop) gates on.
    if report.counts.get("done"):
        verdicts = _qc_read(session.store)
        payload["qc"] = verdicts["checks"]
        payload["qc_ok"] = verdicts["ok"]
        text += _qc_note(verdicts, allowed=_allow_list(args))
    _emit(payload, args.json, text)
    if not report.ok:
        return RESULT_FAILED_EXIT
    if args.fail_on_qc and not payload.get("qc_ok", True):
        return RESULT_FAILED_EXIT
    return 0


def _require_run(
    args: argparse.Namespace, run_id: str | None = None
) -> tuple[MeasurementStore, Rig]:
    store = MeasurementStore.open(args.root, run_id or args.run_id)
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
    store, _ = _require_run(args, run_id=_run_id_of(args))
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
        {
            "run_id": _run_id_of(args),
            "root": str(args.root),
            "jobs": [s.to_json_dict() for s in states.values()],
        },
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
    if getattr(args, "rew_out", None):
        # The way out of the loop the import opened (mini-lu3.9): a merged minirew curve,
        # written in the format REW reads, so an operator can plot it or feed MSO without
        # re-measuring.  Same codec, opposite direction.
        from .parsers.importers import write_rew_export

        directory = Path(args.rew_out)
        written: list[Path] = []
        for item in merged:
            written.append(
                write_rew_export(
                    directory / f"{item.channel}.rew-measurement.txt",
                    item.transfer,
                    name=f"{item.channel} merged ({store.run_id})",
                    smoothing=args.smoothing,
                )
            )
        text += "\n\nREW exports:\n" + "\n".join(f"  {path}" for path in written)
    return _emit([m.to_json_dict() for m in merged], args.json, text)


def cmd_identify(args: argparse.Namespace) -> int:
    rig = _load_rig(args.rig, args)
    assistant = IdentificationAssistant(
        rig,
        backend_of(args),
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
    backend: Any = backend_of(args)
    if args.self_test or backend == "fake":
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
    from_config = args.rig is None
    rig = _load_rig(args.rig, args)
    if args.out:
        rig.save(args.out)
        if from_config:
            config = getattr(args, "resolved_config", None)
            source = getattr(config, "source_path", None)
            print(f"wrote {args.out} (seeded from {source or 'the built-in reference rig'})")
            if source is not None:
                print(
                    "edit this file from here: a named rig file is what a local measure reads for"
                    " the devices, the mic and the layout"
                )
        else:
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
# doctor: is this box ready to measure (mini-hv3.2)
#
# The checks themselves are in :mod:`minirew.setup_checks`, one small function each; this is
# the part that resolves the same config/rig/backend a real command would use, prints the
# table, and turns the statuses into an exit code. The contract is that it always answers:
# a check that cannot run on this machine says ``skip`` and says what would have made it run.
# ---------------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace) -> int:
    """``minirew doctor``: one command that says whether this box is ready to measure.

    One row per check with a reason and, where there is one, the command that fixes it; exit
    ``1`` if anything failed so a shell loop or a CI job can gate on it, and exit ``1`` on
    warnings too with ``--strict``.  With ``--remote``/``$MINIREW_REMOTE`` set it still audits
    *this* box and probes the named control API as one of its rows (see
    :data:`LOCAL_ALWAYS`).
    """
    wanted = [str(name) for name in (args.only or [])]
    missing = unknown_checks(wanted)
    if missing:
        raise ConfigError(
            f"doctor has no check {', '.join(missing)}; it runs: " + ", ".join(CHECK_NAMES)
        )
    if args.list_checks:
        summaries = check_summaries()
        rows = [[name, text] for name, text in summaries.items()]
        return _emit(
            {"checks": summaries},
            args.json,
            format_table(["check", "what it asks"], rows, align="<<"),
        )
    config, config_error = resolve_config(args.config)
    timeout = timeout_of(args) if getattr(args, "timeout", None) else DOCTOR_TIMEOUT_S
    context = DoctorContext(
        config=config,
        config_error=config_error,
        config_source=describe_config_source(args.config),
        backend=backend_of(args),
        rig_path=str(args.rig or ""),
        profile=str(args.profile or ""),
        runs_root=str(args.root or ""),
        remote_url=remote_url_of(args),
        token=str(getattr(args, "token", None) or ""),
        timeout_s=float(timeout),
        strict=bool(args.strict),
    )
    report = run_checks(context, only=wanted)
    text = (
        f"minirew {__version__} doctor - backend {context.backend}, rig from"
        f" {context.rig_source()}\n\n{report.table()}\n\n{report.summary()}"
    )
    if report.warnings and not args.strict:
        text += (
            f"\n        {len(report.warnings)} warning(s) did not stop the run; --strict makes them"
            " stop it"
        )
    elif report.strict and report.warnings:
        text += "\n        --strict: a warning counts as a failure here"
    return _emit_as(report.to_dict(), args.json, text, report.exit_code)


# ---------------------------------------------------------------------------------
# quality checks: the verdict table, locally and over --remote (mini-pep.6)
#
# The rules are not here: they are :mod:`minirew.server.quality`, the one place that decides
# whether a sweep is usable, shared by the SSE event, the run journal, the plot endpoint and
# `GET /api/quality-checks`.  These functions read the rows, print them, and turn them into an
# exit code - which is the whole point of the ticket: a shell loop needs a verdict, not a
# table to eyeball.
# ---------------------------------------------------------------------------------


def _qc_module() -> Any:
    """The QC rules, imported lazily (``minirew.server.quality`` needs no web framework)."""
    from .server import quality

    return quality


def _allow_list(args: argparse.Namespace) -> list[str]:
    """``--allow off-level --allow skipped`` (repeatable, comma-separated) as a list."""
    allowed: list[str] = []
    for value in getattr(args, "allow", None) or []:
        allowed += [part.strip() for part in str(value).split(",") if part.strip()]
    return allowed


def _qc_read(store: MeasurementStore, *, write: bool = True) -> dict[str, Any]:
    """One run's QC table, refreshed on disk as ``verdicts.json`` (the API's shape)."""
    quality = _qc_module()
    rows = quality.qc_rows_for(store)
    if write:
        quality.write_verdicts(store.path, store.run_id, rows)
    summary = quality.qc_summary(rows)
    return {
        "run_id": store.run_id,
        "count": len(rows),
        "checks": rows,
        "ok": summary["ok"],
        "counts": summary["counts"],
        "failed": summary["failed"],
    }


def _qc_gate(result: dict[str, Any], allowed: Sequence[str]) -> dict[str, Any]:
    """Re-apply the operator's exemptions to rows already read (``--allow off-level``)."""
    return _qc_module().qc_summary(result["checks"], allowed=allowed) | {"checks": result["checks"]}


def _qc_table(rows: Sequence[Mapping[str, Any]], *, only_bad: bool = False) -> str:
    """The verdict table: one row per job, with the advice the API sends with it."""
    keep = [
        row
        for row in rows
        if not only_bad or str(row.get("verdict") or "ok") not in ("ok", "pending")
    ]
    table = format_table(
        [
            "channel",
            "position",
            "verdict",
            "spl",
            "target",
            "err",
            "peak",
            "snr",
            "noise",
            "note",
        ],
        [
            [
                row.get("channel") or "",
                row.get("position") or "",
                row.get("verdict") or "",
                _num(row.get("spl_db")),
                _num(row.get("target_db")),
                _num(row.get("error_db"), signed=True),
                _num(row.get("peak_dbfs")),
                _num(row.get("snr_db")),
                _num(row.get("noise_floor_dbfs")),
                row.get("note") or row.get("error") or "",
            ]
            for row in keep
        ],
        align="<<<>>>>>>>><",
    )
    if not keep:
        return "no jobs in this run" if not rows else "every check passed"
    return table


def _num(value: Any, *, signed: bool = False) -> str:
    """A number for the table, or an em-dash-shaped blank for "not measured"."""
    if value is None:
        return "-"
    try:
        return f"{float(value):+.1f}" if signed else f"{float(value):.1f}"
    except (TypeError, ValueError):
        return str(value)


def _qc_note(result: dict[str, Any], *, allowed: Sequence[str] = ()) -> str:
    """The QC lines appended to a run's own output (``minirew measure``), or ``''`` when clean."""
    gate = _qc_gate(result, allowed)
    counts = ", ".join(f"{name}={n}" for name, n in sorted(gate["counts"].items()) if n)
    if gate["ok"]:
        return f"\n\nquality: ok ({counts})"
    lines = [f"quality: FAILED ({counts})"]
    lines += [f"  {row['job']} {row['verdict']}: {row['note']}" for row in gate["failed"][:20]]
    return "\n\n" + "\n".join(lines)


def _run_id_of(args: argparse.Namespace) -> str:
    """A stored run to read: ``--run-id`` locally, ``--session`` as the API spells it."""
    run_id = getattr(args, "run_id", None) or getattr(args, "session", None)
    if not run_id:
        raise ConfigError(
            "needs a run: --run-id ID (or --session ID, the API's word for the same thing)"
        )
    return str(run_id)


def cmd_quality_checks(args: argparse.Namespace) -> int:
    """``minirew quality-checks``: pass or fail a run on its QC verdicts.

    Reads what is on disk (each job's ``meta.json``, falling back to ``levels.csv`` and the
    journal) and exits ``1`` unless every verdict is ``ok`` - the gate a calibration loop
    watches.  ``--allow`` exempts verdicts the operator accepts on purpose.
    """
    store = MeasurementStore.open(args.root, _run_id_of(args))
    result = _qc_read(store, write=not args.no_write)
    gate = _qc_gate(result, _allow_list(args))
    payload = {**result, "ok": gate["ok"], "counts": gate["counts"], "failed": gate["failed"]}
    text = _qc_table(result["checks"], only_bad=args.only_bad) + "\n\n" + _qc_note(result).strip()
    return _emit_as(payload, args.json, text, 0 if gate["ok"] else RESULT_FAILED_EXIT)


# ---------------------------------------------------------------------------------
# audio: what is attached, and does the loop work
# ---------------------------------------------------------------------------------


def cmd_audio_list(args: argparse.Namespace) -> int:
    """``minirew audio list``: the devices the backend sees (``minirew devices`` by its group name)."""
    return cmd_devices(args)


def cmd_audio_probe(args: argparse.Namespace) -> int:
    """``minirew audio probe``: the audio path, end to end, before you trust a measurement.

    Same engine as ``minirew smoke`` (backend opens, the UMIK-2 answers, the loopback timing
    is sane, each output's sweep comes back), under the name the ticket uses and with the same
    ``--json``/exit-code contract: ``0`` probed clean, ``1`` something is wrong with the path.
    """
    rig = rig_from_args(args)
    backend: Any = backend_of(args)
    if args.self_test or backend == "fake":
        backend = fake_backend_for(rig)
    report = run_smoke(
        backend=backend,
        rig=rig,
        output_device=args.output,
        input_device=args.input,
        level_dbfs=args.level,
        channels=channels_from_args(args),
        quick_sweep=not args.full_sweep,
    )
    text = f"{report.summary()}\n\n{report.table()}"
    if report.latency_ms is not None:
        text += (
            "\n\nround trip "
            f"{report.latency_ms:.2f} ms; rig file entry: input_latency_correction_s = "
            f"{report.latency_ms / 1000.0:.6f}"
        )
    failures = [check for check in report.checks if not check.ok and not check.skipped]
    text += f"\n\n{'FAIL' if failures else 'PASS'}: audio probe on {report.backend or 'no backend'}"
    if failures:
        text += " - " + "; ".join(f"{c.name}: {c.detail}" for c in failures)
    _emit(report.to_json_dict(), args.json, text)
    return 0 if report.ok else RESULT_FAILED_EXIT


# ---------------------------------------------------------------------------------
# sessions and profiles: the two things the API keeps that the CLI can also keep
# ---------------------------------------------------------------------------------


def cmd_sessions(args: argparse.Namespace) -> int:
    """``minirew sessions``: every run in the store, newest last (``--cancel`` stops a live one)."""
    if args.cancel:
        raise ConfigError(
            "`minirew sessions --cancel` needs --remote: a local run is a foreground process, "
            "so stop it with Ctrl-C (and resume it with --resume); only a session started over "
            "the API has something to cancel out of band"
        )
    root = Path(args.root)
    rows: list[dict[str, Any]] = []
    for directory in (
        sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []
    ):
        if not (directory / "manifest.json").is_file():
            continue
        store = MeasurementStore.open(root, directory.name)
        states = list(store.load_state().values())
        counts: dict[str, int] = {}
        for state in states:
            counts[state.status] = counts.get(state.status, 0) + 1
        rows.append(
            {
                "run_id": directory.name,
                "created_at": store.manifest().get("created_at"),
                "backend": store.manifest().get("backend"),
                "jobs_total": len(states),
                "counts": counts,
                "directory": str(directory),
                "url": f"/api/sessions/{directory.name}",
            }
        )
    rows.sort(key=lambda row: str(row.get("created_at") or ""))
    text = format_table(
        ["run id", "created", "backend", "jobs", "counts"],
        [
            [
                row["run_id"],
                row.get("created_at") or "",
                row.get("backend") or "",
                row["jobs_total"],
                ", ".join(f"{k}={v}" for k, v in sorted(row["counts"].items())),
            ]
            for row in rows
        ],
        align="<<<<<",
    )
    if not rows:
        text = f"no sessions in {root}"
    return _emit({"sessions": rows, "count": len(rows), "root": str(root)}, args.json, text)


def cmd_profiles(args: argparse.Namespace) -> int:
    """``minirew profiles``: the rig profiles in the store, without a server.

    ``list``/``show``/``save``/``delete`` over ``<root>/profiles/*.json`` - the same directory
    and the same documents ``GET/POST/DELETE /api/profiles`` uses, so a profile saved here is
    the profile ``minirew measure --profile NAME`` (locally or over ``--remote``) measures.
    """
    directory = profile_directory(args.root)
    action = args.profile_command
    names = sorted(path.stem for path in directory.glob("*.json")) if directory.is_dir() else []
    if action == "list":
        rows = [["default", "(built-in reference rig)"]] + [
            [name, str(profile_directory(args.root) / f"{name}.json")] for name in names
        ]
        payload = {
            "profiles": [{"name": "default", "path": None}]
            + [
                {"name": name, "path": str(profile_directory(args.root) / f"{name}.json")}
                for name in names
            ]
        }
        return _emit(payload, args.json, format_table(["profile", "file"], rows, align="<<"))
    if not getattr(args, "name", None):
        raise ConfigError(f"profiles {action} needs a profile name")
    path = directory / f"{args.name}.json"
    if action == "show":
        rig = _profile_rig(args.name, args.root) if args.name != "default" else reference_rig()
        return _emit(rig.to_json_dict(), args.json, rig.summary())
    if action == "save":
        if not args.file:
            raise ConfigError(
                "profiles save needs a rig file: minirew profiles save FILE --name NAME"
            )
        source = Rig.load(args.file)
        name = args.name or source.name or "profile"
        if name == "default":
            raise ConfigError("'default' is the built-in rig and cannot be overwritten")
        directory.mkdir(parents=True, exist_ok=True)
        saved = directory / f"{name}.json"
        source.save(saved)
        saved_document = {"name": name, "path": str(saved), "channels": len(source.channels)}
        return _emit(saved_document, args.json, f"saved profile {name} to {saved}")
    if action == "delete":
        if not path.is_file():
            raise ConfigError(f"no profile {args.name!r} in {directory}")
        path.unlink()
        return _emit(
            {"name": args.name, "deleted": True}, args.json, f"deleted profile {args.name}"
        )
    raise ConfigError(f"unknown profiles subcommand {action!r}")


# ---------------------------------------------------------------------------------
# history: the store's own command (``mini-pep.4``)
#
# Everything the API can list, delete, annotate, diff and prune, from a shell - on the local
# directories or over ``--remote``, with the same JSON either way.  The reason this is not
# "just use curl" is the same reason `minirew sessions` exists: the operator standing in front
# of the rig has a shell and a deadline, and a prune that only exists behind an HTTPS call is
# a prune that happens by hand at midnight.
# ---------------------------------------------------------------------------------


def history_store_for(args: argparse.Namespace) -> Any:
    """The store for ``--root``/``--data-dir`` (imported lazily: no fastapi, no sqlite cost up front)."""
    from .history import HistoryStore, StoreRoots

    roots = StoreRoots.resolve(
        root=getattr(args, "root", None) or None, data_dir=getattr(args, "data_dir", None) or None
    )
    return HistoryStore(roots)


def history_rows(args: argparse.Namespace) -> list[dict[str, Any]]:
    """The listing as plain rows, whether it came from the local store or from a server."""
    if remote_url_of(args):
        client = remote_client(args)
        payload = client.get("/api/history", **_history_query(args))
        return list(payload.get("entries") or [])
    store = history_store_for(args)
    return [
        entry.to_json_dict()
        for entry in store.rows(
            getattr(args, "kind", None),
            since=getattr(args, "since", None),
            until=getattr(args, "until", None),
            search=getattr(args, "search", None),
            limit=getattr(args, "limit", None),
        )
    ]


def _history_query(args: argparse.Namespace) -> dict[str, Any]:
    return {
        key: value
        for key, value in {
            "kind": getattr(args, "kind", None),
            "since": getattr(args, "since", None),
            "until": getattr(args, "until", None),
            "search": getattr(args, "search", None),
            "limit": getattr(args, "limit", None),
        }.items()
        if value is not None
    }


HISTORY_COLUMNS = ["kind", "id", "created", "size", "inputs", "note"]


def history_table(rows: Sequence[Mapping[str, Any]]) -> str:
    """The one table shape ``history list`` prints locally and remotely."""
    return format_table(
        list(HISTORY_COLUMNS),
        [
            [
                str(row.get("kind") or ""),
                str(row.get("id") or ""),
                str(row.get("created_at") or ""),
                f"{int(row.get('size_bytes') or 0) / 1024.0:.0f}k"
                if row.get("size_bytes")
                else "-",
                str(row.get("inputs_hash") or "")[:12] or "-",
                str(row.get("notes") or ""),
            ]
            for row in rows
        ],
        align="<<<<<^",
    )


def cmd_history(args: argparse.Namespace) -> int:
    """``minirew history``: list, show, annotate, diff and prune everything that is stored."""
    action = str(args.history_command)
    if action == "list":
        rows = history_rows(args)
        text = history_table(rows) or "nothing stored yet"
        return _emit(
            {"count": len(rows), "entries": rows},
            args.json,
            text,
        )
    if action == "stats":
        if remote_url_of(args):
            payload = remote_client(args).get("/api/history/stats")
        else:
            payload = history_store_for(args).stats()
        kinds = payload.get("kinds") or {}
        text = format_table(
            ["kind", "count", "size", "first", "last"],
            [
                [
                    kind,
                    str(row.get("count")),
                    f"{int(row.get('size_bytes') or 0) / 1024.0:.0f}k",
                    str(row.get("first_at") or "-"),
                    str(row.get("last_at") or "-"),
                ]
                for kind, row in kinds.items()
            ],
            align="<<>>>",
        )
        header = (
            f"data dir {payload['data_dir']}  (schema v{payload['schema_version']}, "
            f"{payload['total_count']} entries, {payload['total_bytes'] / 1048576.0:.1f} MiB)\n"
            f"runs     {payload['roots']['runs']}"
        )
        return _emit(payload, args.json, f"{header}\n{text}")
    if action == "show":
        kind, ident = str(args.kind), str(args.id)
        if remote_url_of(args):
            payload = remote_client(args).get(f"/api/history/{kind}/{ident}")
        else:
            entry = history_store_for(args).entry(kind, ident)
            payload = entry.to_json_dict()
        return _emit(payload, args.json, str(payload.get("path") or entry_path_text(payload)))
    if action == "note":
        kind, ident = str(args.kind), str(args.id)
        note = "" if args.clear else str(args.note or "")
        if remote_url_of(args):
            payload = remote_client(args).put(f"/api/history/{kind}/{ident}/notes", {"note": note})
        else:
            payload = history_store_for(args).note(kind, ident, note).to_json_dict()
        return _emit(payload, args.json, f"{kind} {ident}: {payload.get('notes') or '(no note)'}")
    if action == "diff":
        return cmd_history_diff(args)
    if action == "prune":
        return cmd_history_prune(args)
    raise ConfigError(f"unknown history subcommand {action!r}")


def entry_path_text(payload: Mapping[str, Any]) -> str:
    """One line about an entry for the text output (kind, when, and the note)."""
    return (
        f"{payload.get('kind')} {payload.get('id')}  {payload.get('created_at')}"
        f"  inputs {(payload.get('inputs_hash') or '')[:12]}\n"
        f"note: {payload.get('notes') or '(none)'}"
    )


def cmd_history_diff(args: argparse.Namespace) -> int:
    """``minirew history diff LEFT RIGHT``: what changed between two sessions or two plans."""
    kind = str(getattr(args, "kind", None) or "session")
    if kind not in ("session", "plan"):
        raise ConfigError("history diff compares a session or a plan (default: session)")
    if remote_url_of(args):
        payload = remote_client(args).get(
            "/api/history/diff",
            kind=kind,
            left=args.left,
            right=args.right,
            **({"band": args.band} if args.band else {}),
        )
    else:
        if kind == "session":
            left, right = _local_run(args, args.left), _local_run(args, args.right)
            payload = compare_sessions(left, right, band=args.band or "1/6")
        else:
            left = _local_plan(args, args.left)
            right = _local_plan(args, args.right)
            payload = compare_plans(left, right)
    text = (
        session_diff_table(payload, only_changed=bool(args.only_changed))
        if kind == "session"
        else plan_diff_table(payload)
    )
    summary = payload.get("summary") or {}
    head = (
        f"{kind} {args.left} -> {args.right}: {summary.get('verdict')}"
        f" ({', '.join(f'{k}={v}' for k, v in (summary.get('counts') or {}).items() if v)})"
    )
    code = 0
    if args.fail_on_change and str(summary.get("verdict") or "same") != "same":
        code = RESULT_FAILED_EXIT
    return _emit_as(payload, args.json, f"{head}\n{text}", code)


def _local_run(args: argparse.Namespace, run_id: str) -> Path:
    root = Path(getattr(args, "root", None) or "runs")
    directory = root / run_id
    if not (directory / "manifest.json").is_file():
        raise ConfigError(f"no session {run_id!r} in {root} (see `minirew sessions`)")
    return directory


def _local_plan(args: argparse.Namespace, plan_id: str) -> Path:
    root = Path(getattr(args, "root", None) or "runs")
    directory = root / "plans" / plan_id
    if not (directory / "plan.json").is_file():
        raise ConfigError(f"no plan {plan_id!r} in {root / 'plans'} (see `minirew optimize`)")
    return directory


def history_policy_args(args: argparse.Namespace) -> dict[str, Any]:
    """The retention policy as a mapping (shared by the local and remote prune paths)."""
    return {
        "keep_last": int(args.keep_last),
        "keep_days": None if not args.keep_days else int(args.keep_days),
        "kinds": list(args.kinds) if args.kinds else None,
        "protect_noted": not args.no_protect_noted,
        "protect_referenced": not args.no_protect_referenced,
        "protect_unfinished": not args.no_protect_unfinished,
        "dry_run": not bool(args.apply),
        "force": bool(args.force),
    }


def cmd_history_prune(args: argparse.Namespace) -> int:
    """``minirew history prune``: apply the retention policy (a dry run unless ``--apply``)."""
    policy = history_policy_args(args)
    if remote_url_of(args):
        payload = remote_client(args).post("/api/history/prune", policy)
    else:
        store = history_store_for(args)
        plan = store.prune(
            RetentionPolicy.from_mapping(policy),
            dry_run=bool(policy["dry_run"]),
            force=bool(policy["force"]),
        )
        payload = plan.as_dict()
    rows = payload.get("prune") or []
    deleted = payload.get("deleted") or []
    failed = payload.get("failed") or []
    text = "\n".join(
        [
            f"{policy['keep_last']} kept per kind"
            + (f", up to {policy['keep_days']} days old" if policy["keep_days"] else "")
            + (
                f": would delete {len(rows)} entries"
                f" ({int(payload.get('size_bytes') or 0) / 1048576.0:.1f} MiB)"
                if policy["dry_run"]
                else f": deleted {len(deleted)} entries"
                + (f", refused {len(failed)}" if failed else "")
            ),
            history_table(rows) if rows else "nothing to delete",
        ]
        + [f"  refused {row['kind']} {row['id']}: {row['error']}" for row in failed]
    )
    return _emit(payload, args.json, text)


def remote_history(args: argparse.Namespace, client: RemoteClient) -> int:
    """``--remote`` history: the same commands against a running server."""
    return cmd_history(args)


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
    policy = limits.headroom
    overrides = {
        "mode": getattr(args, "headroom_mode", None),
        "margin_db": getattr(args, "headroom_margin", None),
        "refuse_margin_db": getattr(args, "headroom_refuse_margin", None),
    }
    if any(value is not None for value in overrides.values()):
        limits = replace(limits, headroom=replace_policy(policy, **overrides))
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


def cmd_device_probe(args: argparse.Namespace) -> int:
    """``minirew device probe``: what is on the minidsp-rs daemon, and what it can be driven as.

    A read, always: one ``GET /devices`` and nothing else (ADR 0004 Decision 3).  The value it adds
    over ``minidsp probe`` is the verdict - the difference between a working session and an
    afternoon of wondering why nothing changed.  ``32 / 115`` is a Flex HTx and upstream's own table
    matches it, so nothing needs forcing; ``32 / 113`` is the same box on older firmware and does;
    ``31 / 113`` is a Flex HT, ``Generic`` to upstream, and comes with the ``--force-kind`` remedy and
    its three limits spelled out.  Exits ``1`` when the daemon is unreachable or holds no
    Flex-HT-family box, so a script can branch on it.
    """
    report = probe(DaemonClient.connect(args.url))
    return _emit_as(
        report.to_mapping(), args.json, report.text(), 0 if report.ok else RESULT_FAILED_EXIT
    )


def cmd_device_push(args: argparse.Namespace) -> int:
    """``minirew device push``: a write plan as the daemon would receive it - and no further.

    The plan goes through the same :func:`~minirew.minidsp.config_write.apply_plan` that
    ``minirew xml write`` uses, so every ADR 0002 refusal (the head-room budget, the slot count, the
    frequency/Q/gain ranges) is paid here too: a live push is the preset in another encoding, never a
    plan that skipped its checks.  ``--dry-run`` is the default and ``--apply`` refuses with exit 2
    until the hardware checklist of ADR 0004 has been run, because a write is the one act in this
    pipeline that can be heard.
    """
    config = load_config(args.config) if getattr(args, "config", None) else AppConfig()
    push = push_for_command(
        template=args.template,
        plan=args.plan,
        config=config,
        daemon_url=args.url,
        device_index=args.device_index,
    )
    if args.apply:
        apply_push(DaemonClient.connect(args.url), push)
    if args.out:
        Path(args.out).write_text(dumps(push.as_mapping(), indent=2) + "\n", encoding="utf-8")
    return _emit(push.as_mapping(), args.json, push.text())


# ---------------------------------------------------------------------------------
# device status / preset / source / master / label: the on-device controls (mini-pep.7)
#
# The same five intents as ``/api/device``, straight to the daemon: the phone gets the console and
# the operator with a shell gets these, and neither is a second implementation - both go through
# :mod:`minirew.device_control`.  Writes are gated by the same constant ``device push`` obeys, and a
# refusal prints the body it would have sent plus the upstream command that says the same thing.
#
# Nothing here renumbers the box either.  The preset number ``status`` prints is the number
# ``preset`` takes, because a tool that quietly added 1 to a device index is a tool nobody can
# script twice.
# ---------------------------------------------------------------------------------


def _device_book(args: argparse.Namespace) -> Any:
    """The operator's book of names, from ``--data-dir`` (the store ``history`` reads)."""
    from .device_control import DeviceBook
    from .history import StoreRoots

    roots = StoreRoots.resolve(
        root=getattr(args, "root", None) or None,
        data_dir=getattr(args, "data_dir", None) or None,
    )
    return DeviceBook(roots.data.root)


def _refused_to_write(exc: BaseException, plan: Any) -> int:
    """One refusal line on stderr, plus what would have been sent (exit 2, like every refusal here)."""
    print(f"minirew: {type(exc).__name__}: {exc}", file=sys.stderr)
    if plan is not None and getattr(plan, "body", None):
        print(f"  would POST {plan.endpoint}: {dumps(plan.body)}", file=sys.stderr)
        for command in plan.cli_commands:
            print(f"  or run:      {command}", file=sys.stderr)
    return RESULT_REFUSED_EXIT


def cmd_device_status(args: argparse.Namespace) -> int:
    """``minirew device status``: what the box says about itself right now.

    A read, like ``probe`` - and the honest half of what a remote control can know: master gain,
    master mute, the active preset and the active source are the four things upstream says stay
    visible after a change, so they are what this prints.  Per-output state is not readable over
    this transport at all (ADR 0004); ``minirew xml inspect`` prints it from the file that holds it.
    Exits ``1`` when the daemon is unreachable or has no such device, so a script can branch on it.
    """
    report = read_status(DaemonClient.connect(args.url), args.device_index)
    return _emit_as(
        report.to_mapping(), args.json, report.text(), 0 if report.ok else RESULT_FAILED_EXIT
    )


def cmd_device_preset(args: argparse.Namespace) -> int:
    """``minirew device preset``: list the slots, name one, or recall one.

    Naming is a local write - the box knows its presets by number and nothing else - so it works
    whatever the gate says.  Recalling is a device write and is gated like any other, and the
    refusal carries the ``minidsp config N`` line that does it today.
    """
    book = _device_book(args)
    if args.preset_of_record:
        book.set_preset(args.preset_of_record)
        return _emit(
            {"preset": args.preset_of_record},
            args.json,
            f"preset of record: {args.preset_of_record}",
        )
    if args.slot is None or args.name is not None:
        report = read_status(DaemonClient.connect(args.url), args.device_index)
        names = book.slot_names()
        active = None if report.master is None else report.master.preset
        if args.slot is not None and args.name is not None:
            result = book.name_slot(args.slot, args.name)
            return _emit(
                result, args.json, f"slot {result['slot']}: {result['name'] or '(unnamed)'}"
            )
        slots = sorted(set(names) | ({active} if active is not None else set()))
        rows = [["*" if slot == active else "", slot, names.get(slot) or ""] for slot in slots]
        text = (
            format_table(["", "preset", "name"], rows, align="^^<")
            if rows
            else "no preset slots named yet (and the daemon reported no active preset)"
        )
        payload = {
            "active": active,
            "slots": [{"slot": slot, "name": names.get(slot)} for slot in slots],
            "daemon_url": report.daemon_url,
            "reachable": report.error is None,
            "error": report.error,
            "writes_enabled": WRITES_ENABLED,
            "book": book.describe(),
        }
        return _emit_as(payload, args.json, text, 0 if report.error is None else RESULT_FAILED_EXIT)
    try:
        plan = build_preset_select(int(args.slot), daemon_url=resolve_daemon_url(args.url))
    except ValueError as exc:  # a slot outside the daemon's u8, say
        raise ConfigError(str(exc)) from exc
    try:
        apply_control(DaemonClient.connect(args.url), plan)
    except DeviceWriteGated as exc:
        return _refused_to_write(exc, plan)
    return _emit(plan.as_mapping(), args.json, plan.text())


def cmd_device_source(args: argparse.Namespace) -> int:
    """``minirew device source``: what input is live, what this box can switch to, or switch it.

    The list is upstream's own table for this box's ``hw_id`` - which for a Flex HT is *no* table,
    so the command says why instead of offering names that would write ``0`` and call it success.
    """
    client = DaemonClient.connect(args.url)
    report = read_status(client, args.device_index)
    sources = report.sources or {}
    if args.name is None:
        payload = {**sources, "daemon_url": report.daemon_url, "error": report.error}
        lines = [f"active  {payload.get('active') or 'unreported'}"]
        if sources.get("selectable"):
            lines.append("offers  " + ", ".join(str(name) for name in sources["selectable"]))
        else:
            lines.append("cannot  " + str(sources.get("reason") or "this box has no source table"))
        return _emit_as(
            payload, args.json, "\n".join(lines), 0 if report.error is None else RESULT_FAILED_EXIT
        )
    plan = build_source_select(
        args.name, None if report.device is None else report.device.identity, daemon_url=client.url
    )
    try:
        apply_control(client, plan, device=report.device)
    except DeviceWriteGated as exc:
        return _refused_to_write(exc, plan)
    return _emit(plan.as_mapping(), args.json, plan.text())


def cmd_device_master(args: argparse.Namespace) -> int:
    """``minirew device master``: the master volume and mute (gated, like every live write)."""
    mute: bool | None = True if args.mute else (False if args.unmute else None)
    if args.gain is None and mute is None:
        raise ConfigError("nothing to do: --gain DB, --mute or --unmute")
    try:
        gain = None if args.gain is None else float(args.gain)
    except ValueError as exc:
        raise ConfigError(f"--gain wants a number of dB, got {args.gain!r}") from exc
    try:
        plan = build_master_change(gain_db=gain, mute=mute, daemon_url=resolve_daemon_url(args.url))
    except ValueError as exc:  # outside the daemon's -127..0, mostly
        raise ConfigError(str(exc)) from exc
    try:
        apply_control(DaemonClient.connect(args.url), plan)
    except DeviceWriteGated as exc:
        return _refused_to_write(exc, plan)
    return _emit(plan.as_mapping(), args.json, plan.text())


def cmd_device_label(args: argparse.Namespace) -> int:
    """``minirew device label``: the preset's sixteen names, read or renamed.

    A rename is a new *version* of the stored preset, with a note saying what was renamed - not a
    device write: the daemon's config body has no label field, so a name reaches the box when the
    file is loaded, exactly as it does through the desktop app.  That is why this is the one device
    command that needs no daemon, no gate and no permissions, and why renaming a label cannot make
    the room louder.
    """
    store = history_store_for(args)
    book = _device_book(args)
    name = args.preset or book.preset_name
    if not name:
        known = store.presets.names()
        if len(known) == 1:
            name = known[0]
        else:
            listed = (
                ", ".join(known)
                if known
                else ("none - store one with `minirew history` or POST /api/history/preset")
            )
            raise ConfigError(f"which preset? pass --preset NAME (stored: {listed})")
    parsed = _label_pairs(args.set or [])
    if not parsed:
        detail = store.presets.detail(name)
        text = store.presets.path_for(name, args.version).read_text(encoding="utf-8")
        config = config_io.loads(text.encode("utf-8"), source=name)
        rows = [[f"Input{n}", label] for n, label in enumerate(config.input_labels, 1)] + [
            [f"Output{n}", label] for n, label in enumerate(config.output_labels, 1)
        ]
        payload = {
            "preset": name,
            "version": detail.get("latest"),
            "input": list(config.input_labels),
            "output": list(config.output_labels),
        }
        table = format_table(["label", "text"], rows, align="<<")
        return _emit(payload, args.json, f"{name} v{detail.get('latest')}\n{table}")
    result = store.presets.set_labels(
        name,
        inputs=parsed.get("input"),
        outputs=parsed.get("output"),
        version=args.version,
        notes=args.note,
    )
    book.set_preset(name)
    if result["changed"]:
        text = "\n".join(
            f"{row['name']}: {row['old'] or '(empty)'} -> {row['new']}" for row in result["changed"]
        )
        text += f"\n{result['name']} v{result['version']} written"
    else:
        text = f"{name}: nothing to rename"
    return _emit(result, args.json, text)


_LABEL_SET_RE = re.compile(r"\s*([A-Za-z]+)?[ _-]*(\d+)\s*$")


def _label_pairs(pairs: list[str]) -> dict[str, dict[int, str]]:
    """``Output3=LFE`` (or ``in 3=LFE``, or a bare ``3=LFE`` for an output) to ``{"output": {3: ...}}``.

    The one bit of parsing kept here rather than in the codec, because the spelling is a CLI
    convenience: what the codec insists on is a kind and a port, and it says so in its own words
    when this hands it something odd.
    """
    out: dict[str, dict[int, str]] = {}
    for pair in pairs:
        left, sep, right = pair.partition("=")
        match = _LABEL_SET_RE.fullmatch(left) if sep else None
        if match is None:
            raise ConfigError(
                f"--set wants NAME=TEXT like `Output3=LFE` or `Input1=L-Front`, got {pair!r}"
            )
        kind = (match.group(1) or "out").strip().lower()
        if kind in ("i", "in", "input"):
            kind = "input"
        elif kind in ("o", "out", "output"):
            kind = "output"
        else:
            raise ConfigError(f"--set: {pair!r} - a label is an Input or an Output of the Flex HT")
        port = int(match.group(2))
        if not 1 <= port <= 8:
            raise ConfigError(f"--set: {pair!r} - a Flex HT has ports 1..8")
        out.setdefault(kind, {})[port] = right
    return out


# ---------------------------------------------------------------------------------
# optimize / report: the plan and its four artefacts (mini-lu3.6)
# ---------------------------------------------------------------------------------


def _session_dir(args: argparse.Namespace) -> Path:
    """Where the plan is built from: ``--session DIR``, or ``--root``/``--run-id``.

    The ticket's spelling is ``--session DIR`` and it is kept: one flag, one directory, no
    guessing.  ``--root``/``--run-id`` stay working because that is how every other run
    subcommand names a run, and a flag that used to parse must not start failing.
    """
    session = getattr(args, "session", None)
    if session:
        return Path(session)
    run_id = getattr(args, "run_id", None)
    if not run_id:
        raise ConfigError("needs a session: --session <run directory> (or --root and --run-id)")
    return Path(getattr(args, "root", "runs")) / str(run_id)


def _plan_out(args: argparse.Namespace, session: Path) -> Path:
    """Where the artefacts go: ``--out``, else ``plan-<run>`` next to the current directory.

    Deliberately not inside the session directory: the plan hashes every file in the session
    it was built from, and an artefact living there would change the fingerprint of its own
    inputs on the next run.
    """
    if getattr(args, "out", None):
        return Path(args.out)
    return Path(f"plan-{session.name}")


def _config_with_overrides(args: argparse.Namespace) -> AppConfig:
    """The config file, with the command-line overrides the optimiser exposes.

    ``--target``, ``--max-filters``, ``--cut-only`` and the frequency band override
    ``[target]``/``[optimizer]``; everything else (headroom, the null rule, the crossover
    corners) comes from the file so a plan is reproducible from the config that is
    committed, not from the shell history that typed the command.  These are the same
    constraints ``POST /api/optimize`` accepts, so a local plan and a remote one under the
    same flags are the same plan (``mini-pep.6``).
    """
    config = load_config(args.config) if getattr(args, "config", None) else AppConfig()
    target = getattr(args, "target", None)
    if target:
        path = Path(target)
        update = {"kind": "file", "path": str(path)} if path.is_file() else {"kind": str(target)}
        config = config.model_copy(update={"target": config.target.model_copy(update=update)})
    optimizer: dict[str, Any] = {}
    max_filters = getattr(args, "max_filters", None)
    if max_filters:
        optimizer["max_filters_per_output"] = int(max_filters)
    cut_only = getattr(args, "cut_only", None)
    if cut_only is not None:
        optimizer["cut_only"] = bool(cut_only)
    for flag, field in (
        ("min_frequency", "min_frequency_hz"),
        ("max_frequency", "max_frequency_hz"),
    ):
        value = getattr(args, flag, None)
        if value is not None:
            optimizer[field] = float(value)
    if optimizer:
        config = config.model_copy(
            update={"optimizer": config.optimizer.model_copy(update=optimizer)}
        )
    return config


def cmd_optimize(args: argparse.Namespace) -> int:
    """``minirew optimize``: session in, plan + report + REW text + preset out.

    Fully headless (the ticket's acceptance line): the session is read from disk, the report
    is rendered on matplotlib's Agg backend and nothing asks for a terminal.  Refusals are
    :class:`~minirew.errors.MinirewError` values and ``main`` turns them into one line on
    stderr with exit 2 - which includes a plan whose preset would clip, because
    ``config_write`` gets the last word.

    ``--from-rew DIR`` swaps the source for a folder of REW measurement exports
    (``mini-lu3.9``): same engines, same four artefacts, PEQ only, because a REW export is a
    frequency response with no SPL reading and no impulse response in it.
    """
    config = _config_with_overrides(args)
    stamp = _plan_stamp(args.stamp)
    from_rew = getattr(args, "from_rew", None)
    if from_rew:
        # One source per plan. `--from-rew` is a whole source - a folder of files that *is* the
        # session - so a second one next to it is a contradiction, not a precedence: refusing is
        # cheaper than letting an operator's stale --session (or MINIREW_REMOTE in the shell) sit
        # under a plan they think came from somewhere else.
        other = next(
            (
                named
                for named in ("--session", "--run-id", "--session-id")
                if getattr(args, named.lstrip("-").replace("-", "_"), None)
            ),
            None,
        )
        if other is not None:
            raise ConfigError(
                f"optimize --from-rew reads a local folder of REW exports and cannot be combined "
                f"with {other}: drop --from-rew to plan a minirew session, or drop {other} to plan "
                "the folder"
            )
        timing_knob = next(
            (
                named
                for named in ("--delay-reference", "--delay-headroom-ms")
                if getattr(args, named.lstrip("-").replace("-", "_"), None) is not None
            ),
            None,
        )
        if timing_knob is not None:
            raise ConfigError(
                f"optimize --from-rew cannot be given {timing_knob}: a REW export is a frequency "
                "response with no impulse response in it, so an imported plan has no delays to "
                "time (see the plan's timing block)"
            )
        session = Path(from_rew)
        plan = plan_from_rew_dir(
            session,
            config=config,
            rig=_load_rig(args.rig) if getattr(args, "rig", None) else None,
            smoothing=args.smoothing,
            channels=args.channels,
            with_multisub=not args.no_multisub,
            pattern="*.txt",
            align=getattr(args, "rew_align", "arrival"),
            stamp=stamp,
        )
    else:
        session = _session_dir(args)
        plan = plan_from_session(
            session,
            config=config,
            smoothing=args.smoothing,
            position=args.position,
            channels=args.channels,
            with_multisub=not args.no_multisub,
            delay_reference=getattr(args, "delay_reference", None),
            delay_headroom_ms=getattr(args, "delay_headroom_ms", None),
            stamp=stamp,
        )
    if args.dry_run:
        payload = {
            "dry_run": True,
            "session": plan.session.get("dir"),
            "out": str(_plan_out(args, session)),
            "totals": plan.compute_totals(),
            "warnings": list(plan.warnings),
        }
        return _emit(
            payload,
            args.json,
            f"{plan_table(plan)}\n\n{plan_summary(plan, with_wall_clock=True)}"
            # Where the plan came from matters more than usual for --from-rew: a plan built
            # from six REW exports at three seats is not a plan built from one measurement.
            + "".join(f"\n{note}" for note in plan.notes),
        )
    out = _plan_out(args, session)
    artifacts = write_artifacts(
        plan,
        out,
        template=args.template,
        plots=not args.no_plots,
        config=config,
    )
    payload = artifacts.to_json_dict()
    payload["schema"] = plan.schema
    payload["generated_at"] = plan.generated_at
    payload["totals"] = plan.compute_totals()
    payload["warnings"] = list(plan.warnings)
    payload["notes"] = list(plan.notes)
    payload["channels"] = list(plan.channel_names)
    # The wall clock, for the operator only: the plan document itself does not carry it.
    payload["fit_ms"] = plan.fit_wall_clock
    text = (
        f"{plan_table(plan)}\n\n{plan_summary(plan, with_wall_clock=True)}\n\n{artifacts.summary()}"
    )
    text += "".join(f"\n{note}" for note in plan.notes)
    if plan.warnings:
        text += "\n\nwarnings:\n" + "\n".join(f"  - {warning}" for warning in plan.warnings)
    return _emit(payload, args.json, text)


def cmd_report(args: argparse.Namespace) -> int:
    """``minirew report``: re-render the human artefacts, or check what is already written.

    Two modes, because there are two moments: right after a fit (build the plan and render
    it) and any time afterwards (``--plan`` reads a ``plan.json`` and renders the same
    report again, with no refit, so a report re-issued next month says what it said then).
    ``--check DIR`` writes nothing and validates a directory instead - the step CI runs.
    """
    config = _config_with_overrides(args)
    if args.check:
        report = validate_artifacts(args.check, config=config)
        return _emit_as(report.to_json_dict(), args.json, report.text(), report.exit_code)
    if args.plan:
        source = Path(args.plan)
        plan_path = source / ARTIFACT_NAMES["plan"] if source.is_dir() else source
        plan = OptimizerPlan.load(plan_path)
        session_dir = Path(plan.session.get("dir", plan_path.parent))
    else:
        session_dir = _session_dir(args)
        plan = plan_from_session(
            session_dir,
            config=config,
            smoothing=args.smoothing,
            position=args.position,
            channels=args.channels,
            stamp=_plan_stamp(args.stamp),
        )
    out = _plan_out(args, session_dir)
    formats = {"md": ("md",), "markdown": ("md",), "html": ("html",), "both": ("md", "html")}[
        args.format
    ]
    artifacts = write_artifacts(
        plan,
        out,
        template=args.template,
        plots=not args.no_plots,
        formats=formats,
        config=config,
    )
    payload = artifacts.to_json_dict()
    payload["schema"] = plan.schema
    payload["totals"] = plan.compute_totals()
    payload["generated_at"] = plan.generated_at
    payload["channels"] = list(plan.channel_names)
    text = f"{plan_table(plan)}\n\n{artifacts.summary()}"
    return _emit(payload, args.json, text)


def cmd_serve(args: argparse.Namespace) -> int:
    """``minirew serve``: the REST + SSE control API (``mini-pep.1``).

    The import is inside the function on purpose: fastapi and uvicorn are runtime
    dependencies of *this command*, and nothing else should pay their import cost (or
    require them at all on a machine that only measures).

    Everything about where it listens is resolved by
    :meth:`minirew.server.settings.ServerSettings.resolve` - flag, then environment
    (``$MINIREW_API_TOKEN`` and friends), then the config file's ``[api]`` section - and
    a routable bind without a token is refused before the socket opens.
    """
    from .server import ServerSettings, serve
    from .server.settings import ENV_API_TOKEN

    config = load_config(args.config)
    settings = ServerSettings.resolve(
        config=config,
        config_path=None if not args.config else str(args.config),
        bind=args.bind,
        port=args.port,
        token=args.token,
        root=args.root,
        backend=getattr(args, "backend", None),
        data_dir=getattr(args, "data_dir", None),
        allow_unauthenticated=bool(getattr(args, "allow_unauthenticated", False)),
        ui=getattr(args, "ui", None),
    )
    settings.validate()
    if bool(getattr(args, "print_config", False)):
        # A deployment smoke test: `minirew serve --print-config | jq .port` proves the flags,
        # the environment and [api] all agree - without taking a port.
        return _emit(settings.public_dict(), True, "")
    if args.json:
        # Machine-readable first line, then the server: stdout is otherwise never written by
        # this command, so a supervisor can read the bound address out of the log instead.
        print(dumps(settings.public_dict(), indent=2))
    log = get_logger("serve")
    log.debug(
        "serving %s (auth=%s, backend=%s)", settings.url, bool(settings.token), settings.backend
    )
    if not settings.auth_required:
        get_logger("serve").warning(
            "serving without a bearer token; set --token or $%s to require one", ENV_API_TOKEN
        )
    return serve(settings, dev=bool(args.dev))


# ---------------------------------------------------------------------------------
# remote control: ``--remote http://host:port`` makes any of these a thin API client
#
# There is no second implementation here.  Each handler builds one documented request body,
# calls the route the web console calls (through :class:`minirew.remote.RemoteClient`) and
# prints the answer - with the JSON shape of the local command where the two can agree, so a
# script written for one works against the other.  A refusal is the server's error envelope
# raised as :class:`~minirew.remote.RemoteError`: one line on stderr, exit ``2``.
#
# Exit codes are the ticket's point: ``0`` the rig did what was asked and the checks passed,
# ``1`` it ran and the *result* failed (a bad QC verdict, a plan that verified ``worse``),
# ``2`` the command itself was refused.
# ---------------------------------------------------------------------------------

#: Commands with a remote spelling, and a hint for the ones that have none.
REMOTE_NOEquivalent = {
    "trims": "the trims are solved from a run directory: `minirew fetch --session ID` then `minirew trims --run-id ID`",
    "delays": "same as trims: `minirew fetch --session ID` then `minirew delays --run-id ID`",
    "merge": "same as trims: `minirew fetch --session ID` then `minirew merge --run-id ID`",
    "identify": "the probe needs the sound card in this process; run it where the rig is",
    "smoke": "use `minirew audio probe --remote` for the remote half (device presence, one level reading)",
    "rig": "`minirew profiles --remote` reads the stored rigs",
    "config": "the server's own settings are `minirew serve --print-config`, not a client call",
    "xml": "a Flex HT preset is a file: `minirew report --remote --plan-id ID --out DIR` downloads the one the plan wrote",
    "serve": "that is the server; --remote talks to one",
    "doctor": (
        "it audits the box you typed it on - the install, the sound card, the store - and probes"
        " the API --remote names as one of its checks; on the server itself, run it there"
    ),
}


def remote_client(args: argparse.Namespace) -> RemoteClient:
    """The client for ``--remote`` (URL, bearer token, per-request timeout)."""
    return RemoteClient(remote_url_of(args), token=token_of(args), timeout=timeout_of(args))


def _session_id_of(args: argparse.Namespace) -> str:
    """The session to act on: ``--session`` (the API's word) or ``--run-id`` (the CLI's)."""
    session = getattr(args, "session", None) or getattr(args, "run_id", None)
    if not session:
        raise ConfigError("needs a session: --session <session id> (or --run-id <run id>)")
    return str(session)


def remote_ping(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET /api/health`` - the one route that answers without a token."""
    payload = client.health()
    text = (
        f"{payload.get('status', '?')} minirew {payload.get('version', '?')} at {client.base}"
        f" (api {payload.get('api', '?')}, backend {payload.get('backend', '?')},"
        f" auth {'required' if payload.get('auth') else 'off'}"
        + (f", active session {payload['active_session']}" if payload.get("active_session") else "")
        + ")"
    )
    return _emit(payload, args.json, text)


def remote_version(args: argparse.Namespace, client: RemoteClient) -> int:
    payload = client.version()
    return _emit(
        payload,
        args.json,
        f"{payload.get('api', 'minirew-api')} {payload.get('version', '?')} at {client.base}"
        + (" (console " + str(payload["ui"]) + ")" if payload.get("ui") else ""),
    )


def remote_devices(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET /api/devices`` in the same shape as ``minirew devices`` locally (a list)."""
    payload = client.devices()
    devices = payload.get("devices") or []
    text = format_table(
        ["idx", "name", "in", "out", "rate", "umik"],
        [
            [
                d.get("index"),
                d.get("name"),
                d.get("inputs"),
                d.get("outputs"),
                d.get("default_samplerate") or d.get("rate"),
                d.get("umik") or d.get("umik_model") or "",
            ]
            for d in devices
        ],
        align="<^<>^",
    )
    return _emit(devices, args.json, f"{payload.get('backend')} backend\n\n{text}")


def remote_summary(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET /api/sessions/{id}`` - the session resource, journal and QC table."""
    record = client.session(_session_id_of(args))
    rows = record.get("qc") or []
    text = (
        f"session {record.get('session_id')}: {record.get('status')}"
        f" {record.get('jobs_done', 0)}/{record.get('jobs_total', 0)} jobs"
        f" ({', '.join(f'{k}={v}' for k, v in sorted((record.get('counts') or {}).items()) if v)})"
        + ("\n\n" + _qc_table(rows) if rows else "")
    )
    return _emit(record, args.json, text)


def remote_quality_checks(args: argparse.Namespace, client: RemoteClient) -> int:
    payload = client.quality_checks(_session_id_of(args))
    gate = _qc_gate(payload, _allow_list(args))
    text = (
        _qc_table(payload.get("checks") or [], only_bad=args.only_bad)
        + "\n\n"
        + _qc_note(payload, allowed=_allow_list(args)).strip()
    )
    out = {**payload, "ok": gate["ok"], "counts": gate["counts"], "failed": gate["failed"]}
    return _emit_as(out, args.json, text, 0 if gate["ok"] else RESULT_FAILED_EXIT)


def remote_sessions(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET /api/sessions``, or ``POST /api/sessions/{id}/cancel`` with ``--cancel``."""
    if args.cancel:
        record = client.cancel_session(_session_id_of(args))
        return _emit(record, args.json, f"cancelling {record.get('session_id')}")
    payload = client.sessions()
    rows = payload.get("sessions") or []
    text = format_table(
        ["session", "status", "jobs", "counts", "profile"],
        [
            [
                row.get("session_id"),
                row.get("status"),
                row.get("jobs_total"),
                ", ".join(f"{k}={v}" for k, v in sorted((row.get("counts") or {}).items()) if v),
                row.get("profile") or "",
            ]
            for row in rows
        ],
        align="<<<<<",
    )
    return _emit(payload, args.json, text or f"no sessions on {client.base}")


def remote_measure(args: argparse.Namespace, client: RemoteClient) -> int:
    """``POST /api/sessions`` + the progress stream + the finished session resource.

    Progress goes to stderr so ``--json`` stdout stays a single parseable document; the exit
    code is the session's own (a run that did not complete is ``1``), and ``--fail-on-qc``
    makes a non-``ok`` verdict fail it too - which is what a calibration loop tests.
    """
    kinds = cli_kinds(args.kinds)
    body: dict[str, Any] = {"kinds": list(kinds)}
    if getattr(args, "profile", None):
        body["profile"] = args.profile
    channels = channels_from_args(args)
    if channels:
        body["channels"] = channels
    if args.positions:
        body["positions"] = args.positions
    if args.level is not None:
        body["level_dbfs"] = float(args.level)
    run_id = args.resume or args.run_id
    if run_id:
        body["run_id"] = str(run_id)
    if args.resume:
        body["resume"] = True
    if args.dry_run:
        # No dry-run route: the job list is derived from the profile the server would use,
        # which is the same product the channel and position filters would apply.
        document = client.profile(str(args.profile or "default"))
        rig = document.get("rig") or document
        names = channels or [
            c.get("name") for c in (rig.get("channels") or []) if c.get("enabled", True)
        ]
        seats = args.positions or [p.get("name") for p in (rig.get("positions") or [])]
        jobs = [f"{channel}@{position}" for position in seats for channel in names]
        return _emit(
            {
                "dry_run": True,
                "profile": body.get("profile", "default"),
                "kinds": list(kinds),
                "jobs": jobs,
            },
            args.json,
            format_table(["job"], [[job] for job in jobs]) + f"\n\n{len(jobs)} job(s) planned",
        )
    started = client.start_session(body)
    session_id = str(started.get("session_id"))
    log = get_logger("measure")
    log.info("session %s started on %s", session_id, client.base)

    def on_event(frame: dict[str, Any]) -> None:
        name = str(frame.get("event") or "")
        data = frame.get("data") or {}
        if not isinstance(data, dict):
            return
        if args.quiet:
            return
        if name == "job_started":
            print(f"... {data.get('job')}", end=" ", file=sys.stderr, flush=True)
        elif name == "job_done":
            print(f"spl {data.get('spl')} dB", file=sys.stderr)
        elif name == "job_failed":
            print(f"FAILED: {data.get('error')}", file=sys.stderr)
        elif name == "job_skipped":
            print(f"... {data.get('job')} skipped ({data.get('reason')})", file=sys.stderr)
        elif name.startswith("session_") and name != "session_started":
            print(f"{name} ({data.get('status')})", file=sys.stderr)

    record = (
        client.wait_for_session(session_id, on_event=on_event, follow=not args.no_follow)
        if not args.no_follow
        else started
    )
    status = str(record.get("status") or "")
    rows = record.get("qc") or []
    text = (
        f"session {session_id}: {status}"
        + "\n\n"
        + (_qc_table(rows) if rows else "")
        + (
            ""
            if not rows
            else "\n\n" + _qc_note({"checks": rows}, allowed=_allow_list(args)).strip()
        )
    )
    payload = {**record, "kinds": list(kinds)}
    _emit(payload, args.json, text)
    if not args.no_follow and status != "completed":
        # completed_with_errors, failed, cancelled: the run happened and did not finish clean.
        return RESULT_FAILED_EXIT
    if args.fail_on_qc and rows and not _qc_gate({"checks": rows}, _allow_list(args))["ok"]:
        return RESULT_FAILED_EXIT
    return 0


def remote_profiles(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET/POST/DELETE /api/profiles`` in the local ``profiles`` command's shape."""
    action = args.profile_command
    if action == "list":
        payload = client.profiles()
        rows = payload.get("profiles") or []
        text = format_table(
            ["profile", "channels", "positions", "builtin"],
            [
                [
                    row.get("name"),
                    ",".join(row.get("enabled_channels") or []),
                    ",".join(row.get("positions") or []),
                    "yes" if row.get("builtin") else "",
                ]
                for row in rows
            ],
            align="<<<<",
        )
        return _emit(payload, args.json, text or f"no profiles on {client.base}")
    if action == "show":
        document = client.profile(str(args.name))
        rig = document.get("rig") or {}
        # The same document the local command prints - "the profile as the rig it is" - so a
        # script that reads `profiles show --json` does not care which side it asked.
        return _emit(rig or document, args.json, str(rig.get("name", args.name)))
    if action == "save":
        if not args.file:
            raise ConfigError(
                "profiles save needs a rig file: minirew profiles save FILE --name NAME"
            )
        rig = Rig.load(args.file)
        document = rig.to_json_dict()
        document["name"] = args.name or document.get("name") or "profile"
        return _emit(
            client.put_profile(document),
            args.json,
            f"saved profile {document['name']} on {client.base}",
        )
    if action == "delete":
        return _emit(
            client.delete_profile(str(args.name)), args.json, f"deleted profile {args.name}"
        )
    raise ConfigError(f"unknown profiles subcommand {action!r}")


def remote_audio(args: argparse.Namespace, client: RemoteClient) -> int:
    """``minirew audio list|probe`` over the API: device presence, and one level reading."""
    if args.audio_command == "list":
        return remote_devices(args, client)
    devices = client.devices()
    payload: dict[str, Any] = {
        "backend": devices.get("backend"),
        "reachable": True,
        "devices": devices.get("devices") or [],
        "checks": [
            {
                "name": "backend-available",
                "ok": True,
                "detail": f"{devices.get('backend')} backend answered at {client.base}",
            }
        ],
    }
    channels = channels_from_args(args)
    if channels:
        started = client.start_session({"kinds": ["level"], "channels": channels})
        record = client.wait_for_session(str(started["session_id"]), follow=not args.no_follow)
        rows = record.get("qc") or []
        payload["session_id"] = record.get("session_id")
        payload["checks"] += [
            {
                "name": f"probe-{row.get('channel')}",
                "ok": str(row.get("verdict")) == "ok",
                "detail": f"{row.get('spl_db')} dB (target {row.get('target_db')}): {row.get('note') or row.get('verdict')}",
            }
            for row in rows
        ]
    checks = payload["checks"]
    failures = [check for check in checks if not check["ok"]]
    text = format_table(
        ["status", "check", "detail"],
        [["ok" if c["ok"] else "FAIL", c["name"], c["detail"]] for c in checks],
        align="<^^",
    )
    text += f"\n\n{'FAIL' if failures else 'PASS'}: audio probe on {client.base}"
    payload["ok"] = not failures
    return _emit_as(payload, args.json, text, 0 if not failures else RESULT_FAILED_EXIT)


def remote_fetch(args: argparse.Namespace, client: RemoteClient) -> int:
    """Download one session's artefacts into a local run directory.

    This is what makes the local-only analysis commands (``trims``, ``delays``, ``merge``,
    ``optimize``) work on a remote run: the run directory the API wrote is the same layout
    ``minirew measure`` writes, so pulling the files down is enough.
    """
    session_id = _session_id_of(args)
    listing = client.session_artifacts(
        session_id,
        **{key: value for key, value in (("job", args.job), ("kind", args.kind)) if value},
    )
    out = Path(args.out) if args.out else Path(args.root) / session_id
    files: list[dict[str, Any]] = []
    total = 0
    for row in listing.get("artifacts") or []:
        relative = str(row["path"])
        if args.force or not (out / relative).is_file():
            client.download(f"/api/sessions/{session_id}/artifacts/{relative}", out / relative)
        size = int(row.get("size_bytes") or 0)
        total += size
        files.append({"path": relative, "size_bytes": size})
    payload = {
        "session_id": session_id,
        "out": str(out),
        "count": len(files),
        "bytes": total,
        "files": files,
    }
    text = f"{len(files)} file(s), {total / 1024.0:.0f} KiB into {out}\n\n" + format_table(
        ["path", "bytes"], [[f["path"], f["size_bytes"]] for f in files], align="<<"
    )
    return _emit(payload, args.json, text)


def remote_optimize(args: argparse.Namespace, client: RemoteClient) -> int:
    """``POST /api/optimize`` with the local command's constraints, then fetch what it wrote."""
    session_id = getattr(args, "session_id", None) or getattr(args, "run_id", None)
    if not session_id and getattr(args, "session", None) and "/" not in str(args.session):
        # ``--session`` is a directory to the local command and an id to the API; a bare word
        # can only be the latter, which is the forgiving reading of what the user meant.
        session_id = args.session
    if not session_id:
        raise ConfigError(
            "optimize --remote needs the session to plan: --remote-session ID (or --run-id ID)"
        )
    body: dict[str, Any] = {"session_id": str(session_id)}
    for flag, key in (
        ("smoothing", "smoothing"),
        ("position", "position"),
        ("delay_reference", "delay_reference"),
        ("delay_headroom_ms", "delay_headroom_ms"),
        ("target", "target"),
        ("max_filters", "max_filters"),
        ("plan_id", "plan_id"),
    ):
        value = getattr(args, flag, None)
        if value is not None and str(value) != "":
            body[key] = value
    channels = channels_from_args(args)
    if channels:
        body["channels"] = channels
    for flag, key in (
        ("cut_only", "cut_only"),
        ("min_frequency", "min_frequency_hz"),
        ("max_frequency", "max_frequency_hz"),
    ):
        value = getattr(args, flag, None)
        if value is not None:
            body[key] = value
    if getattr(args, "no_multisub", False):
        body["with_multisub"] = False
    if getattr(args, "no_plots", False):
        body["plots"] = False
    if getattr(args, "template", None):
        # The client's own current preset, sent inline: the server never needs to see this disk.
        body["template_xml"] = Path(args.template).read_text(encoding="utf-8")
    result = client.optimize(body)
    saved: list[dict[str, Any]] = []
    if args.out:
        out = Path(args.out)
        for row in result.get("artifacts") or []:
            client.download(
                f"/api/plans/{result['plan_id']}/files/{row['path']}",
                out / row["path"],
                sha256=row.get("sha256"),
            )
            saved.append(
                {
                    "path": str(out / row["path"]),
                    "relative": str(row["path"]),
                    "sha256": row.get("sha256"),
                }
            )
    payload = {**result, "downloaded": saved}
    plan = _plan_from_document(result.get("plan") or {})
    text = f"plan {result.get('plan_id')} for session {result.get('session_id')}\n\n" + (
        plan_table(plan) + "\n\n" + plan_summary(plan) if plan.channels else "(no channels)"
    )
    if saved:
        text += "\n\n" + format_table(
            ["file", "sha256"], [[row["path"], str(row["sha256"])[:12]] for row in saved]
        )
    return _emit(payload, args.json, text)


def _plan_from_document(document: Mapping[str, Any]) -> Any:
    """A stored ``plan.json`` back into the object the report renders (no session, no refit)."""
    if not document:
        return OptimizerPlan()
    return OptimizerPlan.from_json_dict(document)


def remote_report(args: argparse.Namespace, client: RemoteClient) -> int:
    """``GET /api/plans`` / ``GET /api/plans/{id}``, and the artefacts with ``--out``."""
    if getattr(args, "list", False) or not getattr(args, "plan_id", None):
        payload = client.plans()
        rows = payload.get("plans") or []
        text = format_table(
            ["plan", "created", "session", "channels", "filters", "verified"],
            [
                [
                    row.get("plan_id"),
                    (row.get("created_at") or "")[:19],
                    row.get("session_id") or "",
                    ",".join(row.get("channels") or []),
                    (row.get("totals") or {}).get("filters"),
                    row.get("verifications") or 0,
                ]
                for row in rows
            ],
            align="<<<<<<",
        )
        return _emit(payload, args.json, text or f"no plans on {client.base}")
    document = client.plan(str(args.plan_id))
    plan = _plan_from_document(document.get("plan") or {})
    saved: list[dict[str, Any]] = []
    if args.out:
        out = Path(args.out)
        for row in document.get("artifacts") or []:
            client.download(
                f"/api/plans/{document['plan_id']}/files/{row['path']}",
                out / row["path"],
                sha256=row.get("sha256"),
            )
            saved.append(
                {
                    "path": str(out / row["path"]),
                    "relative": str(row["path"]),
                    "sha256": row.get("sha256"),
                }
            )
        document["downloaded"] = saved
    text = plan_table(plan) + "\n\n" + plan_summary(plan)
    text += "\n\n" + format_table(
        ["artefact", "kind", "bytes"],
        [
            [
                row.get("download_name") or row.get("path"),
                row.get("kind") or "",
                row.get("size_bytes"),
            ]
            for row in document.get("artifacts") or []
        ],
    )
    if saved:
        text += f"\n\nwrote {len(saved)} file(s) to {args.out}"
    return _emit(document, args.json, text)


def remote_verify(args: argparse.Namespace, client: RemoteClient) -> int:
    """``POST /api/plans/{id}/verify``: did the room agree with the plan it got?"""
    if not args.plan_id:
        raise ConfigError(
            "`minirew verify --remote` needs --plan-id (which stored plan to check); a local "
            "closed loop is `minirew verify --session DIR [--plan plan.json]`"
        )
    body: dict[str, Any] = {"session_id": _session_id_of(args)}
    if args.tolerance_db is not None:
        body["tolerance_db"] = float(args.tolerance_db)
    if args.smoothing:
        body["smoothing"] = args.smoothing
    if args.position:
        body["position"] = args.position
    if args.verify_id:
        body["verify_id"] = args.verify_id
    channels = channels_from_args(args)
    if channels:
        body["channels"] = channels
    record = client.verify(str(args.plan_id), body)
    summary = record.get("summary") or {}
    rows = record.get("rows") or []
    text = format_table(
        ["channel", "verdict", "pre", "predicted", "measured", "delta"],
        [
            [
                row.get("channel"),
                row.get("verdict"),
                _num(row.get("rms_measured_db")),
                _num(row.get("rms_predicted_db")),
                _num(row.get("rms_measured_post_eq_db")),
                _num(row.get("delta_db"), signed=True),
            ]
            for row in rows
        ],
        align="<<<<<<",
    )
    text += f"\n\n{summary.get('verdict', '?')}"
    if summary.get("worst_delta_db") is not None:
        text += (
            f": worst channel is {summary['worst_delta_db']:+.2f} dB from what the plan predicted"
        )
    _emit(record, args.json, text)
    kind = str(summary.get("verdict_kind") or "")
    if kind == "bad" or (args.strict and kind == "warn"):
        return RESULT_FAILED_EXIT
    return 0


#: Which handler answers each command when ``--remote`` was given.
REMOTE_COMMANDS: dict[str, Any] = {
    "ping": remote_ping,
    "version": remote_version,
    "devices": remote_devices,
    "audio": remote_audio,
    "measure": remote_measure,
    "sessions": remote_sessions,
    "summary": remote_summary,
    "quality-checks": remote_quality_checks,
    "profiles": remote_profiles,
    "history": remote_history,
    "fetch": remote_fetch,
    "optimize": remote_optimize,
    "report": remote_report,
    "verify": remote_verify,
}


def dispatch_remote(args: argparse.Namespace) -> int:
    """Send ``args`` to the server instead of the local library (see the section header).

    A command with no remote spelling is a refusal with the advice that actually helps - the
    point of ``--remote`` is that the *same* commands work, not that every analysis has an
    HTTP route.
    """
    name = str(args.command)
    handler = REMOTE_COMMANDS.get(name)
    if handler is None:
        hint = REMOTE_NOEquivalent.get(name, "")
        raise ConfigError(
            f"`minirew {name}` has no --remote equivalent" + (f": {hint}" if hint else "")
        )
    return int(handler(args, remote_client(args)))


def cmd_ping(args: argparse.Namespace) -> int:
    """``minirew ping --remote URL``: is that server up, and what is its auth state?

    One unauthenticated ``GET /api/health`` - the thing a script needs before it starts a
    calibration loop against a box it just booted.
    """
    raise ConfigError(
        "`minirew ping` asks a control API whether it is up: minirew ping --remote http://host:8080"
    )


def cmd_fetch(args: argparse.Namespace) -> int:
    """``minirew fetch`` is a --remote command (there is nothing to fetch from this machine)."""
    raise ConfigError(
        "`minirew fetch` downloads a session from a control API:"
        " minirew fetch --remote URL --session ID [--root runs]"
    )


def _verify_rig(session: Path, args: argparse.Namespace) -> Rig:
    """The rig a session was measured with (its manifest), or ``--profile``/the reference rig."""
    if getattr(args, "profile", None):
        return _load_rig(None if args.profile == "default" else args.profile)
    manifest: dict[str, Any] = {}
    path = Path(session) / MeasurementStore.MANIFEST
    if path.is_file():
        manifest = read_json(path)
    if manifest.get("rig"):
        return Rig.from_mapping(manifest["rig"])
    return reference_rig()


#: What an operator has to do between "plan" and "verified" on real hardware.
VERIFY_IMPORT_INSTRUCTIONS = """the plan is written, not applied: load it and measure again.
  1. load the preset (or import the REW text) - the artefacts are in {out}:
       {xml}
       {rew}
  2. run the sweep set again:  minirew measure --session ... (same rig, same seats)
  3. verify what came back:    minirew verify --session <pre-run> --post-session <post-run>
Or, if you have already loaded it and want this command to do the sweep: add
--preset-loaded. Nothing here can check that the preset went in, so it asks instead of guessing."""


def cmd_verify(args: argparse.Namespace) -> int:
    """``minirew verify --session DIR``: the closed loop, headless (``mini-lu3.8``).

    Three situations, and the command works out which one it is in:

    * **``--post-session DIR``** - the operator applied the plan, measured again, and is
      handing over the run: the honest real-hardware path, no simulation anywhere;
    * **``--backend fake``** (the default) - CI and a bench with no box: the plan is applied
      to the fake world implied by the rig and the sweep set is re-run through it, so the
      loop, the verdict and the artefacts are all exercised without a sound card;
    * **a real backend without ``--preset-loaded``** - the loop cannot know the plan is in the
      box, so it writes the plan's artefacts, says what to do next, and returns *unverified*
      rather than dress a prediction up as a measurement.

    Exit 1 with ``--strict`` unless the verdict is "accepted"; a null-limited room is a fact
    about the room, not a failed command.
    """
    config = _config_with_overrides(args)
    session = _session_dir(args)
    smoothing = args.smoothing or DEFAULT_SMOOTHING
    options = VerifyOptions.from_config(
        config,
        **{
            key: value
            for key, value in {
                "smoothing": smoothing,
                "tolerance_db": args.tolerance_db,
                "band_max_db": args.band_max_db,
                "min_gain_db": args.min_gain_db,
                "max_passes": args.max_passes,
                "budget_s": args.budget_seconds,
            }.items()
            if value is not None
        },
    )
    #: Where a re-measurement goes when the loop does the measuring: next to the run it
    #: verifies, the way ``minirew measure`` would have put it there.
    root = session.parent
    plan: OptimizerPlan | None = None
    if args.plan:
        source = Path(args.plan)
        plan = OptimizerPlan.load(source / ARTIFACT_NAMES["plan"] if source.is_dir() else source)
    out = _plan_out(args, session)
    rig = _verify_rig(session, args)
    remeasure: Any
    notes: list[str] = []
    if args.post_session:
        remeasure = SessionReMeasurer(list(args.post_session))
        notes.append(f"verified against {len(args.post_session)} operator-measured session(s)")
    elif str(getattr(args, "backend", "fake")) == "fake":
        remeasure = FakeWorldReMeasurer(rig=rig, root=root, run_id=f"verify-{session.name}")
        notes.append(
            "re-measured on the fake world implied by the rig (not a real room): this proves "
            "the loop, the verdicts and the artefacts, not the room"
        )
    elif args.preset_loaded:
        remeasure = BackendReMeasurer(
            rig=rig,
            backend=getattr(args, "backend", "alsa"),
            root=root,
            run_id=f"verify-{session.name}",
        )
        notes.append("re-measured on the real rig, as confirmed by --preset-loaded")
    else:
        remeasure = None
        notes.append(
            VERIFY_IMPORT_INSTRUCTIONS.format(
                out=out,
                xml=str(out / ARTIFACT_NAMES["xml"]),
                rew=f"{out / ARTIFACT_NAMES['rew_dir']}/*.rew.txt",
            )
        )
    report = verify_session(
        session,
        out=out,
        template=args.template,
        plots=not args.no_plots,
        config=config,
        rig=rig,
        plan=plan,
        remeasure=remeasure,
        options=options,
        position=args.position,
        channels=channels_from_args(args),
    )
    payload = report.to_json_dict()
    payload["notes"] = notes
    text = f"{report.summary()}\n\n{report.table()}"
    if notes:
        text += "\n\n" + "\n".join(notes)
    if report.artifacts:
        named = sorted(
            Path(value).name
            for key, value in report.artifacts.items()
            if not key.startswith(("plot:", "verify-plot:", "rew:"))
        )
        rew = sum(1 for key in report.artifacts if key.startswith("rew:"))
        plots = sum(1 for key in report.artifacts if key.startswith(("plot:", "verify-plot:")))
        extra = [
            f"{count} {noun}(s)" for count, noun in ((rew, "REW file"), (plots, "plot")) if count
        ]
        text += (
            f"\n\nwrote {len(report.artifacts)} file(s) to {out}: "
            + ", ".join(named)
            + (", plus " + ", ".join(extra) if extra else "")
        )
    failed = args.strict and not report.accepted
    return _emit_as(payload, args.json, text, RESULT_FAILED_EXIT if failed else 0)


# ---------------------------------------------------------------------------------
# Scaffold stubs (none right now; see STUB_COMMANDS)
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


def _add_remote_options(parser: argparse.ArgumentParser, *, token: bool = True) -> None:
    """Give a subcommand the client flags in the position people actually type them.

    The root parser already defines them (``minirew --remote URL --json measure``), but a
    flag that only parses before the subcommand is a flag nobody finds.  ``argparse.SUPPRESS``
    is the trick: an option the subparser does not see leaves the value the root parser
    resolved, so both spellings work and the typed one wins.
    """
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="machine-readable output (also works before the subcommand)",
    )
    parser.add_argument(
        "--remote",
        metavar="URL",
        default=argparse.SUPPRESS,
        help="act as a client of the control API at this URL (or $MINIREW_REMOTE)",
    )
    if token:
        parser.add_argument(
            "--token",
            default=argparse.SUPPRESS,
            help="bearer token for --remote (or $MINIREW_API_TOKEN)",
        )
    parser.add_argument(
        "--timeout",
        default=argparse.SUPPRESS,
        metavar="SECONDS",
        help="per-request timeout for --remote (default 120)",
    )


def _qc_gate_args(parser: argparse.ArgumentParser) -> None:
    """``--allow`` / ``--only-bad``, shared by ``quality-checks`` and ``measure``."""
    parser.add_argument(
        "--allow",
        action="append",
        metavar="VERDICT",
        help="treat this verdict as acceptable (repeatable or comma-separated), e.g."
        " --allow off-level when a sub is deliberately trim-limited",
    )
    parser.add_argument(
        "--only-bad", action="store_true", help="print only the rows that did not pass"
    )


def _measure_args(parser: argparse.ArgumentParser, *, kinds: bool = True) -> None:
    """The measurement options every ``measure``-shaped command takes."""
    if kinds:
        parser.add_argument(
            "kinds",
            nargs="*",
            metavar="KIND",
            choices=["spl", "level", "sweep", "ir", "all"],
            help="what to measure: spl (a level reading), sweep, ir (default), or all",
        )
    parser.add_argument(
        "--profile",
        help="stored profile name (locally <root>/profiles/NAME.json, over --remote"
        " GET /api/profiles); 'default' is the built-in rig",
    )
    parser.add_argument(
        "--channels",
        nargs="*",
        metavar="NAME",
        help="subset of outputs (default: all enabled) - same list as --channel",
    )
    parser.add_argument(
        "--channel",
        action="append",
        dest="channels",
        metavar="NAME",
        help="measure only this output (repeatable) - same list as --channels",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="minirew",
        description="REW-style measurement for a UMIK (1 or 2) + miniDSP Flex HT",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--backend",
        default=argparse.SUPPRESS,
        help="audio backend: fake (no hardware) or alsa; the config's [audio] backend decides "
        "when this flag is absent (fake if there is no config file either)",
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
    parser.add_argument(
        "--remote",
        metavar="URL",
        default=None,
        help="talk to a control API (`minirew serve`) instead of the local rig; also"
        " $MINIREW_REMOTE. See docs/cli.md for which commands have a remote spelling.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="bearer token for --remote (also $MINIREW_API_TOKEN, $MINIREW_SERVER_TOKEN)",
    )
    parser.add_argument(
        "--timeout",
        default=None,
        metavar="SECONDS",
        help="per-request timeout for --remote (default 120)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", help="list audio devices")
    _add_remote_options(p)
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("ping", help="ask a control API whether it is up (no token needed)")
    _add_remote_options(p)
    p.set_defaults(func=cmd_ping)

    p = sub.add_parser("measure", help="run a measurement session")
    p.add_argument("--rig", help="rig file (.toml or .json); default is the built-in 5.2 rig")
    p.add_argument("--root", default="runs", help="run root directory (default: runs)")
    _measure_args(p)
    p.add_argument("--run-id", dest="run_id", help="name for this run (default: timestamped)")
    p.add_argument("--resume", help="resume an existing run id")
    p.add_argument("--positions", nargs="*", help="subset of mic positions (default: all)")
    p.add_argument("--level", type=float, help="override the sweep play level in dBFS")
    p.add_argument("--dry-run", action="store_true", help="print the job plan and exit")
    p.add_argument("-q", "--quiet", action="store_true", help="no per-job progress")
    p.add_argument(
        "--fail-on-qc",
        action="store_true",
        help="exit 1 when a QC verdict is not ok (the gate a calibration loop watches)",
    )
    p.add_argument(
        "--no-follow",
        action="store_true",
        help="--remote: start the session and return without following its progress",
    )
    _qc_gate_args(p)
    _add_remote_options(p)
    p.set_defaults(func=cmd_measure)

    p = sub.add_parser("audio", help="the audio path: list what is attached, probe the loop")
    audio_sub = p.add_subparsers(dest="audio_command", required=True)
    a = audio_sub.add_parser(
        "list", help="the devices the backend sees (same as `minirew devices`)"
    )
    _add_remote_options(a)
    a.set_defaults(func=cmd_audio_list)
    a = audio_sub.add_parser(
        "probe",
        help="backend, microphone, loopback timing and each output's return (the rig smoke test)",
    )
    a.add_argument("--rig", help="rig file to probe against")
    a.add_argument("--root", default="runs", help="where profiles live (with --profile)")
    _measure_args(a, kinds=False)
    a.add_argument("--input", help="capture device name or index")
    a.add_argument("--output", help="playback device name or index")
    a.add_argument("--level", type=float, default=-20.0, help="probe sweep level in dBFS")
    a.add_argument(
        "--full-sweep", action="store_true", help="use the rig's long sweeps instead of a quick one"
    )
    a.add_argument("--self-test", action="store_true", help="force the fake backend (what CI runs)")
    a.add_argument(
        "--no-follow",
        action="store_true",
        help="--remote: start the probe session and return without following it",
    )
    _add_remote_options(a)
    a.set_defaults(func=cmd_audio_probe)

    p = sub.add_parser("sessions", help="every run in the store; --cancel stops a live one")
    p.add_argument("--root", default="runs")
    p.add_argument("--session", help="session id to act on (with --cancel)")
    p.add_argument("--run-id", dest="run_id", help="same as --session")
    p.add_argument(
        "--cancel",
        action="store_true",
        help="cancel the session named by --session (needs --remote)",
    )
    _add_remote_options(p)
    p.set_defaults(func=cmd_sessions)

    p = sub.add_parser("summary", help="show what a run contains")
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id")
    p.add_argument("--session", help="session id (the API's word for a run id; needs --remote)")
    _add_remote_options(p)
    p.set_defaults(func=cmd_summary)

    p = sub.add_parser(
        "quality-checks",
        help="pass or fail a run on its QC verdicts (exit 1 unless every job is ok)",
    )
    p.add_argument("--root", default="runs")
    p.add_argument("--run-id", dest="run_id")
    p.add_argument("--session", help="session id (the API's word for a run id; needs --remote)")
    p.add_argument("--no-write", action="store_true", help="do not refresh <run>/verdicts.json")
    _qc_gate_args(p)
    _add_remote_options(p)
    p.set_defaults(func=cmd_quality_checks)

    p = sub.add_parser("profiles", help="the rig profiles: list, show, save, delete")
    p.add_argument(
        "--root",
        default="runs",
        help="store root (profiles live in <root>/profiles); before the subcommand",
    )
    profile_sub = p.add_subparsers(dest="profile_command", required=True)
    pr = profile_sub.add_parser("list", help="what is stored (plus the built-in default)")
    pr.add_argument("--root", default="runs", help="store root (default: runs)")
    _add_remote_options(pr)
    pr.set_defaults(func=cmd_profiles)
    pr = profile_sub.add_parser("show", help="one profile as the rig it is")
    pr.add_argument("name", help="profile name")
    pr.add_argument("--root", default="runs", help="store root (default: runs)")
    _add_remote_options(pr)
    pr.set_defaults(func=cmd_profiles)
    pr = profile_sub.add_parser("save", help="validate a rig file and store it as a profile")
    pr.add_argument("file", help="rig file (.toml/.json)")
    pr.add_argument("--name", help="profile name (default: the rig's own name)")
    pr.add_argument("--root", default="runs", help="store root (default: runs)")
    _add_remote_options(pr)
    pr.set_defaults(func=cmd_profiles)
    pr = profile_sub.add_parser("delete", help="remove a stored profile")
    pr.add_argument("name", help="profile name")
    pr.add_argument("--root", default="runs", help="store root (default: runs)")
    _add_remote_options(pr)
    pr.set_defaults(func=cmd_profiles)

    # --- history: everything the store holds (``mini-pep.4``) -------------------
    p = sub.add_parser(
        "history",
        help="the store: list, show, annotate, diff and prune every artefact",
    )
    history_sub = p.add_subparsers(dest="history_command", required=True)

    def _history_store_args(parser: argparse.ArgumentParser) -> None:
        """The two directories a history command reads (both are optional, both have defaults)."""
        parser.add_argument(
            "--root",
            default=None,
            help="run store (sessions live here, with profiles/ and plans/ beside them)",
        )
        parser.add_argument(
            "--data-dir",
            dest="data_dir",
            default=None,
            help="history store: the SQLite index, calibrations, targets, presets"
            " (default $MINIREW_DATA_DIR or ~/.local/share/minirew)",
        )

    h = history_sub.add_parser("list", help="what is stored, newest first")
    _history_store_args(h)
    h.add_argument(
        "--kind",
        help="one kind, or comma-separated (profile, calibration, target, preset, session, plan)",
    )
    h.add_argument("--since", metavar="WHEN", help="only from this date or date-time (inclusive)")
    h.add_argument("--until", metavar="WHEN", help="only up to this date or date-time (inclusive)")
    h.add_argument("--search", help="substring of id, title, note or inputs hash")
    h.add_argument("--limit", type=int, help="newest N")
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    h = history_sub.add_parser("show", help="one entry, with what its kind can say about itself")
    _history_store_args(h)
    h.add_argument("kind", help="profile, calibration, target, preset, session or plan")
    h.add_argument("id", help="the entry's id (a run id, a plan id, a file name)")
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    h = history_sub.add_parser("note", help="annotate an entry (what was changed, why it was kept)")
    _history_store_args(h)
    h.add_argument("kind", help="profile, calibration, target, preset, session or plan")
    h.add_argument("id", help="the entry's id")
    h.add_argument("--note", help="the sentence to attach to it")
    h.add_argument("--clear", action="store_true", help="remove the note instead")
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    h = history_sub.add_parser(
        "diff", help="compare two sessions or two plans (last month vs today)"
    )
    _history_store_args(h)
    h.add_argument("left", help="the older id")
    h.add_argument("right", help="the newer id")
    h.add_argument("--kind", default="session", help="session (default) or plan")
    h.add_argument("--band", help="smoothing band to compare the response at (default 1/6)")
    h.add_argument(
        "--only-changed", action="store_true", help="print only the rows that are not the same"
    )
    h.add_argument(
        "--fail-on-change",
        dest="fail_on_change",
        action="store_true",
        help="exit 1 unless every row is the same (a gate for a nightly check)",
    )
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    h = history_sub.add_parser("prune", help="apply a retention policy (dry run unless --apply)")
    _history_store_args(h)
    h.add_argument(
        "--keep-last",
        dest="keep_last",
        type=int,
        default=10,
        metavar="N",
        help="always keep the newest N per kind (default 10)",
    )
    h.add_argument(
        "--keep-days",
        dest="keep_days",
        type=int,
        metavar="DAYS",
        help="keep anything younger than this many days; older goes (beyond --keep-last)",
    )
    h.add_argument(
        "--kind", dest="kinds", action="append", help="restrict the prune to this kind (repeatable)"
    )
    h.add_argument(
        "--no-protect-noted",
        dest="no_protect_noted",
        action="store_true",
        help="delete entries that carry a note too",
    )
    h.add_argument(
        "--no-protect-referenced",
        dest="no_protect_referenced",
        action="store_true",
        help="delete a session even though a stored plan was fitted to it",
    )
    h.add_argument(
        "--no-protect-unfinished",
        dest="no_protect_unfinished",
        action="store_true",
        help="delete a run whose journal says it is not finished",
    )
    h.add_argument("--apply", action="store_true", help="actually delete (default: report only)")
    h.add_argument("--force", action="store_true", help="with --apply, override the protections")
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    h = history_sub.add_parser("stats", help="counts, sizes and where the store lives")
    _history_store_args(h)
    _add_remote_options(h)
    h.set_defaults(func=cmd_history)

    p = sub.add_parser(
        "fetch",
        help="download a remote session's artefacts so the local commands can read them",
    )
    p.add_argument("--session", help="session id to download")
    p.add_argument("--run-id", dest="run_id", help="same as --session")
    p.add_argument("--root", default="runs", help="store to write the run directory into")
    p.add_argument("--out", help="write here instead of <root>/<session id>")
    p.add_argument("--job", help="only this job id, e.g. L@mlp")
    p.add_argument("--kind", help="only this measurement kind: level, sweep or ir")
    p.add_argument("--force", action="store_true", help="re-download files already present")
    _add_remote_options(p)
    p.set_defaults(func=cmd_fetch)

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
    p.add_argument(
        "--rew-out",
        dest="rew_out",
        metavar="DIR",
        help="write each merged curve out as a REW measurement export (the format REW's own "
        "text import reads) in DIR",
    )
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

    p = sub.add_parser("smoke", help="hardware smoke test (UMIK + Flex HT)")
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
        "doctor",
        help="is this box ready to measure? one line per check, each with the fix (exit 1 if not)",
    )
    p.add_argument(
        "--rig",
        help="rig file to check (.toml/.json); the default is the rig your config file describes",
    )
    p.add_argument("--profile", help="check a stored profile instead of the config's rig")
    p.add_argument(
        "--root",
        help="run store to check (default: runs_root from the config, else runs)",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero on warnings as well as failures",
    )
    p.add_argument(
        "--only",
        action="append",
        metavar="CHECK",
        help="run just this check (repeatable); `--only nope` lists the ones that exist",
    )
    p.add_argument(
        "--list-checks",
        action="store_true",
        help="print the check names --only takes and what each one asks (no probes run)",
    )
    p.set_defaults(func=cmd_doctor)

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
    w.add_argument(
        "--headroom-mode",
        choices=("off", "warn", "refuse"),
        help="signal-path budget (mini-lu3.10): 'off' publishes it, 'warn' (the default)"
        " warns about an output under the margin, 'refuse' refuses the plan outright",
    )
    w.add_argument(
        "--headroom-margin",
        metavar="DB",
        type=float,
        help="margin to 0 dBFS the plan has to leave (config: headroom.margin_db, default 6)",
    )
    w.add_argument(
        "--headroom-refuse-margin",
        metavar="DB",
        type=float,
        help="with --headroom-mode refuse, the margin below which the plan is refused"
        " (config: headroom.refuse_margin_db, default 0)",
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

    # --- device: the live control path (mini-yyl.6, ADR 0004) --------------------
    p = sub.add_parser(
        "device",
        help="the box itself, through the minidsp-rs daemon: probe it, review a push (no writes yet)",
    )
    device_sub = p.add_subparsers(dest="device_command", required=True)
    device_probe = device_sub.add_parser(
        "probe",
        help="ask the minidsp-rs daemon what is attached and say what each box can be driven as",
    )
    device_probe.add_argument(
        "--url",
        help="the daemon: a unix socket path, unix:///path or http://host:port"
        f" (default: ${ENV_DAEMON_URL} or {DEFAULT_DAEMON_SOCKET})",
    )
    device_probe.add_argument(
        "--dry-run",
        action="store_true",
        help="accepted for symmetry with push: a probe writes nothing either way",
    )
    device_probe.set_defaults(func=cmd_device_probe)
    device_push = device_sub.add_parser(
        "push",
        help="a write plan as the daemon would receive it: the payloads, and nothing sent",
    )
    device_push.add_argument(
        "--template",
        required=True,
        help="the Flex HT settings XML the preset would be written from - the same file"
        " `xml write` wants, and the thing to reload in the desktop app if a push surprised you",
    )
    device_push.add_argument(
        "--plan",
        required=True,
        help="write plan (.toml/.yaml/.json), validated here by the same checks `xml write` runs",
    )
    device_push.add_argument(
        "--device-index",
        type=int,
        default=0,
        help="which device on the daemon (its 0-based index, as `device probe` prints it)",
    )
    device_push.add_argument(
        "--url",
        help="the daemon to address (same spellings as `device probe --url`)",
    )
    device_mode = device_push.add_mutually_exclusive_group()
    device_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="the default: build and print the payloads, write nothing anywhere",
    )
    device_mode.add_argument(
        "--apply",
        action="store_true",
        help="send them - refused until the hardware checklist in"
        " docs/adr/0004-minidsp-transport.md has been run on a real Flex HT",
    )
    device_push.add_argument(
        "--out",
        help="write the payloads as JSON to this path, for review or a git-tracked record",
    )
    device_push.set_defaults(func=cmd_device_push)

    # ... and the four live controls (mini-pep.7): status, preset, source, master, labels.
    def _daemon_target(parser: argparse.ArgumentParser) -> None:
        """The two flags every daemon-addressing subcommand needs (same meaning as ``probe``)."""
        parser.add_argument(
            "--url",
            help="the daemon to address (same spellings as `device probe --url`,"
            f" default ${ENV_DAEMON_URL} or {DEFAULT_DAEMON_SOCKET})",
        )
        parser.add_argument(
            "--device-index",
            type=int,
            default=0,
            help="which device on the daemon (its 0-based index, as `device probe` prints it)",
        )

    def _book_target(parser: argparse.ArgumentParser) -> None:
        """The store flags, for the subcommands that write minirew's own book rather than the box."""
        parser.add_argument(
            "--data-dir",
            dest="data_dir",
            help="the store that holds the presets and the book of names (default:"
            " $MINIREW_DATA_DIR or ~/.local/share/minirew)",
        )
        parser.add_argument(
            "--root",
            help="the run root that the store's default data dir sits beside",
        )

    device_status = device_sub.add_parser(
        "status",
        help="what the box says about itself: master gain/mute, active preset and source",
    )
    _daemon_target(device_status)
    device_status.set_defaults(func=cmd_device_status)

    device_preset = device_sub.add_parser(
        "preset",
        help="list the preset slots, name one, or recall one (recall is gated, naming is not)",
    )
    device_preset.add_argument(
        "slot",
        type=int,
        nargs="?",
        help="the preset number the box reports (0-based, unrenumbered) to recall or name",
    )
    device_preset.add_argument(
        "--name",
        help="what to call this slot in minirew's book (empty to forget it); the box itself"
        " has no names, only numbers",
    )
    device_preset.add_argument(
        "--preset-of-record",
        dest="preset_of_record",
        help="record which stored preset stands for the box (labels and the output table are"
        " read from it)",
    )
    _daemon_target(device_preset)
    _book_target(device_preset)
    device_preset.set_defaults(func=cmd_device_preset)

    device_source = device_sub.add_parser(
        "source",
        help="which input is live, what this box can be switched to, or switch it",
    )
    device_source.add_argument(
        "name",
        nargs="?",
        help="source to select (Analog, Toslink, Spdif, Usb, ...); with no name, report",
    )
    _daemon_target(device_source)
    device_source.set_defaults(func=cmd_device_source)

    device_master = device_sub.add_parser(
        "master",
        help="master gain and mute (gated, like every live write)",
    )
    device_master.add_argument(
        "--gain",
        metavar="DB",
        help="master volume in dB, -127..0 - a negative value needs the equals sign,"
        " `--gain=-20` (the same argparse rule every negative number meets)",
    )
    device_master.add_argument(
        "--mute", action="store_true", help="mute the whole device (refused while a session runs)"
    )
    device_master.add_argument("--unmute", action="store_true", help="unmute the whole device")
    _daemon_target(device_master)
    device_master.set_defaults(func=cmd_device_master)

    device_label = device_sub.add_parser(
        "label",
        help="the preset's input/output names: read them, or rename them into a new version",
    )
    device_label.add_argument(
        "--set",
        action="append",
        metavar="NAME=TEXT",
        help="rename one port, repeatable: `--set Output1=L-Front --set Input3=LFE`",
    )
    device_label.add_argument(
        "--preset", help="which stored preset to read or rename (default: the preset of record)"
    )
    device_label.add_argument(
        "--version", type=int, help="which version of it to rename from (default: the newest)"
    )
    device_label.add_argument("--note", help="a note for the new version, beside the auto one")
    _book_target(device_label)
    device_label.set_defaults(func=cmd_device_label)

    # --- serve: the control API (implemented in mini-pep.1) --------------------
    p = sub.add_parser(
        "serve",
        help="host the control API: REST + SSE progress, bearer-token auth",
    )
    p.add_argument(
        "--bind",
        "--host",
        dest="bind",
        default=None,
        help="bind address (default: [api] bind, else 127.0.0.1)",
    )
    p.add_argument(
        "--port", type=int, default=None, help="bind port (default: [api] port, else 8080)"
    )
    p.add_argument(
        "--token",
        default=None,
        help="bearer token every request must carry (or $MINIREW_API_TOKEN, or [api] token)",
    )
    p.add_argument(
        "--root",
        default=None,
        help="store root: run directories, profiles and plans (default: runs_root)",
    )
    p.add_argument(
        "--data-dir",
        dest="data_dir",
        default=None,
        help="history store: the SQLite index, mic calibrations, target curves and preset"
        " versions (default: $MINIREW_DATA_DIR, else ~/.local/share/minirew); setting it"
        " without --root also puts the run directories under it",
    )
    p.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="allow a non-loopback bind with no token (a trusted network is assumed)",
    )
    p.add_argument(
        "--no-ui",
        dest="ui",
        action="store_false",
        default=None,
        help="do not serve the web console at /ui (API only)",
    )
    p.add_argument(
        "--backend",
        default=argparse.SUPPRESS,
        help="audio backend the sessions run on: fake (default, no hardware) or alsa",
    )
    p.add_argument(
        "--dev", action="store_true", help="reload on source changes (needs the source tree)"
    )
    p.add_argument(
        "--print-config",
        action="store_true",
        help="print the resolved settings as JSON and exit, without binding a socket",
    )
    p.set_defaults(func=cmd_serve)

    # --- scaffold stubs: real option surface, not-implemented bodies ------------
    # (none right now - STUB_COMMANDS is empty; see cmd_not_implemented)

    p = sub.add_parser(
        "optimize",
        help="turn a measurement session into a plan: report, REW text and Flex HT preset",
    )
    p.add_argument("--root", default="runs", help="run root directory (with --run-id)")
    p.add_argument("--run-id", dest="run_id", help="run to optimise (with --root)")
    p.add_argument(
        "--session",
        help="the run directory to plan from, e.g. runs/run-2026-12-25T10-00-00",
    )
    p.add_argument(
        "--from-rew",
        dest="from_rew",
        metavar="DIR",
        help="plan from a folder of REW measurement exports instead of a minirew session "
        "(PEQ only: an export carries no SPL reading and no impulse response)",
    )
    p.add_argument(
        "--rew-align",
        dest="rew_align",
        default="arrival",
        choices=("arrival", "none"),
        help="how to line up several seats of one channel: on REW's own timing note "
        "(default) or not at all",
    )
    p.add_argument(
        "--rig",
        help="rig file (.toml or .json) whose channel and seat names the REW names map onto",
    )
    p.add_argument("--target", help="target override: a curve file or a preset name (flat, harman)")
    p.add_argument("--max-filters", type=int, help="override optimizer.max_filters_per_output")
    p.add_argument(
        "--out",
        help="directory for plan.json, report.md/html, peq/ and the preset (default: plan-<run>)",
    )
    p.add_argument(
        "--template",
        help="current Flex HT preset export to write the plan onto (writes flex-ht-settings.xml)",
    )
    p.add_argument(
        "--position", help="listening position to time-align against (default: best covered)"
    )
    p.add_argument(
        "--delay-reference",
        dest="delay_reference",
        metavar="CHANNEL",
        help="output the delays are measured against (default: [delays] reference, else the "
        "first to arrive); the same knob as `minirew delays --reference`, so the plan and the "
        "delay table can be given the same convention",
    )
    p.add_argument(
        "--delay-headroom-ms",
        dest="delay_headroom_ms",
        type=float,
        metavar="MS",
        help="delay given to the reference output, so every delay stays non-negative "
        "(default: [delays] headroom_ms, 12 ms); the same knob as `minirew delays --headroom-ms`",
    )
    p.add_argument(
        "--channel",
        action="append",
        dest="channels",
        help="plan only this channel (repeatable; default: everything measured)",
    )
    p.add_argument("--smoothing", help="smoothing band to fit on (default: 1/6)")
    p.add_argument(
        "--no-multisub",
        action="store_true",
        help="fit each subwoofer on its own instead of consolidating the pair",
    )
    p.add_argument("--no-plots", action="store_true", help="skip the plots (no matplotlib needed)")
    p.add_argument(
        "--stamp",
        help="ISO-8601 date-time to stamp the plan with, for byte-reproducible artefacts",
    )
    p.add_argument("--dry-run", action="store_true", help="build and print the plan, write nothing")
    p.add_argument(
        "--plan-id",
        dest="plan_id",
        help="--remote: ask for this plan id instead of the server's generated one",
    )
    p.add_argument(
        "--cut-only",
        dest="cut_only",
        action="store_true",
        default=None,
        help="constraint: forbid positive-gain filters (the shipped policy)",
    )
    p.add_argument(
        "--no-cut-only",
        dest="cut_only",
        action="store_false",
        help="allow boosts, i.e. lift the cut-only policy for this plan",
    )
    p.add_argument(
        "--min-frequency",
        type=float,
        metavar="HZ",
        help="constraint: lowest frequency a filter may sit at",
    )
    p.add_argument(
        "--max-frequency",
        type=float,
        metavar="HZ",
        help="constraint: highest frequency a filter may sit at",
    )
    p.add_argument(
        "--remote-session",
        dest="session_id",
        help="--remote: the session id to plan (the API's name for a run id)",
    )
    _add_remote_options(p)
    p.set_defaults(func=cmd_optimize)

    p = sub.add_parser(
        "report",
        help="re-render a plan's report (md/html/REW text), or check a directory of artefacts",
    )
    p.add_argument("--root", default="runs", help="run root directory (with --run-id)")
    p.add_argument("--run-id", dest="run_id", help="run to report on (with --root)")
    p.add_argument("--session", help="the run directory to report on")
    p.add_argument(
        "--plan",
        help="an existing plan.json (or the directory holding one) to render instead of refitting",
    )
    p.add_argument(
        "--format",
        default="both",
        choices=["md", "html", "both"],
        help="which report to write (the HTML is self-contained and printable; there is no PDF)",
    )
    p.add_argument("--out", help="directory to write to (default: plan-<run>)")
    p.add_argument(
        "--template", help="also write the Flex HT preset from this plan onto a template"
    )
    p.add_argument("--no-plots", action="store_true", help="skip the plots (no matplotlib needed)")
    p.add_argument("--target", help="target override when re-fitting (curve file or preset name)")
    p.add_argument("--max-filters", type=int, help="override optimizer.max_filters_per_output")
    p.add_argument("--position", help="listening position to time-align against")
    p.add_argument(
        "--channel", action="append", dest="channels", help="report on one channel (repeatable)"
    )
    p.add_argument("--smoothing", help="smoothing band to fit on (default: 1/6)")
    p.add_argument("--stamp", help="ISO-8601 date-time to stamp the plan with")
    p.add_argument(
        "--check",
        metavar="DIR",
        help="validate the artefacts in DIR (plan/report/REW/preset) and write nothing",
    )
    p.add_argument(
        "--plan-id",
        dest="plan_id",
        help="--remote: read this stored plan back instead of the local ones",
    )
    p.add_argument("--list", action="store_true", help="--remote: list the plans the server holds")
    _add_remote_options(p)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("version", help="print the version (or a remote server's, with --remote)")
    _add_remote_options(p, token=False)
    p.set_defaults(func=cmd_version)

    p = sub.add_parser(
        "verify",
        help="the closed loop: apply the plan, re-measure, score it, refine until gains plateau",
    )
    p.add_argument(
        "--plan-id", dest="plan_id", help="--remote: the stored plan to check (required there)"
    )
    p.add_argument(
        "--plan",
        help="a plan.json (or the directory holding one) to verify instead of fitting one",
    )
    p.add_argument(
        "--session",
        help="the pre-EQ session to verify against (or, with --post-session, the run measured "
        "*after* the preset went in)",
    )
    p.add_argument("--run-id", dest="run_id", help="same as --session")
    p.add_argument(
        "--tolerance-db",
        dest="tolerance_db",
        type=float,
        help="how far measured post-EQ may sit from the plan's prediction and still be as-planned",
    )
    p.add_argument("--smoothing", help="band to read the post-EQ curves at (default: the plan's)")
    p.add_argument("--position", help="seat to read them at")
    p.add_argument(
        "--channel", action="append", dest="channels", help="narrow the comparison (repeatable)"
    )
    p.add_argument(
        "--post-session",
        dest="post_session",
        action="append",
        metavar="DIR",
        help="a run measured *after* the plan was applied (repeatable: pass 1, pass 2, ...)",
    )
    p.add_argument("--verify-id", dest="verify_id", help="ask for a specific verification id")
    p.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 unless the verdict is accepted (local), or a no-fit channel fails (remote)",
    )
    p.add_argument(
        "--max-passes",
        dest="max_passes",
        type=int,
        help="plans the loop may produce, first one included (default 3)",
    )
    p.add_argument(
        "--budget-seconds",
        dest="budget_seconds",
        type=float,
        help="wall-clock budget for the whole loop, re-measurements included (default 120)",
    )
    p.add_argument(
        "--min-gain-db",
        dest="min_gain_db",
        type=float,
        metavar="DB",
        help="a pass that buys less than this is the plateau (default 0.25)",
    )
    p.add_argument(
        "--band-max-db",
        dest="band_max_db",
        type=float,
        metavar="DB",
        help="acceptance bound on the worst octave band (default 4x the RMS tolerance)",
    )
    p.add_argument(
        "--out", help="directory for the plan and its verification (default: plan-<run>)"
    )
    p.add_argument(
        "--template",
        help="current Flex HT preset to write the verified plan onto (writes flex-ht-settings.xml)",
    )
    p.add_argument(
        "--preset-loaded",
        dest="preset_loaded",
        action="store_true",
        help="confirm the plan is already in the box, so a real backend may be re-measured",
    )
    p.add_argument("--no-plots", action="store_true", help="skip the plots (no matplotlib needed)")
    _add_remote_options(p)
    p.set_defaults(func=cmd_verify)

    # Every remaining subcommand still *parses* --remote, so a command with no remote spelling
    # gets the useful refusal from :func:`dispatch_remote` ("use `minirew fetch` then ...")
    # instead of argparse's "unrecognized arguments".  ``serve`` is excluded because its own
    # ``--token`` is the token the *server* hands out, not one it sends.
    local_only = set(sub.choices) - set(REMOTE_COMMANDS)
    for name in sorted(local_only):
        _add_remote_options(sub.choices[name], token=name != "serve")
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
    # The config file picks the backend; ``--backend`` is the one-off override on top of it (and is
    # absent by construction, ``argparse.SUPPRESS``).  Without this every command ran on the argparse
    # default, so a `minirew.toml` saying `backend = "alsa"` printed real-looking settings while
    # `audio list` enumerated the simulated rig and `measure` measured it.  `minirew serve` already
    # resolved its backend this way (server/settings.py), which is why only the CLI looked broken.
    if getattr(args, "backend", None) is None:
        args.backend = (config.audio.backend if config is not None else None) or "fake"
    # Commands that resolve a rig without being given one read the same config object, so the
    # device names in minirew.toml decide the rig instead of the built-in reference (§2).
    args.resolved_config = config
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
        # ``--remote`` is a different route through the same command: same options, same JSON
        # shape, and the server's own refusal if the command has no remote spelling at all.
        # ``--from-rew`` is not one of them: a folder of REW exports is on this machine, so the
        # remote route would refuse about a missing session and hide what the operator meant.
        # ``doctor`` is the other one (``LOCAL_ALWAYS``): "is this box ready" is a question about
        # the box it was typed on, even when $MINIREW_REMOTE points somewhere else.
        if remote_url_of(args) and getattr(args, "from_rew", None):
            raise ConfigError(
                "optimize --from-rew reads a local folder of REW exports and cannot be combined "
                "with --remote: drop --remote to plan the folder, or drop --from-rew to plan a "
                "session the server measured"
            )
        if remote_url_of(args) and str(args.command) not in LOCAL_ALWAYS:
            return int(dispatch_remote(args))
        return int(args.func(args))
    except RemoteError as exc:
        # The server already said what is wrong, in its own envelope; do not dress it up.
        print(
            f"minirew: {exc}" + (f" [request {exc.request_id}]" if exc.request_id else ""),
            file=sys.stderr,
        )
        return 2
    except MinirewError as exc:
        print(f"minirew: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"minirew: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
