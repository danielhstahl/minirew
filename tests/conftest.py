"""Shared fixtures: a reference rig, a simulated world around it, and small fast sweeps.

Everything in the suite runs without hardware.  The ``sim_backend`` fixture is the same
one ``minirew --backend fake`` builds, so the tests exercise the same code path the CLI
does - including the level calibration, which is what makes the SPL assertions possible.

The scaffold fixtures at the bottom (``FakeAudioBackend``, ``fake_audio_backend``,
``loopback_backend``, ``reference_config``, ``temp_workspace``) are what later tickets
should reach for: a deterministic synthetic loopback with an exactly-known round-trip
delay, the default operator config, and a scratch directory.

The hermeticity block below this one (``mini-hv3.6``) is not a fixture: it is the rule the
file runs under - no outbound network, and a pinned clock, timezone and locale - so a green
job means the same thing on every machine.  Read it before adding a test that talks to
anything.
"""

from __future__ import annotations

import importlib
import ipaddress
import json
import locale
import math
import os
import socket
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from minirew import util as _util
from minirew.audio_io import FakeBackend
from minirew.config import AppConfig
from minirew.errors import SessionCancelled
from minirew.fake import fake_backend_for
from minirew.rig import ChannelSpec, MicPosition, Rig, reference_positions, reference_rig
from minirew.signals import SweepSpec, make_log_sweep, sweep_start_index
from minirew.util import SOUND_SPEED_M_S, seconds_to_samples

# =================================================================================
# Hermeticity (ticket mini-hv3.6): no outbound network, and a pinned clock, locale and
# timezone.
#
# A green test job that only passes on one machine is not a setup, so this module owns
# three things every test inherits:
#
# **No egress.**  ``socket.socket.connect``/``connect_ex``, ``socket.create_connection`` and
# ``socket.getaddrinfo`` are wrapped for the whole session, and a connect to anything that is
# not loopback raises :class:`NetworkBlocked` *before* the kernel is asked.  Loopback stays
# allowed on purpose: the ``minirew serve`` + ``minirew --remote`` smokes, the web checks and
# the API tests all talk to a server this test just started on ``127.0.0.1``, and that traffic
# is local.  A test that genuinely needs the internet asks for the ``allow_network`` fixture -
# there are none today, and the point is that adding one is a decision with your name on it.
#
# **A pinned clock.**  ``TZ`` is ``UTC`` and ``frozen_clock`` freezes "now" for the run-id
# and timestamp paths, so run ids, ``manifest.json`` stamps and the report goldens do not
# depend on when CI ran.  The seam is :func:`minirew.util.utc_now`: every module that wants
# "now" goes through it (``tests/test_determinism.py`` polices that), which is what lets one
# fixture freeze the whole package.
#
# **A pinned locale.**  ``LC_ALL``/``LANG`` are a UTF-8 locale, chosen once from the ones
# this machine actually has, so a decimal point, a thousand separator or an error string
# cannot depend on the runner's shell.
#
# **A scrubbed step environment.**  ``$GITHUB_STEP_SUMMARY``/``$GITHUB_OUTPUT``/``$GITHUB_ENV``
# are removed (see :func:`pin_environment`): half of these tests run ``scripts/ci/*.sh`` for
# real, those scripts write to the step summary when they see it, and the suite is routinely
# started from inside a CI job - by ``make ci``, or by the test job itself.
#
# ``scripts/ci/test.sh`` sets ``MINIREW_TEST_NETWORK=deny`` explicitly so the job is strict
# by construction; ``MINIREW_TEST_NETWORK=allow scripts/ci/test.sh`` loosens exactly one
# run.  The rule and the way out are written up in ``docs/ci.md`` §4.7.
# =================================================================================

#: The knob: ``deny`` (the default) or ``allow``.  Anything else is read as deny.
NETWORK_ENV = "MINIREW_TEST_NETWORK"
NETWORK_DENY = "deny"
NETWORK_ALLOW = "allow"

#: What the suite pins the process to, whatever the shell said.
PINNED_TZ = "UTC"
#: Tried in order; the first one this machine has is the one the run gets.
LOCALE_CANDIDATES = ("C.UTF-8", "C.utf8", "en_US.UTF-8", "C")

#: The frozen "now" a :func:`frozen_clock` test starts on.  A round UTC instant, and the
#: same day the report goldens are stamped with (``REPORT_STAMP``).
FROZEN_INSTANT = "2026-12-25T10:00:00+00:00"

