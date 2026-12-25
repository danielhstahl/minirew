"""Bass management: the crossover plan the Flex HT has to implement (``mini-lu3.4``).

The PEQ fitter (``mini-lu3.3``) fixes what a channel sounds like *above* its crossover;
this module decides where that crossover is, what happens to the bass it removes, and how
the answer is spelled in a Flex HT preset.  It is a *planner*: it designs nothing that
:mod:`minirew.minidsp.biquads` cannot design, writes nothing that
:mod:`minirew.minidsp.config_write` cannot write, and refuses to promise anything the
format does not let it promise.

    from minirew import plan_bass_management

    plan = plan_bass_management(AppConfig())
    plan.summary()            # what a human reads
    plan.to_mapping()         # the plan `minirew xml write` reads
    plan.to_document()        # the same plan plus routing, LFE accounting and the checks

What it derives
---------------
* **an LR4 high-pass on every satellite** at the corner that channel was configured with -
  100 Hz for L/R/SL/SR and 80 Hz for the centre by default (the two corners the vendored
  presets actually carry: ``expected.json`` ``expected.crossover.satellites_hz`` = 100 and
  ``pre_mso_c_hz`` = 80), each channel overridable per name or per output;
* **the complementary low-pass** at the same corner, which is what feeds the sub bus -
  the pair lives in the ``BM_BPF_<out>_1``/``BM_BPF_<out>_5`` slots exactly as the
  reference presets hold them (``docs/minidsp-xml.md`` §2.2, §6.3);
* **the bass-management gain** (``BM_DGain_<out>``): -10 dB on every managed output,
  0 dB on the ones that are not - the split the three reference presets all show, with
  output 3 (unused) at 0 (doc §4.1);
* **the LFE accounting**: the LFE is mixed 10 dB low, so it is owed +10 dB; the -10 dB
  bass-management gain on the sub outputs is the stage that pays it, so the plan adds
  *nothing* to the sub trim for LFE (see :class:`LfePath` for the case where it does not
  cancel and the trim owes the full +10 dB - which is exactly MSO's rule in
  ``expected.json``: ``device_dgain = sub_trim + lfe_compensation_db``);
* **the routing matrix entries** for one input driving both sub outputs, and the
  **output mixer** cells that fan the bass bus out to them, spelled with the file's own
  cell names (``BM_Mixer_9_3``, ``Out_Mixer_2_6``, ``Out_Mixer_2_7``);
* **the sanity checks**: whether each LR4 pair sums flat (it does, to micro-dB), whether
  the plan's polarity is the flat one, where each designed corner actually landed,
  whether two entries double-drive one output, and whether the redirected bass has
  anywhere to go at all.

Two honest limits
-----------------
**Mixer cells are declared, not written.** Every ``BM_Mixer_*``/``Out_Mixer_*`` value word
is ``00000000`` in every reference preset and the writer copies those cells through
unchanged (doc §8, ADR 0002 decision 6), so this module reports the routing as *intent
plus the template's current flags*: which cells would have to change, and - when a template
is handed to :func:`plan_bass_management` - whether they already say what the plan needs.

**The sums are electrical.** A flat ``HP + LP`` is what the box can guarantee; what the
room hears depends on the sub and the satellite arriving in phase, which is the delay
step's job (``mini-lu3.2``).  Every :class:`PairSum` therefore carries the wavelength at
its own corner, because a path difference of half of it turns the flat sum back into a
null - that number is the tolerance the delay plan has to hit.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Final, Literal

import numpy as np
from scipy import signal
from scipy.optimize import brentq

from .errors import BassManagementError
from .minidsp import biquads as bq
from .minidsp.config_io import (
    CROSSOVER_SLOT_INDICES,
    DEFAULT_SAMPLE_RATE_HZ,
    DeviceConfig,
)
from .minidsp.config_write import CrossoverPlan, WritePlan
from .minidsp.config_write import write_plan as write_settings
from .util import SOUND_SPEED_M_S

__all__ = [
    "BASS_SOURCE",
    "BM_GAIN_DB",
    "CENTER_CHANNEL_NAMES",
    "CHECK_OCTAVES",
    "DEFAULT_BM_BUS_ROW",
    "DEFAULT_CENTER_CROSSOVER_HZ",
    "DEFAULT_LFE_OFFSET_DB",
    "DEFAULT_SATELLITE_CROSSOVER_HZ",
    "FAMILIES",
    "FLAT_SUM_TOLERANCE_DB",
    "HPF_SLOT",
    "LFE_BAND_HZ",
    "LFE_SOURCE",
    "LPF_SLOT",
    "PLAN_SCHEMA",
    "SUB_CLASS_DEFAULT_HZ",
    "BassManagementPlan",
    "CrossoverPolicy",
    "LfePath",
    "ManagedChannel",
    "MixerCell",
    "OutputCrossover",
    "PairSum",
    "PlanChecks",
    "Role",
    "RoutingEntry",
    "SubBus",
    "check_pair",
    "check_plan",
    "plan_bass_management",
    "plan_from_config",
    "plan_from_rig",
    "run_checks",
    "sum_of_pair",
]

#: Tag stored with every emitted document, so a run directory can say which revision of
#: this module wrote it (the ``minirew.target.v1`` convention).
PLAN_SCHEMA: Final = "minirew.bassmgmt.v1"

#: Default corner for a satellite.  100 Hz is what every satellite in the vendored
#: calibrated preset is crossed at (``expected.json`` ``expected.crossover.satellites_hz``)
#: and what ``docs/minidsp-xml.md`` §7 calls the documented value.
DEFAULT_SATELLITE_CROSSOVER_HZ: Final = 100.0
#: Default corner for the centre channel: 80 Hz, the corner ``channel_and_bm.xml`` still
#: carried on ``Sat C`` before the final preset moved it to 100 (``expected.crossover``
#: ``pre_mso_c_hz``).  A smaller centre is the usual reason it is called out separately.
DEFAULT_CENTER_CROSSOVER_HZ: Final = 80.0
#: A sub's low-pass follows the satellite corner unless configured (SUB_CLASS_DEFAULT_HZ
#: is the sentinel that says "follow").
SUB_CLASS_DEFAULT_HZ: Final = 0.0
#: The bass-management gain on a managed output (``BM_DGain_<n>``): -10 dB on every output
#: that takes bass management, 0 dB on one that does not (doc §4.1).
BM_GAIN_DB: Final = -10.0
#: What the LFE is owed: it is mixed 10 dB low (``expected.mso.lfe_compensation_db``).
DEFAULT_LFE_OFFSET_DB: Final = 10.0
#: The band Dolby defines the LFE channel to occupy (same constant as ``minirew.target``).
LFE_BAND_HZ: Final = (20.0, 120.0)
#: Channel names treated as the centre (the 80 Hz default).
CENTER_CHANNEL_NAMES: Final[frozenset[str]] = frozenset(
    {"c", "center", "centre", "cen", "mid", "centre 1", "center 1"}
)
#: A Flex HT has eight outputs, and no plan may invent a ninth.
FLEX_HT_OUTPUTS: Final = 8
#: The two crossover slots of one output (doc §2.2): ``_1`` is the low-pass, ``_5`` the
#: high-pass, and nothing else is allocated.
LPF_SLOT: Final = CROSSOVER_SLOT_INDICES[0]
HPF_SLOT: Final = CROSSOVER_SLOT_INDICES[1]
#: The ``BM_Mixer`` row the reference presets use to put the bass sum on the spare chain:
#: ``BM_Mixer_9_3`` is flagged in all three files, and 3 is the unused output whose chain
#: then fans out to the two subs.  The matrix's direction is still an open question
#: (doc §11), so this is a knob with a witnessed default, not a fact.
DEFAULT_BM_BUS_ROW: Final = 9
#: The crossover families the device can design: Linkwitz-Riley (the presets' own) and
#: Butterworth.  ``bq.FILTER_TYPES`` carries the full ``<type>`` spellings.
FAMILIES: Final[tuple[str, ...]] = ("LR", "BW")
#: How flat "flat" has to be for a pair to pass, in dB.  The ticket's acceptance number.
FLAT_SUM_TOLERANCE_DB: Final = 0.1
#: A sum further off than this is not a small ripple, it is a hole: refuse rather than
#: warn, because the room will hear it as a missing octave.
HOLE_DB: Final = 6.0
#: How far around the corner :func:`check_pair` evaluates the sum (in octaves each side).
CHECK_OCTAVES: Final = 2.0
#: Grid points per pair check (the corner is always inserted exactly).
CHECK_POINTS: Final = 401
#: A channel's measured band edge and its crossover may differ by this much (in octaves)
#: before the plan says something: the PEQ is fitted over the band edge (``config.py``),
#: so the two disagreeing by more than a third of an octave means one of them is stale.
BAND_EDGE_TOLERANCE_OCT: Final = 1 / 3.0
#: Names used for the two synthetic routing sources.
BASS_SOURCE: Final = "bass-bus"
LFE_SOURCE: Final = "LFE"
#: The dB of one duplicated drive: two copies of the same bus on one output.
DUPLICATE_DRIVE_DB: Final = 20.0 * math.log10(2.0)

Family = Literal["LR", "BW"]

#: Spellings of "yes" a plan file or a config may use for a boolean.
_TRUE_WORDS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


def _flag(value: Any, *, default: bool = True) -> bool:
    """A boolean spelled any of the four ways a config file spells one."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in _TRUE_WORDS


