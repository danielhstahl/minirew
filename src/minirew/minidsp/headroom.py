"""The signal-path head-room budget of a Flex HT plan (``mini-lu3.10``).

The user's notes keep re-deriving the same arithmetic by hand: the satellites sit 10 dB
down because of bass management, the LFE is mixed 10 dB low, MSO's sub trims were -9.30 and
-5.09 *plus* the +10 dB the LFE is owed, PEQ cuts buy head-room while boosts spend it, and
the device's own output gain sits on top of all of it.  This module is that arithmetic,
written down once: given a plan - per-output trims, PEQ, crossover/bass-management gains and
the sub merges - it predicts the worst-case digital level reaching each output, the margin
left to 0 dBFS, and the specific adjustments that would buy the configured margin back.

    from minirew.minidsp.headroom import budget_from_write_plan

    report = budget_from_write_plan(plan)
    print(report.summary())
    report.worst.risk          # "ok" | "marginal" | "clipping"
    report.adjustments         # what to change, by device word

The model
---------
One output is a summing node with a gain ladder bolted to it.  Every signal that reaches the
output is a *feed* with a level at that node, the feeds are summed, and then the linear
stages after the node (the output trim ``DGain_<n>_0``) are added:

======================  ==============================================  ==================
feed                                    what sets its level           device word
======================  ==============================================  ==================
the channel's own leg   source level + bass-management gain + PEQ      ``BM_DGain_<n>``
one per redirected      the same, on each channel whose bass the       ``BM_BPF_<n>_1``
satellite leg           crossover hands to the bus
the LFE                 source level - the offset it is mixed low by,  the ``+10`` in
                        plus whatever correction the plan applies      ``BM_DGain`` or trim
======================  ==============================================  ==================

Two sums are reported, because which one is the useful number depends on what is playing:

* **in phase** - ``20·log10(Σ 10^(L/20))``: every feed at full level and correlated.  The
  bound.  It is what :func:`minirew.bassmgmt._bus_level` calls the coherent case
  (``docs/bass-management.md`` §6: five feeds at -10 dB sum to **+4.0 dB**).
* **uncorrelated** - ``10·log10(Σ 10^(L/10))``: the same feeds, uncorrelated, i.e. a real
  multichannel mix (-3.0 dB for those same five feeds).  This is the default headline, and
  the in-phase bound is always published next to it.

The source level is a knob, not an assumption baked in: :data:`REFERENCE_DBFS` (0 dBFS,
every channel flat out - the worst case the ticket asks for) and :data:`PROGRAM_DBFS`
(-20 dBFS, the digital-cinema reference level a seat is actually calibrated to).  Both
numbers are published per channel, because a plan that clips the first and clears the
second by 18 dB is a plan that works, and saying so is the difference between a budget and
an alarm.

The reference rig's arithmetic, end to end
------------------------------------------
``tests/fixtures/expected.json`` (the vendored ``danielhstahl/minidsp_configurations`` rig)
carries every input this model needs, so the worked example in
``docs/optimizer.md`` is checked by ``tests/test_minidsp_headroom.py``:

* five satellites bass-managed at ``BM_DGain = -10 dB``, no PEQ at all ("head-room beat
  accuracy here"), trims ``+0.4/+1.2/-2.2/-0.3/-0.6``: a full-scale satellite lands at
  ``-10 + 0 + 0.4 = -9.6 dBFS``, 9.6 dB of margin;
* MSO's sub trims ``-9.30`` and ``-5.09`` plus the ``+10`` dB the LFE is owed, rounded to
  the device's 0.1 dB step: ``0.7`` and ``4.9`` (``LfePath.trim_for`` in
  :mod:`minirew.bassmgmt` derives the same pair);
* MSO's PEQ on those two outputs is three sections per output, every one a cut of exactly
  6.0 dB: ``boost_db`` is ``0.0``, so the cascade spends no head-room at all - which is
  what "MSO floors the PEQ size to leave head-room for the subs" means in this model;
* each sub output then sums its own -10 dB leg, the five redirected satellite legs and the
  LFE, and adds its trim: ``+2.7 dBFS`` uncorrelated for the front sub, ``+6.9 dBFS`` for
  the rear one with its 4.9 dB trim, i.e. *clipping at full scale and 22 dB clear of it at
  reference level*.  That is the finding, not a bug in the rig: nothing in a real programme
  drives six bass feeds and the LFE from full scale at once, which is why the default mode
  is a warning and the fix, if an operator wants the margin anyway, is in
  :attr:`ChannelBudget.adjustments`.

Modes
-----
``off`` computes and publishes; ``warn`` (the default) turns a channel below
:attr:`HeadroomPolicy.margin_db` into a warning; ``refuse`` makes a channel below
:attr:`HeadroomPolicy.refuse_margin_db` a problem, which is what makes
:func:`minirew.minidsp.config_write.write_plan` raise
:class:`~minirew.errors.HeadroomExceededError` instead of writing the preset.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import Any, Final

#: The ``headroom`` block's own schema is published in every document that carries one.

__all__ = [
    "BM_GAIN_DB",
    "CLIP_DBFS",
    "CORRELATIONS",
    "DEFAULT_MARGIN_DB",
    "LFE_OFFSET_DB",
    "MODES",
    "PROGRAM_DBFS",
    "REFERENCE_DBFS",
    "SCHEMA",
    "STEP_DB",
    "Adjustment",
    "ChannelBudget",
    "ChannelPath",
    "Feed",
    "FilterSpec",
    "HeadroomPolicy",
    "HeadroomReport",
    "Stage",
    "budget_from_device_config",
    "budget_from_plan_document",
    "budget_from_plan_on_template",
    "budget_from_write_plan",
    "budget_paths",
    "channel_paths_from_device_config",
    "channel_paths_from_plan_document",
    "channel_paths_from_write_plan",
    "channel_paths_on_template",
    "headroom_problems",
    "headroom_warnings",
    "sum_in_phase",
    "sum_levels",
    "sum_uncorrelated",
]

#: Schema tag of the ``headroom`` block in ``plan.json`` (``docs/optimizer-report.md`` §2).
SCHEMA: Final = "minirew-headroom/1"

#: The digital clip point.  Everything else in here is measured relative to it.
CLIP_DBFS: Final = 0.0
#: A source channel driven flat out: the worst case the budget is quoted against.
REFERENCE_DBFS: Final = 0.0
#: The level a seat is actually calibrated to (digital cinema: -20 dBFS = 85 dB SPL).
PROGRAM_DBFS: Final = -20.0
#: How much margin the budget aims to leave; below it the plan is a warning.
DEFAULT_MARGIN_DB: Final = 6.0
#: What the bass-management stage costs a managed output (``BM_DGain``, doc §4.1).
BM_GAIN_DB: Final = -10.0
#: What the LFE is owed, because it is mixed 10 dB low (``expected.json``).
LFE_OFFSET_DB: Final = 10.0
#: The device prints gains on a 0.1 dB step (``config_io.GAIN_DECIMALS``).
STEP_DB: Final = 0.1
#: The three verdicts a channel gets.
RISKS: Final = ("ok", "marginal", "clipping")
#: How the feeds are summed for the headline number.
CORRELATIONS: Final = ("uncorrelated", "in_phase")
#: What a plan can do with a budget it is over.
MODES: Final = ("off", "warn", "refuse")

#: ``DGain_<n>_0``, the output trim, is the word a budget adjustment moves first.
TRIM_ELEMENT: Final = "DGain_{output}_0"
#: ``BM_DGain_<n>``, the bass-management gain.
BM_ELEMENT: Final = "BM_DGain_{output}"
#: ``PEQ_<n>_<slot>``, one biquad slot.
PEQ_ELEMENT: Final = "PEQ_{output}_{slot}"

#: Channel-role aliases, so a rig, a plan and a preset can all describe the same output.
_ROLE_ALIASES: Final[dict[str, str]] = {
    "satellite": "satellite",
    "sat": "satellite",
    "main": "satellite",
    "speaker": "satellite",
    "sub": "sub",
    "subwoofer": "sub",
    "lfe": "sub",
    "full": "full",
    "large": "full",
    "none": "full",
}


def _round(value: float, digits: int = 2) -> float:
    """Round for publication, and never publish ``-0.0``."""
    out = round(float(value), digits)
    return 0.0 if out == 0 else out


def _lfe_from_bass_management(bass: Any) -> dict[str, float]:
    """Read the bass-management gain and the LFE's route out of ``[bass_management]``.

    This is :meth:`minirew.bassmgmt.LfePath.paid_by_bm_gain` in three lines: if the LFE rides
    the bass-management stage and that stage is exactly the offset with the sign flipped -
    ``-10 dB`` against a ``+10 dB`` debt, the vendored rig's pair - then the two cancel and
    the correction happens *before* the sub's summing node.  Otherwise the sub trim carries
    it, the node sees the LFE still mixed low, and MSO's ``-9.30``/``-5.09`` become the
    ``0.7``/``4.9`` of ``DGain_7_0``/``DGain_8_0``.
    """
    if bass is None:
        return {}
    bm_gain = float(getattr(bass, "gain_db", BM_GAIN_DB))
    offset = float(getattr(bass, "lfe_offset_db", LFE_OFFSET_DB))
    through = bool(getattr(bass, "lfe_through_bm_gain", True))
    paid = through and math.isclose(bm_gain, -offset, abs_tol=1e-9)
    return {
        "bm_gain_db": bm_gain,
        "lfe_offset_db": offset,
        "lfe_correction_db": offset if paid else 0.0,
    }


def _number(value: Any, *, where: str, default: float = 0.0) -> float:
    """A value from a mapping as a float, with the key named when it is not one."""
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: {value!r} is not a number of dB") from exc


def _first_number(*values: Any, default: float = 0.0) -> float:
    """The first value that is not ``None``, as a float - a plan says a thing in two places."""
    for value in values:
        if value is not None:
            return float(value)
    return float(default)


def _linear(level_db: float) -> float:
    return 10.0 ** (float(level_db) / 20.0)


def _power(level_db: float) -> float:
    return 10.0 ** (float(level_db) / 10.0)


def sum_in_phase(levels: Sequence[float]) -> float:
    """Sum levels as voltages: the correlated, every-feed-at-full-level bound.

    Five feeds at -10 dB give ``20·log10(5 · 10^(-10/20))`` = **+3.98 dB**, which is the
    number :mod:`minirew.bassmgmt` publishes for a bass bus (``docs/bass-management.md`` §6).
    """
    total = sum(_linear(level) for level in levels)
    if total <= 0.0:
        return float("-inf")
    return 20.0 * math.log10(total)


def sum_uncorrelated(levels: Sequence[float]) -> float:
    """Sum levels as powers: the uncorrelated case a real multichannel mix is nearer to.

    Those same five feeds at -10 dB give ``10·log10(5 · 10^(-10/10))`` = **-3.02 dB**.
    """
    total = sum(_power(level) for level in levels)
    if total <= 0.0:
        return float("-inf")
    return 10.0 * math.log10(total)


def sum_levels(levels: Sequence[float], correlation: str = "uncorrelated") -> float:
    """The sum under the model a policy asked for."""
    if correlation == "in_phase":
        return sum_in_phase(levels)
    if correlation == "uncorrelated":
        return sum_uncorrelated(levels)
    raise ValueError(f"correlation {correlation!r} is not one of {', '.join(CORRELATIONS)}")


# =====================================================================================
# the policy: what "enough head-room" means, and what happens when there is not
# =====================================================================================


@dataclass(frozen=True, slots=True)
class HeadroomPolicy:
    """What a plan has to clear, and what happens when it does not.

    ``clip_dbfs`` - ``worst_case_dbfs`` is the margin; ``margin_db`` is what the plan is
    asked to leave, ``refuse_margin_db`` is what it must not fall below in ``refuse`` mode.
    The two thresholds are separate numbers on purpose: a warning can ask for 6 dB of
    comfort, a refusal should only fire on something that actually clips.
    """

    #: The digital clip point, dBFS.
    clip_dbfs: float = CLIP_DBFS
    #: Worst-case level one source channel can present, dBFS (0 = flat out).
    reference_dbfs: float = REFERENCE_DBFS
    #: The level a seat is calibrated to, dBFS.  Reported, never used to decide.
    program_dbfs: float = PROGRAM_DBFS
    #: Warn when the margin is under this (and name the adjustments that fix it).
    margin_db: float = DEFAULT_MARGIN_DB
    #: In ``refuse`` mode, a problem when the margin is under this.
    refuse_margin_db: float = CLIP_DBFS
    #: ``off`` publishes, ``warn`` warns, ``refuse`` refuses.
    mode: str = "warn"
    #: Which sum is the headline: ``uncorrelated`` (default) or ``in_phase``.
    correlation: str = "uncorrelated"
    #: What the LFE is owed because it is mixed low.
    lfe_offset_db: float = LFE_OFFSET_DB
    #: What the plan actually applies to the LFE *before* the summing node.  The default is
    #: the whole offset - i.e. the bass-management stage pays it, :class:`LfePath`'s default
    #: in :mod:`minirew.bassmgmt`.  ``0`` means the correction lives in the output trim,
    #: which is MSO's rule (``device_dgain = sub_trim + 10 dB``) and is why those trims read
    #: 0.7 and 4.9 instead of -9.30 and -5.09.
    lfe_correction_db: float = LFE_OFFSET_DB
    #: The bass-management gain assumed for a channel the plan left unsaid.
    bm_gain_db: float = BM_GAIN_DB
    #: The device's gain step, so an adjustment asks for a trim the file can hold.
    step_db: float = STEP_DB
    #: The lowest trim an adjustment may ask for (``WriteLimits.trim_db``'s floor).
    trim_floor_db: float = -40.0

    @classmethod
    def from_config(cls, config: Any) -> HeadroomPolicy:
        """The ``[headroom]`` section of an :class:`~minirew.config.AppConfig`.

        Accepts the section itself, an ``AppConfig`` (whose ``.headroom`` is read), or
        ``None`` for the defaults, so every caller can pass whatever it has to hand.

        Two of the numbers a budget needs are **not** ``[headroom]`` keys, because they are
        already decided in ``[bass_management]``: what the bass-management stage costs, and
        what the LFE is owed and where that +10 dB is applied.  Reading them from there is
        what keeps a plan and its budget agreeing (see
        :func:`_lfe_from_bass_management`), and it is why this section is five keys and not
        nine.
        """
        if config is None:
            return cls()
        section = getattr(config, "headroom", config)
        if isinstance(section, HeadroomPolicy):
            return section

        def get(name: str, default: float) -> float:
            return _number(getattr(section, name, None), where=f"headroom.{name}", default=default)

        kwargs: dict[str, Any] = {
            "clip_dbfs": get("clip_dbfs", CLIP_DBFS),
            "reference_dbfs": get("reference_dbfs", REFERENCE_DBFS),
            "program_dbfs": get("program_dbfs", PROGRAM_DBFS),
            "margin_db": get("margin_db", DEFAULT_MARGIN_DB),
            "refuse_margin_db": get("refuse_margin_db", CLIP_DBFS),
            "step_db": get("step_db", STEP_DB),
            "trim_floor_db": get("trim_floor_db", -40.0),
            **_lfe_from_bass_management(getattr(config, "bass_management", None)),
        }
        for name in ("mode", "correlation"):
            value = getattr(section, name, None)
            if value is not None:
                kwargs[name] = str(value)
        return cls(**kwargs)

    @classmethod
    def from_lfe_path(cls, lfe: Any, **kw: Any) -> HeadroomPolicy:
        """Rebase the LFE accounting on a :class:`minirew.bassmgmt.LfePath`.

        ``LfePath.residual_db`` is what the *trim* still owes the LFE; whatever it does not
        owe the trim was paid before the summing node, and that is the number this model
        needs.  Both routes put the LFE at the same acoustic level; they differ in where the
        +10 dB sits, which is exactly what a budget has to know not to count it twice.
        """
        base = cls(**kw)
        offset = float(getattr(lfe, "offset_db", base.lfe_offset_db))
        residual = float(getattr(lfe, "residual_db", 0.0))
        return replace_policy(base, lfe_offset_db=offset, lfe_correction_db=offset - residual)

    def problems(self) -> tuple[str, ...]:
        problems: list[str] = []
        if self.mode not in MODES:
            problems.append(f"headroom.mode {self.mode!r} is not one of {', '.join(MODES)}")
        if self.correlation not in CORRELATIONS:
            problems.append(
                f"headroom.correlation {self.correlation!r} is not one of {', '.join(CORRELATIONS)}"
            )
        if self.margin_db < 0.0:
            problems.append("headroom.margin_db has to be 0 or more (a negative margin is a clip)")
        if self.refuse_margin_db > self.margin_db:
            problems.append(
                f"headroom.refuse_margin_db {self.refuse_margin_db:+g} dB is above the warning"
                f" margin {self.margin_db:+g} dB: every warning would be a refusal"
            )
        if self.step_db <= 0.0:
            problems.append("headroom.step_db has to be positive (the device's gain step)")
        return tuple(problems)

    def step_up(self, delta_db: float) -> float:
        """Round an adjustment up to the device's step: a budget never rounds itself short."""
        steps = math.ceil(float(delta_db) / self.step_db - 1e-9)
        return round(max(0.0, steps) * self.step_db, 3)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> HeadroomPolicy:
        """Read back the ``policy`` table of a published ``headroom`` block.

        The inverse of :meth:`to_mapping`, so a stored ``plan.json`` can be re-gradeed
        against the margin it was originally graded against (or re-gradeed against a new one,
        by changing one key of the mapping first).
        """
        known = {field.name for field in fields(cls)}
        kwargs = {key: value for key, value in data.items() if key in known}
        return cls(**kwargs)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "mode": self.mode,
            "correlation": self.correlation,
            "clip_dbfs": _round(self.clip_dbfs, 3),
            "reference_dbfs": _round(self.reference_dbfs, 3),
            "program_dbfs": _round(self.program_dbfs, 3),
            "margin_db": _round(self.margin_db, 3),
            "refuse_margin_db": _round(self.refuse_margin_db, 3),
            "lfe_offset_db": _round(self.lfe_offset_db, 3),
            "lfe_correction_db": _round(self.lfe_correction_db, 3),
            "bm_gain_db": _round(self.bm_gain_db, 3),
            "step_db": _round(self.step_db, 3),
            "trim_floor_db": _round(self.trim_floor_db, 3),
        }


