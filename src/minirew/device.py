"""The live control path to the box: a thin client for the minidsp-rs daemon (``mini-yyl.6``).

[ADR 0004](../../docs/adr/0004-minidsp-transport.md) is the decision; this module is the part of it
that ships.  In one sentence: **the preset file stays the contract and this module describes a way to
copy it into the box**, so a plan can be reviewed as JSON before anything reaches a signal path.

What this module deliberately is not:

* **not a USB/HID driver.** ADR 0004 Decision 2 refuses option (b): the frames, the ``AddrLen3`` +
  ``Float32LE`` dialect, the biquad/bypass opcodes and the byte-order question are minidsp-rs's
  job and its hardware's problem, and duplicating them here - with no device in CI - buys nothing a
  socket does not already buy.  There is no ``hidapi`` import anywhere in this repo.
* **not able to write yet.** :data:`WRITES_ENABLED` is ``False`` and :func:`apply_push` refuses,
  until the hardware checklist at the end of ADR 0004 has been run on a real Flex HT.  Everything
  here is a *description* of a write: :func:`probe` reads ``GET /devices`` and :func:`build_push`
  builds the ``POST /devices/{i}/config`` bodies that would carry a plan.

Two facts from the ADR are load-bearing in the code, so they are stated where the code can point:

**Identity.** The rig this repo is built around is a Flex **HTx** reporting ``hw_id 32,
dsp_version 115`` (read off the box with ``minirew device probe``, firmware MCU 1.91 / DSP 1.14,
Console 1.2.5), and that is the one pair upstream's probe table maps to its ``FlexHtx`` definition
- so *this* box needs no ``--force-kind`` at all.  The older exports in ``tests/fixtures/minidsp/``
came off the same box before its firmware update and stamp ``<dspversion>113</dspversion>``, and
upstream keyed ``(32, 113)`` until commit ``5c5d91be``, so a pre-update unit of this hardware is
``Generic`` to today's table and does need the force - :func:`classify` separates the three cases
rather than discovering them at write time.  ``(31, 113)`` is the Flex **HT** of issue #698, a
different product that shares the ``113`` stamp; confusing the two is what ADR 0004's amendment
corrects.

**The map.**  Forcing that definition onto hardware upstream has not keyed is defensible because the
two memory maps were shown to be the same map: all 690 named elements of this box's own 2024 preset
line up with upstream's HTx symbol table, 490 under the same name at the same word address and 200
under one rule - the HTx names an output's controls with index ``n + 8`` (``DGain_1_0`` ↔
``DGain_9_0``, ``PEQ_1_1`` ↔ ``PEQ_9_1`` = word 838).  ``tests/test_minidsp_transport_evidence.py`` recomputes that from the
vendored files.  One consequence is built in here: the daemon's 0-based output index *is* the array
index of that 8-output definition, so Flex HT output 1 is daemon index 0 (:data:`OUTPUT_INDEX_OFFSET`
documents the name offset the two maps differ by).

The transport is JSON over HTTP, on the loopback interface or on the daemon's unix socket - never on
a LAN address, because the daemon has no authentication (ADR 0004 Decision 5).
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import DeviceTransportError, DeviceWriteGated
from .minidsp.config_io import DeviceConfig
from .minidsp.config_write import (
    ChannelPlan,
    WriteLimits,
    WritePlan,
    apply_plan,
    load_plan,
)
from .minidsp.inspection import load_settings

__all__ = [
    "DEFAULT_DAEMON_SOCKET",
    "DEFAULT_DAEMON_URL",
    "ENV_DAEMON_URL",
    "VERDICT_FLEX_HTX",
    "VERDICT_FLEX_HTX_LEGACY",
    "VERDICT_FLEX_HT_FORCED",
    "VERDICT_FLEX_HT_NEEDS_FORCE",
    "VERDICT_OTHER",
    "WRITES_ENABLED",
    "DaemonClient",
    "DaemonDevice",
    "DeviceIdentity",
    "ProbeReport",
    "PushPlan",
    "SourceAccess",
    "apply_push",
    "build_push",
    "classify",
    "duration_of_samples",
    "probe",
    "resolve_daemon_url",
    "source_access",
    "source_names",
    "source_table",
]

# --------------------------------------------------------------------------------------------
# Where the daemon is
# --------------------------------------------------------------------------------------------

#: The one environment variable this module reads.  Precedence is the same as everywhere else in
#: minirew: flag, then ``$MINIREW_*``, then the default (ADR 0003 Decision 6).
ENV_DAEMON_URL = "MINIREW_MINIDSP_URL"

#: minidsp-rs' optional TCP bind.  Only worth a default because the recommended configuration is
#: loopback-only (ADR 0004 Decision 5); the HTTP server is off unless it is configured.
DEFAULT_DAEMON_URL = "http://127.0.0.1:5380"

#: ... and the one that is always on in a packaged install.  ``minidsp`` the CLI auto-detects it.
DEFAULT_DAEMON_SOCKET = "/tmp/minidsp.sock"

#: A box on the end of a USB cable answers in milliseconds; five seconds is generous and keeps a
#: dead socket a fast failure instead of a hung CI job.
DEFAULT_TIMEOUT_S = 5.0

#: **The rig this repo is built around**: a Flex **HTx** reporting ``hw_id 32, dsp_version 115``,
#: read off the box with ``minirew device probe`` (firmware MCU 1.91 / DSP 1.14, Console 1.2.5).
#: Upstream's probe table keys this pair as ``FlexHtx``, so nothing here needs ``--force-kind``.
FLEX_HTX_HW_ID = 32
FLEX_HTX_DSP_VERSION = 115

#: ... and the same box on the firmware it shipped with: the 2024 preset exports under
#: ``tests/fixtures/minidsp/`` stamp ``<dspversion>113</dspversion>``, and upstream keyed
#: ``(32, 113)`` until commit ``5c5d91be`` (2026-04-15) moved the line to 115.  A unit still on
#: that firmware is ``Generic`` to today's table, so it needs the force even though it is the
#: same hardware - ADR 0004's amendment.
FLEX_HTX_DSP_VERSION_LEGACY = 113
FLEX_HTX_DSP_VERSIONS = (FLEX_HTX_DSP_VERSION, FLEX_HTX_DSP_VERSION_LEGACY)

#: The Flex **HT** of minidsp-rs issue #698 - a different product that carries the same ``113``
#: ``<dspversion>`` the 2024 fixtures stamp, which is how this repo called its own box a Flex HT
#: for as long as the identity came from a file stamp instead of a probe.
FLEX_HT_HW_ID = 31
FLEX_HT_DSP_VERSION = 113

#: Outputs and PEQ slots of the Flex HT's output block (docs/minidsp-xml.md §5).
OUTPUT_COUNT = 8
PEQ_SLOTS_PER_OUTPUT = 10

#: ``n`` in ``DGain_<n>_0`` ↔ ``DGain_<n + OFFSET>_0`` between our preset and upstream's HTx map
#: (ADR 0004 E6).  A diagnostic, not an index the daemon needs: the daemon's own index is 0-based
#: over the eight outputs of that definition, so Flex HT output 1 is ``index`` 0.
OUTPUT_INDEX_OFFSET = 8

#: **The write gate.**  ``False`` until ADR 0004's hardware checklist has been run on a real unit.
#: Flipping this is the whole of "enable device writes"; it is one line on purpose, so that the
#: discussion happens on the checklist and not in a new flag a user can pass by accident.
WRITES_ENABLED = False

#: What :func:`apply_push` says while :data:`WRITES_ENABLED`` is False.
WRITE_GATE_REASON = (
    "writing to the device is switched off in this build: WRITES_ENABLED is False in"
    " src/minirew/device.py, because the hardware checklist at the end of"
    " docs/adr/0004-minidsp-transport.md has not been run on the real box (a Flex HTx at hw_id 32,"
    " dsp_version 115) - persistence over a power cycle, where the coefficient words actually"
    " land, the output index on the wire, and the JSON spelling of a delay. A --dry-run push"
    " shows exactly what would be sent."
)

#: Verdicts :func:`classify` returns, so a caller branches on a name and not on prose.
VERDICT_FLEX_HTX = "flex_htx"
#: The same hardware on the pre-``5c5d91be`` firmware: real HTx, ``Generic`` to today's table.
VERDICT_FLEX_HTX_LEGACY = "flex_htx_legacy_firmware"
VERDICT_FLEX_HT_FORCED = "flex_ht_forced_as_flexhtx"
VERDICT_FLEX_HT_NEEDS_FORCE = "flex_ht_needs_force_kind"
VERDICT_OTHER = "not_a_flex_htx"

# --------------------------------------------------------------------------------------------
# input sources: the one table upstream owns
# --------------------------------------------------------------------------------------------

#: Every name upstream's ``Source`` enum can serialise (``protocol/src/source.rs``, vendored at
#: ``data/upstream/minidsp-rs-source-mapping.rs``).  The spelling is the *variant* name, which is
#: what ``serde`` writes into JSON and what the daemon's own OpenAPI enum lists - the CLI's
#: lowercase form (``minidsp input toslink``) is ``strum``'s ``FromStr``, a different surface.
SOURCE_NAMES: tuple[str, ...] = (
    "NotInstalled",
    "Analog",
    "Toslink",
    "Spdif",
    "Usb",
    "Aesebu",
    "Rca",
    "Xlr",
    "Lan",
    "I2S",
    "Bluetooth",
    "Hdmi",
)

#: ``hw_id`` -> the ``(name, id)`` pairs upstream's ``Source::mapping`` returns for that box,
#: transcribed from the vendored file and checked against it by
#: ``tests/test_minidsp_transport_evidence.py``.  **There is no row for hw_id 31**, the Flex HT
#: this repo is built around, because upstream has none: everything unmapped falls through to
#: ``&[(NotInstalled, 0)]`` and ``to_id`` answers a name it does not know with ``0``.  That is
#: the mechanical reason ADR 0004 Decision 4 says a Flex HT cannot change source - it is not a
#: firmware limit somebody observed, it is a missing table row, which is also why the fix is
#: upstream's (issue #664/#698) and not ours.
SOURCE_TABLES: dict[int, tuple[tuple[str, int], ...]] = {
    1: (("Spdif", 0), ("Toslink", 1), ("Aesebu", 2)),
    2: (("Toslink", 0), ("Spdif", 1)),
    4: (("Spdif", 0), ("Toslink", 1), ("Aesebu", 2)),
    5: (("Spdif", 0), ("Toslink", 1), ("Aesebu", 2)),
    10: (("I2S", 0), ("Toslink", 1), ("Usb", 2)),
    11: (("Toslink", 0), ("Spdif", 1)),
    14: (
        ("Toslink", 0),
        ("Spdif", 1),
        ("Aesebu", 2),
        ("Rca", 3),
        ("Xlr", 4),
        ("Usb", 5),
        ("Lan", 6),
    ),
    17: (("Toslink", 0), ("Spdif", 1), ("Aesebu", 2), ("Usb", 3), ("Lan", 4)),
    18: (("Toslink", 0), ("Spdif", 1), ("Aesebu", 2), ("Usb", 3), ("Lan", 4)),
    27: (("Analog", 0), ("Toslink", 1), ("Spdif", 2), ("Usb", 3), ("Bluetooth", 4)),
    32: (("Analog", 0), ("Toslink", 1), ("Spdif", 2), ("Usb", 3), ("Hdmi", 4)),
}

#: The ``hw_id`` 10 rows that disagree (2x4HD at dsp_version 100/101 has an analog input, a newer
#: one does not).  Kept because the vendored file says so and the test recomputes it; minirew
#: still refuses to plan for anything that is not the Flex family.
SOURCE_TABLE_EXCEPTIONS: dict[tuple[int, int], tuple[tuple[str, int], ...]] = {
    (10, 100): (("Analog", 0), ("Toslink", 1), ("Usb", 2)),
    (10, 101): (("Analog", 0), ("Toslink", 1), ("Usb", 2)),
}

#: What a box with no source table reports as its active source (ADR 0004 E4/E5: "source is always
#: listed NotInstalled and can't be changed").
SOURCE_NOT_INSTALLED = "NotInstalled"


def source_table(identity: DeviceIdentity) -> tuple[tuple[str, int], ...]:
    """The ``(name, id)`` pairs this box can be switched between, as upstream defines them.

    Empty for a box upstream has no table for - which includes the Flex HT (``hw_id`` 31).  The
    ``--force-kind flexhtx`` workaround does **not** change this: the table is keyed on the
    *probed* ``hw_id``, not on the definition the daemon was told to drive the box with, which is
    why issue #698's reporter found source unchangeable even with the force in use.

    The rig this repo is built around - a Flex **HTx** at ``hw_id 32`` - does have a row (Analog,
    Toslink, Spdif, Usb, Hdmi) at either firmware, so its source control is live.
    """
    exception = SOURCE_TABLE_EXCEPTIONS.get((identity.hw_id, identity.dsp_version))
    table = exception or SOURCE_TABLES.get(identity.hw_id, ())
    return tuple(pair for pair in table if pair[0] != SOURCE_NOT_INSTALLED)


def source_names(identity: DeviceIdentity) -> tuple[str, ...]:
    """Just the names of :func:`source_table`, in the daemon's own order."""
    return tuple(name for name, _ in source_table(identity))