class Role(StrEnum):
    """What an output drives, in bass-management terms.

    The three words are ``minirew.rig``'s ``CHANNEL_KINDS``, so a rig file feeds this
    module directly; :meth:`parse` also accepts the synonyms the config
    (``satellite``/``sub``) and the target library (``subwoofer``, ``main``, ``full``)
    already use.
    """

    SATELLITE = "satellite"
    SUB = "sub"
    FULL = "full"

    @classmethod
    def parse(cls, value: object) -> Role:
        """The role a word means, refusing anything the rig vocabulary does not cover."""
        if isinstance(value, cls):
            return value
        text = str(value or "satellite").strip().lower().replace(" ", "").replace("-", "")
        if text in {"sub", "subwoofer", "subwoofer1", "woofer", "swoofers", "s", "lfe"}:
            return cls.SUB
        if text in {"satellite", "sat", "main", "mains", "monitor"}:
            return cls.SATELLITE
        if text in {
            "full",
            "fullrange",
            "fullrangeonly",
            "large",
            "unmanaged",
            "none",
            "off",
            "passthrough",
        }:
            return cls.FULL
        if text in {"center", "centre", "cen", "mid"}:
            return cls.SATELLITE
        raise BassManagementError(
            f"unknown channel role {value!r}: expected 'satellite', 'sub' or 'full'"
        )

    @property
    def managed_by_default(self) -> bool:
        """Whether this role takes bass management unless told otherwise.

        A full-range speaker is the case bass management must leave alone: high-passing a
        floorstander at 100 Hz to move its bass to a sub is a decision, not a default.
        """
        return self is not Role.FULL

    @property
    def is_sink(self) -> bool:
        """Whether this role receives redirected bass (it is a subwoofer)."""
        return self is Role.SUB


@dataclass(frozen=True, slots=True)
class ManagedChannel:
    """One output and everything this module needs to know about it.

    Built by :meth:`parse` from a rig channel, a ``config.Speaker``, a plan-file mapping
    or a bare name - the same duck-typing bridge ``minirew.target`` uses, because
    bass management is asked about the room from all three directions.
    """

    name: str
    #: Physical output number; ``0`` means "not given" and :func:`_channels_of` numbers
    #: bare names in order, which is what makes ``plan_bass_management(["L", "R", "C"])`` work.
    output: int = 0
    role: Role = Role.SATELLITE
    #: ``None`` = resolve from the policy (the 100/80 defaults and the per-channel knobs).
    cutoff_hz: float | None = None
    #: Per-channel family/order overrides; ``None`` = the policy's.
    family: str | None = None
    order: int | None = None
    #: ``None`` = whatever the role implies.
    managed: bool | None = None
    #: Does this output carry the LFE (a "Large" main does, a bass-managed one does not)?
    carries_lfe: bool = False
    #: The band this output is measured and equalised over, if known.
    band_hz: tuple[float, float] | None = None
    #: A disabled speaker is not part of the plan at all (``config.Speaker.enabled``).
    enabled: bool = True

    @classmethod
    def parse(cls, source: Any) -> ManagedChannel:
        """Coerce one channel description (rig/config/mapping/name) into this type."""
        if isinstance(source, cls):
            return source
        if isinstance(source, str):
            if not source.strip():
                raise BassManagementError("a channel given as a name cannot be blank")
            return cls(name=source.strip())
        data: Mapping[str, Any]
        if isinstance(source, Mapping):
            data = source
        else:
            data = {
                "name": getattr(source, "name", ""),
                "output": getattr(source, "output", None),
                "kind": getattr(source, "kind", None) or getattr(source, "role", None),
                "cutoff_hz": getattr(source, "cutoff_hz", None)
                or getattr(source, "crossover_hz", None),
                "carries_lfe": getattr(source, "carries_lfe", None),
                "band_hz": getattr(source, "band_hz", None),
                "enabled": getattr(source, "enabled", True),
            }
        name = str(data.get("name") or "").strip()
        if not name:
            raise BassManagementError(f"channel has no name: {source!r}")
        raw_output = data.get("output")
        role = Role.parse(data.get("kind") or data.get("role"))
        cutoff = data.get("cutoff_hz")
        band = data.get("band_hz")
        managed = data.get("managed")
        return cls(
            name=name,
            output=0 if raw_output is None else int(raw_output),
            role=role,
            cutoff_hz=None if cutoff is None else float(cutoff),
            family=None if data.get("family") is None else str(data["family"]).upper(),
            order=None if data.get("order") is None else int(data["order"]),
            managed=None if managed is None else bool(managed),
            carries_lfe=bool(data.get("carries_lfe") or False),
            enabled=_flag(data.get("enabled", True)),
            band_hz=None if band is None else (float(band[0]), float(band[1])),  # type: ignore[index]
        )

    @property
    def is_centre(self) -> bool:
        """Whether this is the channel the 80 Hz default is for."""
        return self.name.strip().lower() in CENTER_CHANNEL_NAMES

    @property
    def takes_bass_management(self) -> bool:
        """``managed`` if it was stated, otherwise whatever the role implies."""
        return self.role.managed_by_default if self.managed is None else self.managed

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "output": self.output,
            "role": self.role.value,
            "managed": self.takes_bass_management,
            "carries_lfe": self.carries_lfe,
        }
        if self.cutoff_hz is not None:
            out["cutoff_hz"] = self.cutoff_hz
        if self.family is not None:
            out["family"] = self.family
        if self.order is not None:
            out["order"] = self.order
        if self.band_hz is not None:
            out["band_hz"] = [self.band_hz[0], self.band_hz[1]]
        return out


@dataclass(frozen=True, slots=True)
class CrossoverPolicy:
    """Where each channel is crossed, before the room is looked at.

    Resolution order for one channel, first match wins: the per-output knob, the per-name
    knob, the channel's own ``cutoff_hz``, the centre default (80 Hz), then the class
    default (100 Hz for satellites; subs follow the satellite corner unless
    :attr:`sub_hz` says otherwise).  That last step is what makes "100 Hz on L/R/SL/SR,
    80 Hz on C, configurable per channel" the documented behaviour rather than a guess.
    """

    satellite_hz: float = DEFAULT_SATELLITE_CROSSOVER_HZ
    center_hz: float = DEFAULT_CENTER_CROSSOVER_HZ
    #: ``0.0`` means "the satellite corner", which is what the reference presets do.
    sub_hz: float = SUB_CLASS_DEFAULT_HZ
    family: Family = "LR"
    order: int = 4
    #: ``{"C": 80.0}`` - keyed by name, compared case-insensitively.
    by_channel: Mapping[str, float] = field(default_factory=dict)
    #: ``{4: 90.0}`` - keyed by physical output number, the knob that survives a rename.
    by_output: Mapping[int, float] = field(default_factory=dict)
    #: Nyquist, as far as this module cares: a corner above it cannot be designed.
    max_cutoff_hz: float = DEFAULT_SAMPLE_RATE_HZ / 2.0

    @classmethod
    def from_config(cls: type[CrossoverPolicy], config: Any) -> CrossoverPolicy:
        """The policy an :class:`~minirew.config.AppConfig` (or its ``[bass_management]``) sets.

        Duck-typed on purpose: ``config`` must not import this module, so the bridge comes
        from this side, the same way ``WriteLimits.from_config`` reaches for
        ``[optimizer]``.
        """
        section = getattr(config, "bass_management", config)
        fallback = cls()
        by_channel = {
            str(key).strip().lower(): float(value)
            for key, value in dict(getattr(section, "crossover_hz_by_channel", {}) or {}).items()
        }
        by_output = {
            int(key): float(value)
            for key, value in dict(getattr(section, "crossover_hz_by_output", {}) or {}).items()
        }
        return cls(
            satellite_hz=float(getattr(section, "crossover_hz", fallback.satellite_hz)),
            center_hz=float(getattr(section, "center_hz", fallback.center_hz)),
            sub_hz=float(getattr(section, "sub_hz", fallback.sub_hz) or 0.0),
            family=str(getattr(section, "family", fallback.family)).upper(),  # type: ignore[arg-type]
            order=int(getattr(section, "order", fallback.order)),
            by_channel=by_channel,
            by_output=by_output,
        )

    def problems(self) -> tuple[str, ...]:
        """Why this policy cannot describe a crossover at all."""
        problems: list[str] = []
        for label, value in (
            ("crossover_hz (satellites)", self.satellite_hz),
            ("center_hz (centre channel)", self.center_hz),
            ("sub_hz (subwoofers)", self.sub_hz),
        ):
            if value != SUB_CLASS_DEFAULT_HZ and not 0.0 < value < self.max_cutoff_hz:
                problems.append(
                    f"{label} is {value:g} Hz, which is outside 0..{self.max_cutoff_hz:g} Hz"
                )
        for key, value in {
            **{f"channel {k}": v for k, v in self.by_channel.items()},
            **{f"output {k}": v for k, v in self.by_output.items()},
        }.items():
            if not 0.0 < float(value) < self.max_cutoff_hz:
                problems.append(
                    f"cutoff for {key} is {float(value):g} Hz, outside 0..{self.max_cutoff_hz:g} Hz"
                )
        if self.family not in FAMILIES:
            problems.append(f"family {self.family!r} is not one of {', '.join(FAMILIES)}")
        if self.order not in bq.ORDERS:
            problems.append(f"order {self.order} is not one of {bq.ORDERS}")
        return tuple(problems)

    def cutoff_for(self, channel: ManagedChannel) -> float:
        """The corner one channel gets, resolving the documented precedence."""
        if channel.output in self.by_output:
            return float(self.by_output[channel.output])
        key = channel.name.strip().lower()
        if key in {str(k).strip().lower() for k in self.by_channel}:
            for name, value in self.by_channel.items():
                if str(name).strip().lower() == key:
                    return float(value)
        if channel.cutoff_hz is not None:
            return float(channel.cutoff_hz)
        if channel.role is Role.SUB:
            return float(self.sub_hz or self.satellite_hz)
        if channel.is_centre:
            return float(self.center_hz)
        return float(self.satellite_hz)

    def family_for(self, channel: ManagedChannel) -> str:
        return (channel.family or self.family).upper()

    def order_for(self, channel: ManagedChannel) -> int:
        return int(channel.order or self.order)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "crossover_hz": self.satellite_hz,
            "center_hz": self.center_hz,
            "sub_hz": self.sub_hz,
            "family": self.family,
            "order": self.order,
            "by_channel": {str(k): float(v) for k, v in self.by_channel.items()},
            "by_output": {int(k): float(v) for k, v in self.by_output.items()},
        }


