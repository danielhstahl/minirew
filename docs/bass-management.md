# Bass management: the crossover plan a Flex HT has to implement

**Scope.** [`src/minirew/bassmgmt.py`](../src/minirew/bassmgmt.py) is the bass-management
planner (ticket `mini-lu3.4`).  It answers the four questions the PEQ fitter leaves open:
*where* each channel is crossed, *where* the bass that high-passing removes goes, *what*
that costs the LFE, and *which words* of a Flex HT preset say so
([`docs/minidsp-xml.md`](minidsp-xml.md) §2.2, §4.1, §7, §10).  Like the PEQ fitter it is a
planner: [`minidsp/biquads.py`](../src/minirew/minidsp/biquads.py) designs the words and
[`minidsp/config_write.py`](../src/minirew/minidsp/config_write.py) writes them
([ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md)).

Every number below is shipped behaviour with a test behind it, and the interesting ones are
the same ones the vendored rig's manifest carries
([`tests/fixtures/README.md`](../tests/fixtures/README.md),
`expected.json` → `expected.crossover` and `expected.mso`).

---

## 0. The shape of one plan

```python
from minirew import plan_from_config

plan = plan_from_config(AppConfig.load("minirew.toml"))

plan.summary()            # the table a human reads
plan.to_mapping()         # the plan `minirew xml write` reads (and nothing else)
plan.to_write_plan()      # the same thing, validated by config_write itself
plan.to_document()        # plan + routing + LFE accounting + every check
plan.apply_to("template.xml", "out.xml")   # straight to a preset
plan.ok, plan.problems, plan.warnings, plan.notes
```

`plan.summary()` for the shipped 5.2 config, verbatim:

```
bass management: 5 managed + 2 subwoofer output(s), LR4 at 80 Hz, 100 Hz, BM gain -10 dB
  out  channel      role       high-pass      low-pass        BM dB
  1    L            satellite  LRHPF_4 100    LRLPF_4 100     -10.0
  2    R            satellite  LRHPF_4 100    LRLPF_4 100     -10.0
  3    C            satellite  LRHPF_4 80     LRLPF_4 80      -10.0
  4    SL           satellite  LRHPF_4 100    LRLPF_4 100     -10.0
  5    SR           satellite  LRHPF_4 100    LRLPF_4 100     -10.0
  6    SubFront     sub        LRHPF_4 100    LRLPF_4 100     -10.0
  7    SubBack      sub        LRHPF_4 100    LRLPF_4 100     -10.0
  bass bus:   chain 8 (first spare output) -> outputs 6, 7  [BM_Mixer_9_8, Out_Mixer_7_5, Out_Mixer_7_6]
  ...
  lfe:      +10 dB owed, paid by the -10 dB bass-management gain (net +0 dB on the sub trim)
  sums:       7 pair(s), worst |sum|-1 = 0.000 dB (worst at 22.0381 Hz; legs -6.02/-6.02 dB at the corner)
  bus: 5 redirected feeds at -10 dB sum to +4.0 dB worst case in phase, -3.0 dB if uncorrelated
  checks:     OK
```

The plan is derived from a room, not typed: the source may be an
[`AppConfig`](../src/minirew/config.py) (which also carries `[bass_management]`), a
[`Rig`](../src/minirew/rig.py), a `Layout`, or a plain list of channel dicts —
`plan_bass_management([{"name": "L", "output": 1}, {"name": "Sub", "output": 6, "kind":
"sub"}])` is a complete two-output plan.

---

## 1. What one output's crossover is

A managed output gets **both slots of its bass-management pair**, exactly as the reference
presets hold them (doc §2.2: slots `_1` and `_5` are the only two allocated, §7: `bypass=0`
means applied):

| slot | element | type | job |
| --- | --- | --- | --- |
| `_5` | `BM_BPF_<out>_5` | `LRHPF_4` @ the corner | keeps the bass off the satellite |
| `_1` | `BM_BPF_<out>_1` | `LRLPF_4` @ the corner | is the redirected bass, on its way to the sub bus |

