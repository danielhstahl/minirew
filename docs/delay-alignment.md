# Time alignment: turning impulse responses into device delays

**Scope.** [`src/minirew/delay.py`](../src/minirew/delay.py) is the REW *Delay* panel: it
takes the impulse responses a run measured, decides where each one starts, converts that
into the positive per-output delay a Flex HT can store, and reports the IR levels the gain
step cross-checks against. Ticket `mini-lu3.2`; the acquisition side (sweep → IR) is
[`src/minirew/impulse.py`](../src/minirew/impulse.py) and the numbers it has to reproduce
are in [`tests/fixtures/expected.json`](../tests/fixtures/expected.json)
(`expected.time_alignment`, transcribed in
[`tests/fixtures/README.md`](../tests/fixtures/README.md)).

Everything here is a **convention**, not a discovery: a deconvolved sweep is a wavelet, not a
delta, so "the time of arrival" is whatever rule you agree to use — as long as you use the
same rule the recorded numbers were made with, and you use it *identically on every
channel*. That last clause is the whole game: a bias that is the same everywhere cancels in
the relative delay, and a bias that varies per channel is an error no amount of care later
can undo.

```bash
make quick            # tests/test_delay.py runs in the normal suite
.venv/bin/python -m pytest tests/test_delay.py -q     # 73 tests, no hardware
```

## 1. The recorded target

The vendored rig (one real 5.2 Flex HT, REW time alignment against the left channel, subs
merged in MSO) recorded these offsets and delays:

| channel | measured offset vs L (ms) | **device delay (ms)** | samples @48k |
| --- | --- | --- | --- |
| L (reference) | 0.0 | **12.0** | 576 |
| R | +0.3 | **12.3** | 590 |
| C | −0.6475 | **11.3525** | 545 |
| SL | −2.3968 | **9.6032** | 461 |
| SR | −1.9335 | **10.0665** | 483 |
| SubFront | −1.9887 raw, **−10.6613** after MSO merged the pair | **1.3387** | 64 |
| SubBack | −6.6748 raw | **13.1187** | 630 |

Two rules produce every number in the third column, and both are implemented in
`extract_delays`:

```text
delays[c]    = headroom + offset[c]                     for the five satellites
SubFront     = headroom + post_mso_sub_offset           (the pair, re-measured as one)
SubBack      = SubFront + mso_subback_delay             (11.78 ms, MSO's own number)
```

`tests/test_delay.py::TestRecordedTimeAlignment` synthesises that rig's IRs from the
recorded offsets and levels and asserts all seven delays to **0.1 ms**, the whole-sample
delays to ±1 sample, and the relative IR levels against the recorded SPL trims.

## 2. Where an IR starts (`ir_start`)

