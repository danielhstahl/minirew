"""The readiness checks behind ``minirew doctor`` (``mini-hv3.2``).

Before this module existed, finding out whether a box was ready to measure meant reading
``docs/quickstart.md`` and then discovering the answer by failure: ``sounddevice`` dying on
``PortAudio library not found`` at the first sweep, a rig file naming ``UMIK-2`` on a box
whose only mic is ``UMIK-1 (hw:1,0)``, a calibration path pointing at a file that lives on
the laptop, a Flex HT that ``minidspd`` cannot open because the udev rule never made it into
``/etc/udev/rules.d``. Each of those is one line here with a status, a reason and the command
that fixes it.

Every check is a small function of one argument returning a :class:`Check` - individually
importable, individually testable, and never raising past :func:`run_checks`, which turns an
internal crash into a ``warn`` row rather than a traceback. That is what makes the command
safe to put in front of a run: **a check that cannot be answered reports ``skip``, not an
exception**, so the same command runs on a measurement box with a Flex HT and a UMIK and on
a container with neither.

The statuses are the whole contract:

``ok``    checked, and it is right.
``warn``  checked, and it is not right in a way that still lets the box measure (or that only
          matters once the hardware is in front of it). Exit stays ``0`` unless ``--strict``.
``fail``  not ready: this is why a sweep would fail or lie. Exit ``1``.
``skip``  nothing to check here (no config file, no calibration configured, no hardware, the
          fake backend). Named in the output like every other row, so "it did not complain"
          is never mistaken for "it looked".

Hardware-shaped checks key off two facts, both cheap and both read from the kernel rather
than from a process with a stake in the answer: which backend was asked for (``fake`` means
"do not touch my sound card"), and what is actually in the USB tree (``/sys/bus/usb/devices``
matched against the vendor/product pairs in ``deploy/udev``, so the rules file stays the
single source of truth for what "our hardware" means).
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import difflib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .audio_io import DeviceInfo, resolve_device
from .config import DEFAULT_CONFIG_NAMES, ENV_CONFIG_PATH, AppConfig, load_config
from .errors import MinirewError
from .hardware_smoke import kernel_card_names
from .rig import Rig, reference_rig
from .util import format_table

# ---------------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------------

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"
STATUSES = (OK, WARN, FAIL, SKIP)

#: A check that ends the run non-zero, with or without ``--strict``.
BLOCKING = (FAIL,)
#: What ``--strict`` additionally refuses.
STRICT_ONLY = (WARN,)

# ---------------------------------------------------------------------------------
# the fixes, in one place so the wording is the same everywhere
# ---------------------------------------------------------------------------------

FIX_LIBPORTAUDIO = (
    "sudo apt-get install -y libportaudio2 alsa-utils    (Fedora: dnf install portaudio);"
    " docs/deployment.md 3.1"
)
FIX_STORE = "make the directory and give the measuring user write access to it"
FIX_UDEV_HEADER = "install the udev rules and reload:"
FIX_REMOTE = "start it with `minirew serve --bind 127.0.0.1 --port 8080`, or drop --remote"
FIX_CALIBRATION = (
    "point [mic] calibration_path at the UMIK's calibration file (the one the"
    " umikcal.com download is) and re-run; docs/quickstart.md 4"
)
FIX_HOOKS = "make hooks    (scripts/dev/install-hooks.sh; docs/ci.md)"
FIX_PROFILES = "`minirew profiles save RIG.json` stores one; `minirew profiles list` lists them"

#: The file uv reads to decide which interpreter a fresh `.venv` gets (`mini-hv3.1`), and the
#: fix the interpreter row prints when the process is not on it.
PYTHON_PIN_FILE = ".python-version"
FIX_PYTHON_PIN = (
    "build the venv on the pinned interpreter: `uv python install {pin} && uv sync --frozen`"
    "    (`make bootstrap` does it); docs/quickstart.md 1"
)

#: A run store with less than this free is a fail: a session is a few hundred MB of IRs and
#: a run that fills the disk partway through is worse than one that never started.
MIN_FREE_BYTES = 100 * 1024 * 1024
#: ...and less than this is a warning, because the plans and plots come after the IRs.
LOW_FREE_BYTES = 1 * 1024 * 1024 * 1024

#: Where the rules live in the checkout, and where they have to land.
UDEV_SOURCE_DIR = Path("deploy") / "udev"
UDEV_TARGET_DIR = Path("/etc/udev/rules.d")
#: The hook installer the workflow-hook check falls back to on a tree that predates
#: `scripts/ci/hook_status.sh` (`mini-hv3-4`).
HOOKS_SCRIPT = Path("scripts") / "dev" / "install-hooks.sh"
#: What the workflow-hook check delegates to now (`mini-hv3.7`): installed, runner, and
#: whether HEAD has a run recorded in `.ci/last-run.json`.
HOOK_STATUS_SCRIPT = Path("scripts") / "ci" / "hook_status.sh"

#: USB vendor/product pairs, parsed out of the minidsp rules so the rule file stays the
#: one place that decides what "our hardware" is. ``2752`` is miniDSP (matched on vendor,
#: as the rule is), ``04d8:003f`` the legacy Microchip id older units answer to.
MINIDSP_RULE = "99-minirew-minidsp.rules"
#: The two sysfs matches a udev rule can key a USB device on, pulled out separately because
#: a rule line may name one without the other (and does: the miniDSP match is vendor-only).
USB_VENDOR_RE = re.compile(r'ATTRS\{idVendor\}=="([0-9a-fA-F]{4})"')
USB_PRODUCT_RE = re.compile(r'ATTRS\{idProduct\}=="([0-9a-fA-F]{4})"')


# ---------------------------------------------------------------------------------
# a check and a report
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One named answer: what was looked at, what it is, and what to do about it."""

    name: str
    status: str
    detail: str = ""
    #: The actual fix, as a command where one exists. Printed next to the row.
    hint: str = ""

    @property
    def blocking(self) -> bool:
        """Does this row stop `minirew doctor` exiting 0?"""
        return self.status in BLOCKING

    @property
    def strict_blocking(self) -> bool:
        """Does this row stop `minirew doctor --strict` exiting 0?"""
        return self.status in (*BLOCKING, *STRICT_ONLY)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.name, "status": self.status}
        if self.detail:
            payload["detail"] = self.detail
        if self.hint:
            payload["hint"] = self.hint
        return payload

    def __str__(self) -> str:
        text = f"[{self.status:>4}] {self.name}: {self.detail}"
        return text + (f" -> {self.hint}" if self.hint else "")