def replace_policy(policy: HeadroomPolicy, **kw: Any) -> HeadroomPolicy:
    """``dataclasses.replace`` that drops ``None``s, so a caller can pass "unless unset"."""
    clean = {key: value for key, value in kw.items() if value is not None}
    return replace(policy, **clean)


def role_of(value: Any, *, name: Any = None) -> str:
    """``satellite``/``sub``/``full`` from whatever a caller has to describe a channel with.

    A plan says ``class``, a rig says ``kind``, a preset says only a label - and a label is
    enough in practice, because a sub output is labelled ``SubFront`` or ``Sub`` in every
    preset anybody has read.  ``""`` means "nobody said", which is the caller's decision to
    make, not this function's.
    """
    for candidate in (value, name):
        text = str(candidate or "").strip().lower()
        if not text:
            continue
        if text in _ROLE_ALIASES:
            return _ROLE_ALIASES[text]
        if "sub" in text:
            return "sub"
        if "full" in text or "large" in text:
            return "full"
        return "satellite"
    return ""


# =====================================================================================
# what a plan says about one output
# =====================================================================================


@dataclass(frozen=True, slots=True)
class FilterSpec:
    """One biquad in the path, as far as the budget cares: a gain, and a slot to name it by.

    ``slot`` is the PEQ slot number, because an adjustment that says "spend 4 dB less on the
    PEQ" is useless unless it says *which* slot - and the device word is what an operator
    types into the desktop app.
    """

    freq_hz: float
    gain_db: float
    q: float = 0.7
    bypass: bool = False
    slot: int | None = None
    #: ``peaking``/``highshelf``/... - carried for the note text, never for the arithmetic.
    kind: str = "peaking"

    @property
    def boost_db(self) -> float:
        """What this filter adds when it is in the path (0 for a cut or a parked slot)."""
        return 0.0 if self.bypass else max(0.0, float(self.gain_db))

    @property
    def cut_db(self) -> float:
        """What this filter removes (negative, so a set of them sums)."""
        return 0.0 if self.bypass else min(0.0, float(self.gain_db))

    def element(self, output: int) -> str:
        """The device word an operator would have to edit (``PEQ_7_2``, or the whole block)."""
        if self.slot is None:
            return PEQ_ELEMENT.format(output=output, slot="n")
        return PEQ_ELEMENT.format(output=output, slot=self.slot)

    def describe(self, output: int) -> str:
        return f"{self.element(output)} at {self.freq_hz:g} Hz {self.gain_db:+g} dB" + (
            " (bypassed)" if self.bypass else ""
        )

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "freq_hz": _round(self.freq_hz, 3),
            "gain_db": _round(self.gain_db, 3),
            "q": _round(self.q, 4),
            "boost_db": _round(self.boost_db, 3),
            "cut_db": _round(self.cut_db, 3),
        }
        if self.slot is not None:
            out["slot"] = int(self.slot)
        if self.bypass:
            out["bypass"] = True
        return out

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, slot: int | None = None) -> FilterSpec:
        """One ``[[channel.peq]]`` table (a plan's own words: ``freq_hz``/``q``/``gain_db``)."""
        gain = data.get("gain_db", data.get("gain", 0.0))
        bypass = bool(data.get("bypass", False)) or str(data.get("bypass", "")).lower() == "true"
        return cls(
            freq_hz=float(data.get("freq_hz", data.get("freq", 0.0))),
            gain_db=float(gain),
            q=float(data.get("q", 0.7)),
            bypass=bypass,
            slot=int(data["slot"]) if data.get("slot") is not None else slot,
            kind=str(data.get("type", data.get("filter_type", "peaking"))),
        )