| mode | what it does | bias | use it for |
| --- | --- | --- | --- |
| `threshold` (REW's *find IR start*, `ir_start`'s default) | main peak → walk back to the analytic envelope `threshold_db` below the peak → interpolate the crossing | a couple of samples early; **identical for every channel of the same band** | the default for satellites (≈100 Hz – 20 kHz) |
| `max_energy` | sliding energy window (`energy_window_ms`): take the window holding the most energy, walk back to where that energy first rose `threshold_db` below its own maximum | up to one window early | noisy IRs, where a lone spike fools a threshold walk-back |
| `reference` | don't touch the envelope: use the arrival the acquisition stage carried on the IR | none of yours: it is the acquisition stage's accuracy | anything narrow-band, above all a 10–150 Hz subwoofer sweep |
| `peak` | the sub-sample main peak of the envelope | the wavelet's own asymmetry | when you want the peak, e.g. aligning by max magnitude |
| `auto` (`extract_delays`' default) | `reference` when the channel carries an arrival, `threshold` when it only carries samples | — | a run straight out of `minirew measure` |

Two rules keep the pickers honest:

* **Narrow band ⇒ peak.** Below
  [`ONSET_MIN_BANDWIDTH_HZ`](../src/minirew/impulse.py) (500 Hz) of swept bandwidth the
  deconvolved wavelet front is smeared over ~1/B seconds, so the walk-back lands in the
  pre-ring and is biased by *milliseconds*. `ir_start` then returns the (unbiased)
  envelope peak, tags the point `fallback=...`, and reports an
  [`arrival_uncertainty_ms`](../src/minirew/impulse.py) of the same order — the same rule
  `measure_impulse_response` already applies at acquisition time, which is why the two
  agree sample for sample. A 10–150 Hz sub arrival is quoted as `±3.6 ms`, not as a
  precise-looking number.
* **Same band ⇒ same bias, so relative delays are the safe number.** The test suite checks
  the *spread* of the bias across fractional arrivals (< 2 samples) rather than pretending
  the bias is zero, and the absolute arrival carries the uncertainty next to it in
  `DelayPlan.table()`'s `+/-ms` column.

`measured_offset_ms` in the fixture is a *difference of arrivals*, so any common bias
cancels and the recorded numbers come out of the extraction regardless.

## 3. Distance

An arrival is a path length: `distance_m(arrival_ms)` and `arrival_ms_for_distance(m)` use
[`SOUND_SPEED_M_S = 343.0`](../src/minirew/util.py) — the value REW and `minirew identify`
use, so a delay difference means the same metres everywhere in this tool.
`speed_of_sound_m_s(temp_c, humidity)` is there when you want the 331.3 + 0.606 T
correction; it is not the default, on purpose.

Per channel the plan reports three numbers:

| field | meaning |
| --- | --- |
| `distance_m` | arrival × c: a true path length only for a `reference` channel |
| `relative_distance_m` | (arrival − earliest arrival) × c: meaningful whatever the clock offset, because a `self`-aligned IR still contains the sound card's own latency (common to all channels) |
| `expected_distance_m`, `distance_error_m` | the rig-file geometry (`distance_from_positions`, or `--rig` in the CLI) and the residual — the check that the speaker is where the file says it is |

## 4. Relative → absolute: the 12 ms headroom

A Flex HT `Delay_<n>_0` word is **unsigned whole samples**
([docs/minidsp-xml.md §3](minidsp-xml.md)), so REW's relative delays cannot be written as
they are: some of them are negative. The convention in the reference rig's notes — and
`DEFAULT_HEADROOM_MS` — is to give the reference speaker **12 ms** and every other speaker
its offset from there:

```text
delay[c] = clamp(headroom + (arrival[c] - arrival[reference]), 0 .. 1000 ms)
```

Why 12 ms and not the minimum? Three reasons, all of them operational:

1. **It is what the rig was aligned with.** `expected.json`'s
   `time_alignment.reference_delay_ms` is 12.0; reproducing somebody's room means
   reproducing their choice, so it is the default and the fixture asserts it
   (`test_headroom_choice_is_documented_and_default`).
2. **A plan needs reserve below zero.** The most-advanced channel is a subwoofer at
   −6.67 ms raw, and the post-MSO re-measurement of the merged pair sits at −10.66 ms — an
   offset of 12 ms keeps all of them writable without a re-measure. `headroom_ms=0.0` on the
   same fixture produces `clamped=low` for the subs, which is exactly the failure the
   reserve exists to prevent.
3. **Later stages move channels earlier.** MSO (`mini-lu3.5`) sets a sub-to-sub delay of
   its own and can push a sub forward; the reserve is what lets it do that without asking
   the operator to re-align everything.

`offset_mode='tight'` is the opposite policy: spend the *smallest* offset that keeps every
delay non-negative. It is the right choice when delay word space is scarce (it costs
nothing here, which is why it is not the default) and it is a useful cross-check, because a
`tight` plan's minimum is exactly 0 and its spread is `spread_ms`.

### Who names the reference speaker

Both of this module's callers - `minirew delays` and step 6 of
[`report.plan_from_session`](../src/minirew/report.py) - end in the same
`extract_delays` call, and for a while only the first could be told which speaker is the zero
point. `optimize` used the library default (earliest arrival) unconditionally, which on the
reference rig's own geometry is the *centre* channel: so a plan could disagree with the delay
table the same operator produced two commands earlier by a constant on every output, and
nothing in the plan said which convention had been used. Three surfaces now carry the choice, in
that order:

| surface | says | beats |
| --- | --- | --- |
| `optimize --delay-reference CHANNEL` / `--delay-headroom-ms MS` | this plan | everything |
| `[delays] reference` / `[delays] headroom_ms` (`configs/minirew.example.toml`) | this operator's house convention - committed, so `report`, `verify` and the API all inherit it | the fallback |
| *nothing named* | the first output to arrive, and the plan now publishes `timing.reference_source = "earliest_arrival"` so the fallback is visible instead of silent | - |

and the same two fields exist on `POST /api/optimize` (`delay_reference`, `delay_headroom_ms`),
because a remote plan and a local plan under the same convention have to be the same plan.
Where the pair was consolidated, the sub legs are still timed as one output through `SubMerge`
(§5) - naming a reference speaker moves the pair together, never one leg against the other.

Every clamp is reported: `ChannelDelay.clamped` is `low`/`high`, the requested value is kept
in `requested_delay_ms`, a warning says by how much, and `DelayPlan.feasible` goes false.
Nothing is quietly rounded into range. The range itself is
`DEFAULT_DELAY_RANGE_MS = (0.0, 1000.0)`, whose top is
[`DEFAULT_MAX_DELAY_MS`](../src/minirew/minidsp/config_write.py) — the sanity bound on the
unsigned word — and a test asserts the two stay equal.

Whole samples are the device's unit, not ours: `output_samples(48_000)` and
`quantised_ms(48_000)` give the sample-grid values, and
`TestWritePlanIntegration` proves the plan feeds `minirew xml write`
(`resolve_plan`) without the writer moving a delay.

## 5. Merged subwoofers (`SubMerge`)

Once MSO (or `mini-lu3.5`) has optimised a sub pair as one entity, timing each output
against its own narrow-band IR would overwrite that decision. `SubMerge` therefore times
the pair as one:

```text
front = applied_offset + merged_offset          # the merged measurement's offset
rear  = front + relative_delay_ms               # MSO's sub-to-sub delay
```

`merged_offset` comes either from a number the caller has (`merged_offset_ms`) or from an
IR of the pair measured together (`merged=...`), which is the honest way: after the merge
there is one acoustic entity to measure. Two rules keep the pair sane:

* if the front sub would fall below 0 the **whole pair is lifted** by the deficit
  (`lifted_ms`), because only their *difference* is audible — MSO's delay survives;
* if the pair cannot fit the device range at all, the rear is clamped and `clamped=True`
  with a warning, rather than the relative delay being silently cut.

The plan keeps both views side by side in `sub_merge`: the merged numbers it applied and
`measured_relative_ms` — the difference the two individual IRs suggested. On the recorded
rig they disagree by ~16 ms, which is precisely why the merged measurement wins and why
the raw numbers are still printed.

## 6. Levels (the gain step's cross-check)

`measure_levels` gives peak and RMS of the IR — in **dBFS of the deconvolved samples**, not
SPL — plus `crest_db` and each channel's level relative to the reference channel
(`relative_peak_db`, `relative_rms_db`). `level_trim_hints(plan)` turns those into relative
trims with `minirew spl.solve_gain_trims`' sign convention (positive = boost).

The point is a second opinion, not a replacement: an IR is proportional to the acoustic gain,
so the *difference* between two channels' IR levels has to match the dB trim SPL solved
between them. `test_relative_levels_reproduce_the_spl_trims` checks that on the recorded rig
(within 0.25 dB), and a disagreement in the field means the sweep measurement and the pink
noise SPL reading disagree about that channel. Pass `level_window_ms` to measure a window
after the arrival instead of the whole IR — direct path only, no tail.

## 7. CLI

```console
$ minirew delays --root /tmp/runs --run-id demo --reference L
position mlp

7 channels aligned to 'L' with auto, offset 12.000 ms (headroom), spread 3.530 ms

channel   arrival/ms   rel/ms  delay/ms  how        path/m   peak  rms    +/-ms  clamp  note
--------  ----------  -------  --------  ---------  ------  -----  -----  -----  -----  ----
C         +18.4905    -0.8773   11.1227  reference    0.00  -12.5  -53.2  0.001
L         +19.3678    +0.0000   12.0000  reference    0.30  -11.7  -52.5  0.001
R         +19.3678    +0.0000   12.0000  reference    0.30  -11.7  -52.5  0.001
SL        +19.7656    +0.3978   12.3978  reference    0.44  -12.4  -53.1  0.001
SR        +19.7658    +0.3980   12.3980  reference    0.44  -12.3  -53.1  0.001
SubBack   +21.6667    +2.2989   14.2989  reference    1.09  -50.2  -69.6  3.571
SubFront  +22.0208    +2.6531   14.6531  reference    1.21  -49.9  -69.3  3.571
```

(fake backend, so it runs in CI; `--json` adds `output_samples`, the geometry residuals and
the whole `sub_merge` block for the API and for `minirew xml write` plans.)

One position per plan, always: the delays that align the speakers at the MLP do not align
them 60 cm to the left, so `--position` picks one (default: the best-covered position).
`--reference`, `--mode`, `--threshold-db`, `--energy-window-ms`, `--offset-mode` and
`--headroom-ms` are the knobs above; `--sub-merged-offset`/`--sub-relative-delay`/
`--sub-front`/`--sub-rear` are the merged-pair rule.

`minirew optimize` takes two of the same knobs under delay-qualified names,
`--delay-reference` and `--delay-headroom-ms`, for the reason spelled out in §4: a plan and a
delay table for one room have to be given one convention. The rest stay here, because they are
diagnostics you tune while looking at one run's impulse responses rather than a convention to
commit.

The `how` column says where each arrival came from. A stored IR is cut *around* its arrival,
so the window's own sample 0 means nothing; the run store therefore carries
`flight_samples` in `meta.json` and `MeasuredIR.from_impulse` reads it back
(`session.load_measurement` restores it), which is what makes a saved run re-timable
instead of silently aligning every channel to its own window.

## 8. Errors

| situation | raised | because |
| --- | --- | --- |
| IR empty or silent, level window outside the samples, `reference` mode with nothing referenced | `DelayExtractionError` (a `MeasurementFailed`) | the measurement is the problem: re-measure |
| unknown mode / offset mode, reference channel not in the set, duplicate or unnamed channels, empty delay range, a merged pair naming a channel that is not there, a channel with no output number for `per_output_ms` | `PlanningError` | the *options* are the problem |
| a delay outside the device range | no exception: clamped, `clamped="low"/"high"`, warning, `feasible=False` | it is still a writable plan, and the operator has to see it |

## 9. What is asserted where

| claim | test |
| --- | --- |
| the seven recorded delays to 0.1 ms, whole-sample delays to ±1 sample | `TestRecordedTimeAlignment` |
| the headroom choice (12 ms) is the fixture's, and without it the plan is not writable | `test_headroom_choice_is_documented_and_default` |
| threshold arrival = the acquisition stage's arrival, sample for sample | `test_threshold_matches_the_deconvolution_stages_rule` |
| threshold bias small *and consistent* (spread < 2 samples) | `test_threshold_tracks_a_known_arrival` |
| narrow band falls back to the peak, and says so with a wide uncertainty | `test_narrow_band_falls_back_to_the_peak_and_says_so` |
| `max_energy` is window-biased but consistent between channels | `test_max_energy_is_consistent_between_channels` |
| merged pair: MSO's delay survives a lift, clamping is loud | `TestSubPair`, `test_merged_pair_*` |
| clamps/tight offset/per-output samples/write-plan integration | `test_device_range_clamps_are_visible`, `test_output_units`, `TestWritePlanIntegration` |
| IR levels reproduce the recorded SPL trims | `test_relative_levels_reproduce_the_spl_trims` |
| sweep → IR → plan on the fake backend, and `minirew delays` on a real run | `TestAcquisitionHandoff`, `TestCli` |
| the plan's delays are the ones `minirew delays --reference X --headroom-ms H` reports, and the plan says who named that reference | `tests/test_optimizer_epic_acceptance.py::TestThePlanTimesToWhatTheOperatorNamed` |
