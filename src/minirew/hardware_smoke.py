"""Hardware smoke test for the UMIK-2 + miniDSP Flex HT ALSA path (ticket mini-7ys.9).

The real rig fails in ways a unit test cannot see: PortAudio missing, the UMIK
enumerated but silent, the wrong capsule active, the Flex HT output muted, the
sound card looping back with 40 ms of latency, a subwoofer turned down at the amp.
:func:`run_smoke` walks the same path a measurement takes and turns each step into
a named check with a plain pass/fail and an actionable message:

1. the backend can be created and enumerates devices;
2. the capture device (UMIK) and playback device (Flex HT) resolve by name;
3. the microphone is live and quiet enough to measure (noise floor check), and the
   active capsule of a stereo UMIK-2 is identified;
4. a click measures the fixed playback->capture round-trip latency, which is what
   belongs in the rig file as ``input_latency_correction_s``;
5. a short sweep per output produces an impulse response with enough SNR and no
   clipping, i.e. the whole acquisition path works end to end.

``--self-test`` runs the whole thing against the fake backend, so CI exercises this
script too (the point of the epic's "everything must be exercised in CI").
"""

from __future__ import annotations

import math
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audio_io import (
    AudioBackend,
    DeviceInfo,
    DeviceNotFoundError,
    detect_active_capsule,
    find_umik,
    get_backend,
    measure_round_trip_latency,
    resolve_device,
)
from .calibration import normalise_mic_model
from .errors import BackendError, MinirewError
from .fake import fake_backend_for
from .impulse import ImpulseOptions, check_clipping, measure_impulse_response
from .minidsp.biquads import DEFAULT_SAMPLE_RATE_HZ
from .rig import Rig, reference_rig
from .signals import (
    SweepSpec,
    describe_sweep,
    make_log_sweep,
    place_in_channels,
    sweep_start_index,
)
from .spl import noise_floor_dbfs
from .util import Duration, delay_ms_for_distance, format_table, lin_to_db, rms, seconds_to_samples

MAX_QUIET_DBFS = -70.0
MIN_SNR_DB = 20.0


@dataclass
class Check:
    """One named smoke-test check."""

    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False
    hint: str = ""

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "skipped": self.skipped,
            "detail": self.detail or None,
            "hint": self.hint or None,
        }

    def __str__(self) -> str:
        mark = "skip" if self.skipped else ("ok  " if self.ok else "FAIL")
        return f"[{mark}] {self.name}: {self.detail}" + (
            f" -> {self.hint}" if self.hint and not self.ok else ""
        )


@dataclass
class SmokeReport:
    """All checks, with an overall verdict."""

    checks: list[Check] = field(default_factory=list)
    backend: str = ""
    latency_ms: float | None = None
    per_output: list[dict[str, Any]] = field(default_factory=list)
    duration_s: float = 0.0

    def add(
        self, name: str, ok: bool, detail: str = "", *, skipped: bool = False, hint: str = ""
    ) -> Check:
        check = Check(name=name, ok=bool(ok), detail=detail, skipped=skipped, hint=hint)
        self.checks.append(check)
        return check

    @property
    def ok(self) -> bool:
        return all(check.ok or check.skipped for check in self.checks)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "latency_ms": None if self.latency_ms is None else round(self.latency_ms, 3),
            "duration_s": round(self.duration_s, 3),
            "checks": [c.to_json_dict() for c in self.checks],
            "per_output": self.per_output,
        }

    def table(self) -> str:
        rows = [
            ["skip" if c.skipped else ("ok" if c.ok else "FAIL"), c.name, c.detail, c.hint]
            for c in self.checks
        ]
        return format_table(["status", "check", "detail", "hint"], rows, align="<^^<")

    def summary(self) -> str:
        passed = sum(1 for c in self.checks if c.ok and not c.skipped)
        skipped = sum(1 for c in self.checks if c.skipped)
        failed = sum(1 for c in self.checks if not c.ok and not c.skipped)
        return f"smoke ({self.backend}): {passed} ok, {skipped} skipped, {failed} failed"