@dataclass(frozen=True, slots=True)
class ChannelPath:
    """One output as the budget sees it: a trim, a bass-management gain, a filter list.

    ``bm_gain_db`` is the whole signal path's bass-management stage on this output
    (``BM_DGain``): ``-10`` on a managed channel, ``0`` on a full-range one.  It is the
    stage that pays for the bus sum, so it is the stage the budget quotes first.
    """

    output: int
    name: str = ""
    #: ``satellite`` (managed, bass goes to the bus), ``sub`` (the bus lands here) or ``full``.
    role: str = "satellite"
    trim_db: float = 0.0
    bm_gain_db: float = 0.0
    #: Whether this output takes bass management at all.  ``None`` = decide from the role,
    #: which is what :func:`_normalise_role` does; a preset and a plan both say it, and say it
    #: differently (the file has a ``BM_DGain`` and a crossover pair, the plan has a
    #: ``[[channel.crossover]]`` block).  It matters: an output that is *not* managed is not
    #: paying a -10 dB stage, and is not feeding a bus either.
    managed: bool | None = None
    filters: tuple[FilterSpec, ...] = ()
    #: Whether the bass bus is fanned out to this output (true for a sub).
    receives_bass_bus: bool = False
    #: Whether the LFE route lands here.  ``None`` = decide from the role, which is what
    #: :func:`_normalise_role` does: a sub output always receives the LFE, and only a
    #: full-range channel needs to be told (that is what ``carries_lfe`` means in
    #: :mod:`minirew.bassmgmt`, and why a plan's sub rows say ``False``).
    carries_lfe: bool | None = None
    #: A channel whose source is not the full-scale reference (a dedicated LFE input, say).
    source_level_dbfs: float | None = None

    @property
    def label(self) -> str:
        return self.name or f"output {self.output}"

    @property
    def takes_bass_management(self) -> bool:
        """Whether this output pays a bass-management stage (a ``BM_DGain`` of its own)."""
        return bool(self.managed) if self.managed is not None else self.role != "full"

    @property
    def redirects_bass(self) -> bool:
        """Whether this output hands its sub-corner bass to the bus.

        It takes two things to be a bus feed: the role of a channel whose bass is somebody
        else's problem, and the ``BM_DGain`` stage that stage-gate the hand-off.  A preset's
        unused output - ``BM_DGain = 0``, doc §4.1 - pays no stage, so it feeds no bus even
        though a label gives it away as little more than a guess.
        """
        return self.role == "satellite" and self.takes_bass_management and self.bm_gain_db < 0.0

    @property
    def boost_db(self) -> float:
        """Summed PEQ boost - what the filter cascade spends of the budget."""
        return float(sum(item.boost_db for item in self.filters))

    @property
    def cut_db(self) -> float:
        """Summed PEQ cut - what it buys back (negative)."""
        return float(sum(item.cut_db for item in self.filters))

    @property
    def active_filters(self) -> tuple[FilterSpec, ...]:
        return tuple(item for item in self.filters if not item.bypass)

    def boosts(self) -> tuple[FilterSpec, ...]:
        """The applied boosts, biggest first: the order a budget is clawed back in."""
        return tuple(
            sorted((f for f in self.active_filters if f.boost_db > 0.0), key=lambda f: -f.boost_db)
        )

    def leg_level_dbfs(self, source_dbfs: float) -> float:
        """This channel's own leg at the node it feeds: source + bass management + boosts.

        The worst case a *cascade of cuts* leaves is 0 dB of gain, not negative - a -6 dB
        bell is a hole at one frequency and flat everywhere else - so cuts are reported but
        never subtracted from the worst case.  That is what "MSO floors the PEQ size to
        leave head-room" means here: three 6.0 dB cuts spend nothing.
        """
        return float(source_dbfs) + float(self.bm_gain_db) + self.boost_db

    def to_mapping(self) -> dict[str, Any]:
        return {
            "output": int(self.output),
            "channel": self.name,
            "role": self.role,
            "trim_db": _round(self.trim_db),
            "bm_gain_db": _round(self.bm_gain_db),
            "managed": self.takes_bass_management,
            "boost_db": _round(self.boost_db),
            "cut_db": _round(self.cut_db),
            "receives_bass_bus": self.receives_bass_bus,
            "carries_lfe": bool(self.carries_lfe),
            "peq": [item.to_mapping() for item in self.filters],
        }