#: Modules that own a clock seam.  Imported before the seam is scanned, because a lazily
#: imported one would otherwise keep its unfrozen ``iso_now``.
_CLOCK_MODULES = (
    "minirew.util",
    "minirew.session",
    "minirew.report",
    "minirew.history",
    "minirew.device_control",
    "minirew.server.store",
    "minirew.server.runner",
    "minirew.server.plans",
    "minirew.server.quality",
    "minirew.server.progress",
    "minirew.minidsp.config_io",
)


class NetworkBlocked(RuntimeError):
    """An outbound connect was refused because the suite is hermetic.

    Deliberately *not* an :class:`OSError`: code under test that wraps a connect in
    ``except OSError`` - which is how a real refused route looks - must not be able to
    swallow the fact that it was never allowed to leave the machine.
    """


#: Host names that mean "this machine" without being an IP literal.
_LOCAL_NAMES = frozenset(
    {
        "",
        "localhost",
        "localhost.localdomain",
        "localhost.",
        "ip6-localhost",
        "ip6-loopback",
    }
)


def is_local_address(address: Any) -> bool:
    """Whether a socket address stays on this machine (loopback, ``0.0.0.0``, or not IP at all).

    A non-``(host, port)`` address - a ``AF_UNIX`` path, for instance - is local by
    definition: nothing leaves the box, so the guard has no business refusing it.
    """
    host = address_host(address)
    if host is None or "/" in str(host):  # a unix path, or anything that is not an internet address
        return True
    name = str(host).strip().lower().strip("[]")
    if name in _LOCAL_NAMES:
        return True
    try:
        address_value = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address_value.is_loopback or address_value.is_unspecified


def address_host(address: Any) -> str | None:
    """The host part of a socket address, or ``None`` when the address is not an internet one."""
    if isinstance(address, tuple) and address and isinstance(address[0], (str, bytes)):
        host = address[0]
        return host.decode() if isinstance(host, bytes) else host
    return None


def network_guard_installed() -> bool:
    """Whether the outbound wrappers are in place (they are, from import onwards)."""
    return bool(_state.installed)


def address_label(address: Any) -> str:
    """How an address reads in a refusal message (``93.184.216.34:443``, ``/tmp/x.sock``)."""
    if isinstance(address, tuple):
        return ":".join(str(part) for part in address[:2] if part not in (None, "", 0)) or str(
            address
        )
    return str(address)


# The guard's state lives in a module of its own, registered in ``sys.modules`` under a name
# nothing can import a second way.  Why: ``tests/conftest.py`` can be loaded twice - once by
# pytest as ``conftest``, once by a test as ``tests.conftest`` - and two copies of this file
# would otherwise mean two guards, two counters and two ``NetworkBlocked`` classes, so the guard
# a test asks about would not be the one that raised.  One shared state object makes the guard a
# process-wide singleton however many times this module is imported.
_STATE_NAME = "minirew_test_hermetic_state"
if _STATE_NAME in sys.modules:  # pragma: no cover - the second import of this file
    _state = sys.modules[_STATE_NAME]
else:
    _state = sys.modules[_STATE_NAME] = types.ModuleType(_STATE_NAME)
    _state.lock = threading.Lock()
    _state.depth = 0
    _state.blocked: list[str] = []
    _state.installed = False
    _state.originals: dict[str, Any] = {}


def network_policy() -> str:
    """``deny`` or ``allow``, as the environment (and any open ``allow_network``) say.

    Read at call time, not at import: that is what lets one test opt in without the others
    losing the guard.
    """
    if _state.depth:
        return NETWORK_ALLOW
    raw = (os.environ.get(NETWORK_ENV) or "").strip().lower()
    return NETWORK_ALLOW if raw == NETWORK_ALLOW else NETWORK_DENY


def raw_network_policy() -> str:
    """What ``MINIREW_TEST_NETWORK`` was actually set to (``""`` when unset)."""
    return (os.environ.get(NETWORK_ENV) or "").strip()


def blocked_attempts() -> tuple[str, ...]:
    """Every address the guard refused so far this session (oldest first)."""
    return tuple(_state.blocked)


@contextmanager
def network_allowed() -> Iterator[None]:
    """Open the guard for the block, for code that really does need egress.

    Process-wide while held (a helper thread sees it too), so keep the block small: the
    ``allow_network`` fixture is the intended caller.
    """
    with _state.lock:
        _state.depth += 1
    try:
        yield
    finally:
        with _state.lock:
            _state.depth -= 1