#: Host APIs that resample under the hood and therefore cannot be trusted for timing.
PLUGIN_HOST_APIS = ("pipewire", "pulse", "alsa plug-in", "plug-in")
#: Groups that grant access to the sound card on a normal Linux desktop.
AUDIO_GROUPS = ("audio", "pipewire", "pulse", "pulse-access", "pulse-rt", "realtime")


def _rate_support(
    backend: Any, wanted: float, *, label: str, device: Any
) -> tuple[bool | None, str]:
    """Ask the backend whether ``device`` opens at ``wanted``: ``(verdict, why_unknown)``.

    Duck-typed on purpose: the simulated and stub backends have no rates to check, and a probe that
    fails must not turn into a false "incompatible hardware" verdict. A backend may answer with a
    plain bool or with something carrying ``.ok``/``.reason``.
    """
    probe = getattr(backend, "rate_support", None)
    if probe is None:
        return None, "this backend has no sample rates to check"
    kind = "input" if label == "capture" else "output"
    try:
        answer = probe(wanted, kind=kind, device=device, channels=1)
    except Exception as exc:  # noqa: BLE001 - never let a capability probe break the probe
        return None, f"the rate check itself failed: {exc}"
    ok = getattr(answer, "ok", answer)
    reason = str(getattr(answer, "reason", "") or "")
    return (None if ok is None else bool(ok)), reason


#: Where the kernel says which sound cards are bound.  Read-only, and the only way to tell
#: "no such device" from "the kernel has it and PortAudio did not list it".
ASOUND_CARDS = Path("/proc/asound/cards")