def _normalise_role(path: ChannelPath, policy: HeadroomPolicy) -> ChannelPath:
    """Fill in what a sparse description left unsaid: role, bus, LFE, bass management."""
    role = path.role or role_of(None, name=path.name) or "satellite"
    path = replace(path, role=role)
    if path.managed is None and not path.bm_gain_db and role != "full":
        # Nobody said what the bass-management stage is, and the role says there is one:
        # that is what a satellite *is* on a box with a sub, and the gain every reference
        # preset carries (doc §4.1: -10 on 1,2,4,5,6,7,8 and 0 on the unused 3).
        path = replace(path, bm_gain_db=policy.bm_gain_db)
    path = replace(path, managed=path.takes_bass_management)
    if path.role == "sub":
        return replace(
            path,
            receives_bass_bus=True,
            carries_lfe=True if path.carries_lfe is None else path.carries_lfe,
        )
    return replace(path, carries_lfe=bool(path.carries_lfe))


def _plan_tables(plan: Any) -> list[Mapping[str, Any]]:
    """A write plan's per-output tables, whichever shape the plan arrived in."""
    channels = getattr(plan, "channels", None)
    if channels is not None:
        return [_channel_plan_to_table(item) for item in channels]
    if isinstance(plan, Mapping):
        return [dict(item) for item in (plan.get("channel") or plan.get("channels") or ())]
    raise TypeError(
        f"cannot read a signal path out of {type(plan).__name__}: pass a WritePlan,"
        " its mapping, or a list of ChannelPath"
    )


def channel_paths_from_write_plan(
    plan: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] = (),
    roles: Mapping[int, str] | None = None,
    names: Mapping[int, str] | None = None,
) -> tuple[ChannelPath, ...]:
    """Read a ``minirew xml write`` plan (a :class:`WritePlan`, or its mapping) as paths.

    A write plan does not say which output is a subwoofer - the crossover pair and the
    ``BM_DGain`` say a channel is *managed*, nothing more - so ``sub_outputs``/``roles``
    carry that from the caller (``plan.json``'s ``bass_management.sub_outputs`` does, and so
    does :func:`minirew.bassmgmt`); failing that the output's label gets a vote, which is
    how ``SubFront``/``SubBack`` identify themselves in the reference presets.  With no hint
    at all every managed channel is treated as a satellite and the budget says so in a note
    rather than inventing a bus.
    """
    policy = policy or HeadroomPolicy()
    roles = {int(k): str(v) for k, v in (roles or {}).items()}
    names = {int(k): str(v) for k, v in (names or {}).items()}
    subs = {int(number) for number in sub_outputs}
    paths: list[ChannelPath] = []
    for table in _plan_tables(plan):
        output = int(table["output"])
        managed = table.get("bm_gain_db") is not None or bool(table.get("crossover") or ())
        bm = (
            float(table["bm_gain_db"])
            if table.get("bm_gain_db") is not None
            else (policy.bm_gain_db if managed else 0.0)
        )
        role = roles.get(output) or (
            "sub"
            if output in subs
            else role_of(None, name=names.get(output, "")) or ("satellite" if managed else "full")
        )
        paths.append(
            _normalise_role(
                _apply_plan_table(
                    ChannelPath(output=output, name=names.get(output, ""), role=role),
                    table,
                    managed=managed,
                    bm_gain_db=bm,
                ),
                policy,
            )
        )
    return tuple(paths)


def _apply_plan_table(
    path: ChannelPath,
    table: Mapping[str, Any],
    *,
    managed: bool | None = None,
    bm_gain_db: float | None = None,
) -> ChannelPath:
    """Fold one ``[[channel]]`` table onto a path, touching only what the table names.

    A plan that names no ``gain_db`` leaves the template's trim in the signal path, and a plan
    that names a PEQ list owns the whole block (the writer parks the slots it does not fill,
    doc §7), so "the plan says nothing" and "the plan says none" are different edits.
    """
    updates: dict[str, Any] = {}
    if managed is not None:
        updates["managed"] = managed
    if bm_gain_db is not None:
        updates["bm_gain_db"] = bm_gain_db
    if table.get("gain_db") is not None:
        updates["trim_db"] = float(table["gain_db"])
    if table.get("bm_gain_db") is not None:
        # A plan that writes a BM_DGain owns that stage; a 0 dB one is not bass management.
        updates["bm_gain_db"] = float(table["bm_gain_db"])
        updates["managed"] = float(table["bm_gain_db"]) < 0.0
    if table.get("crossover"):
        updates["managed"] = updates.get("managed", True) or True
    if table.get("peq") is not None:
        updates["filters"] = tuple(
            FilterSpec.from_mapping(item, slot=index)
            for index, item in enumerate(table["peq"], start=1)
        )
    return replace(path, **updates) if updates else path


def channel_paths_on_template(
    plan: Any,
    template: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] = (),
) -> tuple[ChannelPath, ...]:
    """Every output of *template*, as it will read after *plan* has been written onto it.

    This is what makes a write-time budget honest: the preset keeps eight outputs, only some
    of which the plan names, and the un-named ones still carry the trims, the crossover pair
    and the ``type=adv`` filters somebody loaded last month.  Starting from the template's own
    paths and folding the plan's tables over them is the whole of it.
    """
    policy = policy or HeadroomPolicy()
    base = {path.output: path for path in channel_paths_from_device_config(template, policy=policy)}
    merged = dict(base)
    for table in _plan_tables(plan):
        output = int(table["output"])
        underlying = merged.get(output) or base.get(output) or ChannelPath(output=output)
        merged[output] = _apply_plan_table(underlying, table)
    return tuple(merged[key] for key in sorted(merged))


def _channel_plan_to_table(channel: Any) -> dict[str, Any]:
    """One ``config_write.ChannelPlan`` as the mapping form, so there is one reader."""
    to_mapping = getattr(channel, "to_mapping", None)
    if callable(to_mapping):
        return dict(to_mapping())
    return dict(channel)  # pragma: no cover - only for a hand-rolled stand-in


