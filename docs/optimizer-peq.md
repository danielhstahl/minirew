# The PEQ fitter: turning a measured curve into biquads

**Scope.** [`src/minirew/optimizer/peq.py`](../src/minirew/optimizer/peq.py) is the
constrained single-channel PEQ fitter (ticket `mini-lu3.3`).  It takes one measured magnitude
curve, aims it at a target - flat, a shaped curve, or the house curve from
[`docs/target-curves.md`](target-curves.md) - and answers with the peaking biquads that
[`src/minirew/minidsp/`](../src/minirew/minidsp) can put into a Flex HT preset
([`docs/minidsp-xml.md`](minidsp-xml.md) §6.3, and the writer's policy in
[ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md)), together with every number
that explains the answer.  It is a *fitting* engine, not an interactive REW: the measurement
is somebody else's job ([`impulse.py`](../src/minirew/impulse.py),
[`transfer.py`](../src/minirew/transfer.py)), and so is the writing.

Everything below is shipped behaviour with shipped numbers.  Where a number is a choice
rather than a fact, it says so, and the choice is a knob.

---

## 0. The shape of one fit

```python
from minirew.optimizer import fit_peq

plan = fit_peq("FRONT L", measured_db, target, freqs=grid)   # or a TransferFunction, or 0 dB
plan.channel, plan.channel_class    # "FRONT L", "satellite"
plan.filters                        # tuple[PeqFilter, ...] - inside the limits, always
plan.metrics.rms_after_db           # what it achieved
plan.notes                          # plain English about every decision the loop made
plan.to_write_plan()                # the table `minirew xml write` reads
```

The pipeline, in order:

1. **Coerce the input.** A `TransferFunction`, a `(freqs, db)` pair, or a bare array plus
   `freqs=`.  Fewer than four points is refused: there is nothing to fit.
2. **Smooth** to 1/6 octave (`FitOptions.smoothing`) - the same convention the target curves
   use, and the reason the fitter is not chasing a 2 cm microphone difference.
3. **Aim.** The target is a level (a number, or a `ChannelTarget`'s SPL), a curve (an array on
   the same grid, or a `TargetCurve` like `harman_target()`), or a whole `TargetSet`
   assignment - which also carries the channel class, and with it the band and the policy.
4. **Residual** `measured - aim` over the fit band, then **take the level out** as a trim hint
   (§5).  A residual that starts out hopeless is refused rather than fitted (§7).
5. **Fit** (§6): detect → greedy select → joint refine → finalise.
6. **Report** a `PeqPlan`: the filters, the predicted curves, `FitMetrics`, the notes.  The
   plan is checked against the limits on the way out (`PeqLimits.assert_valid`), so a plan
   that broke a bound could not be returned even if the fitter had wanted one.

---

## 1. The response model, and why it is the device's model

One filter is one **RBJ peaking biquad**, and the fitter's idea of what that filter does is
literally the codec that writes it:

```python
PeqFilter(120.0, 2.5, -6.0).to_biquad()      # the device's five words for it
eq_curve_db(freqs, filters)                                   # a chain -> the sum in dB
```

Every filter in a plan can produce its own device words - `PeqFilter.to_biquad()` is
`minidsp.biquads.peaking`, the same call `minirew xml write` uses to fill a slot - and
`eq_curve_db` evaluates `H(z) = (b0 + b1·z⁻¹ + b2·z⁻²) / (1 + a1·z⁻¹ + a2·z⁻²)` for each of
those sections at the requested frequencies and adds the result in dB.  The
suite pins the equivalence instead of trusting the intention: for a four-filter chain,
`eq_curve_db` and `bq.response([bq.peaking(...)], f).magnitude_db` agree to better than
`1e-6` dB (`test_the_curve_is_the_device_codec_exactly`).

That identity is the reason the model lives here rather than in an abstract filter class.  If
the curve the fitter optimised were a textbook RBJ and the codec's were the device's, every
filter would land in the preset slightly wrong, and "slightly" in biquad coefficients is a
group-delay-sized surprise at low frequencies.  Two consequences are worth stating:

* **The sample rate is the device's.** `PeqLimits.sample_rate_hz` is 48 kHz - the Flex HT's
  only rate, proved from the delay words in the vendor file (`docs/minidsp-xml.md` §4) - and
  it is a parameter of every design call, because a biquad designed at one rate is not the
  same filter at another.  The rate travels with the plan (`PeqLimits`), not with the grid it
  was evaluated on.