# =====================================================================================
# the LFE
# =====================================================================================


@dataclass(frozen=True, slots=True)
class LfePath:
    """How the plan pays the LFE its +10 dB.

    The LFE arrives 10 dB below the level it is meant to play at (it is *mixed* 10 dB low:
    ``expected.json`` ``expected.mso.lfe_compensation_db``, and
    ``tests/fixtures/README.md``'s "``+10 dB`` undone on the LFE").  Somebody has to add
    those 10 dB back, and on a Flex HT there are two candidates:

    * **the bass-management gain**.  Every managed output - the subs included - carries
      ``BM_DGain = -10 dB`` (doc §4.1), and if the LFE reaches the sub bus through that
      stage then the two exactly cancel: the plan owes the sub trim *nothing* extra.  This
      is the user's note that the -10 dB bass-management gain offsets the LFE boost, and it
      is the default.
    * **the sub's own trim**.  If the LFE enters the sub output *without* passing that -10 dB
      stage, the trim has to carry the whole +10 dB - which is precisely MSO's rule in
      ``expected.json`` (``device_dgain_db = sub_trims_db + lfe_compensation_db``: -9.30 and
      -5.09 become 0.7 and 4.9).

    Either way the plan states the arithmetic instead of hiding it: :attr:`residual_db` is
    what the sub trim still owes, and :meth:`trim_for` applies it to a trim you already have.
    """

    #: What the LFE is owed, dB (positive means "add this much").
    offset_db: float = DEFAULT_LFE_OFFSET_DB
    #: Does the LFE pass through the managed outputs' ``BM_DGain`` stage on the way in?
    through_bm_gain: bool = True
    #: The gain of that stage, as the plan writes it.
    bm_gain_db: float = BM_GAIN_DB
    #: Do bass-managed "Large" mains carry the LFE as well as the sub bus?
    mains: bool = False

    @property
    def paid_by_bm_gain(self) -> bool:
        """Whether the bass-management gain is what pays the LFE (+10 dB against -10 dB)."""
        return bool(
            self.through_bm_gain and math.isclose(self.bm_gain_db, -self.offset_db, abs_tol=1e-9)
        )

    @property
    def net_bm_db(self) -> float:
        """What the LFE is left owing after the bass-management stage: the cancellation."""
        if self.paid_by_bm_gain:
            return 0.0
        return float(self.offset_db)

    @property
    def residual_db(self) -> float:
        """Alias of :attr:`net_bm_db`, spelled for whoever is setting the sub trim."""
        return self.net_bm_db

    @property
    def bm_shortfall_db(self) -> float:
        """dB by which the BM gain fails to offset the offset (0 in both clean cases)."""
        if self.through_bm_gain and not self.paid_by_bm_gain:
            return float(self.offset_db + self.bm_gain_db)
        return 0.0

    def trim_for(self, trim_db: float) -> float:
        """The device trim a sub output gets, given the trim you measured/optimised."""
        return float(trim_db) + self.residual_db

    def problems(self) -> tuple[str, ...]:
        if self.offset_db < 0.0:
            return ("the LFE offset has to be positive (the LFE is mixed low, not high)",)
        return ()

    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        shortfall = self.bm_shortfall_db
        if shortfall:
            warnings.append(
                f"the LFE enters the sub bus through the {self.bm_gain_db:+g} dB "
                f"bass-management gain, which does not cancel its {self.offset_db:+g} dB "
                f"offset: the sub trim still owes {self.residual_db:+g} dB"
            )
        if not self.through_bm_gain and self.bm_gain_db < 0.0:
            warnings.append(
                f"the LFE bypasses the {self.bm_gain_db:+g} dB bass-management gain, so the "
                f"sub output trim has to carry the whole {self.offset_db:+g} dB itself "
                "(MSO's rule: device trim = sub trim + 10 dB)"
            )
        return tuple(warnings)

    def summary_line(self) -> str:
        if self.paid_by_bm_gain:
            how = (
                f"paid by the {self.bm_gain_db:+g} dB bass-management gain (net "
                f"{self.residual_db:+g} dB on the sub trim)"
            )
        else:
            how = f"NOT paid by the {self.bm_gain_db:+g} dB BM gain: sub trim owes {self.residual_db:+g} dB"
        return f"lfe:      {self.offset_db:+g} dB owed, {how}"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "offset_db": self.offset_db,
            "through_bm_gain": self.through_bm_gain,
            "bm_gain_db": self.bm_gain_db,
            "paid_by_bm_gain": self.paid_by_bm_gain,
            "residual_db": self.residual_db,
            "mains": self.mains,
            "band_hz": [LFE_BAND_HZ[0], LFE_BAND_HZ[1]],
        }


# =====================================================================================
# one output's crossover pair
# =====================================================================================


def check_grid(
    cutoff_hz: float, *, octaves: float = CHECK_OCTAVES, points: int = CHECK_POINTS
) -> np.ndarray:
    """The frequency grid a pair is evaluated on: ``octaves`` either side of the corner.

    The corner itself is always a grid point exactly - the acceptance test is "the sum at
    the cutoff", and interpolating onto a log grid instead of measuring at the point is how
    a 0.02 dB error creeps into a 0.1 dB gate.
    """
    low = max(cutoff_hz / 2.0**octaves, 1.0)
    high = min(cutoff_hz * 2.0**octaves, DEFAULT_SAMPLE_RATE_HZ / 2.0)
    grid = np.geomspace(low, high, int(points))
    return np.unique(np.concatenate([grid, [float(cutoff_hz)]]))