@dataclass(frozen=True, slots=True)
class SourceAccess:
    """Whether *this* box can be told to change input, and what it may be told.

    Three answers, because they are three different sentences: ``selectable`` (what the box's own
    table offers), ``readable`` (whether a reported source name means anything - a tableless box
    answers ``NotInstalled`` for everything), and ``reason`` (the sentence a UI shows and a log
    keeps when the answer is no).
    """

    selectable: tuple[str, ...] = ()
    readable: bool = True
    reason: str = ""

    @property
    def changeable(self) -> bool:
        return bool(self.selectable)

    def as_mapping(self) -> dict[str, Any]:
        return {
            "selectable": list(self.selectable),
            "readable": self.readable,
            "changeable": self.changeable,
            "reason": self.reason,
        }


def source_access(identity: DeviceIdentity) -> SourceAccess:
    """The source-control verdict for one box (ADR 0004 Decision 4, limit 1)."""
    names = source_names(identity)
    if names:
        return SourceAccess(selectable=names, reason="")
    if (identity.hw_id, identity.dsp_version) == (FLEX_HT_HW_ID, FLEX_HT_DSP_VERSION):
        return SourceAccess(
            readable=False,
            reason=(
                "a Flex HT (hw_id 31) has no source table upstream: "
                "`Source::mapping` falls through to `[(NotInstalled, 0)]` for it, and "
                "`to_id` answers an unknown name with 0 - so a switch would silently select "
                "nothing rather than fail. Upstream's own report of a Flex HT says the same "
                "(" + FORCE_SOURCE_NOTE + "). This is a missing row, not a firmware limit: "
                "it closes when minidsp-rs has a flexht definition (issues #664/#698), and "
                "until then the source on a Flex HT is set on the desktop app or the remote."
            ),
        )
    return SourceAccess(
        readable=False,
        reason=(
            f"upstream's `Source::mapping` has no row for hw_id {identity.hw_id}, so this box "
            "reports NotInstalled for its input and cannot be switched by name"
        ),
    )