def check_connect(op: str, address: Any) -> None:
    """The one decision point: raise :class:`NetworkBlocked` unless this connect may go out.

    Every wrapper installed by :func:`install_network_guard` calls this, so the wrapper
    itself is a two-liner and the policy lives in exactly one place - which is also the
    function a test aims at when it wants to ask the guard a question without connecting.
    """
    label = address_label(address)
    host = address_host(address)
    if network_policy() == NETWORK_ALLOW or is_local_address(address):
        return
    _state.blocked.append(label)
    raise NetworkBlocked(
        f"the test suite is hermetic: {op} to {label} was refused before leaving the "
        f"process.\n"
        f"  policy:   {NETWORK_DENY} ({NETWORK_ENV}={raw_network_policy() or 'unset -> deny by default'})"
        f"\n  allowed:  loopback only - 127.0.0.0/8 and ::1, so a server this test started "
        f"still works"
        f"\n  way out:  ask for the `allow_network` fixture in {__name__}, with one line "
        f"saying why, or run the job with {NETWORK_ENV}={NETWORK_ALLOW}"
        + (
            ""
            if host is None
            else f"\n  note:     a name that does not resolve ({host}) is not hermetic; a "
            f"fixture or a loopback server is"
        )
    )


#: The clock seams as they were at import: the frozen clock replaces these bindings, so the
#: scan for them has to compare against the originals and not against the current ones.
_seam_utc_now = _util.utc_now
_seam_iso_now = _util.iso_now


def install_network_guard() -> None:
    """Wrap the outbound entry points for the whole session (idempotent, and process-wide).

    ``connect``, ``connect_ex``, ``create_connection`` and ``getaddrinfo`` are policed: the
    first three are the connects, and ``getaddrinfo`` is the DNS query that usually comes
    first, so refusing it keeps even a lookup off the wire.  The originals live in the shared
    state, so a second import of this file cannot wrap a wrapper.
    """
    with _state.lock:
        if _state.installed:
            return
        originals = _state.originals
        originals.update(
            connect=socket.socket.connect,
            connect_ex=socket.socket.connect_ex,
            create_connection=socket.create_connection,
            getaddrinfo=socket.getaddrinfo,
        )

        def connect(self: socket.socket, address: Any, *_args: Any) -> Any:
            check_connect("socket.socket.connect", address)
            return originals["connect"](self, address, *_args)

        def connect_ex(self: socket.socket, address: Any, *_args: Any) -> int:
            check_connect("socket.socket.connect_ex", address)
            return originals["connect_ex"](self, address, *_args)

        def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
            check_connect("socket.create_connection", address)
            return originals["create_connection"](address, *args, **kwargs)

        def getaddrinfo(host: Any, port: Any = None, *args: Any, **kwargs: Any) -> Any:
            target = (host, port)
            check_connect(f"socket.getaddrinfo (DNS for {address_label(target)})", target)
            return originals["getaddrinfo"](host, port, *args, **kwargs)

        socket.socket.connect = connect
        socket.socket.connect_ex = connect_ex
        socket.create_connection = create_connection
        socket.getaddrinfo = getaddrinfo
        _state.installed = True


def pin_environment(locales: Sequence[str] = LOCALE_CANDIDATES) -> str:
    """Pin the timezone and the locale for the process and for every child of it.

    Returns the locale that was actually installed (``setlocale`` is the proof; a name the
    machine does not have is skipped rather than trusted).
    """
    os.environ["TZ"] = PINNED_TZ
    # A pytest session is not a workflow step. Several of these tests run `scripts/ci/*.sh` for
    # real, and the scripts write to `$GITHUB_STEP_SUMMARY` / `$GITHUB_OUTPUT` when they see it -
    # so a suite started from inside a CI job (which is what `make ci` does locally, and what the
    # test job does on a runner) would otherwise append fixture output to that job's own summary:
    # the audit contract tests planted a **FAIL** advisory table, from a fixture, right above the
    # coverage block. Tests that mean to exercise those variables set them themselves.
    for name in ("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STATE"):
        os.environ.pop(name, None)
    chosen = os.environ.get("LC_ALL") or ""
    for candidate in locales:
        try:
            locale.setlocale(locale.LC_ALL, candidate)
        except locale.Error:
            continue
        chosen = candidate
        break
    if chosen:
        os.environ["LC_ALL"] = chosen
        os.environ["LANG"] = chosen
    tzset = getattr(time, "tzset", None)
    if tzset is not None:  # absent on Windows, and a no-op there
        tzset()
    return chosen


#: The locale the run got, resolved at import so a test can assert on it.
PINNED_LOCALE = pin_environment()
install_network_guard()


@contextmanager
def freeze_clock(instant: str | datetime = FROZEN_INSTANT) -> Iterator[FrozenClock]:
    """Freeze "now" for the block, across every ``minirew`` module that reads it.

    The seam is :func:`minirew.util.utc_now` and its ``iso_now`` wrapper: every consumer
    module holds one of those two names, so replacing the *binding in each module* - rather
    than the function object - freezes the package without patching :class:`datetime`.
    """
    clock = FrozenClock()
    clock.at(instant)
    try:
        yield clock
    finally:
        clock.restore()