def complex_response(design: bq.FilterDesign, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
    """Complex ``H(f)`` of a designed slot on ``freqs`` (its padding is in the cascade)."""
    _, h = signal.sosfreqz(
        bq.sos_of(design.sections), worN=np.asarray(freqs, dtype=float), fs=design.sample_rate_hz
    )
    return np.asarray(h, dtype=complex)


def corner_hz(design: bq.FilterDesign, target_db: float = -6.0206) -> float:
    """Where a leg actually crosses ``target_db``, by root-finding on the design.

    The Flex HT designs are pre-warped, so an LR4 leg crosses -6.02 dB on the corner the
    plan asked for and :func:`check_pair` reports a :class:`PairSum` error of ~0 Hz; a leg
    that lands elsewhere is a design the box will not reproduce, and that is worth naming.
    """
    sections = design.sections
    fs = design.sample_rate_hz
    centre = float(design.freq_hz) or 1.0
    low, high = max(centre / 2.0, 1.0), min(centre * 2.0, fs / 2.0 * 0.999)

    def off(freq: float) -> float:
        return bq.gain_db(sections, freq, sample_rate_hz=fs) - target_db

    try:
        return float(brentq(off, low, high, xtol=1e-7))
    except ValueError:
        grid = np.geomspace(low, high, 4001)
        gains = np.array([bq.gain_db(sections, f, sample_rate_hz=fs) for f in grid])
        return float(grid[int(np.argmin(np.abs(gains - target_db)))])


def sum_of_pair(
    highpass: bq.FilterDesign,
    lowpass: bq.FilterDesign,
    freqs: Sequence[float] | np.ndarray,
    *,
    polarity: int = 1,
) -> np.ndarray:
    """Complex sum of a pair's two legs, with ``polarity`` applied to the low-pass leg.

    ``polarity=-1`` is what "invert one leg" means electrically; :func:`check_pair` uses it
    to decide which polarity the plan has to ask for.
    """
    if polarity not in (-1, 1):
        raise BassManagementError(f"polarity must be +1 or -1, found {polarity!r}")
    grid = np.asarray(freqs, dtype=float)
    return complex_response(highpass, grid) + polarity * complex_response(lowpass, grid)


@dataclass(frozen=True, slots=True)
class PairSum:
    """What one output's crossover pair does when its two legs are summed.

    This is the electrical self-check of a crossover: an LR4 pair's legs leave the corner
    360 degrees apart, so they add **with the same polarity** and the sum is unity to
    micro-dB - which is why ``expected.json``'s rule is "every satellite low-pass and every
    sub high-pass is a 4th-order Linkwitz-Riley pair".  Invert one leg of an LR4 pair and
    that same flat sum becomes a -250 dB hole, which is the single most common crossover
    wiring mistake and exactly what :attr:`inverted_sum_db` measures.
    """

    name: str
    output: int
    cutoff_hz: float
    family: str
    order: int
    polarity: int
    #: Summed magnitude at the corner, dB re unity.
    at_cutoff_db: float
    #: Worst deviation from unity over the evaluated band, and where it happened.
    worst_error_db: float
    worst_error_hz: float
    #: Each leg's gain at the corner (-6.02 dB for LR4, -3.01 for a BW4/B2 pair).
    highpass_gain_db: float
    lowpass_gain_db: float
    #: Phase difference between the legs at the corner (0 degrees for LR4, 180 for LR2).
    phase_difference_deg: float
    #: What the sum at the corner would be if the low-pass leg were inverted instead.
    inverted_sum_db: float
    #: Whether the flatter sum needs the inverted polarity (true for LR2, false for LR4).
    needs_inversion: bool
    #: How far the designed legs' own -6 dB points sit from the requested corner.
    corner_error_hz: tuple[float, float] = (0.0, 0.0)
    #: Metres per wavelength at the corner: half of it is how much path mismatch the flat
    #: sum can survive before the room hears a hole (the delay step's tolerance).
    wavelength_m: float = 0.0

    @property
    def ok(self) -> bool:
        """Whether this pair is flat enough to ship (:data:`FLAT_SUM_TOLERANCE_DB`)."""
        return self.worst_error_db <= FLAT_SUM_TOLERANCE_DB

    @property
    def hole_db(self) -> float:
        """Worst dip in the sum, as a positive number of dB of missing level."""
        return self.worst_error_db

    @property
    def corner_error_hz_max(self) -> float:
        return max(abs(self.corner_error_hz[0]), abs(self.corner_error_hz[1]))

    def to_mapping(self) -> dict[str, Any]:
        return {
            "channel": self.name,
            "output": self.output,
            "cutoff_hz": self.cutoff_hz,
            "family": self.family,
            "order": self.order,
            "polarity": self.polarity,
            "sum_at_cutoff_db": self.at_cutoff_db,
            "worst_sum_error_db": self.worst_error_db,
            "worst_sum_error_hz": self.worst_error_hz,
            "highpass_gain_db": self.highpass_gain_db,
            "lowpass_gain_db": self.lowpass_gain_db,
            "phase_difference_deg": self.phase_difference_deg,
            "inverted_sum_db": self.inverted_sum_db,
            "needs_inversion": self.needs_inversion,
            "corner_error_hz": [self.corner_error_hz[0], self.corner_error_hz[1]],
            "wavelength_m": self.wavelength_m,
            "ok": self.ok,
        }


def check_pair(
    cutoff_hz: float,
    *,
    name: str = "",
    output: int = 0,
    family: str = "LR",
    order: int = 4,
    polarity: int = 1,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    freqs: Sequence[float] | np.ndarray | None = None,
) -> PairSum:
    """Evaluate one LR/BW high-pass + low-pass pair: sums, phases, corners and polarity."""
    hp_type = f"{family}HPF_{order}"
    lp_type = f"{family}LPF_{order}"
    highpass = bq.design(hp_type, float(cutoff_hz), sample_rate_hz=sample_rate_hz)
    lowpass = bq.design(lp_type, float(cutoff_hz), sample_rate_hz=sample_rate_hz)
    grid = check_grid(float(cutoff_hz)) if freqs is None else np.asarray(freqs, dtype=float)
    h_hp = complex_response(highpass, grid)
    h_lp = complex_response(lowpass, grid)
    corner = np.array([float(cutoff_hz)])
    hp_at = complex_response(highpass, corner)[0]
    lp_at = complex_response(lowpass, corner)[0]

    def magnitude_db(h: complex | np.ndarray) -> float:
        return float(20.0 * math.log10(max(abs(np.asarray(h).reshape(-1)[0]), 1e-300)))

    same = abs(h_hp + h_lp)
    inverted = abs(h_hp - h_lp)
    sums = {1: same, -1: inverted}
    chosen = int(polarity)
    # Which polarity is the flat one?  Decided on the same grid the plan is judged on.
    best = min(
        sums, key=lambda p: float(np.max(np.abs(20.0 * np.log10(np.maximum(sums[p], 1e-300)))))
    )

    def corner_error(design: bq.FilterDesign, gain_at_corner: float) -> float:
        """How far one leg's own -6.02 dB point sits from the corner it was asked for.

        Only meaningful for an LR4-shaped leg, whose corner *is* its -6.02 dB point: a
        2nd-order pair crosses -3.01 dB on its corner and a BW4 pair likewise, so measuring
        their -6 dB point would say "the corner is 30 Hz away" about a filter that is
        perfectly centred.  The sum check is what names those two.
        """
        if abs(gain_at_corner + 6.0206) > 0.5:
            return 0.0
        return corner_hz(design) - float(cutoff_hz)

    h_sum = sum_of_pair(highpass, lowpass, grid, polarity=chosen)
    deviation = 20.0 * np.log10(np.maximum(np.abs(h_sum), 1e-300))
    worst = int(np.argmax(np.abs(deviation)))
    return PairSum(
        name=name,
        output=output,
        cutoff_hz=float(cutoff_hz),
        family=family,
        order=int(order),
        polarity=chosen,
        at_cutoff_db=magnitude_db(hp_at + chosen * lp_at),
        worst_error_db=float(np.max(np.abs(deviation))),
        worst_error_hz=float(grid[worst]),
        highpass_gain_db=magnitude_db(hp_at),
        lowpass_gain_db=magnitude_db(lp_at),
        phase_difference_deg=float(math.degrees(np.angle(hp_at) - np.angle(lp_at)) % 360.0),
        inverted_sum_db=magnitude_db(hp_at - lp_at),
        needs_inversion=bool(best != 1),
        corner_error_hz=(
            corner_error(highpass, magnitude_db(hp_at)),
            corner_error(lowpass, magnitude_db(lp_at)),
        ),
        wavelength_m=float(SOUND_SPEED_M_S / float(cutoff_hz)),
    )


@dataclass(frozen=True, slots=True)
class OutputCrossover:
    """One output's LR4 pair as the preset will hold it, plus what it is there for.

    ``managed`` outputs get both slots written and applied - the ``_5`` high-pass that keeps
    the bass out of the satellite and the ``_1`` low-pass that is the redirected bass - which
    is the shape every reference preset holds on every bass-managed output
    (``docs/minidsp-xml.md`` §7: ``BM_BPF_1_1``/``BM_BPF_1_5``, both ``LRLPF_4``/``LRHPF_4``
    at 100 Hz, both ``bypass=0``).  An unmanaged (full-range) output gets no slots at all and
    a ``BM_DGain`` of 0 dB, which is doc §4.1's reading of the unused output.

    ``role`` says which leg is *for* something: on a satellite the low-pass leg is a hand-off
    to the sub bus, on a sub the low-pass leg is the bass it actually plays.
    """

    name: str
    output: int
    role: Role
    cutoff_hz: float
    family: str = "LR"
    order: int = 4
    managed: bool = True
    bm_gain_db: float | None = BM_GAIN_DB
    carries_lfe: bool = False
    band_hz: tuple[float, float] | None = None
    #: Polarity the plan needs on the low-pass leg for the pair to sum flat (-1 = invert).
    polarity: int = 1

    @classmethod
    def of(
        cls,
        channel: ManagedChannel,
        policy: CrossoverPolicy,
        *,
        bm_gain_db: float | None = BM_GAIN_DB,
    ) -> OutputCrossover:
        """One channel plus one policy = one output's plan."""
        managed = channel.takes_bass_management
        gain = 0.0 if not managed or bm_gain_db is None else float(bm_gain_db)
        return cls(
            name=channel.name,
            output=channel.output,
            role=channel.role,
            cutoff_hz=policy.cutoff_for(channel),
            family=policy.family_for(channel),
            order=policy.order_for(channel),
            managed=managed,
            bm_gain_db=gain,
            carries_lfe=channel.carries_lfe,
            band_hz=channel.band_hz,
        )

    @property
    def lowpass_type(self) -> str:
        return f"{self.family}LPF_{self.order}"

    @property
    def highpass_type(self) -> str:
        return f"{self.family}HPF_{self.order}"

    def designs(
        self, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    ) -> tuple[bq.FilterDesign, bq.FilterDesign]:
        """The ``(high-pass, low-pass)`` designs, exactly as ``biquads`` would write them."""
        if not self.managed:
            raise BassManagementError(
                f"{self.name}: output {self.output} is not bass-managed, so it has no crossover to design"
            )
        return (
            bq.design(self.highpass_type, self.cutoff_hz, sample_rate_hz=sample_rate_hz),
            bq.design(self.lowpass_type, self.cutoff_hz, sample_rate_hz=sample_rate_hz),
        )

    def sum_check(
        self, *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ, polarity: int | None = None
    ) -> PairSum:
        """This pair's :class:`PairSum` (sums, corner accuracy, recommended polarity)."""
        pol = self.polarity if polarity is None else polarity
        return check_pair(
            self.cutoff_hz,
            name=self.name,
            output=self.output,
            family=self.family,
            order=self.order,
            polarity=pol,
            sample_rate_hz=sample_rate_hz,
        )

    def crossover_plans(self, *, bypass: bool = False) -> tuple[CrossoverPlan, CrossoverPlan]:
        """The two ``config_write`` crossover plans: the low-pass in slot 1, the high-pass in 5.

        Slot/passband pairing is the reference presets' own (doc §2.2, §10); writing the
        high-pass into slot 1 would make :func:`~minirew.minidsp.config_write.apply_plan`
        warn about it, so the pairing is not left to the caller.
        """
        return (
            CrossoverPlan(
                slot=LPF_SLOT,
                filter_type=self.lowpass_type,
                freq_hz=self.cutoff_hz,
                bypass=bypass,
            ),
            CrossoverPlan(
                slot=HPF_SLOT,
                filter_type=self.highpass_type,
                freq_hz=self.cutoff_hz,
                bypass=bypass,
            ),
        )

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "channel": self.name,
            "output": self.output,
            "role": self.role.value,
            "managed": self.managed,
            "bm_gain_db": self.bm_gain_db,
            "carries_lfe": self.carries_lfe,
        }
        if self.managed:
            out.update(
                {
                    "cutoff_hz": self.cutoff_hz,
                    "family": self.family,
                    "order": self.order,
                    "lowpass": {"slot": LPF_SLOT, "type": self.lowpass_type},
                    "highpass": {"slot": HPF_SLOT, "type": self.highpass_type},
                    "polarity": self.polarity,
                }
            )
        if self.band_hz is not None:
            out["band_hz"] = [self.band_hz[0], self.band_hz[1]]
        return out


