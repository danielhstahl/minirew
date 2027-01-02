"""The live controls a person (or a phone) asks for: status, preset, source, master, labels.

``mini-pep.7`` is the ticket that asks for the second half of the remote story: after a plan has
been reviewed and written, the operator still wants to *use* the box from the sofa - recall the
night preset, mute the room, put the TV's optical in instead of the USB, and give the eight
outputs the names the room actually has.  ``minirew.device`` is the transport and
[ADR 0004](../../docs/adr/0004-minidsp-transport.md) is the decision it implements; this module is
the small vocabulary on top of it: what the box can be asked to do, what it can be *asked about*,
and what neither this module nor anything else can honestly report.

Three rules run through everything here, and all three come from the ADR:

* **the gate stays shut.**  Every mutating call goes through :func:`apply_control`, which refuses
  with :class:`~minirew.errors.DeviceWriteGated` until ``WRITES_ENABLED`` is flipped on real
  hardware.  A refusal carries the payload it *would* have sent, because "gated" is not the same
  as "vague".
* **what the box cannot report is said to be unreportable.**  ``GET /devices/{i}`` answers with a
  *status summary*: master gain, master mute, the active preset, the active source, the Dirac
  flag and - on a recognised box - level meters.  That is the whole readable surface (upstream
  says so itself: the settings visible after a change are master gain, mute, preset, source and
  Dirac status).  Per-output gain, mute and delay are **not** in it, and no amount of
  ``--force-kind`` changes that.  So :func:`preset_view` reads them from the preset file of record
  and labels them as the file's numbers, and a per-output mute is reported as ``None`` with a
  reason rather than guessed from a status word whose vocabulary this repo has openly recorded as
  undetermined (docs/minidsp-xml.md §10).
* **a label is a file's business.**  The sixteen ``<label>`` elements are metadata, not words: the
  daemon's config body has no label field at all, so renaming ``Output1`` is a *store* operation
  (a new version of the preset, through :meth:`~minirew.history.PresetStore.set_labels`), and the
  name reaches the box when the file is loaded.  Nothing here pretends to write a name over USB.

Naming is minirew's, because the box has none to give: the device knows its preset slots by number
and nothing else, so :class:`DeviceBook` keeps the operator's names for them next to the history
store.  That is a small file with an honest header - names are what the operator called them, not
what the box was told.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .device import (
    SOURCE_NOT_INSTALLED,
    VERDICT_OTHER,
    WRITE_GATE_REASON,
    WRITES_ENABLED,
    DaemonClient,
    DaemonDevice,
    DeviceIdentity,
    classify,
    resolve_daemon_url,
    source_access,
)
from .errors import DeviceTransportError, DeviceWriteGated
from .util import iso_now

__all__ = [
    "MAX_MASTER_GAIN_DB",
    "MIN_MASTER_GAIN_DB",
    "MAX_PRESET_SLOT",
    "ControlPlan",
    "DeviceBook",
    "MasterReading",
    "StatusReport",
    "apply_control",
    "build_master_change",
    "build_preset_select",
    "build_source_select",
    "preset_view",
    "read_status",
]

#: The master volume range the daemon's own schema states (``MasterStatus.volume``, "a gain
#: between -127 and 0 dB").  Refusing outside it here is what keeps a typo in a phone field from
#: becoming a 0 dB hit to the amplifiers.
MIN_MASTER_GAIN_DB = -127.0
MAX_MASTER_GAIN_DB = 0.0

#: The daemon's ``preset`` field is a ``u8``.  minirew does **not** renumber it: the number
#: ``GET /devices/{i}`` reports is the number a write takes (upstream's own status example reads
#: ``MasterStatus { preset: 0, ... }``, so the box's own numbering starts at 0 - renumbering it
#: to 1-based here would be a lie a user would have to learn).
MAX_PRESET_SLOT = 255


# =================================================================================
# reading the box
# =================================================================================


@dataclass(frozen=True, slots=True)
class MasterReading:
    """The readable half of the box's state, as ``GET /devices/{i}`` reported it.

    Every field is ``None`` when the daemon did not answer it, and :attr:`missing` keeps the list
    of what did not come back so a report can say "unreported" instead of showing a zero.
    """

    gain_db: float | None = None
    mute: bool | None = None
    preset: int | None = None
    source: str | None = None
    dirac: bool | None = None
    missing: tuple[str, ...] = ()

    @classmethod
    def from_summary(cls, summary: Mapping[str, Any]) -> MasterReading:
        """Read one ``StatusSummary`` body (``{master: {...}, input_levels, output_levels}``).

        The key is ``master`` here and ``master_status`` on the *write* body (the daemon's
        OpenAPI uses one name for reading and another for writing); both are accepted so a
        firmware or daemon rename is not a crash.
        """
        block = summary.get("master")
        if not isinstance(block, Mapping):
            block = summary.get("master_status")
        block = block if isinstance(block, Mapping) else {}
        gain = _number(block.get("volume", block.get("gain")))
        mute = _bool(block.get("mute"))
        preset = _int_or_none(block.get("preset"))
        source = _text(block.get("source", block.get("input")))
        dirac = _bool(block.get("dirac"))
        missing = tuple(
            name
            for name, value in (
                ("gain", gain),
                ("mute", mute),
                ("preset", preset),
                ("source", source),
            )
            if value is None
        )
        return cls(
            gain_db=gain, mute=mute, preset=preset, source=source, dirac=dirac, missing=missing
        )

    def as_mapping(self) -> dict[str, Any]:
        return {
            "gain_db": self.gain_db,
            "mute": self.mute,
            "preset": self.preset,
            "source": self.source,
            "dirac": self.dirac,
            "missing": list(self.missing),
        }

    def text(self) -> str:
        def say(value: Any, suffix: str = "") -> str:
            return "unreported" if value is None else f"{value}{suffix}"

        return (
            f"gain {say(self.gain_db, ' dB')}  mute {say(self.mute)}  "
            f"preset {say(self.preset)}  source {say(self.source)}"
        )


@dataclass(frozen=True, slots=True)
class StatusReport:
    """One ``GET /devices`` + ``GET /devices/{i}`` read, with the verdict and the caveats."""

    daemon_url: str
    device: DaemonDevice | None = None
    master: MasterReading | None = None
    meters_reported: bool = False
    sources: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.error is None and self.device is not None

    def to_mapping(self) -> dict[str, Any]:
        return {
            "daemon_url": self.daemon_url,
            "reachable": self.error is None,
            "ok": self.ok,
            "writes_enabled": WRITES_ENABLED,
            "error": self.error,
            "device": None if self.device is None else self.device.as_mapping(),
            "master": None if self.master is None else self.master.as_mapping(),
            "meters_reported": self.meters_reported,
            "sources": dict(self.sources),
            "notes": list(self.notes),
        }

    def text(self) -> str:
        lines = [
            f"minidsp-rs daemon  {self.daemon_url}",
            f"live writes        {'enabled' if WRITES_ENABLED else 'disabled (ADR 0004 gate)'}",
        ]
        if self.error is not None:
            return "\n".join([*lines, "", self.error])
        assert self.device is not None  # ok implies a device
        device = self.device
        lines += [
            "",
            f"[{device.index}] {device.product_name or 'unnamed'} at {device.url or '-'}",
            f"     {device.identity.text()}  ->  {device.verdict}",
        ]
        if self.master is not None:
            lines += ["", f"master             {self.master.text()}"]
        lines += [
            "",
            f"meters             {'the daemon reports level meters' if self.meters_reported else 'no level meters reported'}"
            " (minirew does not read them either way: ADR 0004 Decision 4)",
        ]
        if self.sources:
            selectable = self.sources.get("selectable") or []
            lines += [
                "input source       "
                + (
                    "switchable: " + ", ".join(str(name) for name in selectable)
                    if selectable
                    else str(self.sources.get("reason") or "not switchable on this box")
                )
            ]
        for note in self.notes:
            lines.append(f"note: {note}")
        return "\n".join(lines)


def read_status(
    client: DaemonClient,
    device_index: int = 0,
    *,
    device: DaemonDevice | None = None,
) -> StatusReport:
    """Ask the box what it is and what it is doing.  Never writes, never guesses.

    Two reads, no connection kept: ``GET /devices`` for the identity (and so the verdict),
    ``GET /devices/{i}`` for the status summary.  A daemon that answers one and not the other is
    reported as such rather than half-shown.
    """
    try:
        if device is None:
            devices = client.list_devices()
            if device_index >= len(devices):
                return StatusReport(
                    daemon_url=client.url,
                    error=(
                        f"{client.url} reports {len(devices)} device(s); index {device_index}"
                        " is not one of them (--device-index)"
                    ),
                )
            device = devices[device_index]
        summary = client.status(device.index)
    except DeviceTransportError as exc:
        return StatusReport(daemon_url=client.url, error=str(exc))
    master = MasterReading.from_summary(summary)
    meters = bool(summary.get("input_levels") or summary.get("output_levels"))
    access = source_access(device.identity)
    notes = [
        "per-output gain/mute/delay are not readable over this transport (upstream: only master"
        " gain, mute, preset, source and Dirac status are visible after a change); read them from"
        " the preset file - `minirew xml inspect`, or the device panel's preset-of-record table",
    ]
    if master.source == SOURCE_NOT_INSTALLED and not access.readable:
        notes.append(
            f"the box answered {SOURCE_NOT_INSTALLED} for its input, which is what a tableless"
            " device says rather than a measurement (upstream `Source::from_id` falls back to it)"
        )
    if master.missing:
        notes.append("the daemon did not report: " + ", ".join(master.missing))
    return StatusReport(
        daemon_url=client.url,
        device=device,
        master=master,
        meters_reported=meters,
        sources={**access.as_mapping(), "active": master.source},
        notes=tuple(notes),
    )


# =================================================================================
# the preset file of record (the half that *is* readable)
# =================================================================================


def preset_view(
    xml: str | bytes, *, name: str = "preset", version: int | None = None
) -> dict[str, Any]:
    """A stored preset as the device panel needs it: labels, per-output state, and honesty.

    The Flex HT cannot report its outputs, so the outputs the panel shows are the file's, and the
    payload says so (``"read_from": "preset"``).  Values come from the same reader
    ``minirew xml inspect`` uses, so a number on the screen is a number in the ``hex`` words.

    Per-output **mute** is ``None`` for every row on purpose: the preset's mute-adjacent words are
    ``*_status`` values whose 1/2/3 vocabulary is recorded as undetermined
    (docs/minidsp-xml.md §10), and inventing a mute bit is how a panel ends up lying about a
    silent output.
    """
    from .minidsp import config_io

    text = xml.decode("utf-8") if isinstance(xml, bytes) else str(xml)
    config = config_io.loads(text.encode("utf-8"), source=name)
    rows: list[dict[str, Any]] = []
    for number in range(1, len(config.channels) + 1):
        channel = config.channel(number)
        live = sum(1 for slot in channel.peq if slot.applied and not slot.is_pass_through)
        rows.append(
            {
                "output": number,
                "index": number - 1,
                "label": channel.output_label,
                "gain_db": round(channel.gain_db, 4),
                "delay_ms": round(channel.delay_ms, 4),
                "delay_samples": channel.delay_samples,
                "inverted": bool(channel.polarity),
                "peq_live": live,
                "peq_slots": len(channel.peq),
                "mute": None,
            }
        )
    return {
        "name": name,
        "version": version,
        "dspversion": config.dspversion,
        "read_from": "preset",
        "input_labels": list(config.input_labels),
        "output_labels": list(config.output_labels),
        "outputs": rows,
        "note": (
            "these are the values in the preset file, not a readback of the box: the daemon's"
            " status endpoint carries master state and meters only (ADR 0004)"
        ),
    }


# =================================================================================
# the controls
# =================================================================================


@dataclass(frozen=True, slots=True)
class ControlPlan:
    """One intent, as the daemon would receive it - plus whether it may be sent at all.

    The shape mirrors :class:`~minirew.device.PushPlan` deliberately: ``endpoint`` + ``body`` +
    ``cli_commands`` + ``notes``, and a refusal that is a sentence with a pointer in it.  A
    refusal is not an empty result; the caller (CLI or API) still shows what would have been sent.
    """

    daemon_url: str
    device_index: int
    summary: str
    body: dict[str, Any]
    cli_commands: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    refusal: str | None = None

    @property
    def endpoint(self) -> str:
        return f"POST /devices/{self.device_index}/config"

    @property
    def sends(self) -> bool:
        """Whether this plan may be posted right now (gate and refusal both checked)."""
        return WRITES_ENABLED and self.refusal is None

    def as_mapping(self) -> dict[str, Any]:
        return {
            "daemon_url": self.daemon_url,
            "device_index": self.device_index,
            "endpoint": self.endpoint,
            "summary": self.summary,
            "writes_enabled": WRITES_ENABLED,
            "body": dict(self.body),
            "cli_commands": list(self.cli_commands),
            "notes": list(self.notes),
            "refused": self.refusal is not None,
            "refusal": self.refusal,
        }

    def text(self) -> str:
        lines = [
            f"minidsp-rs daemon  {self.daemon_url}",
            f"would POST         {self.endpoint}",
            f"saying           {_json_line(self.body)}",
            f"live writes        {'enabled' if WRITES_ENABLED else 'disabled (ADR 0004 gate)'}",
        ]
        if self.refusal is not None:
            lines.append(f"refused          {self.refusal}")
        for note in self.notes:
            lines.append(f"note: {note}")
        if self.cli_commands:
            lines.append("the same intent with the upstream CLI:")
            lines += [f"    {command}" for command in self.cli_commands]
        return "\n".join(lines)


def build_master_change(
    *,
    gain_db: float | None = None,
    mute: bool | None = None,
    preset: int | None = None,
    daemon_url: str = "",
    device_index: int = 0,
) -> ControlPlan:
    """Master gain, master mute and/or the active preset as one ``master_status`` body.

    One body, because the daemon's config object has one block for all three, and posting them
    separately would be two writes where the box has one.
    """
    master: dict[str, Any] = {}
    said: list[str] = []
    if gain_db is not None:
        value = float(gain_db)
        if not MIN_MASTER_GAIN_DB <= value <= MAX_MASTER_GAIN_DB:
            raise ValueError(
                f"master gain must be between {MIN_MASTER_GAIN_DB:g} and {MAX_MASTER_GAIN_DB:g}"
                f" dB (the daemon's own range for MasterStatus.volume), got {value:g}"
            )
        master["volume"] = value
        said.append(f"gain {value:+g} dB")
    if mute is not None:
        master["mute"] = bool(mute)
        said.append("muted" if mute else "unmuted")
    if preset is not None:
        slot = int(preset)
        if not 0 <= slot <= MAX_PRESET_SLOT:
            raise ValueError(
                f"preset slot must be 0..{MAX_PRESET_SLOT} (the daemon's `preset` is a u8, and"
                " minirew does not renumber it)"
            )
        master["preset"] = slot
        said.append(f"preset {slot}")
    if not master:
        raise ValueError("nothing to change: pass a gain, a mute state or a preset slot")
    commands = _master_commands(master, daemon_url=daemon_url, device_index=device_index)
    return ControlPlan(
        daemon_url=daemon_url,
        device_index=device_index,
        summary="master " + ", ".join(said),
        body={"master_status": master},
        cli_commands=commands,
    )


def build_preset_select(
    slot: int,
    *,
    daemon_url: str = "",
    device_index: int = 0,
) -> ControlPlan:
    """Recall on-device preset *slot* (the number the box reports, not a renumbered one)."""
    plan = build_master_change(preset=slot, daemon_url=daemon_url, device_index=device_index)
    return ControlPlan(
        daemon_url=plan.daemon_url,
        device_index=plan.device_index,
        summary=plan.summary,
        body=plan.body,
        cli_commands=plan.cli_commands,
        notes=(
            "preset recall is one of the five things upstream says stays visible after a change"
            " (master gain, mute, preset, source, Dirac), so unlike a PEQ write it can be"
            " confirmed by reading the box back",
        ),
    )


def build_source_select(
    source: str,
    identity: DeviceIdentity | None = None,
    *,
    daemon_url: str = "",
    device_index: int = 0,
) -> ControlPlan:
    """Switch the active input, if this box has a source table to switch within.

    The name is matched against the *box's* table - the one transcribed from upstream's
    ``Source::mapping`` and checked against the vendored file by a test - case-insensitively, so
    ``toslink`` from a phone and ``Toslink`` from a script both work.  A box with no table (a Flex
    HT included) gets a refusal instead of a silent ``0``: upstream's ``to_id`` answers an unknown
    name with ``0``, which on that box is ``NotInstalled``, so the write would "succeed" and do
    nothing - the worst possible outcome for a remote control.
    """
    wanted = str(source).strip()
    if not wanted:
        raise ValueError("a source name is needed (e.g. `Toslink`, `Usb`, `Analog`)")
    access = source_access(identity or DeviceIdentity(-1, -1))
    match = next((name for name in access.selectable if name.lower() == wanted.lower()), None)
    if match is None:
        refusal = access.reason or (
            f"{wanted!r} is not a source this box offers; it offers"
            f" {', '.join(access.selectable) or 'none'}"
        )
        body = {"master_status": {"source": wanted}}
        return ControlPlan(
            daemon_url=daemon_url,
            device_index=device_index,
            summary=f"source {wanted}",
            body=body,
            refusal=refusal,
        )
    body = {"master_status": {"source": match}}
    return ControlPlan(
        daemon_url=daemon_url,
        device_index=device_index,
        summary=f"source {match}",
        body=body,
        cli_commands=_source_commands(match, daemon_url=daemon_url, device_index=device_index),
        notes=(
            "the wire spelling is the enum variant ({match!r}); upstream's CLI takes the"
            f" lowercase form ({match.lower()!r}) because that is strum's FromStr, not serde",
        ),
    )


def apply_control(
    client: DaemonClient, plan: ControlPlan, *, device: DaemonDevice | None = None
) -> None:
    """Send one control body - or refuse, in one of three distinguishable ways.

    The order is the order of the questions: is writing enabled in this build (the ADR gate), does
    *this* control make sense on this box (the source table), is the box one minirew will drive at
    all (``not_a_flex_htx`` - Decision 4's refusal to plan for hardware it has no evidence for).
    All three are :class:`~minirew.errors.DeviceWriteGated`, so a caller handles one exception
    type and the message carries which one it was.
    """
    if not WRITES_ENABLED:
        raise DeviceWriteGated(WRITE_GATE_REASON)
    if plan.refusal is not None:
        raise DeviceWriteGated(plan.refusal)
    if device is None:
        try:
            devices = client.list_devices()
            device = devices[plan.device_index] if plan.device_index < len(devices) else None
        except DeviceTransportError:
            device = None
    if device is not None and device.verdict == VERDICT_OTHER:
        _, notes = classify(device.identity, device.product_name)
        raise DeviceWriteGated(
            f"refusing to write to {device.product_name or 'this box'}: {notes[0]}"
        )
    client.post_config(plan.device_index, plan.body)


# =================================================================================
# minirew's book of names for the box
# =================================================================================


class DeviceBook:
    """``<data>/device.json`` - the names the operator gives the box's preset slots.

    The Flex HT knows its presets by number and nothing else, so "recall the night preset from the
    phone" needs a name kept somewhere, and the honest place for it is here, in minirew's own store,
    with the file saying what it is.  It also holds the **preset of record** - the name of the
    stored preset that stands for "what the box is running", which is what the labels and the
    per-output table are read from.

    It is a JSON file, not a database row: it is small, it is edited by hand as often as by the API,
    and losing it costs names, not measurements.
    """

    FILENAME = "device.json"

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / self.FILENAME

    # -- read / write -------------------------------------------------------
    def read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        import json

        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def write(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        import json

        self.directory.mkdir(parents=True, exist_ok=True)
        body = dict(payload)
        body["updated_at"] = _now()
        self.path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
        return body

    # -- the preset of record ----------------------------------------------
    @property
    def preset_name(self) -> str | None:
        name = self.read().get("preset")
        return str(name) if name else None

    def set_preset(self, name: str | None) -> dict[str, Any]:
        payload = self.read()
        payload["preset"] = None if name is None else str(name)
        return self.write(payload)

    # -- preset slot names --------------------------------------------------
    def slot_names(self) -> dict[int, str]:
        """``{slot: name}``, keyed by the daemon's own preset number."""
        slots = self.read().get("slots")
        if not isinstance(slots, Mapping):
            return {}
        out: dict[int, str] = {}
        for key, value in slots.items():
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            name = value.get("name") if isinstance(value, Mapping) else value
            if name:
                out[number] = str(name)
        return out

    def name_slot(self, slot: int, name: str | None) -> dict[str, Any]:
        """Name (or, with ``None``/empty, forget) one preset slot."""
        number = int(slot)
        if not 0 <= number <= MAX_PRESET_SLOT:
            raise ValueError(f"preset slot must be 0..{MAX_PRESET_SLOT}")
        payload = self.read()
        slots = dict(payload.get("slots") or {})
        key = str(number)
        cleaned = " ".join(str(name or "").split())
        if cleaned:
            slots[key] = {"name": cleaned[:40]}
        else:
            slots.pop(key, None)
        payload["slots"] = slots
        self.write(payload)
        return {"slot": number, "name": cleaned or None}

    def describe(self) -> dict[str, Any]:
        """The whole book, as the API and the CLI print it."""
        payload = self.read()
        slots = self.slot_names()
        return {
            "path": str(self.path),
            "preset": payload.get("preset"),
            "updated_at": payload.get("updated_at"),
            "slots": [{"slot": slot, "name": name} for slot, name in sorted(slots.items())],
        }


# =================================================================================
# small helpers
# =================================================================================


def _master_commands(
    master: Mapping[str, Any], *, daemon_url: str, device_index: int
) -> tuple[str, ...]:
    """The upstream CLI lines for the same intent (ADR 0004 Decision 6, step 1).

    Spellings are upstream's own, from ``docs/src/cli/master/`` at the vendored commit:
    ``minidsp config <n>`` for the preset ("activate configuration preset 0"), ``minidsp gain --
    -20`` for the master volume (the ``--`` because the value looks like a flag), ``minidsp mute
    on|off`` and ``minidsp source toslink`` - lowercase there, because that command's argument is
    strum's ``FromStr``, while the JSON body uses the enum variant.
    """
    head = _cli_head(daemon_url, device_index)
    commands: list[str] = []
    if "preset" in master:
        commands.append(f"{head} config {master['preset']}")
    if "source" in master:
        commands.append(f"{head} source {str(master['source']).lower()}")
    if "volume" in master:
        value = float(master["volume"])
        commands.append(f"{head} gain {'-- ' if value < 0 else ''}{value:g}")
    if "mute" in master:
        commands.append(f"{head} mute {'on' if master['mute'] else 'off'}")
    return tuple(commands)


def _source_commands(source: str, *, daemon_url: str, device_index: int) -> tuple[str, ...]:
    return (f"{_cli_head(daemon_url, device_index)} source {source.lower()}",)


def _cli_head(daemon_url: str, device_index: int) -> str:
    parts = ["minidsp"]
    if daemon_url and not daemon_url.endswith("/tmp/minidsp.sock"):
        parts.append(f"--url {daemon_url}")
    if int(device_index):
        parts.append(f"--device-index {device_index}")
    return " ".join(parts)


def _json_line(body: Mapping[str, Any]) -> str:
    import json

    return json.dumps(body, sort_keys=True)


def _now() -> str:
    """The stamp a device write carries - the shared clock seam, never a bare ``datetime``."""
    return iso_now()


def _number(value: Any) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on", "muted"):
            return True
        if lowered in ("false", "0", "no", "off", "unmuted"):
            return False
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None or isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def device_for(client: DaemonClient, device_index: int) -> DaemonDevice | None:
    """One entry of ``GET /devices`` by index, or ``None`` (never an index error)."""
    try:
        devices: Sequence[DaemonDevice] = client.list_devices()
    except DeviceTransportError:
        return None
    return devices[device_index] if 0 <= device_index < len(devices) else None


def resolve_url(explicit: str | None = None) -> str:
    """The daemon URL a command or request should use (flag, env, socket, loopback)."""
    return resolve_daemon_url(explicit)


def verdict_of(identity: DeviceIdentity, product_name: str = "") -> str:
    """Just the verdict word for an identity (the panel shows it next to the box's name)."""
    return classify(identity, product_name)[0]