def check(name: str, status: str, detail: str = "", hint: str = "") -> Check:
    """Build a :class:`Check`, refusing a status that is not one of the four."""
    if status not in STATUSES:  # pragma: no cover - programmer error, kept honest by tests
        raise ValueError(f"unknown status {status!r} (expected one of {', '.join(STATUSES)})")
    return Check(name=name, status=status, detail=detail, hint=hint)


@dataclass
class DoctorReport:
    """The checks, plus the verdict and the two renderings of them."""

    checks: list[Check] = field(default_factory=list)
    backend: str = "fake"
    strict: bool = False
    version: str = __version__

    def counts(self) -> dict[str, int]:
        return {status: sum(1 for c in self.checks if c.status == status) for status in STATUSES}

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.blocking]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == WARN]

    @property
    def ok(self) -> bool:
        """Exit-0 verdict: nothing failed (warnings allowed)."""
        return not self.failures

    @property
    def strict_ok(self) -> bool:
        """What ``--strict`` asks for: nothing failed and nothing warned."""
        return not self.failures and not self.warnings

    @property
    def exit_code(self) -> int:
        """``1`` when the box is not ready (or, under ``--strict``, not spotless); else ``0``."""
        if self.strict:
            return 0 if self.strict_ok else 1
        return 0 if self.ok else 1

    def summary(self) -> str:
        counts = self.counts()
        parts = [f"{counts['ok']} ok", f"{counts['warn']} warn", f"{counts['fail']} failed"]
        if counts["skip"]:
            parts.append(f"{counts['skip']} skipped")
        verdict = (
            "this box is ready to measure"
            if self.exit_code == 0
            else "NOT ready to measure"
            + ("" if not self.failures else " - " + ", ".join(c.name for c in self.failures))
        )
        return f"doctor ({self.backend}): " + ", ".join(parts) + f" - {verdict}"

    def table(self) -> str:
        """Human table: one row per check, the fix in the last column."""
        rows = [[c.status, c.name, c.detail, c.hint] for c in self.checks]
        return format_table(["status", "check", "detail", "fix"], rows, align="<<<<")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "backend": self.backend,
            "strict": self.strict,
            "ok": self.ok,
            "strict_ok": self.strict_ok,
            "exit_code": self.exit_code,
            "counts": self.counts(),
            "checks": [c.to_dict() for c in self.checks],
            "failed": [c.name for c in self.failures],
            "skipped": [c.name for c in self.checks if c.status == SKIP],
        }


# ---------------------------------------------------------------------------------
# what a check is allowed to look at
# ---------------------------------------------------------------------------------


def find_repo_root(start: Path | None = None) -> Path | None:
    """The checkout root, or ``None`` when running from an installed wheel.

    The marker is ``deploy/udev`` rather than ``pyproject.toml``: the two things doctor
    compares against - the udev rules and the hook installer - are both in the repo, and a
    ``pipx``/wheel install has neither, which is exactly when the checks should say "I have
    nothing to compare against" instead of guessing.
    """
    here = (start or Path(__file__).resolve()).parent
    for candidate in [here, *here.parents]:
        if (candidate / UDEV_SOURCE_DIR).is_dir():
            return candidate
    return None


def human_bytes(value: float) -> str:
    """``1.2 GiB`` - a disk number a human can act on."""
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024.0 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TiB"  # pragma: no cover - the loop always returns first


def _first(lines: Iterable[str], default: str = "") -> str:
    """First non-empty, stripped line of a command's output (for `install-hooks --status`)."""
    for line in lines:
        if line.strip():
            return line.strip()
    return default


@dataclass
class DoctorContext:
    """Everything a check is allowed to look at, with the filesystem hooks tests need.

    Paths default to the real ones (``/sys``, ``/dev``, ``/etc/udev/rules.d``) and every one
    of them is a field, so a test can build a box that has a Flex HT, or a read-only run
    store, or a stale hook, without touching the machine running the test.
    """

    #: The loaded config, or ``None`` when the file did not validate (see ``config_error``).
    config: AppConfig | None = None
    #: Why the config did not load, if it did not - the config check's whole job.
    config_error: str | None = None
    #: How the config was chosen ("--config x", "$MINIREW_CONFIG", "./minirew.toml", defaults).
    config_source: str = "built-in defaults"
    #: The backend the run would use: ``fake`` means no sound card is touched.
    backend: str = "fake"
    #: ``--rig`` / ``--profile`` / ``--root`` as given (``""`` when not given).
    rig_path: str = ""
    profile: str = ""
    runs_root: str = ""
    #: The control API to probe, and its token (``""`` when neither flag nor environment named one).
    remote_url: str = ""
    token: str = ""
    #: Seconds for the HTTP and hook calls; short, because doctor must stay a reflex.
    timeout_s: float = 5.0
    #: ``--strict``, remembered so the report can carry it into its exit code.
    strict: bool = False
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    cwd: Path = field(default_factory=Path.cwd)
    repo_root: Path | None = field(default_factory=find_repo_root)
    sys_root: Path = Path("/sys")
    dev_path: Path = Path("/dev")
    udev_target: Path = UDEV_TARGET_DIR
    #: Procfs sound cards, for "is there a UMIK on this box at all".
    asound_cards: Path = Path("/proc/asound/cards")
    #: Memoised probes (USB tree, device list, rig) so two checks never probe twice.
    facts: dict[str, Any] = field(default_factory=dict)

    # -- memoised probes ---------------------------------------------------------

    def fact(self, key: str, produce: Callable[[], Any]) -> Any:
        """Compute ``produce()`` once per run and remember it (probing is not free)."""
        if key not in self.facts:
            self.facts[key] = produce()
        return self.facts[key]

    @property
    def settings(self) -> AppConfig:
        """The config to describe when there is one, else the built-in defaults."""
        return self.config if self.config is not None else AppConfig.default()

    @property
    def config_failed(self) -> bool:
        return self.config_error is not None

    @property
    def runs_directory(self) -> Path:
        """Where runs go: ``--root``, then ``[api] data_dir``/``runs_root``, then ``runs``."""
        root = self.runs_root or self.settings.runs_root or "runs"
        path = Path(os.path.expandvars(os.path.expanduser(str(root))))
        return path if path.is_absolute() else self.cwd / path

    @property
    def wants_real_audio(self) -> bool:
        """Did the operator ask for the real backend (so a broken audio stack is a failure)?"""
        return str(self.backend).lower() not in ("fake", "sim", "null", "none")

    # -- the two facts every hardware-shaped check keys off ----------------------

    @property
    def minidsp_usb_ids(self) -> tuple[tuple[str, str | None], ...]:
        """The vendor/product pairs the minidsp udev rule matches (empty if no rule file)."""
        return self.fact(
            "minidsp_usb_ids", lambda: usb_pairs_from_rule(self.udev_source / MINIDSP_RULE)
        )

    @property
    def udev_source(self) -> Path:
        return (self.repo_root or self.cwd) / UDEV_SOURCE_DIR

    @property
    def usb_minidsp(self) -> list[str]:
        """``['2752/2bca:004b']``-style list of what the kernel enumerated for us."""
        return self.fact("usb_minidsp", lambda: usb_devices(self.sys_root, self.minidsp_usb_ids))

    @property
    def usb_audio_present(self) -> bool:
        """Is there any sound card the kernel bound at all (UMIK, Flex HT, anything)?"""
        return self.fact("usb_audio_present", lambda: bool(kernel_card_names(self.asound_cards)))

    @property
    def hardware_present(self) -> bool:
        """Either of this repo's devices is physically attached."""
        return bool(self.usb_minidsp) or self.usb_audio_present

    def rig(self) -> Rig:
        """The rig the command would measure with, resolved the way the CLI resolves it.

        ``--profile`` beats ``--rig`` beats the rig the config file describes beats the
        built-in 5.2 reference - the same order as :func:`minirew.cli.rig_from_args`, kept
        here so the check can report *which* of the four it picked, which is the half of the
        answer ``minirew rig`` alone cannot give.
        """
        return self.fact("rig", lambda: self._resolve_rig())

    def _resolve_rig(self) -> Rig:
        if self.profile:
            name = self.profile.strip()
            if not name or name == "default":
                return reference_rig()
            path = self.runs_directory / "profiles" / f"{name}.json"
            if not path.is_file():
                raise MinirewError(f"no profile {name!r} in {path.parent}")
            return Rig.load(path)
        if self.rig_path:
            return Rig.load(self.rig_path)
        config = self.config
        if config is not None and getattr(config, "source_path", None) is not None:
            return config.to_rig()
        return reference_rig()

    def rig_source(self) -> str:
        """Where the rig came from, in the words an operator acts on."""
        if self.profile:
            return f"--profile {self.profile}"
        if self.rig_path:
            return f"--rig {self.rig_path}"
        config = self.config
        if config is not None and getattr(config, "source_path", None) is not None:
            return f"the rig [audio]/[mic]/[layout] describe in {config.source_path}"
        return "the built-in reference 5.2 rig (no config file, no --rig)"