def kernel_card_names(path: Path = ASOUND_CARDS) -> list[str]:
    """The long card names the kernel has bound, from ``/proc/asound/cards``.

    ``[ 2]\tFlex HT`` and ``[ 0]\tHDA-Intel PCH`` - which is a different string from whatever
    PortAudio calls the same card, so matching is by shared word, not equality.  An empty list
    means the file is not there (a container), not that the machine has no audio.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    names: list[str] = []
    for match in re.finditer(r"^\s*\[?\s*\d+\]?\s+(.+?)\s*$", text, flags=re.MULTILINE):
        name = match.group(1)
        # Lines look like "1 [U0x65f0x273    ]: USB-Audio - USB Microphone"; the useful part is
        # after the " - ", or the whole bracket-less remainder on the shorter format.
        names.append(name.rsplit(" - ", 1)[-1].strip() or name.strip())
    return [n for n in names if n]


def _kernel_has_card(wanted: str, cards: list[str]) -> str | None:
    """The kernel card that corresponds to a device name the backend did not offer, if any.

    ``"Flex HT"`` has to match both the kernel's ``Flex HT`` and a PortAudio name like
    ``Flex HT: USB Audio (hw:2,0)``, so this compares significant words either way and is
    deliberately loose: the question is only "is the box on the bus at all".
    """
    want = {w for w in re.split(r"[^0-9a-z]+", wanted.lower()) if len(w) > 2}
    if not want:
        return None
    for card in cards:
        have = {w for w in re.split(r"[^0-9a-z]+", card.lower()) if len(w) > 2}
        if want & have:
            return card
    return None


def unlisted_kernel_cards(devices: list[Any], cards: list[str]) -> list[str]:
    """Kernel cards that the audio backend did not offer a device for.

    This is the gap a USB DAC lands in when the driver bound the card but PortAudio refused to
    enumerate it - the card is in :file:`/proc/asound/cards`, ``aplay -l`` may even see it, and
    every audio tool built on PortAudio (this one included) simply never offers it. Naming the card
    is the whole diagnosis; without it the operator concludes the box is dead.
    """
    names = " ".join(str(getattr(d, "name", d)) for d in devices).lower()
    missing: list[str] = []
    for card in cards:
        words = {w for w in re.split(r"[^0-9a-z]+", card.lower()) if len(w) > 2}
        if not words:
            continue  # a card named "HT" says nothing worth reporting
        if not any(word in names for word in words):
            missing.append(card)
    return missing


def _check_mic_model(report: SmokeReport, rig: Rig, device: Any, *, backend_name: str) -> None:
    """Does the capture device match the mic model the rig describes?

    ``rig.mic_model`` is not a label: it is the nominal dBV/Pa that the dBFS-to-dB-SPL scale is
    built from (see :data:`minirew.calibration.MIC_MODELS`), so a wrong one moves *every* level in
    the run by a constant - and every trim solved from those levels inherits it. Nothing downstream
    notices, because §5's gate, the QC verdicts and the verification pass all share the same wrong
    scale and agree with each other perfectly. That is why this is a failed check rather than a note.
    """
    claimed = str(rig.mic_model)
    with suppress(ValueError):  # pragma: no cover - Rig.validate rejects these before we get here
        claimed = normalise_mic_model(claimed)
    if "fake" in str(backend_name).lower():
        report.add(
            "mic-model",
            True,
            f"simulated capture device; the rig describes a {claimed}",
            skipped=True,
        )
        return
    found = getattr(device, "umik_model", None)
    if not found:
        report.add(
            "mic-model",
            True,
            f"{device.name} is not a UMIK; levels use mic_model = {claimed}",
            skipped=True,
        )
        return
    if found == claimed:
        report.add("mic-model", True, f"{device.name} matches mic_model = {claimed}")
        return
    report.add(
        "mic-model",
        False,
        f"the rig says mic_model = {claimed} but the capture device is {found.upper()}",
        hint=(
            "the model is the nominal dBV/Pa behind every dB SPL number: a UMIK-1 described as "
            "umik2 reads 12 dB low with an `AGain = 18dB` calibration file (6 dB without one), and "
            "every trim from `minirew trims` inherits that offset. Fix mic_model in the rig file."
        ),
    )


def _device_rate_note(wanted: float) -> str:
    """Why a rig that measures at anything other than the box's own rate is asking for trouble.

    A UMIK calibration file is a decibel scale and carries no rate, so 44.1 kHz does not touch the
    SPL calibration at all. What it does touch is everything downstream that is *addressed* in the
    device's own samples: the peq fit is designed at ``DEFAULT_SAMPLE_RATE_HZ`` (the Flex's DSP
    rate) while verification and refinement re-read those filters at the rig's rate, which skews the
    comparison by 48/44.1 - about 8.8 % in frequency - whenever the two disagree.
    """
    if abs(wanted - float(DEFAULT_SAMPLE_RATE_HZ)) <= 1.0:
        return ""
    return (
        f"note: a rig at {wanted:.0f} Hz does not change the SPL calibration (a UMIK file is a "
        f"decibel scale, no rate in it), but the fit is designed at the box's own "
        f"{DEFAULT_SAMPLE_RATE_HZ} Hz and read back at {wanted:.0f} Hz, an 8.8 % frequency skew in "
        "verification: keep the rig at the rate the box's DSP runs at unless it refuses it"
    )


def _check_samplerate(
    report: SmokeReport,
    rig: Rig,
    in_dev: DeviceInfo,
    out_dev: DeviceInfo,
    backend: Any = None,
) -> None:
    """USB mics quietly sit at 44.1 kHz and ALSA plug/PipeWire resample for you.

    Both are fatal here: the first makes every measured delay wrong by 8 %, the
    second adds an unknown, drifting latency.  Name the offending device and the fix
    instead of measuring nonsense.
    """
    wanted = float(rig.samplerate)
    odd = [
        (label, device)
        for label, device in (("capture", in_dev), ("playback", out_dev))
        if device.default_samplerate and abs(float(device.default_samplerate) - wanted) > 1.0
    ]
    # A card's *default* rate is a leftover, not a limit: ALSA's hardware device takes the rate from
    # whoever opens it, so a DAC sitting at 44.1k is not one bit incompatible with a 48k
    # measurement. The question that matters is whether the device will *open* at the rig's rate -
    # and two cards with different defaults is a state no rig value can satisfy, so it must never be
    # reported as one unless a card actually refuses.
    refused: list[str] = []
    harmless: list[str] = []
    unchecked: list[str] = []
    reasons: list[str] = []
    for label, device in odd:
        note = f"{label} {device.name} defaults to {device.default_samplerate:.0f} Hz"
        support, why = _rate_support(backend, wanted, label=label, device=device)
        if support is False:
            refused.append(f"{note} and will not open at {wanted:.0f} Hz")
        elif support is True:
            harmless.append(note)
        else:
            unchecked.append(note)
            if why:
                reasons.append(why)
    if refused:
        report.add(
            "sample-rate",
            False,
            "; ".join(refused),
            hint="no rig value satisfies two cards with different defaults, so pick a rate they "
            f"both open at: `aplay -D hw:<card>,0 -f S16_LE -r {wanted:.0f} -c 2 -d 1 /dev/zero` "
            "names the one that refuses (a refusal while something else owns the PCM is a busy "
            "device, not a rate limit). " + _device_rate_note(wanted),
        )
    elif unchecked:
        # Could not ask, and a leftover default is not a fault: report it, say why it is unknown,
        # and never fail a state no rig value could ever satisfy.
        report.add(
            "sample-rate",
            True,
            "; ".join(unchecked) + f", while the rig asks for {wanted:.0f} Hz",
            skipped=True,
            hint=("; ".join(reasons) or "nothing could be asked of this backend")
            + f" - so the {wanted:.0f} Hz rate is unverified, not wrong. Two cards with different "
            "defaults is a state no rig value satisfies, and a default is only what the last opener "
            "left behind. Settle it by hand: `sudo fuser -v /dev/snd/*` first (a busy PCM refuses "
            f"every rate), then `aplay -D hw:<card>,0 -f S16_LE -r {wanted:.0f} -c 2 -d 1 "
            "/dev/zero` (deployment.md 6.1). " + _device_rate_note(wanted),
        )
    elif harmless:
        report.add(
            "sample-rate",
            True,
            "; ".join(harmless) + f", and all of them open at {wanted:.0f} Hz",
            hint="a card's default rate is only what the last opener left behind; on the hardware "
            "device the stream sets the rate. Through a `plug:`/Pulse path it would be resampling "
            "instead (deployment.md 6.1). " + _device_rate_note(wanted),
        )
    else:
        report.add(
            "sample-rate",
            True,
            f"capture and playback default to {wanted:.0f} Hz",
            hint=_device_rate_note(wanted),
        )
    plugins = [
        f"{label} {device.name} ({device.host_api})"
        for label, device in (("capture", in_dev), ("playback", out_dev))
        if any(token in str(device.host_api).lower() for token in PLUGIN_HOST_APIS)
    ]
    if plugins:
        report.add(
            "resampling-plugin",
            True,
            "plugin/virtual device in the path: " + ", ".join(plugins),
            skipped=True,
            hint="a resampling plugin adds an unknown, drifting delay: use the hardware device "
            "(alsa host api) for measurements",
        )


def _check_permissions(
    report: SmokeReport, *, groups: set[str] | None = None, dev_snd: Path | None = None
) -> None:
    """Can this user open the sound card at all?

    Missing ``audio`` group membership is the most common "no devices" report on
    Linux, so check it before blaming the app.
    """
    dev_snd = Path("/dev/snd") if dev_snd is None else dev_snd
    if groups is None:
        try:
            import grp

            names = {grp.getgrgid(g).gr_name for g in os.getgroups()}
        except Exception:  # noqa: BLE001 - non-POSIX, or a container without grp
            names = set()
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            names.add("audio")  # root can open anything
    else:
        names = set(groups)
    nodes = sorted(path.name for path in dev_snd.glob("*")) if dev_snd.is_dir() else []
    if not nodes:
        # Containers and CI boxes have no card nodes at all - nothing to check there.
        report.add(
            "audio-permissions",
            True,
            f"no {dev_snd} nodes visible (container or software device)",
            skipped=True,
            hint="on the real machine: sudo usermod -aG audio $USER, then log out and in",
        )
    elif names & set(AUDIO_GROUPS):
        granted = ", ".join(sorted(names & set(AUDIO_GROUPS))) or "root"
        report.add(
            "audio-permissions",
            True,
            f"sound card access via {granted}; {len(nodes)} /dev/snd node(s)",
        )
    else:
        report.add(
            "audio-permissions",
            False,
            f"not a member of any of {', '.join(AUDIO_GROUPS)}; {dev_snd} has {len(nodes)} node(s)",
            hint="sudo usermod -aG audio $USER (then log out and in), or install a udev rule: "
            'SUBSYSTEM=="sound", MODE="0666"',
        )


def run_smoke(
    *,
    backend: AudioBackend | str = "fake",
    rig: Rig | None = None,
    output_device: str | None = None,
    input_device: str | None = None,
    mic_model: str | None = None,
    level_dbfs: float = -20.0,
    quick_sweep: bool = True,
    check_outputs: bool = True,
    channels: list[str] | None = None,
    groups: set[str] | None = None,
    dev_snd: Path | None = None,
    asound_cards: Path | None = None,
) -> SmokeReport:
    """Run every smoke check and return the report (never raises).

    ``mic_model`` is the model digit the capture-device fallback searches for (``"1"``, ``"2"``);
    it defaults to the digit in ``rig.mic_model``, because the rig - not this function - is what
    the operator configured.
    """
    timer = Duration.start()
    rig = rig or reference_rig()
    asound_cards = ASOUND_CARDS if asound_cards is None else asound_cards
    if mic_model is None:
        mic_model = normalise_mic_model(rig.mic_model).removeprefix("umik") or None
    backend_name = getattr(backend, "name", str(backend))
    report = SmokeReport(backend=str(backend_name))

    # 1. backend + devices --------------------------------------------------
    try:
        backend = backend if not isinstance(backend, str) else get_backend(backend)
    except BackendError as exc:
        report.add(
            "backend-available", False, str(exc), hint="install libportaudio2 / use --backend fake"
        )
        report.duration_s = timer.seconds
        return report
    report.add("backend-available", True, f"{backend.name} backend ready")

    try:
        devices = backend.devices()
    except Exception as exc:  # noqa: BLE001 - report, never crash
        report.add("enumerate-devices", False, f"{type(exc).__name__}: {exc}")
        report.duration_s = timer.seconds
        return report
    inputs = [d for d in devices if d.is_capture]
    outputs = [d for d in devices if d.is_playback]
    report.add(
        "enumerate-devices",
        bool(devices),
        f"{len(inputs)} capture / {len(outputs)} playback device(s)",
        hint="no devices at all: check the card is not claimed by another process",
    )

    # 2. device resolution ---------------------------------------------------
    want_in = input_device or rig.input_device
    want_out = output_device or rig.output_device
    try:
        in_dev = resolve_device(devices, want_in, kind="input")
        report.add(
            "capture-device",
            True,
            f"{in_dev.index}: {in_dev.name} ({in_dev.max_input_channels} ch)",
        )
    except DeviceNotFoundError as exc:
        try:
            in_dev = find_umik(devices, model=mic_model)
            report.add("capture-device", True, f"found by UMIK search: {in_dev.name}")
        except DeviceNotFoundError:
            report.add(
                "capture-device",
                False,
                str(exc),
                hint="pass --input with the exact ALSA name or index",
            )
            report.duration_s = timer.seconds
            return report
    # 2b. the mic that answered against the mic the rig describes.
    _check_mic_model(report, rig, in_dev, backend_name=str(backend_name))

    try:
        out_dev = resolve_device(devices, want_out, kind="output")
        report.add(
            "playback-device",
            True,
            f"{out_dev.index}: {out_dev.name} ({out_dev.max_output_channels} ch)",
        )
    except DeviceNotFoundError as exc:
        # "no such playback device" has two opposite causes, and only the audio backend cannot tell
        # them apart: the box is not on the bus, or it is on the bus (the kernel bound it) and
        # PortAudio refused to list it.  The kernel's own card list settles which.
        detail, hint = str(exc), "pass --output with the exact ALSA name or index"
        card = _kernel_has_card(str(want_out), kernel_card_names(asound_cards))
        if card is not None:
            detail += f"; the kernel bound {card!r}, so the box is on USB"
            hint = (
                "the backend would not open it, which is what a session audio server holding the "
                "card looks like from the outside: `sudo fuser -v /dev/snd/*` names the process, and "
                "if it runs as *you* it is PipeWire/WirePlumber - `systemctl --user mask pipewire "
                "pipewire-pulse wireplumber` for a measurement box (docs/deployment.md 6.2), or "
                "power-cycle the box if the kernel only lists its control interface"
            )
        report.add("playback-device", False, detail, hint=hint)
        report.duration_s = timer.seconds
        return report

    # 3. sample rate and card permissions - the two things that break USB mics ----
    _check_samplerate(report, rig, in_dev, out_dev, backend)
    _check_permissions(report, groups=groups, dev_snd=dev_snd)

    # 4. mic is live and quiet ----------------------------------------------
    try:
        record = backend.record(
            duration_s=0.25,
            samplerate=rig.samplerate,
            input=want_in,
            input_channels=max(1, rig.input_channels),
        )
        floors = record.noise_floor_dbfs(samples=record.samples)
        loudest = max(floors)
        report.add(
            "mic-noise-floor",
            loudest < MAX_QUIET_DBFS,
            f"capsule noise floor {loudest:.1f} dBFS",
            hint="too loud: check gain staging / remove the room noise source",
        )
        if record.channels > 1:
            capsule = detect_active_capsule(record)
            report.add(
                "mic-capsule",
                True,
                f"active capsule is channel {capsule} of {record.channels}; set mic_capsule="
                f"{'left' if capsule == 0 else 'right'}",
            )
        else:
            report.add("mic-capsule", True, "mono capture device", skipped=True)
    except Exception as exc:  # noqa: BLE001
        report.add(
            "mic-noise-floor",
            False,
            f"{type(exc).__name__}: {exc}",
            hint="is the UMIK plugged in and free?",
        )

    # 5. round-trip latency --------------------------------------------------
    try:
        first = rig.enabled_channels[0]
        delay = measure_round_trip_latency(
            backend,
            samplerate=rig.samplerate,
            output=want_out,
            input=want_in,
            input_channels=max(1, rig.input_channels),
            capsule=rig.mic_capsule,
            output_index=first.output_index,
        )
        round_trip_ms = 1000.0 * delay.lag_samples / rig.samplerate
        # What belongs in the rig file is the *electrical* device delay, so take the
        # direct-flight time of the probed speaker off the round trip.
        flight_ms = (
            delay_ms_for_distance(rig.positions[0].distance_to(first.position_m))
            if first.position_m is not None
            else 0.0
        )
        report.latency_ms = round_trip_ms - flight_ms
        report.add(
            "loopback-latency",
            0.0 <= report.latency_ms < 250.0,
            f"playback->capture round trip {round_trip_ms:.2f} ms via {first.name}, minus the predicted "
            f"{flight_ms:.2f} ms flight time = {report.latency_ms:.2f} ms device delay; put "
            f"input_latency_correction_s = {report.latency_ms / 1000.0:.6f} in the rig file",
            hint="an implausible delay means the capture is not hearing the playback",
        )
    except Exception as exc:  # noqa: BLE001
        report.add("loopback-latency", False, f"{type(exc).__name__}: {exc}", skipped=True)

    # 6. one short sweep per output -----------------------------------------
    if check_outputs:
        selected = rig.select_channels(channels)
        for channel in selected:
            entry = _smoke_output(
                backend,
                rig,
                channel.name,
                level_dbfs=level_dbfs,
                quick=quick_sweep,
                output_device=want_out,
                input_device=want_in,
            )
            report.per_output.append(entry)
            report.add(
                f"sweep[{channel.name}]",
                bool(entry["ok"]),
                entry.get("detail", ""),
                hint=entry.get("hint", ""),
            )
    report.duration_s = timer.seconds
    return report


def _smoke_output(
    backend: AudioBackend,
    rig: Rig,
    channel_name: str,
    *,
    level_dbfs: float,
    quick: bool,
    output_device: str | None,
    input_device: str | None,
) -> dict[str, Any]:
    """Measure one output and summarise it for the smoke report."""
    sr = rig.samplerate
    channel = rig.channel(channel_name)
    if quick:
        # Stay inside the channel's own band: a sub on an 80 Hz crossover simply
        # cannot reproduce a 200 Hz - 8 kHz sweep, and that is not a fault.
        low, high = channel.band_hz
        top = min(high, 8_000.0)
        if math.log2(top / low) < 1.5:
            top = high
        spec = SweepSpec(
            fstart=low,
            fend=top,
            duration_s=2.0 if channel.is_sub else 1.5,
            level_dbfs=level_dbfs,
            trailing_silence_s=0.25,
        )
    else:
        spec = rig.sweep_for(channel).with_level(level_dbfs)
    sweep = make_log_sweep(spec, sr)
    lead = sweep_start_index(spec, sr)
    playback = place_in_channels(sweep, rig.output_channel_count(), channel.output_index)
    try:
        capture = backend.play_capture(
            playback,
            samplerate=sr,
            output=output_device,
            input=input_device,
            input_channels=max(1, rig.input_channels),
            tail_s=spec.trailing_silence_s,
            context={"position": rig.positions[0].name, "channel": channel.name},
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "channel": channel_name,
            "ok": False,
            "detail": f"capture failed: {exc}",
            "hint": "check the cable",
        }
    mic = capture.capsule(rig.mic_capsule)
    clip = check_clipping(mic)
    noise_samples = max(min(lead, seconds_to_samples(0.05, sr)), 64)
    # Quietest-block floor: a crossover (or the simulation's band limiting) pre-rings
    # backwards into the lead-in, and counting that as noise would fake a bad SNR.
    noise_dbfs = noise_floor_dbfs(mic[:noise_samples], sr)
    signal_dbfs = float(lin_to_db(max(float(rms(mic[noise_samples:])), 1e-15)))
    snr = signal_dbfs - noise_dbfs
    detail = f"capture peak {clip.peak_dbfs:+.1f} dBFS, level {signal_dbfs:.1f} dBFS, noise {noise_dbfs:.1f} dBFS"
    if snr < MIN_SNR_DB:
        return {
            "channel": channel_name,
            "ok": False,
            "detail": detail + f", SNR {snr:.1f} dB",
            "hint": "output muted at the amp, wrong output index, or the mic is not in the room",
        }
    try:
        ir = measure_impulse_response(
            mic,
            sweep,
            sr,
            options=ImpulseOptions(
                ir_length_s=0.25, band_hz=(spec.low_hz, min(spec.high_hz, sr / 2 * 0.98))
            ),
            sweep_start=lead,
            noise_floor_samples=noise_samples,
        )
    except MinirewError as exc:
        return {
            "channel": channel_name,
            "ok": False,
            "detail": detail + f"; deconvolution failed: {exc}",
            "hint": "",
        }
    detail += f"; {ir.summary()}"
    ok = snr >= MIN_SNR_DB and not (ir.clip and ir.clip.clipped)
    return {
        "channel": channel_name,
        "ok": ok,
        "detail": detail,
        "hint": "" if ok else "lower the playback level (currently the capture clipped)",
        "spl_db": round(float(20 * math.log10(max(float(rms(mic)), 1e-15) / 2e-5)), 2),
        "play_level_dbfs": spec.level_dbfs,
        "sweep": describe_sweep(spec, sr),
    }


__all__ = [
    "AUDIO_GROUPS",
    "Check",
    "SmokeReport",
    "fake_backend_for",
    "run_smoke",
]
