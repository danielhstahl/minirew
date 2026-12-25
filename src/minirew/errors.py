"""Error types shared across minirew.

Every recoverable failure raised by the library derives from :class:`MinirewError`
so that the CLI (and the HTTP layer in the remote-control front end) can turn any
of them into a structured error response instead of a traceback.
"""

from __future__ import annotations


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


class CalibrationError(MinirewError):
    """A calibration file could not be parsed or does not cover the band."""


class PlanningError(MinirewError):
    """A measurement/identification plan cannot be built (bad rig, ...)."""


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


__all__ = [
    "AddressMapError",
    "BackendError",
    "BiquadDesignError",
    "CalibrationError",
    "CaptureError",
    "ClippedCaptureError",
    "ConfigError",
    "DeviceNotFoundError",
    "HexWordError",
    "MalformedSettingsError",
    "MeasurementFailed",
    "MinirewError",
    "PlanningError",
    "SettingsXmlError",
    "UnknownFilterTypeError",
]