#: Issue #698's own words, quoted once (ADR 0004 E5).
FORCE_SOURCE_NOTE = "source is always listed NotInstalled and can't be changed"


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """What the box said it is: ``GET /devices``'s ``version`` block."""

    hw_id: int
    dsp_version: int
    serial: int | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> DeviceIdentity:
        data = data or {}
        return cls(
            hw_id=_int(data.get("hw_id")),
            dsp_version=_int(data.get("dsp_version")),
            serial=None if data.get("serial") is None else _int(data.get("serial")),
        )

    def as_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {"hw_id": self.hw_id, "dsp_version": self.dsp_version}
        if self.serial is not None:
            out["serial"] = self.serial
        return out

    def text(self) -> str:
        serial = "" if self.serial is None else f", serial {self.serial}"
        return f"hw_id {self.hw_id}, dsp_version {self.dsp_version}{serial}"


@dataclass(frozen=True, slots=True)
class DaemonDevice:
    """One entry of ``GET /devices``, classified."""

    index: int
    product_name: str
    url: str
    identity: DeviceIdentity
    verdict: str
    notes: tuple[str, ...] = ()

    @property
    def is_flex_family(self) -> bool:
        return self.verdict != VERDICT_OTHER

    def as_mapping(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "product_name": self.product_name,
            "url": self.url,
            "identity": self.identity.as_mapping(),
            "verdict": self.verdict,
            "notes": list(self.notes),
        }