# =====================================================================================
# routing: the bass bus, the matrix cells and the output mixer
# =====================================================================================


@dataclass(frozen=True, slots=True)
class MixerCell:
    """One cell of one of the two matrices, named the way the file names it.

    The two matrices use different index conventions on purpose (``BM_Mixer`` is 1-based
    with nine rows, ``Out_Mixer`` is 0-based with eight; doc §2.1 says do not "fix" that),
    so a cell carries the matrix it belongs to and renders its own name.
    """

    matrix: Literal["BM_Mixer", "Out_Mixer"]
    row: int
    column: int
    active: bool = True

    @property
    def name(self) -> str:
        return f"{self.matrix}_{self.row}_{self.column}"

    @property
    def status_name(self) -> str:
        """The flag word that decides whether this cell is in the signal path (doc §8)."""
        return f"{self.name}_status"

    @property
    def polarity_name(self) -> str:
        return f"{self.name}_pol"

    def __str__(self) -> str:
        return self.name

    def to_mapping(self) -> dict[str, Any]:
        return {
            "matrix": self.matrix,
            "row": self.row,
            "column": self.column,
            "cell": self.name,
            "status": self.status_name,
            "polarity": self.polarity_name,
            "active": self.active,
        }


@dataclass(frozen=True, slots=True)
class RoutingEntry:
    """One declared route: what feeds what, at what gain and what polarity.

    Three kinds, and the difference is not cosmetic:

    * ``redirect`` - one managed output's low-pass leg handed to the bass bus;
    * ``lfe`` - the LFE channel's route to the sub bus (its gain is the :class:`LfePath`
      arithmetic, and it is 0.0 dB when the bass-management gain already paid the +10 dB);
    * ``bus`` - the bass bus itself, fanned out to the sub outputs by the output mixer.
      This is the "one input driving both sub outputs" entry, and :attr:`cells` is where
      the file would have to say so.
    """

    source: str
    kind: Literal["redirect", "lfe", "bus"]
    outputs: tuple[int, ...]
    gain_db: float = 0.0
    polarity: int = 1
    cutoff_hz: float | None = None
    cells: tuple[MixerCell, ...] = ()

    @property
    def drives_both_subs(self) -> bool:
        return self.kind == "bus" and len(self.outputs) > 1

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "kind": self.kind,
            "outputs": list(self.outputs),
            "gain_db": self.gain_db,
            "polarity": self.polarity,
        }
        if self.cutoff_hz is not None:
            out["cutoff_hz"] = self.cutoff_hz
        if self.cells:
            out["cells"] = [cell.to_mapping() for cell in self.cells]
        return out


@dataclass(frozen=True, slots=True)
class SubBus:
    """Where the redirected bass collects, and which outputs it is played back on.

    The Flex HT has no spare "sub out" pair it reserves for the purpose, so the reference
    rigs park the sum on a chain nothing else uses (output 3 in all three presets) and fan
    it out from there: ``BM_Mixer_9_3`` puts the bass sum on chain 3, and
    ``Out_Mixer_2_6`` + ``Out_Mixer_2_7`` - one row, two columns, the only row in either
    matrix with two flagged cells - send it to both sub outputs.  :func:`plan_bass_management`
    derives that shape from the template when it is given one, and from the layout's spare
    output when it is not.
    """

    output: int
    outputs: tuple[int, ...]
    bm_row: int = DEFAULT_BM_BUS_ROW
    #: Where the bus row came from, for the summary: explicit / template / spare output.
    source: str = "spare output"

    @property
    def row(self) -> int:
        """The ``Out_Mixer`` row of the bus chain (the matrix is 0-based, doc §2.1)."""
        return self.output - 1

    @property
    def source_cell(self) -> MixerCell:
        """The ``BM_Mixer`` cell that puts the bass sum on this chain."""
        return MixerCell("BM_Mixer", self.bm_row, self.output)

    @property
    def fanout(self) -> tuple[MixerCell, ...]:
        """The ``Out_Mixer`` cells that send the bus to each sub output."""
        return tuple(MixerCell("Out_Mixer", self.row, output - 1) for output in self.outputs)

    @property
    def cells(self) -> tuple[MixerCell, ...]:
        return (self.source_cell, *self.fanout)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "chain_output": self.output,
            "sub_outputs": list(self.outputs),
            "source": self.source,
            "source_cell": self.source_cell.to_mapping(),
            "fanout": [cell.to_mapping() for cell in self.fanout],
        }


def _flag_columns(matrix: Any, row_index: int) -> tuple[int, ...]:
    """Which columns of one matrix row are flagged as routed (the reference presets use 2).

    ``*_status`` words are 1 or 2 and doc §10 is explicit that no rule reproduces them; the
    one pattern all three presets agree on is *exactly one flagged cell per row*, with the
    bass-bus row being the sole exception - it flags two, and they are the two sub outputs.
    That is what this reads, and nothing more.
    """
    try:
        row = matrix.row(row_index)
    except Exception:  # pragma: no cover - a config that is missing the row entirely
        return ()
    return tuple(
        index + matrix.first_index for index, status in enumerate(row.statuses) if int(status) != 1
    )


def sub_bus_from_template(
    config: DeviceConfig | None, sub_outputs: Sequence[int], *, bm_row: int = DEFAULT_BM_BUS_ROW
) -> SubBus | None:
    """Read a template's own bass-bus shape out of its output mixer, if it has one.

    Returns the row that drives the sub outputs (more than one flag) or ``None`` when no
    row points at them - which is also the answer when there is no template at all.
    """
    if config is None or not sub_outputs:
        return None
    best: tuple[int, int] | None = None
    for row in config.output_mixer.rows:
        columns = _flag_columns(config.output_mixer, row.index)
        hits = [column for column in columns if column + 1 in set(sub_outputs)]
        if not hits:
            continue
        score = (len(hits), 1 if len(columns) > 1 else 0)
        if best is None or score > best:
            best = (row.index + 1, score[0])
    if best is None:
        return None
    return SubBus(output=best[0], outputs=tuple(sub_outputs), bm_row=bm_row, source="template")


def _cell_status(config: DeviceConfig | None, cell: MixerCell) -> int | None:
    """What a template flags one cell (``None`` when there is no template to ask)."""
    if config is None:
        return None
    matrix = config.output_mixer if cell.matrix == "Out_Mixer" else config.bass_management.mixer
    try:
        row = matrix.row(cell.row)
    except Exception:
        return None
    index = cell.column - matrix.first_index
    if not 0 <= index < len(row.statuses):
        return None
    return int(row.statuses[index])


# =====================================================================================
# the checks
# =====================================================================================


@dataclass(frozen=True, slots=True)
class PlanChecks:
    """Everything the plan proved about itself, and everything it is worried about.

    Three lists, because they mean three different things to whoever reads a report:

    * **problems** - the plan is not shippable (a sub that receives nothing, a crossover
      that leaves a hole, a chain that two sources both claim);
    * **warnings** - shippable, but the room will notice (a pair that is 2 dB from flat,
      corners that disagree, a routing the template does not implement);
    * **notes** - the arithmetic a reviewer keeps asking for (how the bus sums add up, what
      the LFE accounting did, which cells the template already had).
    """

    pairs: tuple[PairSum, ...] = ()
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    #: How many outputs hand their bass to the bus, and what that does to the level.
    bus_feeds: int = 0
    bus_coherent_db: float = 0.0
    bus_incoherent_db: float = 0.0
    #: Corners the plan actually used, and how far apart the bass from two of them arrives.
    cutoffs_hz: tuple[float, ...] = ()
    corner_spread_db: float = 0.0
    #: Template comparison: every routing cell consulted, and the ones that are not flagged.
    routing_seen: tuple[str, ...] = ()
    routing_missing: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """No problems (warnings are allowed)."""
        return not self.problems

    @property
    def worst_error_db(self) -> float:
        """Worst deviation from unity over all the pairs - the headline sum number."""
        return float(max((pair.worst_error_db for pair in self.pairs), default=0.0))

    @property
    def worst_pair(self) -> PairSum | None:
        if not self.pairs:
            return None
        return max(self.pairs, key=lambda pair: pair.worst_error_db)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "worst_sum_error_db": self.worst_error_db,
            "pairs": [pair.to_mapping() for pair in self.pairs],
            "bus": {
                "feeds": self.bus_feeds,
                "coherent_sum_db": self.bus_coherent_db,
                "incoherent_sum_db": self.bus_incoherent_db,
            },
            "cutoffs_hz": list(self.cutoffs_hz),
            "corner_spread_db": self.corner_spread_db,
            "routing": {"seen": list(self.routing_seen), "missing": list(self.routing_missing)},
            "problems": list(self.problems),
            "warnings": list(self.warnings),
            "notes": list(self.notes),
        }


def _bus_level(feeds: int, gain_db: float) -> tuple[float, float]:
    """Coherent and incoherent sum of ``feeds`` copies of the same band at ``gain_db``.

    Worst case five satellites' bass arriving in phase is +14 dB before the -10 dB
    bass-management gain, i.e. +4 dB relative to one full-range channel: that is the level
    the sub's trim and the compressor have to survive, and the reason the gain is not 0.
    """
    if feeds <= 0:
        return 0.0, 0.0
    coherent = 20.0 * math.log10(feeds) + gain_db
    incoherent = 10.0 * math.log10(feeds) + gain_db
    return float(coherent), float(incoherent)