Plus `BM_DGain_<out>`, the bass-management gain: **-10 dB on every managed output and 0 dB
on one that is not**.  That split is not invented here: all three vendored presets carry
`-10` on outputs 1, 2, 4, 5, 6, 7, 8 and `0` on output 3 (doc §4.1), and a full-range
("Large") speaker is the honest case for the 0 side, so a `kind = "full"` channel gets no
crossover and `BM_DGain = 0`.

The `role` says which leg is *for* something rather than what exists: on a satellite the
high-pass is what the satellite plays and the low-pass is a hand-off; on a sub the low-pass
is the bass it plays.  Both are written, because both are written in every preset anybody
has read.

---

## 2. Where the corners come from

`CrossoverPolicy` resolves one corner per channel, first match wins:

1. `by_output` — `{4: 90.0}`, keyed by physical output (the knob that survives renaming a speaker);
2. `by_channel` — `{"c": 90.0}`, keyed by name, compared case-insensitively;
3. the channel's own `cutoff_hz` / `crossover_hz`, if the description carried one;
4. `center_hz` = **80 Hz** if the name is the centre (`C`, `Centre`, `Center`, `CEN`, `MID`);
5. `satellite_hz` = **100 Hz** for a satellite, and for a subwoofer unless `sub_hz` says
   otherwise (`sub_hz = 0` means "follow", which is what the presets do).

Those two defaults are the shipped rig's own: `expected.json` records
`satellites_hz = 100.0` and `pre_mso_c_hz = 80.0` — 100 Hz everywhere in the calibrated
preset, with the centre still at 80 Hz in the earlier `channel_and_bm.xml`.  `family`
(`LR`|`BW`) and `order` (2|4, the two `biquads.ORDERS` the device can store) come from the
same policy and can be overridden per channel.

### From the config file

The `[bass_management]` section of `configs/minirew.example.toml` is the operator's knob;
`CrossoverPolicy.from_config` reads it (and `plan_from_config` applies it):

```toml
[bass_management]
crossover_hz = 100.0        # satellites
center_hz = 80.0            # the centre channel
sub_hz = 0.0                # 0 = the subs' low-pass follows crossover_hz
family = "LR"
order = 4
gain_db = -10.0             # BM_DGain on every managed output
lfe_offset_db = 10.0        # what the LFE is owed
lfe_through_bm_gain = true  # does the LFE pass through that -10 dB stage?
crossover_hz_by_channel = { "c" = 90.0 }
crossover_hz_by_output = { 4 = 90.0 }
```

`gain_db` is refused if it is a boost: redirected bass is attenuated, never amplified.

### Against the band the channel was measured over

`layout.speakers[].band_hz`'s low edge is documented as *the same edge* (config.py says so
in the model), so a corner that disagrees with it means one of the two is stale: a corner at
or above the band's top edge is a **problem** (the high-pass eats part of the band the PEQ
was fitted against), and a corner more than a third of an octave from the low edge is a
**warning**.  Subwoofers are exempt — their band's low edge is the bottom of their own
passband, not a crossover.

---

## 3. The maths: what "complementary" has to mean

The crossover model is the device's own — the same
[`linkwitz_riley`](../src/minirew/minidsp/biquads.py) sections that
`biquads.design("LRHPF_4", …)` writes into a slot, evaluated with `sosfreqz`.  Four numbers
come out of `check_pair`, and they are the reason `LR4` is the default:

| what | LR4 | LR2 | BW4 |
| --- | --- | --- | --- |
| each leg's gain at the corner | −6.021 dB | −3.010 dB | −3.010 dB |
| leg-to-leg phase at the corner | 0° | 180° | 0° |
| `HP + LP` at the corner | **−1e-12 dB** | −263 dB | +3.010 dB |
| worst `\|HP + LP\| − 1` over ±2 octaves | **1e-11 dB** | 263 dB | 3.010 dB |
| `HP − LP` (one leg inverted) at the corner | −260 dB | +3.010 dB | −255 dB |