class FrozenClock:
    """A frozen "now" you can move: see :func:`freeze_clock`."""

    def __init__(self) -> None:
        self.moment: datetime = _as_moment(FROZEN_INSTANT)
        self._undo: list[Callable[[], None]] = []

    @property
    def iso(self) -> str:
        """What ``minirew.util.iso_now()`` answers - the stamp every artefact carries."""
        return self.moment.isoformat(timespec="seconds")

    def at(self, instant: str | datetime) -> datetime:
        """Move the frozen instant (a test that needs two different wall clocks)."""
        self.restore()
        self.moment = _as_moment(instant)
        for module, name, kind in _clock_seam():
            self._install(module, name, self.moment, kind)
        return self.moment

    def _install(self, module: Any, name: str, moment: datetime, kind: str) -> None:
        """Replace one clock binding, remembering how to put it back."""
        if kind == "utc":

            def frozen(moment: datetime = moment) -> datetime:
                return moment

        else:

            def frozen(moment: datetime = moment) -> str:  # type: ignore[misc]
                return moment.isoformat(timespec="seconds")

        previous = getattr(module, name)
        frozen.minirew_clock_seam = kind  # type: ignore[attr-defined]
        setattr(module, name, frozen)

        def undo(module: Any = module, name: str = name, previous: Any = previous) -> None:
            setattr(module, name, previous)

        self._undo.append(undo)

    def restore(self) -> None:
        for undo in reversed(self._undo):
            undo()
        self._undo.clear()


def _as_moment(instant: str | datetime) -> datetime:
    if isinstance(instant, datetime):
        return instant if instant.tzinfo else instant.replace(tzinfo=UTC)
    return datetime.fromisoformat(instant.replace("Z", "+00:00"))


def _clock_seam() -> list[tuple[Any, str, str]]:
    """Every ``minirew`` module attribute that is one of the two clock seams.

    Yielded as ``(module, attribute, kind)``, where ``kind`` is which seam it is - decided by
    identity with :func:`minirew.util.utc_now` / :func:`minirew.util.iso_now`, so a module that
    imported one under another name is still caught.
    """
    for name in _CLOCK_MODULES:
        if name not in sys.modules:
            try:
                importlib.import_module(name)
            except ImportError:  # pragma: no cover - a stripped install
                continue
    seam: list[tuple[Any, str, str]] = []
    for name, module in sorted(sys.modules.items()):
        if not (name == "minirew" or name.startswith("minirew.")):
            continue
        for attribute, value in list(vars(module).items()):
            kind = getattr(value, "minirew_clock_seam", None)
            if kind is None:
                if value is _seam_utc_now:
                    kind = "utc"
                elif value is _seam_iso_now:
                    kind = "iso"
            if kind:
                seam.append((module, attribute, kind))
    return seam


@pytest.fixture
def frozen_clock() -> Iterator[FrozenClock]:
    """Freeze "now" for one test: run ids, manifests and plan stamps all use it.

    The run-store and report tests take this when they want a byte-comparable artefact; a
    test that does not take it still runs at UTC, it just does not pretend the clock stood
    still.
    """
    with freeze_clock() as clock:
        yield clock


@pytest.fixture
def allow_network() -> Iterator[None]:
    """The one sanctioned hole in the guard: this test really does need egress.

    Say why, next to it. There are no users in the tree on purpose - a test that reaches the
    internet is a test that goes red on a plane, and ``tests/test_hermetic.py`` fails the
    build if a committed test file grows a public URL without one.
    """
    with network_allowed():
        yield


@pytest.fixture(scope="session", autouse=True)
def hermetic_session() -> Iterator[None]:
    """Re-pin the environment at session start, so nothing imported earlier can drift."""
    pin_environment()
    yield


def pytest_report_header(config: pytest.Config) -> str:
    raw = raw_network_policy()
    shown = raw if raw else f"unset, so {NETWORK_DENY}"
    locale_note = PINNED_LOCALE or "unchanged (no UTF-8 locale here)"
    return (
        f"hermetic: network={network_policy()} ({NETWORK_ENV}={shown}), tz={PINNED_TZ}, "
        f"locale={locale_note}"
    )


def pytest_terminal_summary(terminalreporter: Any, exitstatus: Any = 0) -> None:
    refused = blocked_attempts()
    if refused:
        plural = "" if len(refused) == 1 else "s"
        unique = ", ".join(sorted(dict.fromkeys(refused)))
        terminalreporter.write_line(
            f"hermetic: refused {len(refused)} outbound connect{plural}: {unique}"
        )


