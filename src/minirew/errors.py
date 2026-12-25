"""Error types shared across minirew.

Every recoverable failure raised by the library derives from :class:`MinirewError`
so that the CLI (and the HTTP layer in the remote-control front end) can turn any
of them into a structured error response instead of a traceback.
"""

from __future__ import annotations

from collections.abc import Sequence


class MinirewError(Exception):
    """Base class for all expected minirew failures."""


class ConfigError(MinirewError):
    """A rig file, run directory or option set is invalid."""


class BackendError(MinirewError):
    """The audio backend refused a request (missing device, no PortAudio, ...)."""


class DeviceNotFoundError(BackendError):
    """A named capture/playback device could not be resolved."""


class CaptureError(MinirewError):
    """A capture was unusable (no sweep found, far too quiet, wrong length)."""


class ClippedCaptureError(CaptureError):
    """The capture clipped; the measurement must be repeated at a lower level."""

    def __init__(self, message: str, *, peak: float, clipped_samples: int) -> None:
        super().__init__(message)
        self.peak = peak
        self.clipped_samples = clipped_samples


class MeasurementFailed(MinirewError):
    """A measurement job failed after all retries."""


class SessionCancelled(MeasurementFailed):
    """A running measurement session was cancelled by an operator or the HTTP API.

    Raised between jobs (and inside an injected backend's ``play_capture``) by the
    session runner in :mod:`minirew.server`, because :class:`~minirew.session.MeasurementSession`
    is a synchronous loop and the only honest way to stop one is to refuse the next job.
    A cancelled job is put back to ``pending`` in the journal, so ``--resume`` re-measures
    exactly the jobs that never ran.
    """


class DelayExtractionError(MeasurementFailed):
    """A channel's impulse response cannot be timed (``mini-lu3.2``).

    Raised by :mod:`minirew.delay` for an IR that is empty or silent, for a level window
    that fell outside the samples, and for a ``reference``-mode channel that carries no
    timing-reference arrival.  A *policy* problem - an unknown mode, a reference channel
    that is not in the set, a plan that cannot fit the device - is
    :class:`PlanningError` instead, because the fix is in the options, not the measurement.
    """


class CalibrationError(MinirewError):
    """A calibration file could not be parsed or does not cover the band."""


class PlanningError(MinirewError):
    """A measurement/identification plan cannot be built (bad rig, ...)."""


class DeviceError(MinirewError):
    """Something on the live control path to the box went wrong (:mod:`minirew.device`)."""


class DeviceTransportError(DeviceError):
    """The minidsp-rs daemon could not be reached, or answered something unexpected.

    Always names the URL that was tried, because the three real causes are "not running", "a
    different socket than the one I asked for" and "bound where I may not reach it" - and the
    fourth, a ``tcp://`` address, is refused on purpose (ADR 0004 Decision 2 and Decision 5).
    """


class DeviceWriteGated(DeviceError):
    """A live write was asked for and refused: see ``WRITES_ENABLED`` in :mod:`minirew.device`.

    Not a transport failure. The gate is a decision - the checklist at the end of
    ``docs/adr/0004-minidsp-transport.md`` has not been run on a real Flex HT - and the message
    says what would lift it.
    """


class TargetCurveError(MinirewError):
    """A target curve could not be read, built, shaped or round-tripped.

    Raised by :mod:`minirew.target` (``mini-lu3.1``): a curve file whose columns are not
    the documented ``Freq(Hz) Magnitude(dB) [Phase(degrees)]``, a curve with duplicate or
    non-positive frequencies, a shaping parameter outside the range the shelf/bell
    formulas can evaluate, or stored curve JSON that does not describe a curve.
    """


class SettingsXmlError(MinirewError):
    """Base class for failures while reading or writing a Flex HT settings XML.

    Raised by :mod:`minirew.minidsp.config_io`; the three subclasses say *which* of the
    contract in ``docs/minidsp-xml.md`` the file breaks, which is what a CLI or an API
    needs in order to tell "your file is corrupt" from "that preset is for another box".
    """


class MalformedSettingsError(SettingsXmlError):
    """The XML is not well-formed, or is missing elements the format always carries."""


class HexWordError(SettingsXmlError):
    """A ``<hex>`` word is not 8 hex digits, or a value does not fit in one word."""


class AddressMapError(SettingsXmlError):
    """A name or an ``addr`` is outside the documented word map.

    Per ``docs/minidsp-xml.md`` §9.3 that is not a file to repair: it is a different
    device or a newer format, and guessing would write a preset the unit ignores.
    """