#: Things that are true of a Flex HT driven by the HTx definition, from ADR 0004 E4/E5/E7.  Named
#: once here so `probe`, `push` and the tests quote the same three sentences.
FORCE_KIND_NOTES = (
    f"source selection reports {SOURCE_NOT_INSTALLED} and cannot be changed - upstream has no "
    f"source table for hw_id {FLEX_HT_HW_ID} - so an input-source control has no transport on a "
    f"Flex HT ({FORCE_SOURCE_NOTE}); preset recall and master gain/mute do",
    "the input PEQ bank is not writable - upstream puts it at words 1656..2055, outside a Flex HT"
    " preset's whole word space (0..1655) - so a payload carries outputs only, never inputs",
    "level meters come back only when the device is recognised; a Generic Flex HT reports none, and"
    " minirew does not read levels at all rather than reporting silence as zero",
)


def classify(identity: DeviceIdentity, product_name: str = "") -> tuple[str, tuple[str, ...]]:
    """Verdict + notes for one box, given what the daemon reported about it.

    The daemon reports the *hardware id and DSP version it probed*, and the product name of the
    definition it is driving the box with, which is how a ``--force-kind flexhtx`` in use shows up
    as ``FlexHtx`` next to a ``31/113`` identity.
    """
    forced = product_name.strip().lower().replace(" ", "").startswith("flexhtx")
    if (identity.hw_id, identity.dsp_version) == (FLEX_HTX_HW_ID, FLEX_HTX_DSP_VERSION):
        return VERDICT_FLEX_HTX, (
            "upstream's device matrix matches this box: minidspd needs no --force-kind for it",
        )
    if (identity.hw_id, identity.dsp_version) == (FLEX_HTX_HW_ID, FLEX_HTX_DSP_VERSION_LEGACY):
        return VERDICT_FLEX_HTX_LEGACY, (
            f"Flex HTx hardware on the pre-update firmware (dsp_version {FLEX_HTX_DSP_VERSION_LEGACY},"
            " the stamp every preset under tests/fixtures/minidsp/ carries): upstream keyed"
            " (32, 113) until commit 5c5d91be and keys (32, 115) today, so today's probe leaves this"
            " box Generic and the daemon needs --force-kind flexhtx",
            f"updating the firmware to the current DSP build moves it to the ({FLEX_HTX_HW_ID},"
            f" {FLEX_HTX_DSP_VERSION}) row above and the force goes away",
            f"input source does work at either firmware: upstream's Source::mapping is keyed on"
            f" hw_id {FLEX_HTX_HW_ID}, which this box has, unlike a Flex HT (hw_id"
            f" {FLEX_HT_HW_ID}) - see FORCE_KIND_NOTES, which are about the HT",
        )
    if (identity.hw_id, identity.dsp_version) == (FLEX_HT_HW_ID, FLEX_HT_DSP_VERSION):
        if forced:
            return VERDICT_FLEX_HT_FORCED, (
                "upstream maps (31, 113) to Generic, so the daemon is driving it with the Flex HTx"
                f" definition (--force-kind flexhtx), which is the supported way; the two maps were"
                f" checked to be the same map under the output index +{OUTPUT_INDEX_OFFSET} rule",
                *FORCE_KIND_NOTES,
            )
        return VERDICT_FLEX_HT_NEEDS_FORCE, (
            "upstream's probe table maps (31, 113) to Generic, which can change master gain, mute"
            " and the active preset but nothing else: PEQ, delay and trim writes need the daemon"
            " started with --force-kind flexhtx",
            f"the two maps agree element for element (490 names at identical word addresses, 200"
            f" more under the output index +{OUTPUT_INDEX_OFFSET} rule), which is what makes that"
            " force defensible - see ADR 0004",
            *FORCE_KIND_NOTES,
        )
    return VERDICT_OTHER, (
        "not a Flex HTx (hw_id 32) and not a Flex HT (hw_id 31): the word map in"
        " data/minidsp_addr_map.json is device-specific evidence (ADR 0003's non-goals), so"
        " minirew will not plan for this box",
    )


# --------------------------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------------------------