__all__: list[str] = [
    "FROZEN_INSTANT",
    "NETWORK_ENV",
    "NetworkBlocked",
    "address_host",
    "allow_network",
    "blocked_attempts",
    "check_connect",
    "freeze_clock",
    "frozen_clock",
    "install_network_guard",
    "is_local_address",
    "network_allowed",
    "network_guard_installed",
    "network_policy",
    "pin_environment",
]


@pytest.fixture(scope="session")
def rig() -> Rig:
    return reference_rig()


@pytest.fixture(scope="session")
def small_rig() -> Rig:
    """A 3-channel rig with short sweeps, for tests that do not need the full 5.2."""
    rig = reference_rig(positions=reference_positions()[:1])
    object.__setattr__(rig, "ir_length_s", 0.2)
    spec = SweepSpec(
        fstart=200.0, fend=8_000.0, duration_s=1.0, level_dbfs=-18.0, trailing_silence_s=0.2
    )
    rig.default_sweep = spec
    for channel in rig.channels:
        if channel.name in {"L", "C", "SubFront"}:
            continue
        object.__setattr__(channel, "enabled", False)
    return rig


@pytest.fixture(scope="session")
def sim_backend(small_rig):
    return fake_backend_for(small_rig)


@pytest.fixture(scope="session")
def sim_backend_full(rig):
    return fake_backend_for(rig)


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(20240607)


# ---------------------------------------------------------------------------------
# Scaffold fixtures (ticket mini-me4.1)
#
# The contract every later ticket builds on: a hardware-free backend whose timing is
# known to the sample, plus the default operator config.
# ---------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def FakeAudioBackend() -> type[FakeBackend]:
    """The fake backend class, for tests that want to build their own world.

    ``minirew.audio_io.FakeBackend`` is the ``AudioBackend`` implementation the whole
    suite runs on: seeded rooms built from a :class:`~minirew.rig.Rig`, no PortAudio,
    no devices, no permissions.
    """
    return FakeBackend


@pytest.fixture(scope="session")
def loopback_rig() -> Rig:
    """One mic position, stereo capture, electrical loopback on output 1.

    The loopback path has *no* flight time and no reverb, only the card's own round
    trip and a fixed -6 dB, which is exactly what a timing assertion wants.
    """
    return reference_rig(
        positions=reference_positions()[:1],
        reference_output=1,
        reference_input_channel=2,
        input_channels=2,
        ir_length_s=0.1,
    )


@pytest.fixture
def fake_audio_backend(loopback_rig: Rig) -> Iterator[FakeBackend]:
    """A fresh deterministic synthetic-loopback backend (seed 0, bit-identical runs).

    ``play_impulse(backend)`` on ``output=1`` then produces:

    * capture channel 1: the room copy, delayed by the card latency *plus* the
      geometry flight time of that speaker,
    * capture channel 2: the electrical loopback, delayed by the card latency alone.
    """
    backend = fake_backend_for(loopback_rig, seed=0)
    yield backend
    backend.close()  # drops the call log; the rooms are seeded, so nothing is lost


@pytest.fixture(scope="session")
def reference_config() -> AppConfig:
    """The built-in operator config (5 satellites + 2 subs, fake backend, house curve)."""
    return AppConfig.default()


@pytest.fixture
def temp_workspace(tmp_path: Path) -> Path:
    """Empty scratch directory (runs, config files, exports)."""
    workspace = tmp_path / "work"
    workspace.mkdir()
    return workspace


def play_impulse(
    backend: FakeBackend,
    *,
    output: int = 1,
    at_sample: int = 0,
    value: float = 1.0,
    samples: int = 4096,
) -> Any:
    """Play a single sample impulse on the 1-based ``output`` and capture the loopback."""
    playback = np.zeros((samples, int(backend.output_channels)))
    playback[at_sample, int(output) - 1] = value
    return backend.play_capture(playback, samplerate=backend.samplerate, input_channels=2)


def tone(
    freq: float,
    duration_s: float,
    samplerate: int,
    *,
    level_dbfs: float = -20.0,
    phase: float = 0.0,
) -> np.ndarray:
    """A pure sine, peak-normalised to ``level_dbfs``."""
    n = seconds_to_samples(duration_s, samplerate)
    t = np.arange(n) / samplerate
    return db_to_arr(freq, t, level_dbfs, phase)


def db_to_arr(freq: float, t: np.ndarray, level_dbfs: float, phase: float = 0.0) -> np.ndarray:
    return 10.0 ** (level_dbfs / 20.0) * np.sin(2 * math.pi * freq * t + phase)


def delay_samples_for(distance_m: float, samplerate: int) -> float:
    return distance_m / SOUND_SPEED_M_S * samplerate