class UnknownFilterTypeError(SettingsXmlError):
    """A ``<filter><type>`` is outside the vocabulary the reference presets show."""

    def __init__(self, message: str, *, filter_type: str, slot: str) -> None:
        super().__init__(message)
        self.filter_type = filter_type
        self.slot = slot


class BiquadDesignError(SettingsXmlError):
    """A biquad cannot be designed, decoded or packed into a slot.

    Raised by :mod:`minirew.minidsp.biquads` for an out-of-range frequency or ``Q``, a
    filter ``type`` whose coefficients are not derivable from its metadata (``adv``,
    docs §6.3), a section that is not the shape the decoder expects, or a coefficient
    that is not finite.
    """


class SettingsPlanError(MinirewError):
    """A write plan must not be turned into a settings file.

    Raised by :mod:`minirew.minidsp.config_write` (``mini-yyl.4``) for a plan that is
    malformed, names an output the device does not have, or asks for a value outside the
    ranges the writer will write.  Every rejection lists *all* the problems it found and
    says what to change, because the point of refusing is a fixable message rather than a
    preset the desktop app loads and ignores.
    """

    def __init__(self, message: str, *, problems: Sequence[str] = ()) -> None:
        problems = tuple(problems)
        if problems:
            message = message + "\n  - " + "\n  - ".join(problems)
        super().__init__(message)
        self.problems = problems


class BassManagementError(MinirewError):
    """A bass-management plan cannot be derived.

    Raised by :mod:`minirew.bassmgmt` (``mini-lu3.4``) for a room description it cannot
    read (a channel with no output, a role outside the rig vocabulary), a policy that
    cannot describe a crossover (a corner above Nyquist, an order the device does not
    have), or a routing that points at an output the box does not have.  As with
    :class:`SettingsPlanError`, a refusal lists *every* problem it found in one message:
    the point is a fixable report, not a preset that loads and sounds wrong.
    """

    def __init__(self, message: str, *, problems: Sequence[str] = ()) -> None:
        problems = tuple(problems)
        if problems:
            message = message + "\n  - " + "\n  - ".join(problems)
        super().__init__(message)
        self.problems = problems


class PeqFitError(MinirewError):
    """A PEQ fit cannot be run, or what it emitted breaks a limit.

    Raised by :mod:`minirew.optimizer.peq` (``mini-lu3.3``) for input the fitter cannot
    use - an empty or unsorted frequency grid, a band that does not overlap the device's
    filter range, a target and a measurement of different lengths - and, as an invariant
    check, for a filter set that leaves the bounds it was fitted inside.  The second case
    is a bug rather than bad data: the fitter's contract is that *every* answer it returns
    is a legal one, so a refusal is reported as an empty filter list plus a note instead of
    raising here.
    """

    def __init__(self, message: str, *, problems: Sequence[str] = ()) -> None:
        problems = tuple(problems)
        if problems:
            message = message + "\n  - " + "\n  - ".join(problems)
        super().__init__(message)
        self.problems = problems


class HeadroomExceededError(SettingsPlanError):
    """The plan's summed PEQ boost is over the configured headroom budget.

    A filter set that adds +24 dB of boost on one output is not a room correction, it is
    a clipped signal path: the amplifier clips first and the PEQ's own response is
    destroyed by the limiter after it.  The budget is
    ``optimizer.max_total_gain_db`` in the config, and this error is what a writer raises
    instead of writing the plan quietly.
    """

    def __init__(
        self,
        message: str,
        *,
        summed_boost_db: float | None = None,
        budget_db: float | None = None,
        problems: Sequence[str] = (),
    ) -> None:
        super().__init__(message, problems=problems)
        self.summed_boost_db = summed_boost_db
        self.budget_db = budget_db


__all__ = [
    "AddressMapError",
    "BackendError",
    "BassManagementError",
    "BiquadDesignError",
    "CalibrationError",
    "CaptureError",
    "ClippedCaptureError",
    "ConfigError",
    "DeviceNotFoundError",
    "HeadroomExceededError",
    "HexWordError",
    "MalformedSettingsError",
    "MeasurementFailed",
    "MinirewError",
    "PeqFitError",
    "PlanningError",
    "SessionCancelled",
    "SettingsPlanError",
    "SettingsXmlError",
    "TargetCurveError",
    "UnknownFilterTypeError",
]