class _UnixHTTPConnection(http.client.HTTPConnection):  # type: ignore[misc]
    """``HTTPConnection`` that dials an ``AF_UNIX`` socket instead of a TCP peer."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._unix_path = path

    def connect(self) -> None:  # pragma: no cover - exercised through DaemonClient
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._unix_path)


def resolve_daemon_url(explicit: str | None = None) -> str:
    """Flag, then ``$MINIREW_MINIDSP_URL``, then the better default, then the fallback.

    The better default is the daemon's unix socket, because that is the one a packaged ``minidspd``
    always has - but only if the file is actually there, so a laptop with no service falls back to
    the loopback HTTP URL rather than failing on a missing socket.  Accepted spellings:
    ``unix:///tmp/minidsp.sock``, a bare absolute socket path, or an ``http://host:port`` URL.
    An ``https`` or ``tcp`` URL is named too: the ``tcp://`` one is the *frame* forwarder
    (ADR 0004 E10), which this adapter deliberately does not speak.
    """
    candidate = explicit or os.environ.get(ENV_DAEMON_URL) or ""
    candidate = candidate.strip()
    if not candidate:
        candidate = (
            DEFAULT_DAEMON_SOCKET if Path(DEFAULT_DAEMON_SOCKET).exists() else DEFAULT_DAEMON_URL
        )
    if candidate.startswith("/") or candidate.startswith("unix://"):
        path = candidate[len("unix://") :] if candidate.startswith("unix://") else candidate
        if not path:
            raise DeviceTransportError(f"{ENV_DAEMON_URL}: unix:// with no socket path")
        return f"unix://{path}"
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme == "http" and parsed.netloc:
        return candidate.rstrip("/")
    raise DeviceTransportError(
        f"cannot reach a minidsp-rs daemon at {candidate!r}: expected a unix socket path,"
        " unix:///path/to.sock or http://host:port. The tcp:// form is the raw-HID frame"
        " forwarder, which minirew does not speak (ADR 0004 Decision 2), and it should not be"
        f" enabled at all: it is unauthenticated. Set --url or ${ENV_DAEMON_URL}."
    )


@dataclass(frozen=True, slots=True)
class DaemonClient:
    """Three endpoints and nothing else: ``GET /devices``, ``GET /devices/{i}``, ``POST …/config``.

    Errors are always :class:`~minirew.errors.DeviceTransportError`, whose message names the URL
    that was tried, so "is the daemon running / on which socket / may I reach it" is answerable
    from the CLI's one line on stderr.
    """

    url: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    @classmethod
    def connect(
        cls, url: str | None = None, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> DaemonClient:
        return cls(resolve_daemon_url(url), timeout_s)

    # -- plumbing ---------------------------------------------------------------
    def _request(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> tuple[int, bytes]:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        connection: http.client.HTTPConnection | None = None
        try:
            if self.url.startswith("unix://"):
                connection = _UnixHTTPConnection(self.url[len("unix://") :], self.timeout_s)
            else:
                parsed = urllib.parse.urlparse(self.url)
                host = parsed.hostname or ""
                if not host:  # resolve_daemon_url checks this; do not rely on the caller
                    raise DeviceTransportError(f"{self.url!r} has no host to connect to")
                connection = http.client.HTTPConnection(
                    host, parsed.port or 80, timeout=self.timeout_s
                )
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            return int(response.status), response.read()
        except OSError as exc:
            raise DeviceTransportError(
                f"cannot reach the minidsp-rs daemon at {self.url}: {exc}. Is minidspd running, and"
                f" is it the socket this command asked for? (--url, or ${ENV_DAEMON_URL})"
            ) from exc
        finally:
            if connection is not None:
                connection.close()

    def _json(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        status, raw = self._request(method, path, body)
        text = raw.decode("utf-8", "replace")
        if status >= 400:
            raise DeviceTransportError(f"{self.url}{path} answered {status}: {_error_line(text)}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise DeviceTransportError(
                f"{self.url}{path} answered {status} but not JSON: {text[:120]!r}"
            ) from exc

    # -- the three endpoints ----------------------------------------------------
    def list_devices(self) -> tuple[DaemonDevice, ...]:
        """``GET /devices``, index-stamped and classified."""
        data = self._json("GET", "/devices")
        if not isinstance(data, list):
            raise DeviceTransportError(
                f"{self.url}/devices answered a {type(data).__name__}, not a list"
            )
        devices: list[DaemonDevice] = []
        for index, entry in enumerate(data):
            entry = entry if isinstance(entry, Mapping) else {}
            identity = DeviceIdentity.from_mapping(entry.get("version"))
            product_name = str(entry.get("product_name") or "")
            verdict, notes = classify(identity, product_name)
            devices.append(
                DaemonDevice(
                    index=index,
                    product_name=product_name,
                    url=str(entry.get("url") or ""),
                    identity=identity,
                    verdict=verdict,
                    notes=notes,
                )
            )
        return tuple(devices)

    def status(self, device_index: int = 0) -> dict[str, Any]:
        """``GET /devices/{i}`` - master status and level meters."""
        data = self._json("GET", f"/devices/{device_index}")
        return dict(data) if isinstance(data, Mapping) else {}

    def post_config(self, device_index: int, body: Mapping[str, Any]) -> None:
        """``POST /devices/{i}/config`` - the only write verb, and the gate is in :func:`apply_push`."""
        self._json("POST", f"/devices/{device_index}/config", body)


def _error_line(text: str) -> str:
    """A daemon error body on one line: ``{"error": ..., "message": ...}``, or the raw text."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text.strip()[:200] or "(empty body)"
    if isinstance(data, Mapping):
        message = str(data.get("message") or data.get("error") or "").strip()
        if message:
            return message[:200]
    return text.strip()[:200] or "(empty body)"


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