So an LR4 pair is *voltage-complementary*: its legs leave the corner 360 degrees apart,
each half amplitude, and add to exactly unity with **the same polarity**.  That has two
practical consequences the checks encode:

* **inverting one leg of an LR4 pair is a hole, not a fix.** The folklore that "crossovers
  need one driver inverted" belongs to 2nd-order pairs.  `PairSum.inverted_sum_db` is the
  depth of the hole (−260 dB at 100 Hz), and a plan that asks for the inverted polarity gets
  a problem naming it.  The plan records the flat polarity, so `polarity == 1` is the
  shipped answer for LR4.
* **nothing else in the device's vocabulary is flat.** A `BW4` pair bumps +3.01 dB and a
  `LR2` pair nulls; `check_pair` reports the better of the two polarities (and sets
  `needs_inversion`), and the plan says in a warning that LR4 is the flat answer.  They are
  warnings, not refusals: somebody may have a reason.

Two more numbers ride along, because "the corner is where you configured it" needs proving
rather than assuming:

* **`corner_error_hz`** — where each designed leg actually crosses −6.02 dB, root-found on
  the design itself.  The Flex HT's designs are pre-warped, so at 20, 80, 100, 200 and
  1000 Hz the error is under a microhertz; more than a quarter of a hertz is a warning,
  because that corner is not the one the plan asked for.
* **`wavelength_m`** — metres per wavelength at the corner.  Half of it (1.72 m at 100 Hz)
  is how much sub-versus-satellite path mismatch the flat sum survives before the room hears
  a hole again.  The preset cannot see that; the delay step (
  [`docs/delay-alignment.md`](delay-alignment.md), `mini-lu3.2`) is what keeps the plan's
  flat sum audible.

---

## 4. The bass bus, and one input driving both sub outputs

The Flex HT has no spare "sub out" pair reserved for bass, so a plan parks the redirected
sum on a chain nothing else uses and fans it out from there.  The vendored rig does exactly
this, and it is the only two-flag row in either matrix:

```
BM_Mixer_9_3   = routed   the bass sum lands on chain 3 (output 3 is the unused output)
Out_Mixer_2_6  = routed   chain 3 -> output 7 (SubFront)     <- one input,
Out_Mixer_2_7  = routed   chain 3 -> output 8 (SubBack)      <- two sub outputs
```

`SubBus` models that shape (`source_cell` + `fanout`), and the chain is chosen in the same
order of authority:

1. `bus_output=`, the operator's choice (`source="configured"`);
2. the template's own output mixer, i.e. the row that already drives the sub outputs
   (`source="template"`) — hand `plan_bass_management(..., template=parse(preset))` the
   preset you intend to write and it uses the routing that preset already has;
3. the first output the layout does not use (`source="first spare output"`) — output 3 for
   the vendored rig, output 8 for the shipped 5.2 config, which uses 1-7.

`RoutingEntry` rows spell out the rest: one `redirect` per managed non-sub output (its
low-pass leg, at the bass-management gain), the `lfe` route to the sub outputs, and the
`bus` fan-out.  Every entry carries the matrix cells that would have to say so.

**The writer does not write mixer cells.** Every `BM_Mixer_*`/`Out_Mixer_*` value word is
`00000000` in all three presets and `config_write` copies them through unchanged (doc §8,
ADR 0002 decision 6), and the direction of the matrix is still an open question (doc §11).
So the plan declares the routing and then *checks it against the template*: cells the
template already flags become a note, cells it does not become a warning that names them —
that is the difference between "this preset routes the bass" and "this plan will need a
preset that does".

---

## 5. The LFE, and the −10 dB that pays for it

