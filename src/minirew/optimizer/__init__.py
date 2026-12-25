"""The optimiser side of minirew: what to tell the DSP to do about a measurement.

``minirew.optimizer.peq`` is the first piece (``mini-lu3.3``): the constrained PEQ fitter
that turns a smoothed measured curve plus a target into *up to N* peaking biquads per
output - frequency, Q and gain - inside the limits the device and the operator allow.
The objective, the limits and the algorithm are written up in ``docs/optimizer-peq.md``.

``minirew.optimizer.multisub`` is the step that has to happen *before* a sub's PEQ means
anything (``mini-lu3.5``): it solves a two-sub pair for relative gain and relative delay
so they behave as one virtual subwoofer, then fits the PEQ of that merged pair against
the sub target under the head-room rule.  Its objective, bounds and cost are written up in
``docs/optimizer-multisub.md``.

What deliberately lives elsewhere:

* the target the fit aims at - :mod:`minirew.target` (``mini-lu3.1``);
* the smoothing the fit is run on - :mod:`minirew.transfer` (``mini-7ys.5``);
* the trims and delays the EQ cannot provide - :mod:`minirew.spl` and :mod:`minirew.delay`;
* turning a filter list into a preset the Flex HT loads -
  :mod:`minirew.minidsp.config_write` (``mini-yyl.4``), which is also the last word on
  whether a plan fits the box.
"""

from __future__ import annotations

from ..errors import PeqFitError
from .multisub import (
    HeadroomRule,
    SearchCost,
    SearchOptions,
    SubArray,
    SubConsolidation,
    SubMeasurement,
    SubSetting,
    consolidate_subs,
    synthetic_sub_room,
)
from .peq import (
    ChannelInput,
    FitMetrics,
    FitOptions,
    NullPolicy,
    PeqFilter,
    PeqLimits,
    PeqPlan,
    PlanSet,
    eq_curve_db,
    fit_peq,
    fit_plan,
)

__all__ = [
    "ChannelInput",
    "HeadroomRule",
    "SearchCost",
    "SearchOptions",
    "SubArray",
    "SubConsolidation",
    "SubMeasurement",
    "SubSetting",
    "consolidate_subs",
    "synthetic_sub_room",
    "FitMetrics",
    "FitOptions",
    "NullPolicy",
    "PeqFilter",
    "PeqFitError",
    "PeqLimits",
    "PeqPlan",
    "PlanSet",
    "eq_curve_db",
    "fit_peq",
    "fit_plan",
]