def channel_paths_from_plan_document(
    document: Mapping[str, Any],
    *,
    policy: HeadroomPolicy | None = None,
    names: Mapping[int, str] | None = None,
) -> tuple[ChannelPath, ...]:
    """Read a ``plan.json`` (:class:`~minirew.report.OptimizerPlan`'s document) as paths.

    This is the richest source there is: the channel block carries the trim, the PEQ and the
    crossover (with ``role`` and ``carries_lfe`` from :mod:`minirew.bassmgmt`), and
    ``bass_management.sub_outputs`` names the outputs the bus is fanned out to.  The
    ``write_plan`` block is read as well, because that is the mapping the preset was built
    from and it wins on any number the two disagree about.
    """
    policy = policy or HeadroomPolicy()
    bass = document.get("bass_management") or {}
    subs = {int(number) for number in bass.get("sub_outputs") or ()}
    if not document.get("channels") and (document.get("channel") or document.get("write_plan")):
        # A bare ``minirew xml write`` plan rather than a ``plan.json``: same information,
        # one level shallower, and bass management's ``sub_outputs`` still says who is a sub.
        return channel_paths_from_write_plan(
            document, policy=policy, sub_outputs=sorted(subs), names=names or None
        )
    bm_gain_default = _number(
        bass.get("gain_db"), where="bass_management.gain_db", default=policy.bm_gain_db
    )
    written = {
        int(table["output"]): table
        for table in (document.get("write_plan") or {}).get("channel") or ()
    }
    paths: list[ChannelPath] = []
    for entry in document.get("channels") or ():
        output = int(entry.get("output", 0))
        crossover = entry.get("crossover") or {}
        table = written.get(output, {})
        managed = bool(crossover.get("managed", False)) or crossover.get("bm_gain_db") is not None
        filters = tuple(
            FilterSpec.from_mapping(item, slot=index)
            for index, item in enumerate(table.get("peq") or entry.get("peq") or (), start=1)
        )
        trim = table.get("gain_db")
        if trim is None:
            trim = entry.get("gain_db")
        paths.append(
            _normalise_role(
                ChannelPath(
                    output=output,
                    name=str(entry.get("channel") or ""),
                    role=role_of(
                        crossover.get("role") or entry.get("class"),
                        name="sub" if output in subs else None,
                    ),
                    trim_db=_number(trim, where=f"channels[{output}].gain_db"),
                    bm_gain_db=_first_number(
                        table.get("bm_gain_db"),
                        crossover.get("bm_gain_db"),
                        bm_gain_default if managed else 0.0,
                    ),
                    managed=managed,
                    filters=filters,
                    # bassmgmt's `carries_lfe` flags a *full-range* channel that also plays
                    # the LFE; a sub output gets the LFE route by definition, and says so.
                    carries_lfe=bool(crossover.get("carries_lfe", False)) or None,
                ),
                policy,
            )
        )
    return tuple(paths)


def channel_paths_from_device_config(
    config: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] | None = None,
) -> tuple[ChannelPath, ...]:
    """Read a preset (:class:`~minirew.minidsp.config_io.DeviceConfig`) as paths.

    The honest version of "what will this box do": every PEQ slot that is really in the
    signal path counts, including the ``type=adv`` imports MSO left behind and any slot a
    plan did not touch, and the trim is whatever the file holds.  A preset cannot say which
    output is a subwoofer (the mixer cells are ``00000000`` in every file anybody has read,
    doc §10), so the label decides - ``SubFront``/``SubBack`` do in the reference presets -
    with ``sub_outputs`` as the explicit override.
    """
    policy = policy or HeadroomPolicy()
    subs = {int(number) for number in sub_outputs or ()}
    paths: list[ChannelPath] = []
    for channel in config.channels:
        label = str(getattr(channel, "output_label", "") or "")
        bm_gain = float(getattr(channel, "bm_gain_db", 0.0) or 0.0)
        filters = tuple(
            FilterSpec(
                freq_hz=float(slot.freq_hz or 0.0),
                gain_db=float(slot.boost_db or 0.0),
                q=float(slot.q or 0.0),
                slot=index,
                kind=str(slot.filter_type or "peaking"),
            )
            for index, slot in enumerate(channel.peq, start=1)
            if slot.applied and not slot.is_pass_through
        )
        managed = bm_gain < 0.0 or any(
            slot.applied and not slot.is_pass_through
            for slot in _pair_slots(getattr(channel, "bm_crossovers", None))
        )
        label_role = role_of(None, name=label)
        role = (
            "sub"
            if channel.number in subs or label_role == "sub"
            else ("satellite" if managed else "full")
        )
        paths.append(
            _normalise_role(
                ChannelPath(
                    output=int(channel.number),
                    name=label,
                    role=role,
                    trim_db=float(getattr(channel, "gain_db", 0.0) or 0.0),
                    bm_gain_db=bm_gain,
                    managed=managed,
                    filters=filters,
                ),
                policy,
            )
        )
    return tuple(paths)


def _pair_slots(crossover: Any) -> tuple[Any, ...]:
    """The two slots of a crossover pair, or nothing when the model has no pair."""
    if crossover is None:
        return ()
    return tuple(getattr(crossover, "ordered", ()))


# =====================================================================================
# one output's budget
# =====================================================================================


@dataclass(frozen=True, slots=True)
class Feed:
    """One signal arriving at an output's summing node, and how it got that level."""

    name: str
    #: ``channel`` (the output's own leg), ``redirect`` (a crossover hand-off) or ``lfe``.
    source: str
    level_dbfs: float
    note: str = ""
    #: Where the leg came from, so an adjustment can name a word rather than a description.
    output: int | None = None

    def __str__(self) -> str:
        return f"{self.name} {self.level_dbfs:+.2f} dBFS"

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "source": self.source,
            "level_dbfs": _round(self.level_dbfs),
        }
        if self.output is not None:
            out["output"] = int(self.output)
        return out


@dataclass(frozen=True, slots=True)
class Stage:
    """One rung of the gain ladder the feeds are pushed through after the sum."""

    name: str
    gain_db: float
    #: ``source``/``bass-management``/``peq``/``merge``/``trim``.
    kind: str
    note: str = ""

    def __str__(self) -> str:
        return f"{self.name} {self.gain_db:+.2f} dB"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "gain_db": _round(self.gain_db),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class Adjustment:
    """One way to buy head-room back, in units of the dB it buys and the word it moves."""

    output: int
    channel: str
    #: ``peq-boost``/``lfe``/``bus-feed``/``trim``/``source``.
    kind: str
    #: The device word (``PEQ_7_2``, ``DGain_7_0``) or, when it is not one word, what to edit.
    element: str
    #: dB of level this buys back (always positive: it is a reduction).
    delta_db: float
    why: str
    cost: str = ""

    def __str__(self) -> str:
        return f"output {self.output} {self.channel}: {self.element}, {self.delta_db:.1f} dB - {self.why}"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "output": int(self.output),
            "channel": self.channel,
            "kind": self.kind,
            "element": self.element,
            "delta_db": _round(self.delta_db),
            "why": self.why,
            "cost": self.cost,
        }