# ---------------------------------------------------------------------------------
# small probes
# ---------------------------------------------------------------------------------


def usb_pairs_from_rule(path: Path) -> tuple[tuple[str, str | None], ...]:
    """The ``(vendor, product|None)`` pairs a udev rule matches, lowercased.

    Parsing the rule rather than restating it means the rule file stays the truth: a rule
    that learns a new vendor id teaches doctor at the same moment it teaches udev.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    pairs: list[tuple[str, str | None]] = []
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        vendor = USB_VENDOR_RE.search(line)
        if vendor is None:
            continue
        product = USB_PRODUCT_RE.search(line)
        pair = (
            vendor.group(1).lower(),
            product.group(1).lower() if product is not None else None,
        )
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


def usb_devices(sys_root: Path, pairs: Sequence[tuple[str, str | None]]) -> list[str]:
    """Devices under ``/sys/bus/usb/devices`` matching any ``(vendor, product)`` pair.

    Sysfs prints the ids as four hex digits, so ``2752`` in the rule is matched as written;
    a pair with no product matches on vendor, exactly as the rule does.
    """
    if not pairs:
        return []
    found: list[str] = []
    for device in sorted(Path(sys_root).glob("bus/usb/devices/*")):
        try:
            vendor = (device / "idVendor").read_text(encoding="ascii").strip().lower()
            product = (device / "idProduct").read_text(encoding="ascii").strip().lower()
        except OSError:
            continue  # a virtual root hub, or a device that vanished mid-scan
        for want_vendor, want_product in pairs:
            if vendor == want_vendor and (want_product is None or product == want_product):
                found.append(f"{device.name}:{vendor}:{product}")
                break
    return found


def hidraw_nodes(dev_path: Path = Path("/dev")) -> list[Path]:
    """The ``/dev/hidraw*`` nodes - what the udev rule is about, and what the daemon opens."""
    return sorted(Path(dev_path).glob("hidraw*"))


def openable_hidraw(dev_path: Path = Path("/dev")) -> list[str]:
    """``/dev/hidraw*`` nodes this user can read *and* write (what the daemon needs)."""
    return [node.name for node in hidraw_nodes(dev_path) if os.access(node, os.R_OK | os.W_OK)]


def portaudio_library() -> str | None:
    """The PortAudio shared library, or ``None`` when nothing can load it.

    ``find_library`` asks the loader (ldconfig) for ``libportaudio``; Debian's package is
    ``libportaudio2`` and installs ``libportaudio.so.2``, which ``find_library`` does not
    always name, so try the soname directly as well. This is the exact library
    ``sounddevice`` dlopens, so its absence is the ``OSError: PortAudio library not found``
    the README warns about.
    """
    try:
        found = ctypes.util.find_library("portaudio")
    except Exception:  # noqa: BLE001 - a loader with no ldconfig is not a crash
        found = None
    if found:
        return str(found)
    for name in ("libportaudio.so.2", "libportaudio.so"):
        try:
            ctypes.cdll.LoadLibrary(name)
            return name
        except OSError:
            continue
    return None


def import_sounddevice() -> tuple[Any | None, str]:
    """``(module, "")`` or ``(None, why)`` - the import that lies about a working audio stack."""
    try:
        import sounddevice

        return sounddevice, ""
    except Exception as exc:  # noqa: BLE001 - OSError from ctypes is the common case here
        return None, f"{type(exc).__name__}: {exc}"


def package_version(name: str) -> str:
    """A dependency's version, or ``?`` - a detail line is never worth an exception."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "?"