def _corner_spread_db(cutoffs: Sequence[float], *, sample_rate_hz: int) -> float:
    """How much the bass from differently-crossed channels disagree, in dB.

    Redirected bass from a channel crossed at 80 Hz arrives lower at 90 Hz than bass from a
    channel crossed at 100 Hz, so a phantom source panned between them loses its bass
    somewhere in between.  There is no way to make two corners agree, so this is a number to
    know about rather than a bug to fix - and it is why the presets moved the centre to
    100 Hz in the end.
    """
    unique = sorted({round(float(f), 6) for f in cutoffs if 0.0 < float(f) < sample_rate_hz / 2.0})
    if len(unique) < 2:
        return 0.0
    grid = np.geomspace(20.0, unique[-1], 240)
    legs = [bq.design("LRLPF_4", float(f), sample_rate_hz=sample_rate_hz) for f in unique]
    gains = np.array(
        [20.0 * np.log10(np.maximum(np.abs(complex_response(leg, grid)), 1e-300)) for leg in legs]
    )
    return float(np.max(gains.max(axis=0) - gains.min(axis=0)))


def run_checks(
    plan: BassManagementPlan,
    *,
    template: DeviceConfig | None = None,
    sample_rate_hz: int | None = None,
) -> PlanChecks:
    """Run every sanity check over a plan and write the results back into it.

    Called by :func:`plan_bass_management`; exported because a caller that edited a plan by
    hand (a different corner, a different bus) should re-prove it before writing a preset.
    The pair polarity is resolved here: a pair that is not flat with the same polarity is
    re-checked inverted, and the plan keeps whichever polarity is the flat one.
    """
    fs = int(sample_rate_hz or plan.sample_rate_hz)
    problems: list[str] = []
    warnings: list[str] = []
    notes: list[str] = []
    pairs: list[PairSum] = []
    seen: list[str] = []
    missing: list[str] = []
    managed = tuple(c for c in plan.channels if c.managed)
    satellites = tuple(c for c in managed if c.role is not Role.SUB)
    subs = plan.sub_outputs

    # --- the pairs: sums, corners, polarity -------------------------------------
    resolved: list[OutputCrossover] = []
    for crossover in plan.channels:
        if not crossover.managed:
            resolved.append(crossover)
            continue
        if not 0.0 < crossover.cutoff_hz < fs / 2.0:
            problems.append(
                f"{crossover.name}: {crossover.cutoff_hz:g} Hz is not a corner this device can"
                f" design at {fs} Hz (it must sit between 0 and {fs / 2.0:g} Hz)"
            )
            resolved.append(crossover)
            continue
        try:
            pair = crossover.sum_check(sample_rate_hz=fs, polarity=1)
        except (bq.BiquadDesignError, BassManagementError) as exc:
            problems.append(f"{crossover.name}: {exc}")
            resolved.append(crossover)
            continue
        same_polarity = pair
        if not pair.ok and pair.needs_inversion:
            flipped = crossover.sum_check(sample_rate_hz=fs, polarity=-1)
            if flipped.worst_error_db < pair.worst_error_db:
                crossover = replace(crossover, polarity=-1)
                pair = flipped
        resolved.append(crossover)
        pairs.append(pair)
        if crossover.polarity == -1:
            notes.append(
                f"{crossover.name}: the {pair.family}{pair.order} pair only comes close to unity"
                f" with the low-pass leg inverted (the same-way sum is"
                f" {same_polarity.at_cutoff_db:+.3f} dB at {pair.cutoff_hz:g} Hz); set"
                f" Out_Mixer_{crossover.output - 1}_*_pol, which the writer preserves"
            )
        if not pair.ok:
            message = (
                f"{crossover.name}: the {pair.family}{pair.order} pair at {pair.cutoff_hz:g} Hz"
                f" is {pair.worst_error_db:.2f} dB off unity (worst at {pair.worst_error_hz:g} Hz)"
                f"; legs are {pair.highpass_gain_db:.2f}/{pair.lowpass_gain_db:.2f} dB at the"
                f" corner and {pair.phase_difference_deg:.0f} degrees apart"
            )
            (problems if pair.worst_error_db >= HOLE_DB else warnings).append(
                f"{message} - LR4 is the flat answer (docs/bass-management.md)"
                if pair.family == "LR"
                else f"{message} - a {pair.family} pair is not voltage-complementary; LR4 is"
            )
        if pair.corner_error_hz_max > 0.25:
            warnings.append(
                f"{crossover.name}: the designed legs cross -6.02 dB {pair.corner_error_hz[0]:+g}"
                f"/{pair.corner_error_hz[1]:+g} Hz away from {pair.cutoff_hz:g} Hz"
            )
        # --- the corner against the band this output is measured and EQ'd over --------
        band = crossover.band_hz
        if band is not None and crossover.role is not Role.SUB:
            low, high = float(band[0]), float(band[1])
            if crossover.cutoff_hz >= high:
                problems.append(
                    f"{crossover.name}: crossed at {crossover.cutoff_hz:g} Hz but measured over"
                    f" {low:g}-{high:g} Hz, so the high-pass removes part of the band the plan"
                    " was fitted against"
                )
            elif abs(math.log2(crossover.cutoff_hz / low)) > BAND_EDGE_TOLERANCE_OCT:
                warnings.append(
                    f"{crossover.name}: the corner is {crossover.cutoff_hz:g} Hz but the"
                    f" channel's own band starts at {low:g} Hz (config: layout.speakers[].band_hz"
                    " and the crossover are meant to be the same edge)"
                )

    # --- does the bass have somewhere to go? ------------------------------------
    if satellites and not subs:
        problems.append(
            f"{len(satellites)} outputs are high-passed"
            f" ({', '.join(c.name for c in satellites)}) but the plan has no subwoofer output to"
            " take the bass: nothing would play below the corner. Add a 'sub' channel or stop"
            " managing the satellites (role='full')."
        )
    if satellites and plan.bus is None:
        problems.append("the plan has subwoofers but no bass bus to collect the redirected bass")
    if plan.bus is not None:
        if not subs:
            problems.append("a bass bus needs at least one subwoofer output to drive")
        if plan.bus.output in subs:
            warnings.append(
                f"the bass bus sits on output {plan.bus.output}, which is itself a subwoofer"
                " output: that sub plays the sum instead of its own low-pass leg"
            )
        claimed = {c.output: c.name for c in plan.channels if c.role is not Role.SUB}
        if plan.bus.output in claimed:
            warnings.append(
                f"the bass bus sits on output {plan.bus.output}, which the layout uses for"
                f" {claimed[plan.bus.output]}; that speaker will not be heard"
            )
        for sub in subs:
            driven = [
                entry
                for entry in plan.routing
                if entry.kind in ("bus", "lfe") and sub in entry.outputs
            ]
            if not driven:
                problems.append(
                    f"subwoofer output {sub} is on no route: it receives neither the bass bus"
                    " nor the LFE and will play nothing"
                )
            # The LFE and the bass bus are two different signals and both belong on a sub;
            # what sums twice is the *same* signal arriving down two routes.
            for kind in ("bus", "lfe", "redirect"):
                same = [entry for entry in driven if entry.kind == kind]
                if len(same) > 1:
                    problems.append(
                        f"subwoofer output {sub} is driven by {len(same)} {kind} routes"
                        f" ({', '.join(e.source for e in same)}), which sums the same signal"
                        f" {len(same)} times:"
                        f" +{20.0 * math.log10(len(same)):.1f} dB over what one route gives"
                    )

    # --- the bus level -----------------------------------------------------------
    coherent, incoherent = _bus_level(len(satellites), plan.bm_gain_db)
    if satellites:
        notes.append(
            f"bus: {len(satellites)} redirected feeds at {plan.bm_gain_db:+g} dB sum to"
            f" {coherent:+.1f} dB worst case in phase, {incoherent:+.1f} dB if uncorrelated"
            f" (relative to one full-range channel)"
        )

    # --- the LFE ------------------------------------------------------------------
    warnings.extend(plan.lfe.warnings())
    problems.extend(plan.lfe.problems())
    notes.append(plan.lfe.summary_line())
    if plan.lfe.mains:
        large = [c.name for c in plan.channels if c.carries_lfe and c.role is not Role.SUB]
        if large:
            notes.append(
                f"lfe: also sent to the bass-managed mains ({', '.join(large)}); the crossover"
                " keeps the LFE's bass off those speakers unless they are run full-range"
            )
    orphan_lfe = [
        c.name for c in plan.channels if c.carries_lfe and c.managed and not plan.lfe.mains
    ]
    if orphan_lfe and satellites:
        notes.append(
            f"lfe: {', '.join(orphan_lfe)} carries LFE but is bass-managed, so the LFE comes out"
            " of the subwoofers, not those speakers"
        )

    # --- corners that disagree ------------------------------------------------------
    cutoffs = tuple(sorted({round(c.cutoff_hz, 6) for c in managed}))
    spread = _corner_spread_db([c.cutoff_hz for c in satellites], sample_rate_hz=fs)
    if spread > FLAT_SUM_TOLERANCE_DB:
        warnings.append(
            f"the plan crosses at {', '.join(f'{f:g} Hz' for f in cutoffs)}: redirected bass"
            f" from those channels arrives up to {spread:.1f} dB apart in the shared band"
        )
        notes.append(
            f"corners: {', '.join(f'{f:g} Hz' for f in cutoffs)}"
            f" (bass disagreement up to {spread:.1f} dB)"
        )

    # --- the routing, against whatever template we were given -----------------------
    if plan.bus is not None:
        for cell in plan.bus.cells:
            status = _cell_status(template, cell)
            seen.append(f"{cell.name}={'routed' if (status or 0) != 1 else 'not routed'}")
            if template is not None and (status or 0) == 1:
                missing.append(cell.status_name)
        if template is None:
            notes.append(
                f"routing: declared as {', '.join(c.name for c in plan.bus.cells)} - mixer"
                " cells are preserved, not synthesised (docs/minidsp-xml.md §8), so pass"
                " --template to check a preset actually routes them"
            )
        elif missing:
            warnings.append(
                f"{len(missing)} of {len(plan.bus.cells)} routing cells are not flagged in"
                f" the template ({', '.join(missing)}); the writer copies mixer cells through"
                " unchanged, so the preset will not fan the bass bus out that far until the"
                " template does it (doc §10 has the open question)"
            )
        else:
            notes.append(
                f"routing: the template already flags {', '.join(c.name for c in plan.bus.cells)}"
            )

    checks = PlanChecks(
        pairs=tuple(pairs),
        problems=tuple(problems),
        warnings=tuple(warnings),
        notes=tuple(notes),
        bus_feeds=len(satellites),
        bus_coherent_db=coherent,
        bus_incoherent_db=incoherent,
        cutoffs_hz=cutoffs,
        corner_spread_db=spread,
        routing_seen=tuple(seen),
        routing_missing=tuple(missing) if plan.bus is not None else (),
    )
    if resolved:
        plan.channels = tuple(resolved)
    plan.checks = checks
    return checks