@dataclass(frozen=True, slots=True)
class ChannelBudget:
    """One output: the feeds, the ladder, the predicted level and what to do about it.

    ``worst_case_dbfs`` is the headline, under the policy's correlation model; the other
    model, the reference-level figure and the margin are all published next to it, because
    the argument this module exists to settle is always "which of those two numbers is the
    one that matters for this room".
    """

    output: int
    name: str
    role: str
    feeds: tuple[Feed, ...] = ()
    stages: tuple[Stage, ...] = ()
    trim_db: float = 0.0
    trim_element: str = ""
    boost_db: float = 0.0
    cut_db: float = 0.0
    n_filters: int = 0
    #: Both sums *at the node*, before the output trim.
    node_in_phase_dbfs: float = 0.0
    node_uncorrelated_dbfs: float = 0.0
    #: Both sums at the DAC input, i.e. including the output trim.
    in_phase_dbfs: float = 0.0
    uncorrelated_dbfs: float = 0.0
    worst_case_dbfs: float = 0.0
    program_dbfs: float = 0.0
    margin_db: float = 0.0
    #: ``ok``/``marginal``/``clipping``.
    risk: str = "ok"
    adjustments: tuple[Adjustment, ...] = ()

    @property
    def label(self) -> str:
        return self.name or f"output {self.output}"

    @property
    def n_feeds(self) -> int:
        return len(self.feeds)

    @property
    def margin_vs_in_phase_db(self) -> float:
        """Margin against the fully-correlated bound (always the harsher of the two)."""
        return -self.in_phase_dbfs

    def level_text(self) -> str:
        return (
            f"{self.worst_case_dbfs:+.2f} dBFS ({self.margin_db:+.2f} dB margin,"
            f" in-phase {self.in_phase_dbfs:+.2f}, at reference {self.program_dbfs:+.2f})"
        )

    def summary_line(self) -> str:
        return (
            f" {self.output:<3} {self.name:<12} {self.role:<10}"
            f" {self.n_feeds:>3} feed(s)  PEQ {self.boost_db:+5.1f}/{self.cut_db:+5.1f}"
            f"  trim {self.trim_db:+5.1f}  {self.level_text()}  {self.risk}"
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "output": int(self.output),
            "channel": self.name,
            "role": self.role,
            "feeds": [feed.to_mapping() for feed in self.feeds],
            "stages": [stage.to_mapping() for stage in self.stages],
            "trim_db": _round(self.trim_db),
            "trim_element": self.trim_element,
            "boost_db": _round(self.boost_db),
            "cut_db": _round(self.cut_db),
            "filters": int(self.n_filters),
            "node_in_phase_dbfs": _round(self.node_in_phase_dbfs),
            "node_uncorrelated_dbfs": _round(self.node_uncorrelated_dbfs),
            "in_phase_dbfs": _round(self.in_phase_dbfs),
            "uncorrelated_dbfs": _round(self.uncorrelated_dbfs),
            "worst_case_dbfs": _round(self.worst_case_dbfs),
            "program_dbfs": _round(self.program_dbfs),
            "margin_db": _round(self.margin_db),
            "risk": self.risk,
            "adjustments": [item.to_mapping() for item in self.adjustments],
        }


def _risk_of(margin_db: float, policy: HeadroomPolicy) -> str:
    if margin_db < 0.0:
        return "clipping"
    if margin_db < policy.margin_db:
        return "marginal"
    return "ok"


def _feed_note(path: ChannelPath, source: float, boost: float) -> str:
    parts = [f"source {source:+.1f} dBFS"]
    if path.bm_gain_db:
        parts.append(f"bass management {path.bm_gain_db:+.1f} dB")
    else:
        parts.append("no bass-management gain (full range)")
    parts.append(f"PEQ {boost:+.1f} dB boost")
    return ", ".join(parts)


def _lfe_note(policy: HeadroomPolicy) -> str:
    paid = policy.lfe_correction_db
    where = (
        f"{paid:+.1f} dB of that is applied before the summing node (the bass-management "
        "stage pays it)"
        if paid
        else "nothing is applied before the node: the output trim carries the whole offset,"
        " which is MSO's rule (device trim = sub trim + 10 dB)"
    )
    return f"LFE is mixed {policy.lfe_offset_db:.1f} dB low; {where}"


def _budget_channel(
    path: ChannelPath, policy: HeadroomPolicy, redirects: Sequence[ChannelPath]
) -> ChannelBudget:
    """One output's ladder, sums and adjustments."""
    source = (
        policy.reference_dbfs if path.source_level_dbfs is None else float(path.source_level_dbfs)
    )
    feeds = [
        Feed(
            f"{path.label} (own leg)",
            "channel",
            path.leg_level_dbfs(source),
            _feed_note(path, source, path.boost_db),
        )
    ]
    if path.receives_bass_bus:
        for other in redirects:
            other_source = (
                policy.reference_dbfs
                if other.source_level_dbfs is None
                else float(other.source_level_dbfs)
            )
            feeds.append(
                Feed(
                    f"{other.label} bass",
                    "redirect",
                    other.leg_level_dbfs(other_source),
                    f"redirected below the corner through {BM_ELEMENT.format(output=other.output)}",
                    output=other.output,
                )
            )
        if path.carries_lfe:
            feeds.append(
                Feed(
                    "LFE",
                    "lfe",
                    source - policy.lfe_offset_db + policy.lfe_correction_db,
                    _lfe_note(policy),
                )
            )
    levels = [feed.level_dbfs for feed in feeds]
    node_in = sum_in_phase(levels)
    node_unc = sum_uncorrelated(levels)
    head = node_in if policy.correlation == "in_phase" else node_unc
    trim = float(path.trim_db)
    worst = head + trim
    margin = policy.clip_dbfs - worst
    own_ladder = source + path.bm_gain_db + path.boost_db
    stages = (
        Stage("input", source, "source", "worst-case level one source channel can present"),
        Stage(
            "bass management",
            path.bm_gain_db,
            "bass-management",
            f"{BM_ELEMENT.format(output=path.output)} on this output",
        ),
        Stage(
            "PEQ",
            path.boost_db,
            "peq",
            f"{len(path.boosts())} boost(s) summed;"
            f" {path.cut_db:.1f} dB of cuts, which spend nothing",
        ),
        Stage(
            "bass bus merge",
            head - own_ladder,
            "merge",
            f"{len(feeds)} feed(s) summed ({policy.correlation});"
            f" in phase the same feeds are {node_in:+.2f} dBFS at the node",
        ),
        Stage("output trim", trim, "trim", TRIM_ELEMENT.format(output=path.output)),
    )
    budget = ChannelBudget(
        output=int(path.output),
        name=path.name,
        role=path.role,
        feeds=tuple(feeds),
        stages=stages,
        trim_db=trim,
        trim_element=TRIM_ELEMENT.format(output=path.output),
        boost_db=path.boost_db,
        cut_db=path.cut_db,
        n_filters=len(path.active_filters),
        node_in_phase_dbfs=node_in,
        node_uncorrelated_dbfs=node_unc,
        in_phase_dbfs=node_in + trim,
        uncorrelated_dbfs=node_unc + trim,
        worst_case_dbfs=worst,
        program_dbfs=worst + (policy.program_dbfs - policy.reference_dbfs),
        margin_db=margin,
        risk=_risk_of(margin, policy),
    )
    return replace(budget, adjustments=_adjustments(path, policy, feeds, head, worst))


# =====================================================================================
# buying the margin back: the adjustments a plan can actually act on
# =====================================================================================


def _sum_after(
    levels: Sequence[float], policy: HeadroomPolicy, index: int, less_db: float
) -> float:
    """What the node sum would be with one feed lowered - the honest size of a saving."""
    moved = [level - (less_db if at == index else 0.0) for at, level in enumerate(levels)]
    return sum_levels(moved, policy.correlation)