def install_kind() -> tuple[str, str]:
    """``('editable'|'wheel'|'source', path)`` - how this ``minirew`` got here.

    PEP 610's ``direct_url.json`` is the only honest editable marker (pip and uv both write
    it); failing that, the import path says whether this is a site-packages install or a
    bare checkout on ``PYTHONPATH``.
    """
    module_dir = str(Path(__file__).resolve().parent)
    try:
        dist = importlib.metadata.distribution("minirew")
    except importlib.metadata.PackageNotFoundError:
        return "source", module_dir
    raw: str | None = None
    try:
        raw = dist.read_text("direct_url.json")
    except Exception:  # noqa: BLE001 - a dist-info without direct_url.json is normal
        raw = None
    if raw:
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            info = {}
        if isinstance(info, dict) and info.get("dir_info", {}).get("editable"):
            return "editable", module_dir
    parts = {part.lower() for part in Path(sys.executable).parts} | {
        part.lower() for part in Path(module_dir).parts
    }
    if parts & {"site-packages", "dist-packages"}:
        return "wheel", module_dir
    return "source", module_dir


def describe_config_source(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> str:
    """How ``load_config`` chose its file, in the order it tries them.

    ``load_config`` already implements this order; this says it back so the check can print
    *which* of the four ways won instead of printing a path the operator has to re-derive.
    """
    env = os.environ if environ is None else environ
    here = Path.cwd() if cwd is None else cwd
    if explicit:
        return f"--config {explicit}"
    if env.get(ENV_CONFIG_PATH):
        return f"${ENV_CONFIG_PATH}={env[ENV_CONFIG_PATH]}"
    for name in DEFAULT_CONFIG_NAMES:
        if (here / name).is_file():
            return f"./{name}"
    return f"built-in defaults (no {'/'.join(DEFAULT_CONFIG_NAMES)} in {here})"


def _list_names(values: Iterable[str], limit: int = 6) -> str:
    items = [str(value) for value in values]
    if not items:
        return "none"
    shown = items[:limit]
    text = ", ".join(shown)
    if len(items) > limit:
        text += f" (+{len(items) - limit} more)"
    return text


def closest(name: str, candidates: Sequence[str], *, limit: int = 3) -> list[str]:
    """The nearest spellings of a name the config got wrong (case-insensitive)."""
    lowered = {c.lower(): c for c in candidates}
    matches = difflib.get_close_matches(str(name).lower(), list(lowered), n=limit, cutoff=0.4)
    return [lowered[m] for m in matches]


def port_open(host: str, port: int, timeout_s: float = 1.0) -> bool:
    """Is anything listening? (used before probing a *default* local API nobody named)."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout_s):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------------
# the checks
# ---------------------------------------------------------------------------------


def check_package(_: DoctorContext | None = None) -> Check:
    """The package: version, how it was installed, and where it came from."""
    kind, where = install_kind()
    try:
        dist_version = importlib.metadata.version("minirew")
    except importlib.metadata.PackageNotFoundError:
        dist_version = ""
    detail = (
        f"minirew {__version__} ({kind}) from {where}; python {platform.python_version()}"
        f" at {sys.executable}"
    )
    if not dist_version:
        return check(
            "package",
            WARN,
            detail + "; no installed distribution metadata found",
            "install it in this interpreter: `uv sync` or `pip install -e .`",
        )
    if dist_version != __version__:
        return check(
            "package",
            WARN,
            detail + f"; metadata says {dist_version}",
            "two builds are in reach; re-install so the metadata and the import agree",
        )
    return check("package", OK, detail)


def running_python() -> str:
    """The interpreter this process is on, as ``X.Y.Z``.

    A function rather than a ``platform.python_version()`` call at the use site so a test can
    describe a box running an interpreter the machine running the test does not have.
    """
    return platform.python_version()


def python_pin(repo_root: Path | None) -> str:
    """What ``.python-version`` pins, read the way uv reads it: first real line, comments off.

    ``""`` means "nothing is pinned here" - no file (an installed wheel, a tarball), an
    unreadable file, or a file of nothing but comments. The check turns that into a skip; a
    repo that pins nothing is not this row's problem to fix.
    """
    if repo_root is None:
        return ""
    try:
        text = (Path(repo_root) / PYTHON_PIN_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            return line
    return ""


def check_interpreter(ctx: DoctorContext) -> Check:
    """Whether the interpreter running this is the interpreter the repo pins.

    ``mini-hv3.1`` added ``.python-version`` and a lock-drift gate, and
    ``scripts/setup/bootstrap.sh`` warns when ``.venv`` is on something else - but doctor, the
    command every runbook points at for "is this box ready", printed the running version as a
    detail and called the row ok either way. A box on 3.14, which no CI job has ever run, said
    "ready to measure". Warning is the right grade, not failing: the interpreter does not touch
    the sound card, and the CI matrix deliberately runs three of them.

    The matrix is why ``$UV_PYTHON`` gets its own answer. A workflow leg that sets it has
    named the interpreter it wants on purpose (``ci.yml`` does exactly that per matrix row),
    so ``.python-version`` - the pin for the *non*-matrix jobs - is not the thing to compare
    against there, and saying "warn" on every 3.11 and 3.13 leg would be noise that trains
    people to ignore the row.
    """
    pin = python_pin(ctx.repo_root)
    running = running_python()
    where = f"python {running} at {sys.executable}"
    if not pin:
        missing = "no checkout to look in" if ctx.repo_root is None else f"no {PYTHON_PIN_FILE}"
        return check(
            "interpreter",
            SKIP,
            f"{where}; nothing pins the interpreter here ({missing})",
            "pin one: `echo 3.12 > .python-version`, then `uv sync` to rebuild the venv on it",
        )
    if running == pin or running.startswith(f"{pin}."):
        return check("interpreter", OK, f"{where}; .python-version pins {pin}")
    matrix = str(ctx.environ.get("UV_PYTHON", "")).strip()
    if matrix and matrix not in ("system", "default"):
        return check(
            "interpreter",
            SKIP,
            f"{where}, which $UV_PYTHON={matrix} asked for; .python-version pins {pin} for the"
            " jobs that do not name an interpreter (the CI matrix runs several on purpose)",
            "nothing to do here",
        )
    return check(
        "interpreter",
        WARN,
        f"{where}, but .python-version pins {pin}: a green run here is not a green run in CI,"
        " whose non-matrix jobs install the pinned one",
        FIX_PYTHON_PIN.format(pin=pin),
    )


def check_config(ctx: DoctorContext) -> Check:
    """Which config file resolved (``-c`` / ``$MINIREW_CONFIG`` / ``minirew.*``), and does it load?"""
    if ctx.config_failed:
        return check(
            "config",
            FAIL,
            f"{ctx.config_source}: {ctx.config_error}",
            "fix that file (the model is src/minirew/config.py); `minirew config -c FILE`"
            " prints what a good one looks like",
        )
    config = ctx.config
    if config is None or getattr(config, "source_path", None) is None:
        return check(
            "config",
            SKIP,
            f"{ctx.config_source} - nothing to validate (backend={ctx.backend},"
            f" {len(config.layout.enabled) if config else 0} outputs on the built-in layout)",
            f"write one with `minirew config --out {DEFAULT_CONFIG_NAMES[0]}`,"
            f" then point at it with -c or ${ENV_CONFIG_PATH}",
        )
    audio = config.audio
    return check(
        "config",
        OK,
        f"{ctx.config_source}: backend={audio.backend}, samplerate={audio.samplerate},"
        f" {len(config.layout.enabled)} enabled outputs, input={audio.input_device!r},"
        f" output={audio.output_device!r}",
    )


def check_rig(ctx: DoctorContext) -> Check:
    """The rig the run would use, and which of the four places it came from."""
    if ctx.config_failed and not (ctx.rig_path or ctx.profile):
        return check("rig", SKIP, "the config did not validate (see the config check)")
    try:
        rig = ctx.rig()
    except Exception as exc:  # noqa: BLE001 - a bad rig file is a finding, not a traceback
        hint = (
            "`minirew rig --rig FILE` loads it and prints the error in full;"
            " `minirew rig --out myrig.toml` writes the built-in 5.2 rig to edit"
        )
        if ctx.profile:
            hint = f"{FIX_PROFILES}; {hint}"
        return check(
            "rig",
            FAIL,
            f"{ctx.rig_source()}: {type(exc).__name__}: {exc}",
            hint,
        )
    channels = rig.enabled_channels
    return check(
        "rig",
        OK,
        f"{ctx.rig_source()}: {len(channels)} enabled output(s) of {len(rig.channels)},"
        f" {len(rig.positions)} position(s), mic_model={rig.mic_model}",
    )


def check_audio_stack(ctx: DoctorContext) -> Check:
    """Can ``sounddevice`` be imported at all, and does PortAudio initialise?

    This is the "``pip install`` worked but the import fails" case: on Debian the Python
    package installs cleanly and ``import sounddevice`` dies in its first line because
    nothing provides ``libportaudio.so.2``. It costs nothing to ask, so it is asked even on
    the fake backend - where a missing library is a warning, not a failure, because the
    simulated rig needs neither.
    """
    lib = portaudio_library()
    module, error = import_sounddevice()
    severity = FAIL if ctx.wants_real_audio else WARN
    note = "" if ctx.wants_real_audio else "the fake backend needs none of this"
    if module is None:
        detail = f"sounddevice does not import - {error}"
        if note:
            detail += f" ({note})"
        hint = (
            FIX_LIBPORTAUDIO
            if "portaudio" in error.lower() or lib is None
            else "reinstall the package in this interpreter: `uv sync` or `pip install -e .`"
        )
        return check("audio", severity, detail, hint)
    try:
        apis = module.query_api_info()
    except Exception as exc:  # noqa: BLE001 - PortAudio raises OSError for everything
        detail = (
            f"sounddevice imports but PortAudio will not initialise - {type(exc).__name__}: {exc}"
        )
        if note:
            detail += f" ({note})"
        return check("audio", severity, detail, FIX_LIBPORTAUDIO)
    try:
        api_count = len(list(apis))
    except TypeError:
        api_count = 0
    counted = len(module.query_devices()) if hasattr(module, "query_devices") else -1
    detail = (
        f"sounddevice {package_version('sounddevice')}, PortAudio up ({api_count} host API(s)),"
        f" {lib or 'libportaudio not found by the loader'},"
        f" {counted if counted >= 0 else '?'} device(s) enumerated"
    )
    if lib is None:
        detail += " (the wheel carries its own copy, which is fine)"
    return check("audio", OK, detail)


def check_devices(ctx: DoctorContext) -> Check:
    """Do the configured input and output devices exist, at the configured sample rate?

    The device names in the config are matched the same way the backend matches them
    (:func:`minirew.audio_io.resolve_device`: index, or case-insensitive fragment), and a
    name that misses is answered with the closest names the box actually has - which is the
    difference between a 10-second fix and wondering whether the UMIK is dead.
    """
    if not ctx.wants_real_audio:
        return check(
            "devices",
            SKIP,
            f"backend={ctx.backend}: the listing would be the simulated rig, not this box",
            "check the real devices with `minirew --backend alsa doctor` or `minirew audio list`",
        )
    audio = ctx.settings.audio
    try:
        devices = ctx.fact("devices", _list_devices(ctx.backend))
    except Exception as exc:  # noqa: BLE001 - a backend that will not enumerate is a finding
        return check(
            "devices",
            FAIL,
            f"the {ctx.backend} backend would not list devices - {type(exc).__name__}: {exc}",
            "`minirew audio list` prints the same listing with the reason; " + FIX_LIBPORTAUDIO,
        )
    names = [device.name for device in devices]
    problems: list[str] = []
    fixes: list[str] = []
    resolved: list[str] = []
    for kind, spec in (("input", audio.input_device), ("output", audio.output_device)):
        try:
            device = resolve_device(devices, spec, kind=kind)
        except MinirewError:
            suggestions = closest(str(spec), names)
            problems.append(f"{kind} device {spec!r} is not attached")
            fixes.append(
                f"[audio] {kind}_device={spec!r} matches nothing"
                + (
                    f"; nearest here: {', '.join(repr(s) for s in suggestions)}"
                    if suggestions
                    else f"; this backend sees: {_list_names(names)}"
                )
            )
            continue
        resolved.append(f"{kind}={device.name}")
        wanted = audio.input_channels if kind == "input" else audio.output_channels
        have = device.max_input_channels if kind == "input" else device.max_output_channels
        if int(have) < int(wanted):
            problems.append(
                f"{kind} device {device.name!r} has {have} channels, config wants {wanted}"
            )
            fixes.append(f"set [audio] {kind}_channels={have} on this device, or pick another one")
        rate_note = rate_check(ctx, device, kind, audio.samplerate)
        if rate_note:
            problems.append(rate_note)
            fixes.append(
                "set [audio] samplerate to a rate both cards open at, or name the hardware"
                " device (`hw:`/`plughw:` is ALSA's layer, not PortAudio's)"
            )
    if problems:
        return check("devices", FAIL, "; ".join(problems), " | ".join(fixes))
    return check(
        "devices",
        OK,
        f"{len(devices)} device(s); " + ", ".join(resolved) + f" at {audio.samplerate} Hz",
    )


def _list_devices(backend: str) -> Callable[[], list[DeviceInfo]]:
    def produce() -> list[DeviceInfo]:
        from .audio_io import get_backend

        return get_backend(backend).devices()

    return produce


def rate_check(ctx: DoctorContext, device: Any, kind: str, samplerate: int) -> str:
    """Does the backend open this device at the configured rate? ``""`` when it does.

    A card's *default* rate is not a constraint (ALSA takes the rate from the stream), so
    the only question worth asking is whether it opens - which is what
    :meth:`minirew.audio_io.SoundDeviceBackend.rate_support` asks, including the case where
    the refusal is really someone else owning the PCM.
    """
    from .audio_io import get_backend

    real = get_backend(ctx.backend)
    support = getattr(real, "rate_support", None)
    if support is None:
        return ""
    check_result = support(samplerate, kind=kind, device=device, channels=1)
    answer = getattr(check_result, "ok", None)
    reason = str(getattr(check_result, "reason", "") or "")
    if answer:
        return ""
    if answer is None:
        return reason or f"{device.name} could not be tested at {samplerate} Hz"
    return f"{device.name} will not open at {samplerate} Hz" + (f" ({reason})" if reason else "")


def check_calibration(ctx: DoctorContext) -> Check:
    """Does the configured calibration file exist, and does it parse?"""
    if ctx.config_failed:
        return check("calibration", SKIP, "the config did not validate (see the config check)")
    mic = ctx.settings.mic
    configured: dict[str, str] = {}
    if mic.calibration_path:
        configured[mic.calibration_path] = "[mic] calibration_path"
    try:
        rig = ctx.rig()
    except Exception:  # noqa: BLE001 - the rig check reports this
        rig = None
    if rig is not None and rig.calibration_file:
        configured.setdefault(rig.calibration_file, "the rig's calibration_file")
    if not configured:
        return check(
            "calibration",
            SKIP,
            "no calibration file configured ([mic] calibration_path is unset),"
            " so levels are dBFS, not dB SPL",
            FIX_CALIBRATION,
        )
    from .calibration import load_calibration

    details: list[str] = []
    problems: list[str] = []
    for path, where in configured.items():
        candidate = Path(os.path.expandvars(os.path.expanduser(path)))
        if not candidate.is_file():
            problems.append(f"{where} points at {candidate}, which does not exist")
            continue
        try:
            cal = load_calibration(candidate)
        except MinirewError as exc:
            problems.append(f"{candidate}: {exc}")
            continue
        low, high = cal.band_hz
        details.append(f"{candidate} ({where}): {len(cal)} rows, {low:g} Hz - {high / 1000:g} kHz")
    if problems:
        return check("calibration", FAIL, "; ".join(problems), FIX_CALIBRATION)
    return check("calibration", OK, "; ".join(details))


def check_minidsp(ctx: DoctorContext) -> Check:
    """The minidsp-rs daemon: is it there, and does it see the Flex HT?"""
    from .device import ENV_DAEMON_URL, DaemonClient, resolve_daemon_url

    try:
        url = resolve_daemon_url(None)
    except MinirewError as exc:
        return check(
            "minidsp",
            FAIL,
            str(exc),
            f"set ${ENV_DAEMON_URL} to the socket or URL the daemon listens on",
        )
    try:
        devices = ctx.fact(
            "minidsp_devices",
            lambda: DaemonClient(url, timeout_s=ctx.timeout_s).list_devices(),
        )
        error = ""
    except Exception as exc:  # noqa: BLE001 - DeviceTransportError and friends
        devices, error = (), f"{type(exc).__name__}: {exc}"
    visible = ctx.usb_minidsp
    if devices:
        named = ", ".join(
            f"[{device.index}] {device.product_name or 'unnamed'} ({device.verdict})"
            for device in devices
        )
        flex = [d for d in devices if d.is_flex_family]
        if not flex:
            return check(
                "minidsp",
                WARN,
                f"daemon at {url} sees {named}, none of them Flex-HT family",
                "`minirew device probe` prints each one's verdict and its --force-kind remedy",
            )
        return check("minidsp", OK, f"daemon at {url} lists {named}")
    if error and visible:
        return check(
            "minidsp",
            FAIL,
            f"a miniDSP is on the USB tree ({', '.join(visible)}) but the daemon at {url} says"
            f" {error}",
            f"is minidspd running? (deploy/systemd/minidspd.service). If it is and still cannot"
            f" open the node, that is the udev rule's business: {FIX_UDEV_HEADER}"
            f" {install_command([ctx.udev_source / MINIDSP_RULE], ctx)}; the socket it listens on"
            f" is ${ENV_DAEMON_URL} or --url.",
        )
    if error:
        return check(
            "minidsp",
            SKIP,
            f"no miniDSP on the USB tree and nothing answering at {url}",
            "plug in the Flex HT and start the daemon (`minidsp daemon`,"
            " deploy/systemd/minidspd.service); `minirew device probe` then says what it is",
        )
    if visible:
        return check(
            "minidsp",
            FAIL,
            f"the daemon at {url} is up but reports no devices, though {', '.join(visible)}"
            " is on the USB tree",
            f"permissions, most likely: {FIX_UDEV_HEADER}"
            f" {install_command([ctx.udev_source / MINIDSP_RULE], ctx)}; writable nodes here:"
            f" {_list_names(openable_hidraw(ctx.dev_path))}",
        )
    return check(
        "minidsp",
        SKIP,
        f"the daemon at {url} is up and reports no devices, and none are on the USB tree",
    )


def check_udev(ctx: DoctorContext) -> Check:
    """Are ``deploy/udev/*.rules`` in ``/etc/udev/rules.d``, and are they current?

    The rules are what make ``plughw:umik,0`` and a ``minidsp``-owned ``/dev/hidraw`` true on
    every boot, and they are silent when missing: audio still works (the ``audio`` group is
    enough), and the DSP control path fails later with a permissions error nobody expects.
    So it is checked, and missing rules are a warning with the install command - or a skip
    when there is nothing of ours attached for them to apply to.
    """
    source = ctx.udev_source
    if not source.is_dir():
        return check(
            "udev",
            SKIP,
            f"no {UDEV_SOURCE_DIR} to compare against (running from an installed package?)",
            "run doctor from the checkout, or copy the rules from the release tarball",
        )
    sources = sorted(source.glob("*.rules"))
    installed: list[str] = []
    missing: list[Path] = []
    stale: list[Path] = []
    for rules in sources:
        target = ctx.udev_target / rules.name
        if not target.is_file():
            missing.append(rules)
        elif _rule_body(target) != _rule_body(rules):
            stale.append(rules)
        else:
            installed.append(rules.name)
    if stale:
        return check(
            "udev",
            WARN,
            f"{_list_names(p.name for p in stale)} in {ctx.udev_target} differ from {source} -"
            " this box is running an older copy of the rule",
            f"{FIX_UDEV_HEADER} {install_command(stale, ctx)}",
        )
    if missing:
        if not ctx.hardware_present:
            return check(
                "udev",
                SKIP,
                f"{_list_names(p.name for p in missing)} not in {ctx.udev_target}, and none of"
                " this repo's devices are attached for them to apply to",
                f"install them before you plug one in: {install_command(missing, ctx)}",
            )
        return check(
            "udev",
            WARN,
            f"{_list_names(p.name for p in missing)} not in {ctx.udev_target}, though the hardware"
            " is attached",
            f"{FIX_UDEV_HEADER} {install_command(missing, ctx)}",
        )
    return check(
        "udev",
        OK,
        f"{_list_names(installed)} in {ctx.udev_target}, matching {source}",
    )


def install_command(rules: Sequence[Path], ctx: DoctorContext) -> str:
    """The copy-paste fix for missing or stale rules, in the order the rule header gives.

    ``groupadd`` comes first when the minidsp rule is one of them: udev logs a warning and
    leaves the node root-only when the group the rule names does not exist yet, which
    otherwise reads as "the rule did nothing" (the note at the top of the rule file).
    """
    parts: list[str] = []
    if any(rule.name == MINIDSP_RULE for rule in rules) and not group_exists("minidsp"):
        parts.append("sudo groupadd --system minidsp")
    parts.extend(f"sudo install -m 0644 {show(rule, ctx.cwd)} {ctx.udev_target}/" for rule in rules)
    parts += ["sudo udevadm control --reload-rules", "sudo udevadm trigger --action=add"]
    return " && ".join(parts)


def show(path: Path, cwd: Path | None = None) -> str:
    """A path an operator can paste from where they are (``deploy/udev/x.rules``, not /home/...)."""
    try:
        relative = os.path.relpath(path, cwd or Path.cwd())
    except ValueError:  # pragma: no cover - different drives, Windows only
        return str(path)
    return relative if not relative.startswith("..") else str(path)


def group_exists(name: str) -> bool:
    """Does this system have the group? (its absence is the rule file's own warning)."""
    try:
        import grp

        return bool(grp.getgrnam(name))
    except Exception:  # noqa: BLE001 - no grp off POSIX, no such group here
        return False


def _rule_body(path: Path) -> str:
    """A rule file without comments or blank lines - what actually gets loaded."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(
        line.strip() for line in lines if line.strip() and not line.strip().startswith("#")
    )


def check_store(ctx: DoctorContext) -> Check:
    """The run store: does it exist, can this user write it, is there room in it?"""
    root = ctx.runs_directory
    if not root.is_dir():
        return check(
            "store",
            WARN,
            f"{root} does not exist yet (a run creates it)",
            f"mkdir -p {root} as the user that will run minirew, or point runs_root at another"
            " volume",
        )
    probe = f".doctor-{os.getpid()}.tmp"
    try:
        (root / probe).write_text("x", encoding="utf-8")
    except OSError as exc:
        return check("store", FAIL, f"{root} is not writable: {exc.strerror or exc}", FIX_STORE)
    finally:
        with contextlib.suppress(OSError):  # a read-only fs already failed above
            (root / probe).unlink()
    usage = shutil.disk_usage(root)
    free = human_bytes(usage.free)
    if usage.free < MIN_FREE_BYTES:
        return check(
            "store",
            FAIL,
            f"{root} is writable but has {free} free",
            "a session is tens of MB per position; free space or move runs_root"
            ' (config: runs_root = "...", or --root)',
        )
    status = WARN if usage.free < LOW_FREE_BYTES else OK
    detail = f"{root} exists and is writable, {free} free of {human_bytes(usage.total)}"
    hint = (
        ""
        if status == OK
        else "plan to clean up: `minirew history prune` applies the retention policy"
    )
    return check("store", status, detail, hint)


def check_remote(ctx: DoctorContext) -> Check:
    """If a control API is named, is it up and does the token work? (the ``ping`` question)."""
    from .remote import RemoteClient

    token_env = ctx.environ.get("MINIREW_API_TOKEN") or ctx.environ.get("MINIREW_SERVER_TOKEN")
    url = ctx.remote_url
    named = bool(url)
    origin = "--remote" if url else ""
    if not url and ctx.config is not None and ctx.config.api.token:
        # A config that carries an API token says "this box serves the API"; only probe the
        # configured address if something is actually listening, so a laptop with a
        # deployment file in it does not fail for want of a server it never meant to run.
        api = ctx.config.api
        candidate = f"http://{api.bind}:{api.port}"
        if not port_open(api.bind if api.bind != "0.0.0.0" else "127.0.0.1", api.port):
            return check(
                "remote",
                SKIP,
                f"{candidate} is configured ([api] in the config) but nothing is listening there",
                FIX_REMOTE,
            )
        url, origin = candidate, "[api] in the config"
    if not url:
        return check(
            "remote",
            SKIP,
            "no control API named (--remote unset, $MINIREW_REMOTE unset)",
            "this box can host one: `minirew serve` (docs/remote-control.md)",
        )
    client = RemoteClient(url, token=ctx.token or token_env, timeout=ctx.timeout_s)
    try:
        health = client.health()
    except Exception as exc:  # noqa: BLE001 - RemoteError, OSError, json all land here
        status = FAIL if named else WARN
        hint = FIX_REMOTE
        if "401" in str(exc) or "403" in str(exc):
            hint = (
                "the token is wrong or missing: export MINIREW_API_TOKEN (the server's own value);"
                " `minirew ping` needs no token and tells you whether auth is on at all"
            )
        return check(
            "remote",
            status,
            f"{origin} names {client.base}, which did not answer: {type(exc).__name__}: {exc}",
            hint,
        )
    status_name = str(health.get("status", "?"))
    auth = "token accepted" if client.token else "auth off"
    if health.get("auth") and not client.token:
        auth = (
            "auth is required and no token was given (`minirew ping` still works, measure will not)"
        )
        return check(
            "remote",
            WARN,
            f"{origin}: {status_name} minirew {health.get('version', '?')} at {client.base},"
            " auth required, no token",
            "export MINIREW_API_TOKEN (or pass --token) - docs/cli.md 'Pointing the CLI at a server'",
        )
    return check(
        "remote",
        OK,
        f"{origin}: {status_name} minirew {health.get('version', '?')} at {client.base}"
        f" (api {health.get('api', '?')}, backend {health.get('backend', '?')}, {auth})",
    )


def check_hook(ctx: DoctorContext) -> Check:
    """The after-commit act-mcp check: installed, and did it actually run for HEAD?

    Delegated whole to ``scripts/ci/hook_status.sh --json`` - that script already knows how
    to tell our hook from somebody else's, which runner ``run_all.sh`` resolves to, and
    whether ``.ci/last-run.json`` records this commit, and none of those questions are
    doctor's to re-answer with a second copy of the logic. A tree that predates the script
    falls back to ``install-hooks.sh --status``, so an old checkout still gets an honest
    answer instead of a crash; no script at all (an installed wheel, a tarball) is a skip.

    It is a warning, never a failure: a clone without the hook still measures perfectly - it
    just stops being checked after each commit, which is a thing to fix today rather than a
    reason a sweep would lie.
    """
    if ctx.repo_root is None:
        return check(
            "hook",
            SKIP,
            f"no {HOOK_STATUS_SCRIPT} to ask (running from an installed package?)",
            "run doctor from the checkout",
        )
    status_script = ctx.repo_root / HOOK_STATUS_SCRIPT
    if status_script.is_file():
        answer = _run_json_check(status_script, ctx, ("--json",))
        if answer is not None:
            detail, code = answer
            if code == 0:
                return check("hook", OK, detail or "hook installed, HEAD has a run recorded")
            return check("hook", WARN, detail or f"exit {code}", FIX_HOOKS)
        return check(
            "hook",
            WARN,
            f"{HOOK_STATUS_SCRIPT} --json did not answer",
            FIX_HOOKS,
        )
    script = ctx.repo_root / HOOKS_SCRIPT
    if not script.is_file():
        return check(
            "hook",
            SKIP,
            f"neither {HOOK_STATUS_SCRIPT} nor {HOOKS_SCRIPT} exists here",
            "see docs/ci.md on the hook",
        )
    try:
        result = subprocess.run(
            ["bash", str(script), "--status"],
            cwd=str(ctx.repo_root),
            capture_output=True,
            text=True,
            timeout=max(1.0, ctx.timeout_s * 2),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return check("hook", WARN, f"{script} --status would not run: {exc}", FIX_HOOKS)
    detail = _first([*result.stdout.splitlines(), *result.stderr.splitlines()], "no output")
    if result.returncode == 0:
        return check("hook", OK, detail or "installed and current")
    return check("hook", WARN, detail or f"exit {result.returncode}", FIX_HOOKS)


def _run_json_check(
    script: Path, ctx: DoctorContext, argv: tuple[str, ...]
) -> tuple[str, int] | None:
    """``(one-line detail, exit code)`` from a ``--json`` script, or ``None`` if it would not answer.

    The scripts under ``scripts/ci`` print ``problems`` - the sentences an operator acts on -
    so doctor prints those rather than re-phrasing them. ``None`` means "no answer" (missing
    interpreter, timeout, no JSON), which the caller turns into a warning about the script.
    """
    try:
        result = subprocess.run(
            ["bash", str(script), *argv],
            cwd=str(ctx.repo_root or ctx.cwd),
            capture_output=True,
            text=True,
            timeout=max(1.0, ctx.timeout_s * 4),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    problems = [str(p) for p in payload.get("problems", []) if str(p).strip()]
    if problems:
        return "; ".join(problems), int(payload.get("exit_code", result.returncode) or 1)
    lines = [
        str(v[1]) for v in payload.get("lines", {}).values() if isinstance(v, list) and len(v) > 1
    ]
    return "; ".join(lines) or "", int(payload.get("exit_code", result.returncode))


#: The registry, in the order they read best: what is installed, what it read, then the
#: three paths out to the hardware, then the store and the network, then the dev hook.
CHECKS: tuple[tuple[str, Callable[[DoctorContext], Check]], ...] = (
    ("package", check_package),
    ("interpreter", check_interpreter),
    ("config", check_config),
    ("rig", check_rig),
    ("audio", check_audio_stack),
    ("devices", check_devices),
    ("calibration", check_calibration),
    ("minidsp", check_minidsp),
    ("udev", check_udev),
    ("store", check_store),
    ("remote", check_remote),
    ("hook", check_hook),
)

CHECK_NAMES: tuple[str, ...] = tuple(name for name, _ in CHECKS)


def check_summaries() -> dict[str, str]:
    """``{name: what it asks}`` - each check's own first docstring line, for ``--list-checks``.

    Generated from the checks so the list cannot drift from what runs; a check that loses its
    docstring shows up with an empty description, which is a review hint rather than a crash.
    """
    summaries: dict[str, str] = {}
    for name, fn in CHECKS:
        doc = (fn.__doc__ or "").strip()
        # The docstrings are written for the API docs, where ``x`` is markup; here they are a
        # table cell, so the backticks come off and the sentence is what reads.
        summaries[name] = doc.splitlines()[0].replace("``", "").rstrip(".") + "." if doc else ""
    return summaries


def unknown_checks(wanted: Sequence[str]) -> list[str]:
    """Names the registry does not have, for a refusal that lists what it does."""
    return [name for name in wanted if name not in CHECK_NAMES]


def run_checks(ctx: DoctorContext, *, only: Sequence[str] = ()) -> DoctorReport:
    """Run every check (or the ``only`` subset) and turn the answers into a verdict.

    Nothing here may raise: a check that throws becomes a ``warn`` row naming the exception,
    because the point of the command is to answer even when it is the one that broke.
    """
    selected = [(name, fn) for name, fn in CHECKS if not only or name in set(only)]
    checks: list[Check] = []
    for name, fn in selected:
        try:
            result = fn(ctx)
        except Exception as exc:  # noqa: BLE001 - doctor answers, it does not traceback
            result = check(
                name,
                WARN,
                f"the check itself failed: {type(exc).__name__}: {exc}",
                "that is a bug in doctor, not in this box; `minirew --json doctor` carries it",
            )
        checks.append(result)
    return DoctorReport(checks=checks, backend=str(ctx.backend), strict=bool(ctx.strict))


def resolve_config(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[AppConfig | None, str | None]:
    """``(config, error)`` - ``load_config`` with the refusal turned into an answer."""
    try:
        return load_config(explicit, env=environ), None
    except MinirewError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - a config file can raise anything it likes
        return None, f"{type(exc).__name__}: {exc}"