# =====================================================================================
# the plan
# =====================================================================================


def _assign_outputs(channels: Sequence[ManagedChannel]) -> tuple[ManagedChannel, ...]:
    """Give the outputs the plan did not name, in order: 1, 2, 3 over the free numbers.

    A plan file that says ``[{"name": "L"}, {"name": "R"}]`` is describing a two-output box,
    and making the caller write numbers they cannot get wrong is ceremony; a plan that names
    its outputs is never renumbered.
    """
    used = {channel.output for channel in channels if channel.output}
    free = 1
    out: list[ManagedChannel] = []
    for channel in channels:
        if not channel.output:
            while free in used:
                free += 1
            channel = replace(channel, output=free)
            used.add(free)
            free += 1
        out.append(channel)
    return tuple(out)


def _channels_of(source: Any) -> tuple[ManagedChannel, ...]:
    """Coerce a layout, a rig, a config or a plain iterable into managed channels.

    Accepting the four shapes the rest of minirew carries a room in is what lets
    ``plan_bass_management(AppConfig())`` work in one call while a plan file can still say
    ``[{"name": "L", "output": 1}, ...]``.
    """
    if isinstance(source, ManagedChannel):
        return _assign_outputs((source,))
    if isinstance(source, (str, Mapping)):
        return _assign_outputs((ManagedChannel.parse(source),))
    # An AppConfig carries its layout, a Layout carries its speakers, a Rig its channels;
    # checking in that order means one call handles all three.
    layout = getattr(source, "layout", None)
    speakers = getattr(layout, "speakers", None) if layout is not None else None
    candidates: Sequence[Any] | None = speakers
    if candidates is None:
        for attribute in ("enabled_channels", "channels", "speakers"):
            items = getattr(source, attribute, None)
            if items and not isinstance(items, (str, Mapping)) and isinstance(items, Iterable):
                candidates = list(items)
                break
    if candidates is None and isinstance(source, Iterable):
        candidates = list(source)
    if candidates is None:
        raise BassManagementError(
            f"cannot read a channel list out of {type(source).__name__}:"
            " pass channels, a Layout, a Rig or an AppConfig"
        )
    parsed = tuple(ManagedChannel.parse(entry) for entry in candidates)
    return _assign_outputs(tuple(channel for channel in parsed if channel.enabled))


@dataclass(slots=True)
class BassManagementPlan:
    """The crossover plan: what to write on every output, and what it was checked against.

    :meth:`to_mapping` is the machine-readable half the XML writer consumes - a
    ``config_write`` plan and nothing else, so it round-trips through
    :class:`~minirew.minidsp.config_write.WritePlan` unchanged - and :meth:`to_document` is
    the same plan plus the parts the writer has no field for (the routing, the LFE
    accounting, the checks).  :meth:`summary` is the human half.
    """

    channels: tuple[OutputCrossover, ...] = ()
    sub_outputs: tuple[int, ...] = ()
    bus: SubBus | None = None
    lfe: LfePath = field(default_factory=LfePath)
    policy: CrossoverPolicy = field(default_factory=CrossoverPolicy)
    bm_gain_db: float = BM_GAIN_DB
    routing: tuple[RoutingEntry, ...] = ()
    checks: PlanChecks | None = None
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    template: str = ""
    #: ``{output: name}`` for the outputs the layout does not use at all.
    spare_outputs: tuple[int, ...] = ()

    # ---------------------------------------------------------------- inspection
    @property
    def managed(self) -> tuple[OutputCrossover, ...]:
        """The outputs that take bass management."""
        return tuple(crossover for crossover in self.channels if crossover.managed)

    @property
    def satellites(self) -> tuple[OutputCrossover, ...]:
        """Managed outputs that hand bass away (everything but the subs)."""
        return tuple(c for c in self.managed if c.role is not Role.SUB)

    @property
    def subs(self) -> tuple[OutputCrossover, ...]:
        """Managed outputs that receive bass."""
        return tuple(c for c in self.channels if c.role is Role.SUB)

    @property
    def outputs(self) -> tuple[int, ...]:
        return tuple(crossover.output for crossover in self.channels)

    @property
    def cutoffs_hz(self) -> dict[str, float]:
        """``channel -> corner`` for every managed output, in the plan's own order."""
        return {c.name: c.cutoff_hz for c in self.managed}

    @property
    def ok(self) -> bool:
        """Whether the checks came back with no problems (they always run in the planner)."""
        return bool(self.checks is None or self.checks.ok)

    @property
    def problems(self) -> tuple[str, ...]:
        return () if self.checks is None else self.checks.problems

    @property
    def warnings(self) -> tuple[str, ...]:
        return () if self.checks is None else self.checks.warnings

    @property
    def notes(self) -> tuple[str, ...]:
        return () if self.checks is None else self.checks.notes

    def for_output(self, output: int) -> OutputCrossover:
        for crossover in self.channels:
            if crossover.output == output:
                return crossover
        raise BassManagementError(f"output {output} is not in this plan")

    # ---------------------------------------------------------------- machine-readable
    def to_mapping(self) -> dict[str, Any]:
        """The plan as ``minirew xml write`` reads it (schema + one table per output).

        Deliberately *only* what the writer accepts, so that
        ``WritePlan.from_mapping(plan.to_mapping())`` is a round trip rather than a
        translation: per-output ``bm_gain_db`` and the two crossover slots, nothing else.
        The routing, the LFE note and the checks live in :meth:`to_document`.
        """
        tables: list[dict[str, Any]] = []
        for crossover in self.channels:
            table: dict[str, Any] = {"output": crossover.output}
            if crossover.bm_gain_db is not None:
                table["bm_gain_db"] = crossover.bm_gain_db
            if crossover.managed:
                table["crossover"] = [entry.to_mapping() for entry in crossover.crossover_plans()]
            tables.append(table)
        return {"schema": 1, "channel": tables}

    def to_write_plan(self) -> WritePlan:
        """A :class:`~minirew.minidsp.config_write.WritePlan`, validated by the writer itself."""
        return WritePlan.from_mapping(self.to_mapping(), source="bass management plan")

    def apply_to(
        self,
        template: str | Any,
        out: str | None = None,
        *,
        limits: Any = None,
    ) -> Any:
        """Write a preset from this plan onto ``template`` (thin ``config_write.write_plan``).

        ``template`` is a path or a parsed :class:`~minirew.minidsp.config_io.DeviceConfig`;
        ``out=None`` is a dry run that still reads the rendered bytes back.
        """
        return write_settings(template, self.to_write_plan(), out, limits=limits)

    def to_document(self) -> dict[str, Any]:
        """Everything, in one JSON-safe mapping (the ``--json`` face of the plan)."""
        return {
            "schema": PLAN_SCHEMA,
            "sample_rate_hz": self.sample_rate_hz,
            "template": self.template,
            "policy": self.policy.to_mapping(),
            "bass_management_gain_db": self.bm_gain_db,
            "sub_outputs": list(self.sub_outputs),
            "sub_bus": None if self.bus is None else self.bus.to_mapping(),
            "lfe": self.lfe.to_mapping(),
            "crossovers": [crossover.to_mapping() for crossover in self.channels],
            "routing": [entry.to_mapping() for entry in self.routing],
            "spare_outputs": list(self.spare_outputs),
            "checks": None if self.checks is None else self.checks.to_mapping(),
            "plan": self.to_mapping(),
        }

    def to_json(self, *, indent: int = 2) -> str:
        """The document as text, on stdout or in a file (``sort_keys`` for a stable diff)."""
        return json.dumps(self.to_document(), indent=indent, sort_keys=True)

    # ---------------------------------------------------------------- human-readable
    def summary(self) -> str:
        """The table a human reads: corners, gains, bus, LFE, sums, verdict."""
        checks = self.checks
        lines: list[str] = []
        families = sorted({f"{c.family}{c.order}" for c in self.managed}) or ["none"]
        corners = sorted({c.cutoff_hz for c in self.managed})
        lines.append(
            f"bass management: {len(self.satellites)} managed + {len(self.subs)} subwoofer"
            f" output(s), {'/'.join(families)} at"
            f" {', '.join(f'{f:g} Hz' for f in corners)}, BM gain {self.bm_gain_db:+g} dB"
        )
        header = f"  {'out':<4} {'channel':<12} {'role':<10} {'high-pass':<14} {'low-pass':<14} {'BM dB':>6}"
        lines.append(header)
        for crossover in self.channels:
            if crossover.managed:
                lines.append(
                    f"  {crossover.output:<4} {crossover.name:<12} {crossover.role.value:<10}"
                    f" {crossover.highpass_type + ' ' + format(crossover.cutoff_hz, 'g'):<14}"
                    f" {crossover.lowpass_type + ' ' + format(crossover.cutoff_hz, 'g'):<14}"
                    f" {crossover.bm_gain_db:>6.1f}"
                    + ("  (inverted low-pass leg)" if crossover.polarity == -1 else "")
                    + ("  (LFE)" if crossover.carries_lfe else "")
                )
            else:
                lines.append(
                    f"  {crossover.output:<4} {crossover.name:<12} {crossover.role.value:<10}"
                    f" {'-':<14} {'-':<14} {crossover.bm_gain_db if crossover.bm_gain_db is not None else 0.0:>6.1f}"
                    "  (full range, not managed)"
                )
        if self.bus is not None:
            lines.append(
                f"  bass bus:   chain {self.bus.output} ({self.bus.source}) -> outputs"
                f" {', '.join(str(o) for o in self.bus.outputs)}  ["
                + ", ".join(cell.name for cell in self.bus.cells)
                + "]"
            )
        for entry in self.routing:
            if entry.kind == "redirect":
                lines.append(
                    f"  redirect:   {entry.source} -> bass bus at {entry.gain_db:+g} dB"
                    f" ({entry.cutoff_hz:g} Hz low-pass)"
                )
            elif entry.kind == "lfe":
                lines.append(
                    f"  {LFE_SOURCE.lower()}:       {entry.source} -> outputs"
                    f" {', '.join(str(o) for o in entry.outputs)} at {entry.gain_db:+g} dB"
                )
        lines.append(f"  {self.lfe.summary_line()}")
        if checks is not None:
            worst = checks.worst_pair
            if worst is not None:
                lines.append(
                    f"  sums:       {len(checks.pairs)} pair(s), worst |sum|-1 ="
                    f" {checks.worst_error_db:.3f} dB"
                    f" (worst at {worst.worst_error_hz:g} Hz; legs"
                    f" {worst.highpass_gain_db:.2f}/{worst.lowpass_gain_db:.2f} dB at the corner)"
                )
                lines.append(
                    f"              half a wavelength at {worst.cutoff_hz:g} Hz is"
                    f" {worst.wavelength_m / 2.0:.2f} m: the delays have to keep the sub and the"
                    " satellite inside that or the room hears a hole the preset cannot see"
                )
            for note in checks.notes:
                if note.startswith("lfe:"):
                    continue  # already printed above, once
                lines.append(f"  {note}")
            if checks.problems:
                lines.append(f"  PROBLEMS ({len(checks.problems)}):")
                lines.extend(f"    - {problem}" for problem in checks.problems)
            if checks.warnings:
                lines.append(f"  warnings ({len(checks.warnings)}):")
                lines.extend(f"    - {warning}" for warning in checks.warnings)
            lines.append(
                "  checks:     OK"
                if checks.ok
                else f"  checks:     {len(checks.problems)} problem(s)"
            )
        return "\n".join(lines)


