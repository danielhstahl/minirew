"""minirew - Linux-native room measurement and correction for a UMIK-2 + miniDSP Flex HT.

This is the acquisition half of the tool (the REW side of the user's current
REW + MSO workflow): play a log sweep out of one Flex HT output, capture it with
the UMIK-2, deconvolve to an impulse response, smooth it into a transfer function
and report the SPL level - for every output and every microphone position, with
every step exercised in CI through :class:`~minirew.audio_io.FakeBackend`.

Module map (the Layout table in ``README.md``):

``minirew.signals``      sweep / tone / noise generation with level control
``minirew.audio_io``     ALSA (sounddevice) and fake audio backends
``minirew.calibration``  UMIK calibration files and SPL weightings
``minirew.impulse``      alignment, deconvolution, clipping checks
``minirew.delay``        IR arrival/delay extraction, device delay plan, IR levels
``minirew.transfer``     transfer functions, octave smoothing, export
``minirew.spl``          SPL metering and the gain-trim solver
``minirew.target``       target curves: Harman load, shaping, per-channel-class aims
``minirew.bassmgmt``     bass management: the LR4 crossover plan, sub routing and LFE accounting
``minirew.rig``          the rig model (outputs, speakers, mic positions)
``minirew.session``      the measurement session / run store / resume
``minirew.merge``        multi-position merging and averaging
``minirew.identify``     which output drives which speaker
``minirew.minidsp``      the Flex HT settings XML: read a preset into a DeviceConfig
``minirew.cli``          ``minirew measure`` and friends
"""

from __future__ import annotations

import importlib.metadata as metadata

from .audio_io import (
    Capture,
    DeviceInfo,
    FakeBackend,
    PathSpec,
    SimulatedRoom,
    SoundDeviceBackend,
    get_backend,
)
from .bassmgmt import (
    BassManagementPlan,
    CrossoverPolicy,
    LfePath,
    OutputCrossover,
    PairSum,
    PlanChecks,
    plan_bass_management,
    plan_from_config,
    plan_from_rig,
)
from .calibration import CalibrationFile, SPLCalibration, load_calibration, weighting_curve_db
from .delay import DelayPlan, MeasuredIR, SubMerge, extract_delays
from .errors import (
    BackendError,
    CaptureError,
    ClippedCaptureError,
    ConfigError,
    DelayExtractionError,
    DeviceNotFoundError,
    MeasurementFailed,
    MinirewError,
)
from .impulse import (
    ClippingReport,
    ImpulseOptions,
    ImpulseResponse,
    check_clipping,
    measure_impulse_response,
)
from .rig import ChannelSpec, MicPosition, Rig, reference_rig
from .session import MeasurementSession, MeasurementStore, RunReport
from .signals import SweepSpec, make_log_sweep, make_noise, make_sine
from .spl import SPLCalibration as SPLCalibrationAlias  # noqa: F401  (re-export convenience)
from .spl import SPLMeter, SPLReading, measure_spl, solve_gain_trims
from .transfer import TransferFunction, ir_to_transfer, read_response_txt, smooth_fractional_octave


def _resolve_version() -> str:
    """The installed version, read back from the package metadata.

    ``[project] version`` in ``pyproject.toml`` is the one place a version is written down
    (``mini-me4.6``): the build backend stamps it into the wheel metadata, and
    :func:`importlib.metadata.version` reads it back here.  So ``minirew.__version__``,
    ``minirew version``, the control API's ``/health`` and a plan's ``tool`` block all report
    the version that was actually installed rather than a second copy that can rot.  A source
    tree that was never installed has no metadata to read and reports ``0.0.0+unknown`` - an
    honest unknown beats a version that might be a lie.  ``scripts/ci/release_check.py``
    fails the build if a literal ``__version__ = "..."`` comes back.
    """
    try:
        return metadata.version("minirew")
    except metadata.PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _resolve_version()

__all__ = [
    "AppConfig",
    "AudioConfig",
    "BackendError",
    "BassManagementPlan",
    "CaptureError",
    "CalibrationFile",
    "Capture",
    "ChannelSpec",
    "ClippedCaptureError",
    "ClippingReport",
    "ConfigError",
    "CrossoverPolicy",
    "DeviceInfo",
    "DelayExtractionError",
    "DelayPlan",
    "DeviceNotFoundError",
    "FakeBackend",
    "ImpulseOptions",
    "ImpulseResponse",
    "Layout",
    "LfePath",
    "LoggingConfig",
    "MeasurementFailed",
    "MeasurementSession",
    "MeasurementStore",
    "MeasuredIR",
    "MicConfig",
    "MicPosition",
    "MinirewError",
    "OptimizerLimits",
    "OutputCrossover",
    "PairSum",
    "PathSpec",
    "PlanChecks",
    "Rig",
    "RunReport",
    "SPLCalibration",
    "SPLMeter",
    "SPLReading",
    "SimulatedRoom",
    "SoundDeviceBackend",
    "Speaker",
    "SubMerge",
    "SweepSpec",
    "TargetCurve",
    "TransferFunction",
    "__version__",
    "check_clipping",
    "extract_delays",
    "get_backend",
    "get_logger",
    "ir_to_transfer",
    "load_calibration",
    "load_config",
    "make_log_sweep",
    "make_noise",
    "make_sine",
    "measure_impulse_response",
    "measure_spl",
    "plan_bass_management",
    "plan_from_config",
    "plan_from_rig",
    "read_response_txt",
    "reference_rig",
    "setup_logging",
    "smooth_fractional_octave",
    "solve_gain_trims",
    "weighting_curve_db",
]