def _adjustments(
    path: ChannelPath,
    policy: HeadroomPolicy,
    feeds: Sequence[Feed],
    head_dbfs: float,
    worst_dbfs: float,
) -> tuple[Adjustment, ...]:
    """How to get from ``worst_dbfs`` to the margin the policy asks for, cheapest first.

    The order is a decision, so it is written down: **spend the PEQ boosts first** (a boost
    is head-room bought with nothing but the risk of clipping, and a room mode a +4 dB bell
    chased is usually worth less than 4 dB of clean output), **then the LFE's +10 dB** (a
    real trade: 10 dB of sub head-room for 10 dB of LFE level, and the option the reference
    rig's notes circle), **then one bass-bus leg back** (a channel crossed full-range stops
    feeding the sum), and **the output trim last**, because a trim is the only knob here that
    also moves the level the seat hears.  Whatever the local knobs cannot buy is named as a
    gain-structure problem: no preset fixes an upstream level.
    """
    ceiling_dbfs = policy.clip_dbfs - policy.margin_db
    need = worst_dbfs - ceiling_dbfs
    if need <= 1e-9:
        return ()
    levels = [feed.level_dbfs for feed in feeds]
    out: list[Adjustment] = []
    remaining = need

    for filt in path.boosts():
        if remaining <= 1e-9:
            break
        take = min(remaining, filt.boost_db)
        out.append(
            Adjustment(
                output=path.output,
                channel=path.name,
                kind="peq-boost",
                element=filt.element(path.output),
                delta_db=take,
                why=(
                    f"{filt.describe(path.output)} spends {filt.boost_db:.1f} dB of the"
                    f" budget; {take:.1f} dB of it is what this channel is short"
                ),
                cost=(
                    "that filter stops correcting what it was fitted for - the target moves"
                    f" by up to {filt.boost_db:.1f} dB at {filt.freq_hz:g} Hz"
                ),
            )
        )
        remaining -= take

    lfe_at = [i for i, feed in enumerate(feeds) if feed.source == "lfe"]
    if remaining > 1e-9 and lfe_at and policy.lfe_correction_db > 0.0:
        index = lfe_at[0]
        saving = head_dbfs - _sum_after(levels, policy, index, policy.lfe_correction_db)
        take = min(remaining, saving)
        if take > 1e-9:
            out.append(
                Adjustment(
                    output=path.output,
                    channel=path.name,
                    kind="lfe",
                    element=BM_ELEMENT.format(output=path.output),
                    delta_db=take,
                    why=(
                        f"the LFE is mixed {policy.lfe_offset_db:.1f} dB low and this plan pays"
                        f" it {policy.lfe_correction_db:.1f} dB back before the summing node;"
                        " not paying it is the single largest sub-head-room knob on a box"
                        " like this"
                    ),
                    cost=(
                        f"the LFE plays {policy.lfe_correction_db:.1f} dB low: MSO's alternative"
                        " is to pay it in the trim instead, which costs the same head-room"
                    ),
                )
            )
            remaining -= take

    redirects_at = [i for i, feed in enumerate(feeds) if feed.source == "redirect"]
    if remaining > 1e-9 and len(redirects_at) >= 2:
        index = redirects_at[-1]
        saving = head_dbfs - _sum_after(levels, policy, index, 200.0)
        take = min(remaining, saving)
        if take > 1e-9:
            feed = feeds[index]
            out.append(
                Adjustment(
                    output=path.output,
                    channel=path.name,
                    kind="bus-feed",
                    element=(
                        BM_ELEMENT.format(output=feed.output)
                        if feed.output is not None
                        else feed.name
                    ),
                    delta_db=take,
                    why=(
                        f"the bus lands {len(redirects_at)} redirected legs on this output;"
                        f" crossing {feed.name.removesuffix(' bass')} full-range (no"
                        f" {BM_GAIN_DB:+g} dB stage on it, its low-pass leg parked) takes"
                        f" {saving:.2f} dB out of the sum"
                    ),
                    cost=(
                        "that channel plays its own bass again - a crossover decision with"
                        " consequences for where the bass comes from, not just how loud it is"
                    ),
                )
            )
            remaining -= take

    if remaining > 1e-9:
        available = max(0.0, path.trim_db - policy.trim_floor_db)
        take = policy.step_up(min(remaining, available)) if available > 0.0 else 0.0
        if take > 1e-9:
            out.append(
                Adjustment(
                    output=path.output,
                    channel=path.name,
                    kind="trim",
                    element=TRIM_ELEMENT.format(output=path.output),
                    delta_db=take,
                    why=(
                        f"{TRIM_ELEMENT.format(output=path.output)} down by {take:.1f} dB"
                        f" ({path.trim_db:+.1f} to {path.trim_db - take:+.1f} dB) buys the rest"
                    ),
                    cost=(
                        f"{take:.1f} dB less at the seat, and the SPL trim has to be re-run"
                        " because every other channel kept its level"
                    ),
                )
            )
        remaining -= take
    if remaining > 1e-9:
        out.append(
            Adjustment(
                output=path.output,
                channel=path.name,
                kind="source",
                element="upstream input level",
                delta_db=remaining,
                why=(
                    f"{remaining:.1f} dB is left after every local knob: the source is arriving"
                    " too hot for anything in this preset to undo"
                ),
                cost=(
                    "the upstream level (a pre-amp, an AVR's sub level, or the plan's"
                    f" reference level of {policy.reference_dbfs:+.1f} dBFS) has to come down"
                ),
            )
        )
    return tuple(out)


# =====================================================================================
# the report: every output, the verdict, and the two lists a caller acts on
# =====================================================================================


@dataclass(frozen=True, slots=True)
class HeadroomReport:
    """A whole plan's budget: one :class:`ChannelBudget` per output, plus the verdict.

    ``warnings`` and ``problems`` are what the two wiring points read:
    :func:`~minirew.minidsp.config_write.write_plan` appends the first to its
    :class:`~minirew.minidsp.config_write.WriteReport` and raises
    :class:`~minirew.errors.HeadroomExceededError` on the second (in ``refuse`` mode), and
    ``plan.json`` publishes the whole mapping.
    """

    policy: HeadroomPolicy = field(default_factory=HeadroomPolicy)
    channels: tuple[ChannelBudget, ...] = ()
    #: The arithmetic a reviewer asks for: how the feeds were summed and where the LFE went.
    notes: tuple[str, ...] = ()

    @property
    def worst(self) -> ChannelBudget | None:
        """The tightest output: the one the verdict is about."""
        if not self.channels:
            return None
        return min(self.channels, key=lambda budget: budget.margin_db)

    @property
    def worst_margin_db(self) -> float:
        budget = self.worst
        return 0.0 if budget is None else budget.margin_db

    @property
    def clipping(self) -> tuple[ChannelBudget, ...]:
        return tuple(b for b in self.channels if b.risk == "clipping")

    @property
    def marginal(self) -> tuple[ChannelBudget, ...]:
        return tuple(b for b in self.channels if b.risk == "marginal")

    @property
    def adjustments(self) -> tuple[Adjustment, ...]:
        return tuple(item for budget in self.channels for item in budget.adjustments)

    @property
    def ok(self) -> bool:
        """Nothing clips under the policy's model."""
        return not self.clipping

    def warnings(self, *, only: Sequence[int] | None = None) -> tuple[str, ...]:
        """One line per output under the margin - in every mode but ``off``.

        ``only`` narrows the list to the outputs someone is responsible for: a writer that
        warned about every hot corner of a preset it was only asked to change one output of
        would be reporting somebody else's gain structure as its own news.
        """
        if self.policy.mode == "off":
            return ()
        wanted = None if only is None else {int(number) for number in only}
        lines: list[str] = []
        for budget in self.channels:
            if wanted is not None and budget.output not in wanted:
                continue
            if budget.margin_db >= self.policy.margin_db:
                continue
            fix = budget.adjustments[0] if budget.adjustments else None
            lines.append(
                f"output {budget.output}"
                + (f" ({budget.name})" if budget.name else "")
                + f": worst case {budget.worst_case_dbfs:+.2f} dBFS is"
                f" {budget.margin_db:+.2f} dB of margin, under the"
                f" {self.policy.margin_db:.1f} dB budget"
                f" [{self.policy.correlation};"
                f" in phase {budget.in_phase_dbfs:+.2f} dBFS;"
                f" at reference {budget.program_dbfs:+.2f} dBFS]"
                + (f"; first fix: {fix}" if fix else "")
            )
        return tuple(lines)

    def problems(self, *, only: Sequence[int] | None = None) -> tuple[str, ...]:
        """One line per output under the refusal margin - only in ``refuse`` mode.

        ``only`` means what it does in :meth:`warnings`: a plan is refused for what it does,
        not for what the template it was written onto already had.
        """
        if self.policy.mode != "refuse":
            return ()
        wanted = None if only is None else {int(number) for number in only}
        return tuple(
            f"output {budget.output}"
            + (f" ({budget.name})" if budget.name else "")
            + f": predicted {budget.worst_case_dbfs:+.2f} dBFS clips"
            f" ({budget.margin_db:+.2f} dB against the"
            f" {self.policy.refuse_margin_db:.1f} dB refusal margin)"
            + (f"; first fix: {budget.adjustments[0]}" if budget.adjustments else "")
            for budget in self.channels
            if budget.margin_db < self.policy.refuse_margin_db
            and (wanted is None or budget.output in wanted)
        )

    @property
    def problems_always(self) -> tuple[str, ...]:
        """Every clipping output, whatever the mode: for a report that must show the truth."""
        return tuple(
            f"output {budget.output}"
            + (f" ({budget.name})" if budget.name else "")
            + f": predicted {budget.worst_case_dbfs:+.2f} dBFS,"
            f" {budget.margin_db:+.2f} dB of margin"
            for budget in self.clipping
        )

    def summary(self) -> str:
        """The table ``minirew xml write`` and the report print."""
        from minirew.util import format_table

        header = (
            "out",
            "channel",
            "role",
            "feeds",
            "PEQ boost/cut",
            "trim",
            "worst dBFS",
            "margin",
            "risk",
        )
        rows = [
            (
                budget.output,
                budget.name or "-",
                budget.role,
                budget.n_feeds,
                f"{budget.boost_db:+.1f}/{budget.cut_db:+.1f}",
                f"{budget.trim_db:+.1f}",
                f"{budget.worst_case_dbfs:+.2f}",
                f"{budget.margin_db:+.2f}",
                budget.risk,
            )
            for budget in self.channels
        ]
        lines = [
            f"head-room budget: {self.policy.correlation} sums, source"
            f" {self.policy.reference_dbfs:+.1f} dBFS (reference"
            f" {self.policy.program_dbfs:+.1f}), clip {self.policy.clip_dbfs:+.1f} dBFS, margin"
            f" {self.policy.margin_db:.1f} dB (mode {self.policy.mode})",
        ]
        if rows:
            lines.append(format_table(header, rows, align="<<<<<>>>>"))
        worst = self.worst
        if worst is not None:
            lines.append(
                f"  tightest: output {worst.output}"
                + (f" {worst.name}" if worst.name else "")
                + f" at {worst.worst_case_dbfs:+.2f} dBFS, {worst.margin_db:+.2f} dB of margin"
            )
        for note in self.notes:
            lines.append(f"  {note}")
        adjustments = self.adjustments
        if adjustments:
            lines.append(f"  {len(adjustments)} adjustment(s) to restore the margin:")
            lines.extend(f"  - {item}" for item in adjustments)
        return "\n".join(lines)

    def to_mapping(self) -> dict[str, Any]:
        """The ``headroom`` block of ``plan.json`` (schema ``minirew-headroom/1``)."""
        worst = self.worst
        return {
            "schema": SCHEMA,
            "policy": self.policy.to_mapping(),
            "ok": self.ok,
            "worst_case_dbfs": None if worst is None else _round(worst.worst_case_dbfs),
            "margin_db": None if worst is None else _round(worst.margin_db),
            "channels": [budget.to_mapping() for budget in self.channels],
            "warnings": list(self.warnings()),
            "problems": list(self.problems_always),
            "adjustments": [item.to_mapping() for item in self.adjustments],
            "notes": list(self.notes),
        }