# --------------------------------------------------------------------------------------------
# probe
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProbeReport:
    """What ``minirew device probe`` prints: the daemon, the boxes on it, and the verdict."""

    daemon_url: str
    devices: tuple[DaemonDevice, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and any(device.is_flex_family for device in self.devices)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "daemon_url": self.daemon_url,
            "reachable": self.error is None,
            "ok": self.ok,
            "writes_enabled": WRITES_ENABLED,
            "error": self.error,
            "devices": [device.as_mapping() for device in self.devices],
        }

    def text(self) -> str:
        lines = [
            f"minidsp-rs daemon  {self.daemon_url}",
            f"live writes        {'enabled' if WRITES_ENABLED else 'disabled (ADR 0004 gate)'}",
        ]
        if self.error is not None:
            lines += ["", self.error]
            return "\n".join(lines)
        if not self.devices:
            lines += ["", "the daemon is up and reports no devices"]
            return "\n".join(lines)
        for device in self.devices:
            lines += [
                "",
                f"[{device.index}] {device.product_name or 'unnamed'} at {device.url or '-'}",
                f"     {device.identity.text()}  ->  {device.verdict}",
            ]
            lines += [f"     - {note}" for note in device.notes]
        return "\n".join(lines)


def probe(client: DaemonClient) -> ProbeReport:
    """Ask the daemon what is attached, and say what each box can be driven as."""
    try:
        devices = client.list_devices()
    except DeviceTransportError as exc:
        return ProbeReport(daemon_url=client.url, error=str(exc))
    return ProbeReport(daemon_url=client.url, devices=devices)


# --------------------------------------------------------------------------------------------
# the payload a plan would be sent as
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChannelPayload:
    """One ``outputs[]`` entry of a push: what one output of the plan becomes on the wire."""

    output: int  #: 1-based, the Flex HT's own numbering, for humans
    index: int  #: 0-based, the daemon's numbering (ADR 0004 Decision 4)
    gain_db: float | None = None
    delay_ms: float | None = None
    delay_samples: int | None = None
    peq: tuple[dict[str, Any], ...] = ()

    def as_mapping(self) -> dict[str, Any]:
        body: dict[str, Any] = {"index": self.index}
        if self.gain_db is not None:
            body["gain"] = self.gain_db
        if self.delay_ms is not None and self.delay_samples is not None:
            body["delay"] = duration_of_samples(self.delay_samples)
        if self.peq:
            body["peq"] = [dict(slot) for slot in self.peq]
        return body


def duration_of_samples(samples: int, sample_rate_hz: int = 48_000) -> dict[str, int]:
    """A delay as the daemon's ``Duration``: whole seconds plus whole nanoseconds.

    The Flex HT's own delay word is a whole-sample count (ADR 0001 Decision 3), so the sample count
    is the value and the Duration is a rendering of it - which also keeps a 0.1 ms grid from
    pretending to be finer than the device.  Whether the daemon's serde also accepts ``"25ms"`` is
    checklist item 4 of ADR 0004; this is the spelling its own OpenAPI schema shows.
    """
    seconds, rest = divmod(int(samples), sample_rate_hz)
    return {"secs": seconds, "nanos": round(rest * 1e9 / sample_rate_hz)}