* **`gain_db` means gain at the centre frequency, exactly** - the codec normalises so
  `|H(f0)| == gain_db` (proved against the vendor's `dec` text in `docs/minidsp-xml.md`
  §6.3).  Q changes the width and nothing else, so a candidate's Q is a statement about how
  wide the feature is, which is where it comes from (§6).

The curve of a chain is the sum in dB of the curves of its filters - exact for cascaded
biquads in the magnitude-only sense this whole tool works in.  Phase is not modelled because
the box stores coefficients and nobody is asking for a phase target.

---

## 2. The objective, and what each weight is worth

The fitter minimises one scalar, `J`, in dB²:

```
J(params) = mse_w( residual + EQ(params) )              the fit
          + boost_penalty    * Σ max(0, g_k)²           boost is not free
          + headroom_penalty * max(0, boost - budget)²  nor is going over budget
          + count_penalty    * K                        a filter slot costs something
```

with `boost = Σ max(0, g_k)`, and the report gives the two ends separately
(`FitMetrics.cost_before`, `cost_after`) so a plan can be argued about in the units it was
chosen in.  The shipped weights, and what each one is *for*:

* **`mse_w`** is the weighted mean square of the residual with the EQ in the path.  A plain
  mean over a log-spaced grid already weights each octave equally, which is what a listener -
  and REW's own plot - do; the weights then modify that (§4).
* **`boost_penalty = 0.05`** says 1 dB of boost is worth what 0.22 dB of RMS error is worth.
  Deliberately mild: its job is to make the engine prefer the cut when a cut and a boost would
  do the same job, not to refuse boost the budget already allows.
* **`headroom_penalty = 16`** is the hard one: 1 dB over budget costs 16 dB², more than any
  single feature in a room is worth, so the solver virtually never asks.  "Virtually" is not a
  guarantee, which is why §6 ends with a projection that cannot be argued with.
* **`count_penalty_db2 = 0.1`** is what stops filter soup: a filter must buy more than
  0.1 dB² of mean square - roughly "a third of a dB" at the residual a real room leaves.  It
  is a *discrete* term, so it cannot go inside a continuous least-squares problem; it lives in
  the selection loop, where every candidate has to beat the current answer by more than it
  costs.

`least_squares` is handed a residual vector whose rows are the weighted error plus one row per
penalty, each scaled by `sqrt(M)` (M = grid points) so that `Σr² == M · (J - count_penalty·K)`.
Without that scaling the solver's trade-off between fitting and buying boost would depend on
the grid density: `points_per_octave` would change which filters you got, which is an absurd
way to leave a tuning.

**The tolerance stop is not the objective.** The loop stops early when the answer is already
close enough, and "close enough" is two tests, not one:

```
weighted RMS ≤ tolerance_db   AND   worst 1/6-octave band ≤ tolerance_db
```

The band test exists because a log-spaced RMS dilutes a narrow feature across eight octaves:
a 6 dB bump at 120 Hz in a 20 Hz-8 kHz band is only ~1.2 dB of RMS (§8), so an RMS-only stop
would declare that curve "within the 1.5 dB tolerance" and hand back no filters - a report
saying *done* about the one thing the operator could hear.  Bands are weighted, so a
suppressed null drags its own band far less than a room mode does (§4).

---

## 3. Two authorities: what the box allows, and what this project ships

`PeqLimits` keeps two kinds of bound in separate fields, and a filter is legal only if it
satisfies **both**.  That separation is the reason `reject_reason` asks the device first.