The LFE is **mixed 10 dB low**: what arrives needs +10 dB to play at the level the mix
intended (`expected.json` → `expected.mso.lfe_compensation_db`, and the fixtures README's
"`+10 dB` undone on the LFE").  Somebody has to add it back, and on this box there are two
candidates:

* **the bass-management stage.** Every managed output — the subs included — carries
  `BM_DGain = -10 dB`.  If the LFE reaches the sub bus through that stage, the two cancel
  exactly: `LfePath.paid_by_bm_gain` is true and `residual_db` is `0.0`, so the plan adds
  **nothing** to the sub trim for LFE.  This is the default, and it is the note that the
  -10 dB bass-management gain offsets the LFE boost.
* **the sub's own trim.** If the LFE gets to the sub output without passing that stage
  (`lfe_through_bm_gain = false`), the trim owes the whole +10 dB — which is precisely
  MSO's rule in the same manifest: `device_dgain_db = sub_trims_db + lfe_compensation_db`,
  -9.30 → **0.7** and -5.09 → **4.9**.  `LfePath.trim_for()` reproduces both.

A `bm_gain_db` that *almost* cancels (say -6 dB against a +10 dB offset) is a warning with
the shortfall in the message, not a silent rounding: the plan then owes the sub trim the
full +10 dB and says so.  A sub output that receives both the bass bus and the LFE is
normal; the summing error the check refuses is the same signal arriving down two routes
(+6.0 dB per duplicate).

---

## 6. Levels on the bus

`N` satellites' bass, each at -10 dB, arrive on one bus.  `PlanChecks` publishes both
bounds so the signal-path head-room budget has a number to start from:

* coherent (everything in phase): `20·log10(N) + gain` — **+3.98 dB** for five feeds at -10;
* incoherent (uncorrelated): `10·log10(N) + gain` — **-3.01 dB** for the same five.

Relative to one full-range channel, i.e. what the sub's trim and compressor have to survive
that the satellite path does not.