def budget_paths(
    paths: Iterable[ChannelPath | Mapping[str, Any]],
    *,
    policy: HeadroomPolicy | None = None,
) -> HeadroomReport:
    """Predict the worst-case level on every output of a signal path.

    The one engine: :func:`budget_from_write_plan`, :func:`budget_from_plan_document` and
    :func:`budget_from_device_config` all normalise into :class:`ChannelPath` and call this.
    """
    policy = policy or HeadroomPolicy()
    given = tuple(
        _normalise_role(
            item if isinstance(item, ChannelPath) else ChannelPath(**dict(item)), policy
        )
        for item in paths
    )
    if not given:
        return HeadroomReport(policy=policy, notes=("no outputs to budget",))
    redirects = tuple(path for path in given if path.redirects_bass)
    receivers = tuple(path for path in given if path.receives_bass_bus)
    notes: list[str] = []
    if redirects and not receivers:
        notes.append(
            f"{len(redirects)} output(s) hand bass to a bus and none is identified as a"
            " subwoofer, so the bus was not summed into anything: pass sub_outputs= (or a"
            " plan that says which output is the sub) to get the sub outputs' numbers"
        )
    if receivers:
        notes.append(
            f"bass bus: {len(redirects)} redirected feed(s) + the sub's own leg"
            + (
                f" + an LFE paid {policy.lfe_correction_db:+.1f} dB of its"
                f" {policy.lfe_offset_db:+.1f} dB offset"
                if any(path.carries_lfe for path in receivers)
                else ", no LFE route"
            )
            + f" land on output {', '.join(str(path.output) for path in receivers)}"
        )
    budgets = tuple(_budget_channel(path, policy, redirects) for path in given)
    report = HeadroomReport(policy=policy, channels=budgets, notes=tuple(notes))
    return replace(report, notes=(*report.notes, *_model_notes(budgets, policy)))


def _model_notes(budgets: Sequence[ChannelBudget], policy: HeadroomPolicy) -> tuple[str, ...]:
    """The two sentences every budget owes: what a sum means, and where the LFE went."""
    notes = [
        f"worst case is the {policy.correlation} sum at {policy.reference_dbfs:+.1f} dBFS per"
        f" source channel; the other model is published with it, and a plan that clears one and"
        " not the other is a plan that works for music and not for a test tone",
    ]
    lfe = [budget for budget in budgets if any(feed.source == "lfe" for feed in budget.feeds)]
    if lfe:
        notes.append(_lfe_note(policy))
    cuts = [budget for budget in budgets if budget.cut_db < 0.0]
    if cuts:
        notes.append(
            "PEQ cuts buy nothing back in a worst case (a -6 dB bell is flat everywhere else):"
            f" {len(cuts)} output(s) sum {min(b.cut_db for b in cuts):.1f} dB of cut and spend"
            f" {max(b.boost_db for b in budgets):.1f} dB of boost"
        )
    return tuple(notes)


def budget_from_write_plan(
    plan: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] = (),
    roles: Mapping[int, str] | None = None,
    names: Mapping[int, str] | None = None,
) -> HeadroomReport:
    """Budget a ``minirew xml write`` plan (see :func:`channel_paths_from_write_plan`)."""
    return budget_paths(
        channel_paths_from_write_plan(
            plan, policy=policy, sub_outputs=sub_outputs, roles=roles, names=names
        ),
        policy=policy,
    )


def budget_from_plan_on_template(
    plan: Any,
    template: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] = (),
) -> HeadroomReport:
    """Budget a write plan as it will read once written onto *template*.

    The one :func:`minirew.minidsp.config_write.write_plan` uses: a preset's outputs the plan
    does not name are still in the signal path, and a budget that ignored them would be
    describing a file nobody is about to load.
    """
    return budget_paths(
        channel_paths_on_template(plan, template, policy=policy, sub_outputs=sub_outputs),
        policy=policy,
    )


def budget_from_plan_document(
    document: Mapping[str, Any], *, policy: HeadroomPolicy | None = None
) -> HeadroomReport:
    """Budget a ``plan.json`` document (see :func:`channel_paths_from_plan_document`)."""
    return budget_paths(channel_paths_from_plan_document(document, policy=policy), policy=policy)


def budget_from_device_config(
    config: Any,
    *,
    policy: HeadroomPolicy | None = None,
    sub_outputs: Sequence[int] | None = None,
) -> HeadroomReport:
    """Budget what a preset actually does (see :func:`channel_paths_from_device_config`)."""
    return budget_paths(
        channel_paths_from_device_config(config, policy=policy, sub_outputs=sub_outputs),
        policy=policy,
    )


def headroom_warnings(
    report: HeadroomReport, *, only: Sequence[int] | None = None
) -> tuple[str, ...]:
    """Alias of :meth:`HeadroomReport.warnings`, spelled for the writer's import list."""
    return report.warnings(only=only)


def headroom_problems(
    report: HeadroomReport, *, only: Sequence[int] | None = None
) -> tuple[str, ...]:
    """Alias of :meth:`HeadroomReport.problems`, spelled for the writer's import list."""
    return report.problems(only=only)