@dataclass(frozen=True, slots=True)
class PushPlan:
    """Everything ``minirew device push`` prints: bodies, commands, warnings and refusals."""

    device_index: int
    daemon_url: str
    channels: tuple[ChannelPayload, ...] = ()
    warnings: tuple[str, ...] = ()
    not_representable: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    #: What the writer would have changed, verbatim - the ADR 0002 report, next to the payload.
    changes: tuple[str, ...] = ()
    #: ``minidsp`` CLI lines that carry the same intent (ADR 0004 Decision 2's "thinnest bridge").
    cli_commands: tuple[str, ...] = ()

    @property
    def payloads(self) -> list[dict[str, Any]]:
        """One ``POST /devices/{i}/config`` body per output.

        One per output rather than one for the room: a refusal names the output it stopped at, and a
        review of the file is a review of one output at a time.
        """
        return [channel.as_mapping() for channel in self.channels]

    def as_mapping(self) -> dict[str, Any]:
        return {
            "daemon_url": self.daemon_url,
            "device_index": self.device_index,
            "writes_enabled": WRITES_ENABLED,
            "endpoint": f"POST /devices/{self.device_index}/config",
            "payloads": self.payloads,
            "cli_commands": list(self.cli_commands),
            "changes": list(self.changes),
            "warnings": list(self.warnings),
            "not_representable": list(self.not_representable),
            "notes": list(self.notes),
        }

    def text(self) -> str:
        lines = [
            f"minidsp-rs daemon  {self.daemon_url}",
            f"would POST         {len(self.payloads)} body(s) to"
            f" /devices/{self.device_index}/config",
            f"live writes        {'enabled' if WRITES_ENABLED else 'disabled (ADR 0004 gate)'}",
        ]
        for channel in self.channels:
            parts: list[str] = []
            if channel.gain_db is not None:
                parts.append(f"gain {channel.gain_db:+g} dB")
            if channel.delay_ms is not None:
                parts.append(f"delay {channel.delay_ms:g} ms ({channel.delay_samples} samples)")
            live = sum(1 for slot in channel.peq if slot.get("bypass") is False)
            parked = sum(1 for slot in channel.peq if slot.get("bypass") is True)
            if channel.peq:
                parts.append(f"PEQ {live} applied, {parked} parked, {len(channel.peq)} slots owned")
            lines += ["", f"output {channel.output} (index {channel.index}): " + ", ".join(parts)]
            for slot in channel.peq:
                coeff = slot.get("coeff")
                if coeff is None:
                    lines.append(f"    slot {slot['index']}: bypass={slot['bypass']}")
                    continue
                lines.append(
                    f"    slot {slot['index']}: bypass={str(slot['bypass']).lower()} "
                    + " ".join(f"{key}={coeff[key]:.9g}" for key in ("b0", "b1", "b2", "a1", "a2"))
                )
        for line in self.changes:
            lines.append(f"  wrote  {line}")
        for line in self.warnings:
            lines += ["", f"! {line}"]
        for line in self.not_representable:
            lines += ["", f"! {line}"]
        for line in self.notes:
            lines += ["", f"note: {line}"]
        if self.cli_commands:
            lines += ["", "the same intent with the upstream CLI (ADR 0004 Decision 6, step 1):"]
            lines += [f"    {command}" for command in self.cli_commands]
        return "\n".join(lines)


#: What a plan can ask for that this transport cannot carry, and where the file carries it instead.
_UNREPRESENTABLE: tuple[tuple[str, str], ...] = (
    (
        "crossovers",
        "a crossover slot (the LR4 pair, or parking one): the daemon exposes per-output crossover"
        " biquads, but the index order of that array is not something this repo has evidence for -"
        " minirew xml write carries it in the preset",
    ),
    (
        "bm_gain_db",
        "a bass-management gain: it lives on the input side of the matrix (BM_DGain_/BM_Mixer_),"
        " which a forced Flex HTx definition must not write (ADR 0004 Decision 4)",
    ),
)


def build_push(
    template: str | Path | DeviceConfig,
    plan: WritePlan | Mapping[str, Any] | str | Path,
    *,
    limits: WriteLimits | None = None,
    daemon_url: str = DEFAULT_DAEMON_URL,
    device_index: int = 0,
    force_kind: bool = True,
) -> PushPlan:
    """A plan, as the daemon would receive it - written through the writer first, not alongside it.

    The preset is produced in memory with :func:`~minirew.minidsp.config_write.apply_plan`, which is
    where every ADR 0002 refusal lives (the head-room budget, the slot count, the frequency/Q/gain
    ranges, the clamped gains and their warnings).  The payload is then read *back out of that
    preset*, which is the whole point: the numbers that would go over the wire are the numbers that
    would have gone into the file's ``hex`` words, coefficient for coefficient - a claim
    ``tests/test_device_payload.py`` checks by writing the file and comparing the two.

    ``force_kind`` only decorates the printed upstream commands.
    """
    config = template if isinstance(template, DeviceConfig) else load_settings(template)
    plan = plan if isinstance(plan, WritePlan) else load_plan(plan)
    report = apply_plan(config, plan, limits=limits)

    channels: list[ChannelPayload] = [
        _channel_payload(report.config, channel) for channel in plan.channels
    ]

    not_representable = _not_representable(plan)
    commands = _cli_commands(
        channels, daemon_url=daemon_url, device_index=device_index, force_kind=force_kind
    )
    notes = (
        f"output {OUTPUT_INDEX_OFFSET} index note: the daemon's index 0 is the Flex HT's output 1"
        f" ({', '.join(f'out {c.output} = index {c.index}' for c in channels)})",
        "coefficients are the five stored words of the same filter the preset carries, in the"
        " [b0, b1, b2, -a1, -a2] order of ADR 0001 Decision 6; the daemon's bypass is the mirror of"
        " the file's <bypass> flag, where 0 means applied",
    )
    return PushPlan(
        device_index=device_index,
        daemon_url=daemon_url,
        channels=tuple(channels),
        warnings=tuple(report.warnings),
        changes=tuple(str(change) for change in report.changes),
        not_representable=not_representable,
        notes=notes,
        cli_commands=commands,
    )


def _channel_payload(config: DeviceConfig, channel: ChannelPlan) -> ChannelPayload:
    """One output of the resolved plan, read back out of the preset it was applied to."""
    model = config.channel(channel.output)
    payload = ChannelPayload(
        output=channel.output,
        index=channel.output - 1,
        gain_db=None if channel.gain_db is None else model.gain_db,
        delay_ms=None if channel.delay_ms is None else model.delay_ms,
        delay_samples=None if channel.delay_ms is None else model.delay_samples,
    )
    if channel.peq is not None:
        payload = _with_peq_slots(payload, model)
    return payload


