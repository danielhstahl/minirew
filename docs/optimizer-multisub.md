# Dual-sub consolidation: gain, delay and the joint PEQ

**Scope.** [`src/minirew/optimizer/multisub.py`](../src/minirew/optimizer/multisub.py) is
`mini-lu3.5`: given the same subwoofer measured at several listening positions, solve the
pair's **relative gain** and **relative delay** so the two sum as one virtual subwoofer,
then fit the **joint PEQ** of that merged pair against the user's sub target under the
project's head-room rule. This is minirew's MSO-lite: the decision MultiSub Woofer Optimizer
made on the pinned rig, reproduced from measurements instead of from a vendor's black box.

Everything below is shipped behaviour with shipped numbers. Where a number is a choice rather
than a fact, it says so, and the choice is a knob (§8). The two acceptance bars come from the
ticket: **0.25 ms** of relative delay and **0.5 dB** of relative gain on a room with a known
answer (§3.4), and the **recorded rig's** relative delay and balance on a fixture built to its
numbers (§7).

Read [`docs/optimizer-peq.md`](optimizer-peq.md) for the PEQ engine this hands off to in §4,
[`docs/delay-alignment.md`](delay-alignment.md) §5 (merged subwoofers) for what the answer means
downstream, and [`docs/bass-management.md`](bass-management.md) §4 for where the merged
sub sits in the signal path.

---

## 0. The shape of one call

```python
from minirew.optimizer import consolidate_subs

result = consolidate_subs(measurements)          # a list, or a SyntheticRoom.measurements
result.settings                                  # (gain_db, delay_ms, delay_samples) per sub
result.relative_delay_ms                         # second sub minus first -> delay.SubMerge
result.relative_gain_db                          # the same pair figure, in dB
result.peq                                       # the merged pair's PeqPlan (optimizer-peq.md)
result.cost                                      # evaluations, passes, milliseconds
print(result.summary())
```

The pipeline, in order:

1. **Assemble the stack** (§1). Every sub × every position, complex, on one log band. A sub
   or a position that is missing a cell is refused by name; a repeat is refused.
2. **Score the raw sum** (§2). The objective before anything is applied - the baseline every
   later number is reported against.
3. **Search** (§3). Coarse grid over (relative gain, relative delay), then four shrinking
   refinements; a coordinate sweep instead for three or more subwoofers.
4. **Normalise** to "no boost" (§5). The loudest measured sub becomes the 0 dB / 0 ms
   reference and the group takes a trim, so nothing in the answer is a boost.
5. **Fit the joint PEQ** of the merged pair (§4) against the target shape anchored at the
   pair's own level, inside the head-room rule. `with_peq=False` skips it.
6. **Report** (§5): a table, a JSON block for the plan, and a `SubMerge` for the delay plan.

One call on the recorded rig - two subwoofers, five seats, 70 band points - is
**1061 candidate settings in about 10 ms**, PEQ included (§3.5).

## 1. What a subwoofer measurement is here

`SubMeasurement.parse` accepts, in the order tried,