def check_plan(
    plan: BassManagementPlan,
    *,
    template: DeviceConfig | None = None,
    sample_rate_hz: int | None = None,
) -> PlanChecks:
    """Re-run every check over ``plan`` (after editing a corner, a role or the bus)."""
    return run_checks(plan, template=template, sample_rate_hz=sample_rate_hz or plan.sample_rate_hz)


def plan_bass_management(
    source: Any,
    *,
    policy: CrossoverPolicy | None = None,
    bm_gain_db: float | None = None,
    lfe: LfePath | None = None,
    bus_output: int | None = None,
    bm_bus_row: int = DEFAULT_BM_BUS_ROW,
    sub_outputs: Sequence[int] | None = None,
    template: DeviceConfig | None = None,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> BassManagementPlan:
    """Derive the crossover plan for a room, and prove it before handing it over.

    ``source`` is an :class:`~minirew.config.AppConfig`, a :class:`~minirew.rig.Rig`, a
    :class:`~minirew.config.Layout`, or any iterable of channel descriptions.  The keyword
    arguments are the knobs the ticket names as configurable: the per-class and per-channel
    corners (in :class:`CrossoverPolicy`), the bass-management gain, the LFE path, which
    chain carries the bass bus and which outputs are the subwoofers.  Left unset, all three
    come from the source's own ``[bass_management]`` section when it has one, and from this
    module's documented defaults when it does not.

    Checks run by default and a problem does **not** raise: a plan with problems is a report,
    and refusing to produce one would hide the other 90% of what the plan got right.  Call
    ``if not plan.ok: raise ...`` (or read :attr:`BassManagementPlan.problems`) at the
    point where that is the right behaviour - the writer already refuses on its own account.
    """
    channels_in = _channels_of(source)
    section = getattr(source, "bass_management", None)
    resolved_policy = policy or (
        CrossoverPolicy.from_config(source) if section is not None else CrossoverPolicy()
    )
    resolved_gain = (
        float(bm_gain_db)
        if bm_gain_db is not None
        else float(getattr(section, "gain_db", BM_GAIN_DB))
    )
    resolved_lfe = lfe or LfePath(
        offset_db=float(getattr(section, "lfe_offset_db", DEFAULT_LFE_OFFSET_DB)),
        through_bm_gain=bool(getattr(section, "lfe_through_bm_gain", True)),
        bm_gain_db=resolved_gain,
    )
    bm_gain_db = resolved_gain
    problems = list(resolved_policy.problems())
    problems.extend(resolved_lfe.problems())
    if bm_gain_db > 0.0:
        problems.append(
            f"bass-management gain {bm_gain_db:+g} dB is a boost: the redirected bass is"
            " attenuated, never amplified (doc §4.1 has -10 dB / 0 dB)"
        )
    if bus_output is not None and not 1 <= int(bus_output) <= FLEX_HT_OUTPUTS:
        problems.append(f"the bass bus is on output {bus_output}, outside 1..{FLEX_HT_OUTPUTS}")
    if problems:
        raise BassManagementError("the bass-management plan cannot be built", problems=problems)

    used = {channel.output for channel in channels_in}
    if len(used) != len(channels_in):
        raise BassManagementError(
            "two channels claim the same output: "
            + ", ".join(str(channel.output) for channel in channels_in)
        )
    for channel in channels_in:
        if not 1 <= channel.output <= FLEX_HT_OUTPUTS:
            raise BassManagementError(
                f"{channel.name}: output {channel.output} is outside 1..{FLEX_HT_OUTPUTS},"
                " the outputs a Flex HT has"
            )

    crossovers = tuple(
        OutputCrossover.of(channel, resolved_policy, bm_gain_db=bm_gain_db)
        for channel in channels_in
    )
    subs = (
        tuple(int(o) for o in sub_outputs)
        if sub_outputs is not None
        else tuple(c.output for c in crossovers if c.role is Role.SUB)
    )
    bus: SubBus | None = None
    if subs:
        if bus_output is not None:
            bus = SubBus(
                output=int(bus_output),
                outputs=subs,
                bm_row=bm_bus_row,
                source="configured",
            )
        else:
            bus = sub_bus_from_template(template, subs, bm_row=bm_bus_row)
            if bus is None:
                spare = next((o for o in range(1, FLEX_HT_OUTPUTS + 1) if o not in used), subs[0])
                bus = SubBus(
                    output=spare,
                    outputs=subs,
                    bm_row=bm_bus_row,
                    source="first spare output" if spare not in used else "first sub output",
                )

    routing: list[RoutingEntry] = []
    if bus is not None:
        for crossover in crossovers:
            if crossover.managed and crossover.role is not Role.SUB:
                routing.append(
                    RoutingEntry(
                        source=crossover.name,
                        kind="redirect",
                        outputs=(bus.output,),
                        gain_db=bm_gain_db,
                        cutoff_hz=crossover.cutoff_hz,
                        cells=(bus.source_cell,),
                    )
                )
        routing.append(
            RoutingEntry(
                source=LFE_SOURCE,
                kind="lfe",
                outputs=subs,
                gain_db=0.0 if resolved_lfe.paid_by_bm_gain else resolved_lfe.residual_db,
            )
        )
        routing.append(
            RoutingEntry(
                source=BASS_SOURCE,
                kind="bus",
                outputs=bus.outputs,
                cells=bus.fanout,
            )
        )

    plan = BassManagementPlan(
        channels=crossovers,
        sub_outputs=subs,
        bus=bus,
        lfe=resolved_lfe,
        policy=resolved_policy,
        bm_gain_db=float(bm_gain_db),
        routing=tuple(routing),
        sample_rate_hz=int(sample_rate_hz),
        template="" if template is None else template.document.source,
        spare_outputs=tuple(o for o in range(1, FLEX_HT_OUTPUTS + 1) if o not in used),
    )
    run_checks(plan, template=template, sample_rate_hz=sample_rate_hz)
    return plan


def plan_from_config(
    config: Any,
    *,
    policy: CrossoverPolicy | None = None,
    template: DeviceConfig | None = None,
    **kwargs: Any,
) -> BassManagementPlan:
    """The plan for an :class:`~minirew.config.AppConfig` (its ``[bass_management]`` + layout)."""
    return plan_bass_management(
        config,
        policy=policy or CrossoverPolicy.from_config(config),
        template=template,
        **kwargs,
    )


def plan_from_rig(
    rig: Any,
    *,
    policy: CrossoverPolicy | None = None,
    template: DeviceConfig | None = None,
    **kwargs: Any,
) -> BassManagementPlan:
    """The plan for a :class:`~minirew.rig.Rig` (which carries ``kind``, not a cutoff)."""
    return plan_bass_management(
        rig, policy=policy or CrossoverPolicy(), template=template, **kwargs
    )