| field | authority | shipped value | what it stops |
| --- | --- | --- | --- |
| `device` (`OptimizerLimits`) | the box | 20 Hz-8 kHz, ±12 dB, Q ≤ 20, 10 slots, `gain_step 0.5` | anything the preset writer would refuse or clamp |
| `band_hz` | policy, per channel class | satellite 20-20k, sub 10-200 Hz | equalising outside a channel's range |
| `fit_band_hz` | the two, intersected, then narrowed to what was measured | satellite 20-8 kHz | fitting data that does not exist |
| `max_filters` | policy, capped by the device | 10 | filter soup |
| `min_q` / `max_q` | policy | 0.1 / **10** | notches - see below |
| `min_gain_db` / `max_gain_db` | policy ∩ device | ±12 dB | one filter doing all the damage |
| `max_total_gain_db` | policy | 18 dB | the summed boost - the headroom budget (§5) |
| `max_total_cut_db` | policy | 36 dB | a wall of cuts that is really a level problem |
| `cut_only` | policy | **true** | any boost, anywhere (§5) |
| `tolerance_db` | policy | 1.5 dB | the stop test (§2) |
| `give_up_beyond_db` | policy | 18 dB | fitting a band that needs a placement visit (§7) |
| `time_budget_s` | policy | 1.5 s per channel | one channel overrunning the plan |

Three of those rows are choices rather than copies of the config file:

* **`max_q` is 10 where the device allows 20.** Above about Q 10 a peaking filter is a notch,
  and a notch is a fix for a measurement artefact, not for a room.  `POLICY_MAX_Q = 10` says
  that once, and `from_config` applies `min(config.max_q, POLICY_MAX_Q)` - an explicit
  `max_q=` in a call overrides both, on purpose.
* **`max_filters` cannot be argued up.** `min(asked, device.max_filters_per_output)`: ten
  slots is ten slots, and a config that asks the fitter for twelve would be silently ignored
  by the box, which is worse than an error.
* **`fit_band_hz` never exceeds what was measured.** A satellite measured to 8 kHz has no data
  above it; extrapolating a target into that gap would have the engine "fix" nothing and then
  report the gap as a residual.

Everything out of the fitter passes `PeqLimits.assert_valid`, whose per-filter checks are the
same ones the XML writer makes (`minirew xml write` re-checks its own bounds and clamps gains
with a warning - §14 of `docs/minidsp-xml.md`).  Two independent guards is the point: the
fitter refusing to emit something is not evidence that the writer would have accepted it.

---

## 4. What counts as a null, and what changes because of it

A dip in a response is one of two things: a mode that EQ can move, or destructive interference
between the direct sound and a boundary - a **null**.  Only the first is this channel's
problem.  A filter that cuts 15 dB at 2 kHz to fill a null spends two slots, adds group delay
exactly where the ear is most sensitive, and still leaves a null a centimetre away: the rule
below is the engine being told which dips do not count.

```python
NullPolicy(max_hz=300.0, max_depth_db=12.0, min_prominence_db=1.0, weight=0.1)
```

* a dip whose **prominence** is under `min_prominence_db` is not offered as a candidate at all
  (it is a ripple, not a feature);