| given | read as |
| --- | --- |
| `{"sub", "position", "response", "freqs"}` | complex response on its own grid (REW's export shape) |
| `TransferFunction` | magnitude *and* phase, unwrapped before interpolation |
| `ImpulseResponse` | FFT'd here (`ir_to_transfer`, no group delay) |
| complex array + `freqs=` | same as the first row |
| `LmResponse`, or anything with `freqs`/`magnitude_db` | magnitude only (§6) |

and each one is interpolated - real and imaginary parts separately, which is the same phase
continuity the delay-alignment doc insists on - onto the search band
(`band_hz`, default **20-150 Hz**, at `points_per_octave` = 24).

The stack is a `(sub, position, frequency)` complex array with **subs and positions sorted by
name**, so a search cannot depend on the order a caller happened to build its list in.
`SubArray.from_measurements` refuses: an empty list; a sub measured twice at one position
(merge your repeats first); a missing sub × position pair, named; a non-finite response
anywhere in the band; a bare response with no frequency grid. `reference=` naming a sub that
was not measured is refused by `consolidate_subs`.

Names come from the measurement. `minirew.merge` builds positions like `Seat A`, and the
synthetic fixtures use `seat-1..seat-5`; both are just labels - only their distinctness and
their sort order matter.

## 2. The objective

Two subwoofers at different places cannot be *made identical*: at a seat their pressures
arrive with a frequency-dependent relative phase, and no single delay repairs that across a
band. So the objective is not "make them equal". It is the ticket's two goals plus the one
thing that stops them being gamed.

Write `H_s,p(f)` for the measured response of sub `s` at seat `p`, and `H_p(f; g, d)` for the
sum with candidate gains `g` (dB) and delays `d` (ms):

```
H_p(f) = sum_s  H_s,p(f) * 10^(g_s/20) * exp(-2j*pi*f*(d_s + path_delay_s))
L_p(f) = 20*log10|H_p(f)|                       (floored, see 2.3)
```

The path delay of the *measurement itself* is deliberately absent: it is already in
`H_s,p(f)`, which is what makes the answer immune to REW's and the device's delay chips
(§4 of [`docs/delay-alignment.md`](delay-alignment.md)). Adding a relative delay is then a
pure extra phase ramp, which is exactly what a delay block does to a sub output.

    J(g, d) = E(g, d)                       level term      (2.1)
            + variance_weight * V(g, d)     variance term   (2.2)
            + balance_weight  * B(g, d)     balance term    (2.3)

### 2.1 Level: energy against a reachable, candidate-independent ceiling

The naive target - "the flat curve at the level you happened to measure" - is wrong twice
over: it is unreachable in a reflective room, so the search optimises something it can never
get; and it depends on the level, so the answer depends on the sweep. This module aims at a
ceiling built out of the group's own energy instead:

```
A_p(f) = 10*log10( n_subs * mean_s |H_s,p(f)|^2 ) + target_shape(f)
```

Read it as *one virtual sub*: the level each subwoofer would deliver at this seat if each
carried the group's RMS level there and every arrival was in phase. The energy (RMS) mean is
what makes it reachable-by-balance - for two subwoofers the ceiling is `sqrt(2(a^2+b^2))`
against a coherent sum of `a+b`, and those agree only when `a == b`, so an unbalanced pair
is *definitionally* short of its ceiling rather than short of somebody's flat line.

Then

```
E(g, d) = mean over seats and frequencies of ( shape(L_p) - shape(A_p) )^2
```

where `shape(x) = x - mean_f(x)`: each curve's own in-band mean level is removed before
scoring, because the pair's absolute level is an **output trim** and not a sub-to-sub
decision - the same split the PEQ fitter makes with `FitMetrics.trim_hint_db`
([`docs/optimizer-peq.md`](optimizer-peq.md) §5). Without that, a search would trade a
perfectly good phase answer for the fact that the microphone sat closer on one pass. What
the search wanted on the level axis is not lost: it is reported as
`SubConsolidation.pair_trim_db` and folded into `gains_as_cuts_db()` (§5.2).

`target_shape` is the user's target (§8) mean-removed: `None` (default) is flat; a
`TargetCurve` such as `harman_target()`; an array on the band grid; or a single number, which
is flat by definition. The same shape is also what the joint PEQ is fitted against (§4.2).

### 2.2 Variance: position-to-position consistency

```
V(g, d) = mean over frequencies of  var_seats( L_p(f) )
```

This is "the bass is different in every chair" as a number. `variance_weight` (default
**1.0**) is the exchange rate: 1 dB^2 of seat-to-seat spread is worth 1 dB^2 of level error
against the ceiling. Set it to 0 for a purely energy-maximising fit; the recorded rig's answer
moves by fractions of a decibel either way, which is why 1.0 is shipped as a starting
exchange rate rather than a measurement.

`magnitude_spread_db` from `minirew.merge` is reported alongside
(`SubConsolidation.spread_db`, and `max()` as `spread_max_db`) because that is the figure the
delay and plan tables print; `V` itself is the variance, which punishes one bad seat harder.

### 2.3 Balance: what stops one sub doing all the work

The level term alone has a degenerate optimum: mute the awkward subwoofer and the surviving
one is perfectly consistent from seat to seat. So the third term charges for exactly that,

```
B(g, d) = mean over seats and frequencies of  var_subs( 20*log10|H_s,p(f) * w_s| )
```

the variance across the subwoofers' *own* contribution levels with the candidate applied.
`balance_weight` defaults to **1.0**. `SearchOptions(balance_weight=0.0)` turns it off, and
`tests/test_optimizer_multisub.py::TestKnownOptimum` shows the pair then leaning harder on
one cabinet.

### 2.4 Nulls

`L_p(f)` is floored at `null_floor_db` (default **50 dB**) below the loudest reading in the
stack: at 31 Hz a seat in a pressure null reads 40 dB down, and below that the depth is a
measurement of the microphone's position, not of the pair's phase. A room whose deepest
reading is 96 dB down in-band floors at −49.9 dB relative; nothing in the recorded rig's
fixture is deep enough to be floored, and on a real rig the floored cells stop scoring rather
than being dropped (the cell stays in the mean, pinned at the floor). The PEQ has its own, much
stricter null rule (§4.3).

## 3. The search, its bounds and what it costs

### 3.1 Bounds

| bound | default | origin |
| --- | --- | --- |
| relative delay | **+/- 20 ms** | ticket `mini-lu3.5` |
| relative gain | **+/- 12 dB** | ticket `mini-lu3.5`; also `OptimizerLimits.min_gain_db` |

An answer that lands on the edge of the box is the search telling you the box is too small, so
it says so: `notes` gets *"the answer sits on the edge of the search box ... widen it before
trusting this"*. 20 ms is about 7 m of path difference - most real pairs are inside it, and a
cellar sub will not be.

### 3.2 The schedule

For a **pair** (two free axes, since the reference sub's own numbers are dropped by
normalisation, §5.1) the search is:

1. a coarse grid over the whole box, `coarse_delay_step_ms` = `coarse_gain_step_db` = 1 dB/ms
   spaced, clamped to the bounds: **25 x 41 = 1025** points;
2. `refine_passes` = **4** shrinking pattern searches, each `refine_divisions` = **4**
   divisions per axis per pass, starting one step coarse of the incumbent;
3. the best candidate seen at any point, never the last one.

That reaches a final step of 1/4^4 = **0.0039 ms** of delay and **0.0039 dB** of gain -
roughly a fifth of a sample, and two orders of magnitude finer than the ticket's bar.
Total on the recorded rig: **1061 evaluations** - the coarse pass's 1025, plus 36 refinement
candidates - of which the coarse pass is nearly all the time. The schedule stops as soon as a
refinement pass finds nothing better, and `cost.passes` reports what actually ran (4 here, not
the scheduled 5).

For **three or more** subwoofers the full grid is `bound^3` and pointless, so the same
schedule is run as a coordinate sweep: each subwoofer's (gain, delay) pair is searched in
turn against the others, `coordinate_sweeps` = 1 time by default. It is a sweep, not a
guarantee - the pair tolerance does not apply, and the tests hold it to a looser one.

### 3.3 Cost, measured

`SearchCost` is part of the answer, not a debug leftover:

```
cost.evaluations     1061          candidate settings scored
cost.passes          4             coarse + the refinements that paid (of 4 scheduled)
cost.coarse_grid     (25, 41)
cost.band_points     70            20-150 Hz at 24 points/octave
cost.positions       5
cost.subwoofers      2
cost.time_ms         ~10           the whole search; the PEQ stage is separate ([`docs/optimizer-peq.md`](optimizer-peq.md) §6)
cost.final_delay_step_ms  0.00390625
```

Cost scales as `band_points * positions` per evaluation, and with the coarse grid for a pair.
`tests/test_optimizer_multisub.py::test_the_cost_is_reported_and_bounded` fails above
**500 ms** for the fixture, which is the guard that keeps this inside the benchmark job's
budget; a dense grid (`points_per_octave=48`) costs more *time*, not more evaluations, because
the schedule - not the frequency grid - sets the candidate count.

### 3.4 The known-answer bar

`synthetic_sub_room` is the fixture this is measured with: point sources with an inverse
distance, a 6 dB low shelf in each cabinet, the first reflection off the back wall, and a
`1/(50 d^1.3)` diffuse tail. Its `truth_delay_ms` / `truth_gain_db` are computed from the
geometry and `maxwell`'s own convention - the negative arrival time - so the fixture does not
inherit the solver's idea of what the answer should be.

On a matched pair 1.8 m apart with one cabinet 3.2 ms late, the search returns
**−3.332 ms vs a truth of −3.372 ms** (0.04 ms) and **−0.266 dB vs −0.276 dB** (0.01 dB).
The same test runs at −8, −1, +2.5 and +6 ms of mismatch, all inside 0.25 ms, and the gain
inside 0.5 dB: that is the ticket's bar, in `TestKnownOptimum`.

A room where the answer is *not* to be trusted: one listening position leaves `V` inert, so
the search says so in `notes` and leaves the gains alone, and `mean_coherence` is `None`
because coherence needs a second seat.

### 3.5 Determinism

No RNG is used anywhere: the coarse grid, the pattern, the tie-breaks (`<=` on cost, so an
earlier candidate wins) and the float order are all fixed. Two calls return byte-identical
`to_json_dict()`, and reversing the input list changes nothing - both are pinned by tests.
The one number that cannot be pinned is `cost.time_ms`.

## 4. The joint PEQ and the head-room rule

### 4.1 `HeadroomRule`

One object states how far the EQ is allowed to go. Its default **is the recorded rig's rule**,
read out of `tests/fixtures/expected.json` (`expected.mso`, `expected.peq`):

| field | default | where that comes from |
| --- | --- | --- |
| `section_cut_db` | **6.0 dB** | MSO's exported sections are all 6.0 dB deep (`expected.mso.peq_cut_depth_db`) |
| `sections` | **3** | MSO runs 3 sections per sub output (`expected.peq.sub_active_sections`) |
| `allow_boost` | **False** | no boost is recorded anywhere in the export, and `OptimizerLimits.cut_only` |
| `min_section_db` | 0.5 dB | `FitOptions.min_filter_gain_db`: a section smaller than this is not shipped |
| `max_total_cut_db` | 18 dB | 3 x 6 dB |
| `tolerance_db` | 1.0 dB | the fitter stops once the residual is this close |

`to_peq_limits()` maps that onto `PeqLimits` for the sub band: `max_filters=3`,
`min_gain_db=-6`, `gain_hi=0`, `cut_only=True`, `max_total_cut_db=18`, band `20-150 Hz`, and
`max_q=6.0` - a sub's problems are wide, and a Q of 20 in a 20-150 Hz band is a
notch filter pretending to be room correction. `to_fit_options()` passes the section floor
through. `allow_boost=True` exists for rigs that run with head-room to spare; it lifts
`gain_hi` and turns `cut_only` off, nothing else.

### 4.2 What the EQ is fitted against

The merged pair's summed response, against the **target shape anchored at the pair's own
level** - not against §2.1's ceiling, which is deliberately out of reach and would leave a
cut-only EQ with nothing to do. The pair's level is a trim (§2.1), so the anchor is a level:
the fitter is asked to fix the *shape*, and `FitMetrics.trim_hint_db` reports the rest.

Because the response is synthesised from the measurement rather than recorded, the phase is
carried explicitly (`transfer_from_spectrum`) and `minirew.phase.minimum_phase_deg` is not
needed. The merged curve and its 1/6-octave smoothed magnitude are returned as
`SubConsolidation.combined`, `smoothed` and `per_position` so a plot or a report can show
what was fitted.

The plan is an ordinary `PeqPlan` (`docs/optimizer-peq.md` §0), on channel `"Sub (merged)"`,
class `subwoofer`: `plan.filters`, `plan.metrics`, `plan.to_write_plan()` - the table
`minirew xml write` reads, no adapter.

### 4.3 Nulls, again, and differently

The consolidation floor (§2.4) and the PEQ's null policy are different rules for different
purposes: EQ'ing a null is the classic mistake, so `NullPolicy(max_hz=300, max_depth_db=12)`
applies to the EQ and stays with `fit_peq`. The consolidation floor is only about not letting
one dead seat dominate a mean.

### 4.4 Cost of the EQ stage

The PEQ's own budget is documented in [`docs/optimizer-peq.md`](optimizer-peq.md) §6
(default `time_budget_s` 1.5 s, `max_nfev` 600). `HeadroomRule` does not restate it; the
fitter's `within_tolerance` and "the next filter did not pay for itself" notes come through
into `SubConsolidation.notes` verbatim so one summary tells the whole story.

## 5. Reading the answer

### 5.1 The reference row, and why it is zeros

`reference=None` (default) makes the **loudest measured sub** the reference: its row is printed
as 0 dB / 0 ms and every other number is relative to it. Pass `reference="SubBack"` to state
the answer against a specific cabinet instead - same physical solution, different origin.
`relative_gain_db` and `relative_delay_ms` are always the difference between the last and the
first sub in sorted order, and are `None` when there is not exactly a pair.

### 5.2 No boost, ever

The search answers "what is the *difference*". Applying it as a boost to the quieter sub eats
head-room, so the result is renormalised: every gain is shifted down by the maximum, and the
shift is reported as `gain_shift_db` - a **trim on the merged pair**, not a filter.
`gains_as_cuts_db()` gives the table to dial in. The recorded rig needed +4.17 dB of boost on
`SubBack`; the answer is a −4.17 dB cut on `SubFront` and +4.17 dB of trim, which is what the
note in `notes` is about. This is the same head-room discipline as §4.1 and
[`docs/optimizer-peq.md`](optimizer-peq.md) §5.

### 5.3 What goes where downstream

```
result.to_sub_merge()       ->  delay.SubMerge(front, rear, relative_delay_ms)
result.peq.to_write_plan()  ->  the [[channel.peq]] table `minirew xml write` reads
result.gains_as_cuts_db()   ->  output trims for the SPL / trim stage
result.to_json_dict()       ->  "multisub": {...} in the plan JSON
```

`SubMerge` is the contract [`docs/delay-alignment.md`](delay-alignment.md) §5 describes: once a pair
is optimised as one entity, the pair is timed as a unit and neither output is timed off its
own narrow-band IR. `relative_delay_ms` there is defined as **rear minus front**, and
`to_sub_merge` uses the same sign (it defaults front/rear to `SubFront`/`SubBack` if those
names exist in the measurements, otherwise to the first and last sub).

## 6. Refusals, and what is only an estimate

Refused outright, with a `PlanningError`: everything in §1, `band_hz` the wrong way round, a
reference that was not measured, a `target` array that is neither one point nor the band grid,
non-positive steps/weights/divisions in `SearchOptions`, and a `HeadroomRule` with a
non-positive depth or a negative section count.

Known limits, stated rather than hidden:

* **Magnitude-only input is an estimate.** A `LmResponse` (magnitude, no phase) is accepted,
  and then the phase ramp that carries the delay has to be *assumed*, so the delay answer is
  only as good as that assumption. `notes` says "no phase: the delay answer is an estimate";
  the gain answer is unaffected. Give this module a phase-capable response when you have one.
* **The delay answer is band-wide.** A single number cannot align a pair at 25 Hz and 100 Hz
  at the same time when the path difference is more than a wavelength; `SubConsolidation`
  reports the achieved coherence (`minirew.merge.coherence`, `None` for one seat) so a bad
  compromise is visible rather than implied.
* **Position labels are not seats in space.** The stack keys positions by name; the variance
  term only knows they are different. There is no geometry in the objective - the geometry is
  what the measurements already contain.
* **Three or more subwoofers is a sweep** (§3.2), held to a looser tolerance in the tests.

## 7. Worked example: the recorded rig

`tests/test_optimizer_multisub.py::recorded_room` builds a room whose timing and level *are*
the recorded MSO outcome, so the fixture can be checked against the rig without a rig:

| the rig said | the fixture | what the search answered |
| --- | --- | --- |
| first arrivals: `SubBack` 4.6861 ms behind `SubFront` | 4.69 ms of geometry (corner vs front wall) | - |
| MSO's `SubBack` delay **11.78 ms** | +11.78 ms of cabinet/crossover lag in `extra_delay_ms` | **11.332 ms** (0.45 ms) |
| trims −9.30 / −5.09 dB, i.e. `SubFront` **+4.21 dB** too loud | `SubFront` built 4.21 dB hotter | **−4.168 dB** on `SubFront` (0.04 dB) |
| MSO's sections: 3 per output, all 6.0 dB cuts, no boosts | `HeadroomRule.recorded()` | 1 section, −2.9 dB, no boosts |

The sign flip between 4.686 ms and 11.78 ms is the whole reason this module scores the sum
over a band instead of aligning first arrivals: 16.5 ms of low-frequency group delay - the
cabinets' and their crossovers' own lag - sits between those two numbers, and a first-arrival
rule cannot see any of it. The search finds MSO's answer *against* a measurement whose
impulses say otherwise.

The other numbers, on the same call (five seats, 20-150 Hz, 70 points, `harman_target()`):

```
J            43.07 ->  5.05 dB^2
level error   4.67 ->  1.41 dB      against the ceiling of 2.1
spread        3.81 ->  0.88 dB      seat-to-seat
coherence            0.973          achieved, in band
pair trim    +0.16 dB
cost         1061 candidates, 5 passes, ~10 ms
```

J is smaller than the test printout in `optimizer-peq.md` style because the objective here is
per-frequency and the target shape is included; the same call with no target scores 41.98 →
5.29.

## 8. Knobs

### `SearchOptions`

| knob | default | what it does |
| --- | --- | --- |
| `band_hz` | `(20.0, 150.0)` | the band the pair is consolidated over; below the crossover, above the room's floor |
| `points_per_octave` | 24.0 | density of the search grid; more is slower, not more accurate in delay (§3.3) |
| `delay_bound_ms` / `gain_bound_db` | 20.0 / 12.0 | the box (§3.1); an answer on the edge is announced |
| `coarse_delay_step_ms` / `coarse_gain_step_db` | 1.0 / 1.0 | coarse grid spacing |
| `refine_passes` / `refine_divisions` | 4 / 4 | the schedule; final step = coarse / divisions**passes |
| `coordinate_sweeps` | 1 | extra sweeps for 3+ subwoofers |
| `variance_weight` | 1.0 | what 1 dB^2 of seat-to-seat spread is worth (§2.2) |
| `balance_weight` | 1.0 | what 1 dB^2 of sub-to-sub imbalance is worth (§2.3); 0 turns it off |
| `null_floor_db` | 50.0 | how far below the loudest reading a cell has to be to stop scoring (§2.4) |
| `sample_rate_hz` | 48000 | what `delay_samples` is quantised to |
| `target` | `None` | the target shape, for the level term and the joint PEQ (§4.2) |

### `HeadroomRule` and `consolidate_subs`

| knob | default | what it does |
| --- | --- | --- |
| `section_cut_db`, `sections`, `allow_boost`, `min_section_db`, `max_total_cut_db`, `tolerance_db` | §4.1 | how far the joint PEQ may go |
| `band_hz=` | `SearchOptions` default | overrides the search band |
| `reference=` | loudest sub | which sub's row is the 0 dB / 0 ms origin |
| `headroom=None` | `HeadroomRule.recorded()` | pass a rule to fit the PEQ with something else |
| `with_peq=False` | fit it | skip the PEQ stage (§0) |

## 9. What this is not

* **Not MSO.** It solves one pair's gain and delay and one joint EQ - the ticket's word is
  *lite*. No polarity search (polarity is a sign flip on the gain, and `gain_bound_db` covers
  it), no per-seat optimisation windows, no loudness-management, no filter count search beyond
  the head-room rule, and no re-measure-and-iterate loop.
* **Not a crossover designer.** The merged pair is EQ'd inside `band_hz`; the LR4 at 100 Hz and
  its slope live in the XML and in `docs/bass-management.md`.
* **Not the trim solver.** SPL calibration (`spl.py`) still owns absolute levels. `pair_trim_db`
  is what this module *wishes* for, expressed as a trim; nobody writes it silently.
* **Not a measurement tool.** No sweeping, no windowing, no averaging of repeats - see §1.

## 10. Where these numbers are pinned

| claim | test |
| --- | --- |
| 0.25 ms and 0.5 dB on a room with a known answer | `TestKnownOptimum::test_relative_delay_and_gain_are_recovered`, `test_the_recovery_holds_across_delays_inside_the_bound` |
| the recorded rig's 11.78 ms and −4.21 dB | `TestRecordedPair::test_the_search_reproduces_the_recorded_relative_delay`, `..._relative_gain`, `test_the_fixture_reproduces_the_recorded_first_arrival_difference` |
| the head-room rule is the recorded one, and the PEQ obeys it | `test_the_headroom_rule_is_the_recorded_one`, `test_the_joint_peq_obeys_the_headroom_rule` |
| the three terms of §2, and what each one is for | `TestObjective`, `test_the_balance_term_is_what_stops_one_sub_doing_all_the_work`, `test_a_level_offset_does_not_move_the_scored_shape` |
| bounds, and the note when an answer hits one | `test_the_answer_respects_the_ticket_bounds`, `test_an_answer_on_the_bound_says_so` |
| determinism, cost and the benchmark guard | `TestSearchIsDeterministicAndCostsWhatItSays` |
| §1's accepted inputs and refusals, by name | `TestInputs` |
| §5's forms: no-boost table, JSON block, `SubMerge` | `TestResult`, `test_the_answer_hands_the_delay_plan_a_sub_merge` |
| the fixture's truth comes from geometry, not from the solver | `TestSyntheticRoom` |

Run: `.venv/bin/python -m pytest tests/test_optimizer_multisub.py -q` (62 tests).