def _with_peq_slots(payload: ChannelPayload, model: Any) -> ChannelPayload:
    """Own the whole block: every slot the preset leaves in the path, and park the rest.

    Upstream's own import does the same thing ("if there are less filters on the device, the
    remaining PEQs will be cleared"), and for the same reason: a block-level intent that names three
    filters and sends three leaves whatever the box was already holding in slots 4..10 sounding like
    the plan.
    """
    slots: list[dict[str, Any]] = []
    for position, slot in enumerate(model.peq):
        entry: dict[str, Any] = {"index": position}
        if slot.applied and not slot.is_pass_through:
            entry["bypass"] = False
            entry["coeff"] = _coeff_body(slot.coefficients)
        else:
            entry["bypass"] = True
        slots.append(entry)
    return ChannelPayload(
        output=payload.output,
        index=payload.index,
        gain_db=payload.gain_db,
        delay_ms=payload.delay_ms,
        delay_samples=payload.delay_samples,
        peq=tuple(slots),
    )


def _coeff_body(coefficients: Sequence[float]) -> dict[str, float]:
    """The five stored words as the daemon's ``Biquad``: ``{b0,b1,b2,a1,a2}``.

    The names are REW's and MSO's, and - because the device's stored order is
    ``[b0, b1, b2, -a1, -a2]`` (ADR 0001 Decision 6, proved twice there) - the values are the same
    five numbers the exported REW text prints and the preset's ``<hex>`` words hold.  No sign
    juggling happens here; that is what makes "the payload is the file" checkable.
    """
    names = ("b0", "b1", "b2", "a1", "a2")
    values = [float(value) for value in coefficients[:5]]
    if len(values) != 5:
        raise ValueError(
            f"a biquad slot is five coefficients ([b0, b1, b2, -a1, -a2]), got {len(values)}"
        )
    return dict(zip(names, values, strict=True))


def _not_representable(plan: WritePlan) -> tuple[str, ...]:
    """What the plan asked for that the transport cannot carry - said out loud, never dropped."""
    out: list[str] = []
    for key, sentence in _UNREPRESENTABLE:
        offenders = [
            channel.output
            for channel in plan.channels
            if getattr(channel, key)  # crossovers / bm_gain_db, None means "the plan says nothing"
        ]
        if offenders:
            out.append(f"output(s) {', '.join(str(number) for number in offenders)}: {sentence}")
    if out:
        out.append(
            "because part of this plan cannot be represented, --apply would be a partial write; it"
            " refuses for that reason as well as for the gate"
        )
    return tuple(out)


def _cli_commands(
    channels: Iterable[ChannelPayload],
    *,
    daemon_url: str,
    device_index: int,
    force_kind: bool,
) -> tuple[str, ...]:
    """The step-1 bridge: the same intent as ``minidsp`` commands (ADR 0004 Decision 6).

    Output numbering is 0-based in the upstream CLI, matching the daemon's index, and ``gain`` needs
    ``--`` before a negative number because it is an option-looking argument.  ``--url`` is only
    printed when the daemon is not the unix socket the CLI would find by itself.
    """
    parts = ["minidsp"]
    if daemon_url and daemon_url != f"unix://{DEFAULT_DAEMON_SOCKET}":
        parts.append(f"--url {daemon_url}")
    if device_index:
        parts.append(f"--device-index {device_index}")
    if force_kind:
        parts.append("--force-kind flexhtx")
    head = " ".join(parts)
    commands: list[str] = []
    for channel in channels:
        if channel.peq:
            commands.append(f"{head} output {channel.index} peq all import peq/<channel>.rew.txt")
        if channel.gain_db is not None:
            value = f"-- {channel.gain_db:g}" if channel.gain_db < 0 else f"{channel.gain_db:g}"
            commands.append(f"{head} output {channel.index} gain {value}")
        if channel.delay_ms is not None:
            commands.append(f"{head} output {channel.index} delay {channel.delay_ms:g}")
    return tuple(commands)


def apply_push(client: DaemonClient, push: PushPlan) -> None:
    """Send the payloads - or refuse, which is what it does until ADR 0004's gate is lifted.

    The refusal is a :class:`~minirew.errors.DeviceWriteGated`, so the CLI prints one line and exits
    2 like every other refusal here, and a caller cannot mistake it for a transport failure.
    """
    if not WRITES_ENABLED:
        raise DeviceWriteGated(WRITE_GATE_REASON)
    if push.not_representable:
        raise DeviceWriteGated(
            "this plan asks for something the transport cannot carry, so a live push would be a"
            " partial write: " + push.not_representable[0]
        )
    for payload in push.payloads:
        client.post_config(push.device_index, payload)


# ---------------------------------------------------------------------------------
# CLI helpers (thin; the commands live in minirew.cli)
# ---------------------------------------------------------------------------------


def push_for_command(
    *,
    template: str | Path,
    plan: str | Path,
    config: Any = None,
    daemon_url: str | None = None,
    device_index: int = 0,
) -> PushPlan:
    """``minirew device push``'s one call: resolve the URL, respect the config's limits."""
    from .config import AppConfig  # local import: the CLI owns config resolution

    app_config = config or AppConfig()
    return build_push(
        template,
        plan,
        limits=WriteLimits.from_config(app_config.optimizer),
        daemon_url=resolve_daemon_url(daemon_url),
        device_index=device_index,
    )