* a dip **above `max_hz`** (300 Hz: below that, room modes are broad and real) is a null;
* a dip **deeper than `max_depth_db`** (12 dB, wherever it sits - that is the crossover, the
  microphone's position, or a boundary effect EQ does not fix) is a null too.

Two things follow, and they are different on purpose:

1. **It is not boosted.** A null candidate is never offered, so no filter spends headroom on
   it.  This is the `is_null(frequency, depth)` test in the candidate pass.
2. **It barely counts.** The residual over the dip's footprint is discounted to
   `weight` × (0.1 by default) in `mse_w`, so the objective stops paying for filters whose
   only job is standing next to it.  Only the *deep* dips get this (`is_deep`): discounting
   every dip above 300 Hz would throw away most of the treble, and a 2 dB dip is still worth
   fixing by cutting the peaks around it.

When the rule fires, the plan says so, because a report that silently ignores 15 dB of your
measurement is a report you cannot trust:

```
'null rule: 3 dip(s) deeper than 12 dB discounted to 0.1x'
```

`NullPolicy(max_hz=20_000, max_depth_db=120)` turns the rule off for an experiment; the tests
use exactly that spelling (`NO_NULLS`) when they want the raw curve.

---

## 5. Two budgets the fitter respects: level and headroom

**Level is a trim, not a filter.** The in-band mean of the residual is taken out before
fitting and reported as `FitMetrics.trim_hint_db`:

```
'channel is -2.3 dB off the target level: that is an output trim, not something PEQ can fix'
```

Ten narrow filters chasing a flat offset would spend the whole budget, add delay everywhere,
and still leave the channel the wrong loudness - because a *flat* offset is not something a
peaking filter can produce.  (`FitOptions.level_as_trim = False` keeps the offset in the
residual, which is what a benchmark of the raw solver wants; then a channel 5 dB hot has a
5 dB `rms_before_db` and has to earn it back with cuts.)

**Headroom is the reason `cut_only` ships on.** The device's own budget is
`max_total_gain_db` (18 dB summed per output); positive gain eats amplifier headroom and the
Flex HT's own limiter is downstream of the EQ, so a boost is a real cost, not a rounding
error.  The shipped policy takes that literally: `cut_only = True` means `gain_hi = 0`, no
candidate is ever a boost, and `headroom_margin_db == boost_budget_db` on every plan.  With
`cut_only = False` the budget is enforced in four places, and the fourth is the one that
matters:

1. **Candidate pass:** no boost is offered once `boost_budget_db - Σ boost` is under
   `min_filter_gain_db`.  A dip with no budget left for it is simply not a candidate.
2. **Objective:** `boost_penalty` makes a boost cost residual error even *inside* the budget,
   and `headroom_penalty` makes going over it absurd.
3. **Per-filter clamp:** a boost is clipped to the remaining budget when it is created.
4. **Final projection** (`finalize`): whatever survived the solver is scaled so the summed
   boost fits the budget and the summed cut fits `max_total_cut_db`.  This is arithmetic on
   the emitted numbers, not a preference, so the report cannot disagree with the plan.

`FitMetrics` then states the accounting: `total_boost_db` (Σ positive gain), `total_cut_db`,
`boost_budget_db`, `headroom_margin_db = budget - spent`, and `spends_headroom`.  A plan that
spent boost says so in a field a report can sort by.

---

## 6. The search, and the guarantees at the end of it

Full joint optimisation of `(frequency, Q, gain)` for up to ten filters is a 30-dimensional
non-convex problem; the fitter does not try.  It runs the two-stage scheme every room needs and
every room survives: **greedy selection** to find which features deserve a filter, then **one
joint refinement** of everything it chose.

**Candidate detection.** `scipy.signal.peak_prominences` on the residual - once for the peaks
(cuts) and once for the inverted curve (the valleys that are not nulls, §4).  A candidate is:

* **frequency**: the extremum;
* **gain**: what cancels the error *at that point*, clipped to the per-filter and budget
  bounds - not the prominence, which would overshoot by however deep the neighbouring dips are
  and make the first refit undo it;
* **Q**: from the feature's half-prominence *width*, `Q = f0 / (f_hi - f_lo)`, clamped to
  [`min_q`, `max_q`] and falling back to `default_q = 2` when the feature is too wide to
  measure.  A modal bump comes out Q 3-5 and a broad shelf-out tilt comes out Q 0.5, which is
  the right answer and costs no tuning;
* **claim**: the prominence, which is what orders the candidates (strongest first) and what the
  null rule is measured against.

Two guards keep the candidate list honest: extrema closer than a 1/6-octave band on the grid
are one feature (`points_per_octave` decides the distance, since the residual arrives smoothed
at 1/6 octave), and a candidate within `min_separation_octaves` (⅓) of an already-accepted
filter **of the same kind** is dropped.  "Same kind" is tracked as the *intent* each accepted
filter was bought for, not its refined gain: a boost the solver trimmed to −0.1 dB was still
bought as a boost, and must not invite a second one on top of it.  Without that, one
1/6-octave wiggle eats two slots and the preset gets two +3 dB boosts at 63.6 and 63.7 Hz.

**Selection round.** While the answer is not close enough (§2) and slots remain: score up to
`candidates_per_round = 6` candidates, each as *current answer + that one filter*, refined
cheaply (`trial_nfev = 120`, older filters frozen so a promising candidate cannot rewrite
history) and scored with the full `J` including the slot penalty.  Accept the best *only if it
pays*: `J(new) < J(current)`.  The loop ends on the first of five exits, and each one is
reported in `notes`:

```
'residual within the 1.5 dB target tolerance (worst 1/6-octave band 0.56 dB)'
'the next filter did not pay for itself (J 8.144 vs 8.079 dB²)'
'stopped at the headroom budget of 6 dB; the remaining dips would have needed boost …'
'no candidate left inside the band and the null rule'
'time budget spent after 4 filter(s); the greedy answer stands'
```

**Final refinement.** All accepted filters at once - 3K free parameters, bounds only
(`row_bounds`), `max_nfev = 600`, `method="trf"` with numerical derivatives.  It is kept only if `J` did not get worse, and the plan's `method`
records which of the two you are looking at: `greedy` or `greedy+refined`.  The refinement is
where adjacent features stop fighting each other; without it a plan measures 0.5-1 dB worse.

**`finalize`: the last word, in a fixed order.**

1. clamp every parameter into the limits (§3);
2. round - 0.01 Hz, Q to 0.001, gain to 0.01 dB (finer than the device's 0.5 dB step, so the
   writer's rounding cannot turn a 0.49 dB filter into a 0 dB one);
3. project the summed budgets (§5) - deliberately *after* rounding, because the sums it
   enforces are the sums the report publishes, and rounding a projected set would put them
   back over the line it just brought them inside;
4. drop any filter under `min_filter_gain_db` (the refinement is free to zero a filter the
   greedy stage committed to; keeping it would waste the slot);
5. fold any filter that landed within `min_separation_octaves` of a stronger one of the same
   kind into it - the weaker gain is *added*, not thrown away, and the slot is freed.

Then `assert_valid`.  A `PeqPlan`'s filters are inside `PeqLimits` by construction, and the plan also carries
`to_write_plan()`: the `[[channel]]` table (PEQ rows plus the trim hint, rounded the way the
writer rounds) that `minirew xml write` reads.  The test suite tries to break the guarantee on
purpose (`test_a_hundred_random_channels_never_escape_the_limits`:
100 deterministic rooms, boost allowed, tight budgets, and `assert_valid` on every answer).

---

## 7. Refusals, and what happens when part of the engine fails

**A fit can be refused, and that is an answer.** If the residual starts out worse than
`give_up_beyond_db` (18 dB, `max_target_error_db` in the config), the engine returns an empty
plan and says why:

```
'refused: the band starts out 21.4 dB off target, past max_target_error_db (18 dB);
 fix the level or the crossover before asking for filters'
```

Those are placement, gain-structure or crossover problems - PEQ makes them worse.  The channel
still gets a complete report (`method = "refused"`, real `rms_before_db`), so a plan can print
the reason instead of a blank line.  `FitOptions.refuse_far_off_target = False` turns it off
for the case where you want filters anyway.

**The greedy answer is the fallback for everything that can fail downstream.**

| failure | what happens |
| --- | --- |
| `least_squares` raises (bad bounds, a solver error, a NaN objective) | the refinement is skipped, `method` stays `greedy`, note `'refinement did not run (…); kept the greedy answer'` |
| a *trial* refinement raises | that candidate is scored as detected, so a broken solver costs quality, never a plan |
| the wall-clock budget runs out mid-round | the round is abandoned, the answer so far stands, note `'time budget spent after N filter(s)…'` |
| the budget runs out before anything was chosen | empty plan, note `'no time budget left before the fit; the channel gets no filters'` |
| the refinement is switched off (`refine=False`) | `method = "greedy"`, the same guarantee, ~10× cheaper |
| `least_squares` is missing entirely | the module does not import: `minirew.optimizer` is unavailable, and callers see an `ImportError`, not a silent downgrade |

Every one of those paths returns a filter set that satisfies `assert_valid`.  A PEQ plan is
never "partial": either the filters are inside the limits or there are no filters.

---

## 8. Worked example: a room with a 6 dB bump at 120 Hz

The ticket's example, run with the shipped config and nothing overridden - the code, then the
output the code actually produced:

```python
import numpy as np
from minirew.optimizer import fit_peq, eq_curve_db

grid = np.geomspace(20.0, 20_000.0, 1_500)
measured = eq_curve_db(grid, [(120.0, 2.5, 6.0)])     # one 6 dB modal bump, nothing else
plan = fit_peq("FRONT L", measured, None, freqs=grid) # flat target, shipped defaults
```

One filter comes out:

```
119.99 Hz   Q 3.183   -5.61 dB   (cut)
```

and the report is:

| | before | after |
| --- | --- | --- |
| RMS error, flat average | 1.23 dB | 0.49 dB |
| **worst 1/6-octave band** | **5.13 dB** | **0.56 dB** |
| worst point | 5.26 dB | 0.56 dB |
| objective `J` | 1.517 dB² | 0.336 dB² |
| filters | 0 | 1 of 10 |

```
method='greedy+refined'  iterations=4  evaluations=46  time_ms=4.9  within_tolerance=True
notes=('residual within the 1.5 dB target tolerance (worst 1/6-octave band 0.56 dB)',)
trim_hint_db=+0.56   total_cut_db=-5.61   total_boost_db=0.0   headroom_margin_db=0.0
```

Read in order, that is a whole story about the design:

* **The RMS alone would have quit.** `rms_before_db` is 1.23 dB - already under the 1.5 dB
  tolerance - because a one-octave bump is a ninth of an eight-octave band on a log grid.
  The *band* error, 5.13 dB, is what made the engine fit it (§2).  This exact curve is the
  reason that test exists.
* **The frequency and Q came from the curve, not from a grid of guesses**: the extremum at
  120.0 Hz, a Q of 3.183 from the feature's own half-prominence width (the injected filter was
  Q 2.5, and the smoothed version of it is slightly narrower than what created it).
* **The gain is not −6.00 dB**, it is −5.61: the greedy stage asked for what cancels the
  residual at the peak after the level trim (+0.56 dB of the bump is a level effect across the
  band, so it is a trim, not a filter), and the refinement then traded 0.4 dB of depth for a
  slightly better fit over the whole band.  `cost_after` 0.336 dB² is the number that decision
  was made on.
* **It stopped after one filter because it was done**, not because it ran out: the note says the
  tolerance was met.  Four refinement iterations, 46 cost evaluations, 4.9 ms.
* **Nothing spent headroom**: `total_boost_db = 0`, `headroom_margin_db = 0` because the shipped
  `cut_only` policy sets the boost budget to zero, so a cut was the only legal answer - and
  the only correct one.

The same curve with a sub band (`PeqLimits.default("subwoofer")`) and with boost allowed puts
the correction in the same place; the difference shows up in `headroom_margin_db`, which is the
field a report sorts by when someone asks "what did this cost the amplifier".

---

## 9. Knobs

Two objects, both plain frozen dataclasses, both fully documented at their definition.
`PeqLimits` is *what a legal filter must satisfy*; `FitOptions` is *how hard to work*.  Nothing
in `FitOptions` can make an illegal plan, which is the property the guarantee rests on.

### From the config file

`[optimizer]` in [`configs/minirew.example.toml`](../configs/minirew.example.toml) is the
device's bounds plus the policy, and `AppConfig().optimizer` is what
`PeqLimits.from_config` reads:

| config key | default | becomes |
| --- | --- | --- |
| `min_frequency_hz` / `max_frequency_hz` | 20 / 8000 | the device's frequency range, i.e. `fit_band_hz` |
| `min_gain_db` / `max_gain_db` | ±12 | per-filter gain bounds |
| `min_q` / `max_q` | 0.1 / 20 | Q bounds - `max_q` is then capped by `POLICY_MAX_Q = 10` |
| `max_filters_per_output` | 10 | `max_filters` |
| `max_total_gain_db` | 18 | the headroom budget (ignored when `cut_only`) |
| `max_total_cut_db` | 36 | the summed-cut budget |
| `cut_only` | **true** | no boost, ever |
| `satellite_band_hz` / `subwoofer_band_hz` | 20-20k / 10-200 | the band per channel class |
| `target_tolerance_db` | 1.5 | the stop test (§2) |
| `max_target_error_db` | 18 | the refusal threshold (§7) |
| `null_max_hz` / `null_max_depth_db` | 300 / 12 | the null rule (§4) |
| `time_budget_s` | 1.5 | one channel's fit wall-clock (§7) |

```python
from minirew.config import AppConfig
from minirew.optimizer import PeqLimits, fit_peq

config = AppConfig()                                   # the shipped defaults, or your file
limits = PeqLimits.from_config(config, channel_class="subwoofer")
plan = fit_peq("SUB FRONT", measured, freqs=grid, limits=limits)
```

`fit_peq` with no `limits=` falls back to `PeqLimits.default(...)`, whose numbers are the
shipped config's, so the common path is one call with no arguments to explain.
A keyword override beats the config, and `PeqLimits.default("satellite", cut_only=False)` is
the spelling tests and one-off experiments use.

### `FitOptions`

| field | default | what it changes |
| --- | --- | --- |
| `smoothing` | `"1/6"` | input smoothing; `None` fits the raw curve |
| `points_per_octave` | 24 | fit-grid density (also what "1/6-octave apart" means in samples) |
| `min_filter_gain_db` | 0.5 | a filter worth less than this does not get a slot |
| `candidates_per_round` | 6 | how many candidates each round scores before picking |
| `min_separation_octaves` | 1/3 | two same-kind filters closer than this are one feature |
| `default_q` | 2.0 | Q for a feature too wide to measure |
| `boost_penalty` | 0.05 | what 1 dB² of boost costs, in dB² of residual (§2) |
| `headroom_penalty` | 16 | what 1 dB² over the boost budget costs |
| `count_penalty_db2` | 0.1 | what one filter slot costs |
| `refine` | true | run the joint refinement at all (§7) |
| `trial_nfev` / `max_nfev` | 120 / 600 | solver effort per trial / per full refinement |
| `time_budget_s` | `None` → limits | per-channel wall clock; `≤ 0` means unbounded |
| `level_as_trim` | true | treat the in-band mean as a trim (§5) |
| `refuse_far_off_target` | true | refuse instead of fitting a hopeless band (§7) |

The wall-clock budget is per channel, and `fit_plan` also gives the whole plan a deadline: each
channel's own budget is clipped to the time left, so a seven-channel plan cannot silently turn
1.5 s into 10.5 s.

---

## 10. What this is not

Stated plainly, because a fitter that surprises you about its scope is worse than a slow one.

* **Magnitude only.** No phase, no group delay, no minimum-phase assumption.  The box stores
  biquad coefficients and the measurement is a magnitude curve; time alignment is a different
  ticket and a different file ([`docs/delay-alignment.md`](delay-alignment.md)).
* **One channel at a time.** `fit_plan` fits N channels, but each fit sees only its own curve:
  no shared-sub optimization, no interaction between a sub and the satellite it hands over to.
  Bass management is the crossover's business, and the crossover is not designed here.
* **Peaking filters only.** No highpass, lowpass or shelf is ever emitted - the device's
  `filter_kinds` includes them, and the writer will happily write them, but this fitter designs
  `PK` and nothing else.  A high-pass is what a *high-pass* is for: protection, not correction.
* **Greedy, not global.** Two stages, not a global search.  A room whose best answer is a pair
  of filters neither of which helps on its own is a room this fitter misses; the refinement
  recovers some of that and the candidates-per-round budget is where you would spend more time
  if you wanted to look harder.
* **Garbage in.** A noisy sweep, a mis-levelled microphone or a null at the seating position
  produces a plan that fits the noise.  The null rule, the refusal threshold and the trim hint
  are the three defences; none of them is a replacement for a good measurement.
* **No write, no verify against the box.** `minirew xml write` takes the plan and the writer
  re-checks it; nothing here talks to hardware.

---

## 11. Where these numbers are pinned

* [`tests/test_optimizer_peq.py`](../tests/test_optimizer_peq.py) is the other half of this
  document: the response model against the device codec, the objective against the formula in
  §2, every bound in §3 asserted on real fits, the null rule, the headroom accounting, the
  refusal and fallback paths, and the inversion of a known synthetic filter chain.
* [`tests/test_benchmarks.py`](../tests/test_benchmarks.py) and the `peq_optimiser_iteration`
  case in [`scripts/benchmark/run_benchmarks.py`](../scripts/benchmark/run_benchmarks.py)
  time one full fit of the benchmark rig's own response against the house curve (six filters,
  3.41 → 2.71 dB RMS in about 250 ms), and `scripts/ci/bench.sh --compare` fails a commit that
  makes it more than 20 % slower.
* `make bench` / `make test` / `make lint` are the three jobs the CI runs; the benchmark case
  is the reason "the fit got 3× slower" is a red X rather than a surprise found in a run
  directory.

Related documents: [`target-curves.md`](target-curves.md) (what the aim is),
[`minidsp-xml.md`](minidsp-xml.md) §6.3 and §14 (the biquad codec and the writer's policy),
[`delay-alignment.md`](delay-alignment.md) (the stage that runs before this one),
[ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md) (why a plan, and not a preset, is
the boundary between this module and the device).
