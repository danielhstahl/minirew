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


__all__ = [
    "BackendError",
    "CalibrationError",
    "CaptureError",
    "ClippedCaptureError",
    "ConfigError",
    "DeviceNotFoundError",
    "MeasurementFailed",
    "MinirewError",
    "PlanningError",
]