`mini-lu3.10` spends those two numbers:
[`minidsp/headroom.py`](../src/minirew/minidsp/headroom.py) adds the bass bus, the LFE, each
output's own leg, its PEQ cascade and its trim, and answers "how much level is left at the DAC
input, and what buys more back?" against exactly this pair of bounds.
[`docs/optimizer.md § signal-path head-room`](optimizer.md#headroom) is the worked example, on
this rig.

---

## 7. The checks, and what each verdict costs

`check_plan(plan)` (run automatically by `plan_bass_management`) returns a `PlanChecks`.
Three lists, three meanings:

| | examples | consequence |
| --- | --- | --- |
| **problems** | no sub output to take the bass; a corner above Nyquist or above the channel's measured band; a sub on no route; the same signal driven twice; a pair that leaves a hole of `HOLE_DB` (6 dB) or more | `plan.ok` is False — the plan is a report, not a preset |
| **warnings** | a pair 3 dB off unity (`BW4`, `LR2`); two corners in one plan, with the dB they disagree by (4.7 dB for 80 Hz vs 100 Hz); routing the template does not have; a corner far from the band edge; a bass bus parked on a chain somebody else uses | shippable, the room may notice |
| **notes** | the bus sums, the LFE arithmetic, the corners used, the polarity recommendation, the template's routing verdict | the arithmetic a reviewer asks for |

A plan with problems **does not raise** — the plan is the report, and the writer refuses on
its own account when a preset is asked for.  `BassManagementError` is reserved for the
things that make a plan impossible to build at all: a channel with no name, an output
outside 1-8, two channels claiming one output, a family or order the device cannot store, a
boosting bass-management gain.

One corner everywhere (the calibrated preset's choice) removes the corner-spread warning;
the earlier rig's 80 Hz centre keeps it as a fact about the room: bass redirected from the
centre arrives up to 4.7 dB below bass redirected from the mains at 90 Hz, which is a
panned-bass artefact rather than a bug.

---

## 8. The machine-readable plan, and the writer

`plan.to_mapping()` is deliberately *only* what `config_write` accepts — a schema tag and
one table per output:

```toml
schema = 1

[[channel]]
output = 1
bm_gain_db = -10.0
[[channel.crossover]]
slot = 1
type = "LRLPF_4"
freq_hz = 100.0
[[channel.crossover]]
slot = 5
type = "LRHPF_4"
freq_hz = 100.0
```

which means `WritePlan.from_mapping(plan.to_mapping())` is a round trip rather than a
translation, `cw.validate_plan(template, plan.to_write_plan())` is the dry run, and
`plan.apply_to(template, out)` is the write.  What lands is the `BM_BPF_<out>_<slot>` pair
(applied, with the types and corners the plan names) and `BM_DGain_<out>`; what does not
land is anything else — the mixer cells, the polarity cells and the status words stay the
template's bytes, which a test asserts cell by cell.

`plan.to_document()` is the wider artifact for `mini-lu3.6`'s JSON export: the schema tag
`minirew.bassmgmt.v1`, the policy, the per-output crossovers, the sub bus and its cells, the
LFE accounting, the routing entries, the checks, and the writer plan again under `plan`.

---

## 9. Knobs

| knob | default | what it does |
| --- | --- | --- |
| `policy` | from the config, else 100/80/LR4 | corners, family, order, per-channel overrides |
| `bm_gain_db` | `-10.0` | `BM_DGain` on every managed output |
| `lfe` | `LfePath()` | the +10 dB and where it is paid |
| `bus_output` | derived | which chain carries the bass sum |
| `bm_bus_row` | `9` | the `BM_Mixer` row the sum comes from (`BM_Mixer_9_3`) |
| `sub_outputs` | `role = "sub"` | which outputs receive bass |
| `template` | none | read the routing from a preset and check against it |
| `sample_rate_hz` | 48000 | what the designs are evaluated at |
| `CROSSOVER_*` on a channel | inherit | one channel's own corner/family/order |

## 10. What this is not

* **Not delays.** The sums are electrical.  The sub arriving half a wavelength late puts the
  hole back, and fixing that is [`delay.py`](../src/minirew/delay.py)'s job; this module
  only publishes the tolerance (half a wavelength at the corner).
* **Not trims.** Sub level is `mini-lu3.5`/`spl.py`'s; this module only says what the LFE
  arithmetic leaves the trim owing.
* **Not a PEQ consumer.** A crossover plan and a `PeqPlanSet` are siblings: both hand the
  same `WritePlan` fields to the writer, and neither needs the other.
* **Not a mixer writer.** The encoding of the mixer cells is an open question (doc §11) and
  a plan that invented one would be a preset that silently does nothing.

## 11. Where these numbers are pinned

[`tests/test_bassmgmt.py`](../tests/test_bassmgmt.py) is the other half of this document:
the LR4 sum inside 0.1 dB at every corner (the ticket's acceptance gate), the legs at -6.02
dB, the corner landing where configured, the -260 dB hole when a leg is inverted, the LR2/BW4
contrast cases, the per-class and per-channel corner resolution (including the `[bass_management]`
section and the shipped example file), the bass-bus derivation from the vendored preset
cell-by-cell, the duplicated-drive and orphaned-bass refusals, the LFE arithmetic against
MSO's own numbers, the level bounds on the bus, and the round trip through
`config_write` — including the assertion that no mixer cell moved.

Related documents: [`minidsp-xml.md`](minidsp-xml.md) (the word map, §2.2/§4.1/§7/§10),
[ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md) (why a plan is the boundary),
[`optimizer-peq.md`](optimizer-peq.md) (what happens above the corner),
[`target-curves.md`](target-curves.md) (the band a crossover leaves a channel),
[`delay-alignment.md`](delay-alignment.md) (the tolerance this module publishes).