def make_capture(
    rig: Rig, channel_name: str, *, extra_delay_samples: float = 0.0, level_offset_db: float = 0.0
) -> tuple[np.ndarray, np.ndarray, int]:
    """An exactly-known (capture, sweep, sweep_start) triple for delay tests."""
    channel = rig.channel(channel_name)
    spec = rig.sweep_for(channel)
    sweep = make_log_sweep(spec, rig.samplerate)
    lead = sweep_start_index(spec, rig.samplerate)
    distance = rig.position(rig.positions[0].name).distance_to(
        channel.position_m or (0.0, 0.0, 0.0)
    )
    delay = delay_samples_for(distance, rig.samplerate) + extra_delay_samples
    gain = 10.0 ** (level_offset_db / 20.0)
    start = int(round(lead + delay))
    capture = np.zeros(start + sweep.size + rig.samplerate // 2)
    end = min(capture.size, start + sweep.size - lead)
    capture[start:end] = sweep[lead : lead + (end - start)] * gain
    return capture, sweep, lead


__all__ += [
    "db_to_arr",
    "delay_samples_for",
    "make_capture",
    "play_impulse",
    "tone",
]


# ---------------------------------------------------------------------------------
# The optimiser's fixture session (ticket mini-lu3.6)
#
# `minirew optimize` and `minirew report` need a *session*: a run directory with
# measurements in it.  This is the smallest one that exercises every part of the plan -
# a satellite (so a crossover band-edge and a PEQ fit), a sub pair (so the multi-sub
# consolidation and its joint PEQ) and two seats (so the seat-to-seat term is real).
# It is measured once per test session: the fake backend is deterministic, so the
# numbers are a constant, and the goldens under tests/golden/report/ are allowed to be
# byte-compared.
# ---------------------------------------------------------------------------------


#: Fixed stamp for the golden plan: the only volatile field in a plan is its own timestamp.
#: The vendored reference preset (``mini-me4.5``): a real Flex HT save, which is what a
#: Flex HT preset has to be written onto - see ``docs/optimizer-report.md`` §4.
VENDOR_PRESET = Path(__file__).resolve().parent / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
REPORT_STAMP = "2026-12-25T10:00:00+00:00"


def write_report_rig(directory: Path) -> Path:
    """The fixture rig as a JSON file, for the tests that drive the CLI (``--rig`` reads JSON/TOML).

    Deliberately a file and not ``report_rig`` dumped: a rig that arrives over the CLI is parsed
    by ``Rig.from_mapping``, so this is the one place the two paths meet in a test.
    """
    import json

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "report-rig.json"
    path.write_text(
        json.dumps(
            {
                "name": "report-fixture",
                "ir_length_s": 0.3,
                "smoothing": ["1/6"],
                "channels": [
                    {
                        "name": "L",
                        "output": 1,
                        "kind": "satellite",
                        "group": "mains",
                        "spl_target_db": 75.0,
                        "position_m": [-1.5, 2.6, 0.9],
                        "sweep": {"fstart": 100.0, "fend": 8000.0, "duration_s": 1.0},
                    },
                    {
                        "name": "SubFront",
                        "output": 6,
                        "kind": "sub",
                        "group": "subs",
                        "spl_target_db": 78.0,
                        "position_m": [-2.2, 3.0, 0.0],
                        "sweep": {"fstart": 20.0, "fend": 100.0, "duration_s": 1.0},
                    },
                    {
                        "name": "SubBack",
                        "output": 7,
                        "kind": "sub",
                        "group": "subs",
                        "spl_target_db": 78.0,
                        "position_m": [2.7, -2.4, 0.0],
                        "sweep": {"fstart": 20.0, "fend": 100.0, "duration_s": 1.0},
                    },
                ],
                "positions": [
                    {"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]},
                    {"name": "seat-2", "xyz_m": [0.6, 0.2, 1.0]},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture(scope="session")
def report_rig() -> Rig:
    """One satellite and two subwoofers, short sweeps, two listening positions."""
    main = SweepSpec(
        fstart=100.0, fend=8_000.0, duration_s=1.0, level_dbfs=-18.0, trailing_silence_s=0.2
    )
    sub = SweepSpec(
        fstart=20.0, fend=100.0, duration_s=1.0, level_dbfs=-18.0, trailing_silence_s=0.2
    )
    channels = [
        ChannelSpec(
            name="L",
            output=1,
            kind="satellite",
            group="mains",
            spl_target_db=75.0,
            position_m=(-1.5, 2.6, 0.9),
            sweep=main,
        ),
        ChannelSpec(
            name="SubFront",
            output=6,
            kind="sub",
            group="subs",
            spl_target_db=78.0,
            position_m=(-2.2, 3.0, 0.0),
            sweep=sub,
        ),
        ChannelSpec(
            name="SubBack",
            output=7,
            kind="sub",
            group="subs",
            spl_target_db=78.0,
            position_m=(2.7, -2.4, 0.0),
            sweep=sub,
        ),
    ]
    positions = [
        MicPosition(name="mlp", xyz_m=(0.0, 0.0, 1.0)),
        MicPosition(name="seat-2", xyz_m=(0.6, 0.2, 1.0)),
    ]
    return Rig(
        name="report-fixture",
        channels=channels,
        positions=positions,
        ir_length_s=0.3,
        smoothing=("1/6",),
    )


@pytest.fixture(scope="session")
def fixture_session(tmp_path_factory: pytest.TempPathFactory, report_rig: Rig) -> Path:
    """A measured, hardware-free session directory: the input every report test reads."""
    from minirew.session import run_measurement

    root = tmp_path_factory.mktemp("report-session")
    report = run_measurement(report_rig, "fake", root=root, run_id="fixture")
    assert report.ok, f"the fixture session did not measure cleanly: {report.counts}"
    return report.root


@pytest.fixture(scope="session")
def report_plan(fixture_session: Path):
    """The fixture session's plan, built once with the golden stamp."""
    from minirew.report import plan_from_session

    return plan_from_session(fixture_session, stamp=REPORT_STAMP)


@pytest.fixture(scope="session")
def report_artifacts(fixture_session: Path, tmp_path_factory: pytest.TempPathFactory):
    """The four artefacts, written once (with the vendored preset as the template)."""
    from minirew.report import plan_from_session, write_artifacts

    out = tmp_path_factory.mktemp("report-out")
    plan = plan_from_session(fixture_session, stamp=REPORT_STAMP)
    return write_artifacts(plan, out, template=VENDOR_PRESET)


# --------------------------------------------------------------------------------
# The control API fixtures (ticket mini-pep.1)
#
# What the HTTP tests share: a server root under tmp, a three-channel rig with short
# sweeps (so a whole session measures in about half a second), the bearer header, and
# ``GateBackend`` - a backend that blocks inside ``play_capture`` until a test releases
# it.  The gate is what makes the interesting concurrency cases deterministic instead of
# racy: "a second session while the first holds the device" and "cancel mid-run" both need
# a measurement that is *known* to be in flight, and a fake that finishes in 0.2 s never
# gives you that reliably.
# --------------------------------------------------------------------------------

#: The token every API test's server is configured with (``--token`` for a real one).
API_TOKEN = "test-token"


def bearer(token: str = API_TOKEN) -> dict[str, str]:
    """The ``Authorization`` header a request has to carry."""
    return {"Authorization": f"Bearer {token}"}


def short_sweep(low: float, high: float, duration_s: float = 0.6) -> dict[str, float]:
    """A rig-file sweep mapping short enough for a test suite."""
    return {
        "fstart": low,
        "fend": high,
        "duration_s": duration_s,
        "level_dbfs": -18.0,
        "trailing_silence_s": 0.1,
    }


def api_rig_document() -> dict[str, Any]:
    """The API fixture rig as a rig *document* (the shape ``POST /api/profiles`` takes)."""
    return {
        "name": "api-fixture",
        "ir_length_s": 0.2,
        "smoothing": ["1/6"],
        "channels": [
            {
                "name": "L",
                "output": 1,
                "kind": "satellite",
                "group": "mains",
                "spl_target_db": 75.0,
                "position_m": [-1.5, 2.6, 0.9],
                "sweep": short_sweep(200.0, 8000.0),
            },
            {
                "name": "R",
                "output": 2,
                "kind": "satellite",
                "group": "mains",
                "spl_target_db": 75.0,
                "position_m": [1.5, 2.6, 0.9],
                "sweep": short_sweep(200.0, 8000.0),
            },
            {
                "name": "SubFront",
                "output": 6,
                "kind": "sub",
                "group": "subs",
                "spl_target_db": 78.0,
                "position_m": [-2.2, 3.0, 0.0],
                "sweep": short_sweep(20.0, 120.0),
            },
        ],
        "positions": [
            {"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]},
            {"name": "seat", "xyz_m": [0.4, 0.0, 1.0]},
        ],
    }


class GateBackend:
    """A backend whose captures block until a test releases the gate.

    It wraps the ordinary fake world, so once released it measures normally.  Each
    capture waits for the gate and then clears it again (a turnstile), so a test can walk a
    session job by job: release, read the ``job_done`` event, release again.  It polls the
    run's ``cancel`` event while it waits, which is what makes a mid-run cancellation
    observable without a sleep anywhere.
    """

    def __init__(self, inner: Any, gate: threading.Event, cancel: threading.Event | None = None):
        self.inner = inner
        self.gate = gate
        self.cancel = cancel if cancel is not None else threading.Event()
        self.entered: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return str(getattr(self.inner, "name", "gated"))

    def wait_for_gate(self, context: Mapping[str, Any] | None = None) -> None:
        self.entered.append(dict(context or {}))
        while not self.gate.is_set():
            if self.cancel.is_set():
                raise SessionCancelled("the gated backend was cancelled while waiting")
            time.sleep(0.005)
        self.gate.clear()

    def play_capture(self, playback: Any, **kwargs: Any) -> Any:
        self.wait_for_gate(kwargs.get("context"))
        return self.inner.play_capture(playback, **kwargs)

    def record(self, **kwargs: Any) -> Any:
        self.wait_for_gate(kwargs.get("context"))
        return self.inner.record(**kwargs)

    def __getattr__(self, item: str) -> Any:  # devices(), close(), rooms, ...
        return getattr(self.inner, item)


@pytest.fixture
def api_root(tmp_path: Path) -> Path:
    """An empty server root (it creates ``profiles/`` and ``plans/`` itself)."""
    root = tmp_path / "server-root"
    root.mkdir()
    return root


@pytest.fixture(scope="session")
def api_rig() -> Rig:
    """Three channels, two seats, sub-second sweeps: the API tests' default profile."""
    return Rig.from_mapping(api_rig_document())


@pytest.fixture
def make_api_client(api_rig: Rig) -> Any:
    """Build a ``TestClient`` over a fresh server (see :func:`minirew.server.create_app`).

    ``backend_factory`` is the injection point the ticket is built around: pass
    ``gate_factory(gate)`` to get a session that waits for permission to make a sound.
    """

    def factory(
        root: Path,
        *,
        token: str | None = API_TOKEN,
        rig: Rig | None = None,
        backend_factory: Any = None,
        settings: dict[str, Any] | None = None,
        hub: Any = None,
    ) -> Any:
        from fastapi.testclient import TestClient

        from minirew.server import ServerSettings, create_app
        from minirew.server.store import ProfileStore

        resolved = ServerSettings.resolve(root=root, token=token, **(settings or {}))
        app = create_app(
            resolved,
            backend_factory=backend_factory,
            profiles=ProfileStore(resolved.profiles_dir, default_rig=rig or api_rig),
            hub=hub,
        )
        return TestClient(app)

    return factory


@pytest.fixture
def client(api_root: Path, make_api_client: Any) -> Any:
    """The default API client: fake backend, bearer auth on, three-channel default profile."""
    return make_api_client(api_root)


@pytest.fixture
def gate() -> threading.Event:
    """A closed gate for :class:`GateBackend` (release it with ``gate.set()``)."""
    return threading.Event()


@pytest.fixture
def gate_factory(gate: threading.Event) -> Any:
    """A ``backend_factory`` that gates every capture; keeps the last instance in ``.last``."""
    state: dict[str, Any] = {"last": None}

    def factory(rig: Rig, ctx: Any) -> GateBackend:
        backend = GateBackend(fake_backend_for(rig), gate, ctx.cancel)
        state["last"] = backend
        return backend

    factory.state = state  # type: ignore[attr-defined]
    return factory


def wait_until(predicate: Callable[[], bool], timeout: float = 10.0, step: float = 0.01) -> bool:
    """Poll ``predicate`` until it is true (bounded); the tests' only "sleep"."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def drain_gate(gate: threading.Event, backend: GateBackend, jobs: int) -> None:
    """Let ``jobs`` captures through a :class:`GateBackend`, one release per job.

    The gate is a turnstile (each capture waits for its own release), which is what lets a
    test walk a session job by job; a run with several jobs needs that many releases.
    """
    for index in range(jobs):
        assert wait_until(lambda want=index + 1: len(backend.entered) >= want), (
            f"capture {index + 1} never arrived"
        )
        gate.set()


def parse_sse(text: str) -> list[dict[str, Any]]:
    """Parse an SSE body into ``[{id, event, data}]`` (what the event-order tests read)."""
    events: list[dict[str, Any]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        frame: dict[str, Any] = {}
        for line in block.splitlines():
            key, _, value = line.partition(":")
            value = value.strip()
            if key == "id":
                frame["id"] = int(value)
            elif key == "event":
                frame["event"] = value
            elif key == "data":
                frame["data"] = json.loads(value)
        if frame:
            events.append(frame)
    return events


__all__ += [
    "API_TOKEN",
    "GateBackend",
    "api_rig_document",
    "bearer",
    "drain_gate",
    "parse_sse",
    "short_sweep",
    "wait_until",
]
