# ADR 0001 — interpreting the Flex HT settings XML

Date: 2026-12-25
Deciders: mini-yyl.1 (spike)
Evidence: `tests/fixtures/minidsp/` (three real presets), `tests/fixtures/expected.json`,
[`docs/minidsp-xml.md`](../minidsp-xml.md), `data/minidsp_addr_map.json`,
`scripts/dev/minidsp_spike.py`
Relates to: `mini-yyl.2` (reader), `mini-yyl.3` (biquad + float32 codec), `mini-yyl.6` (control path)

## Context

The Flex HT stores a whole configuration as one XML settings file: 576 `<item>` scalars and 114
`<filter>` slots, each with an `addr`, a decimal rendering and a hex bit pattern. There is no
vendor schema. Three presets from a real 5.2 rig are vendored under `tests/fixtures/minidsp/`, and
`tests/fixtures/README.md` plus `tests/fixtures/expected.json` carry what the owner's own notes say
about them.

Every later ticket needs the same questions answered the same way — what is a float, what is an
int, what does `addr` address, what does `bypass` mean, which of the two copies of a value wins —
and the format has several places where the obvious reading is wrong. This ADR records the choices,
the readings they were chosen over, and what each one costs if it turns out to be wrong.

## Decision 1 — `hex` is the value; `dec` is a rendering

Both copies are present for every value. We read and compare `hex`, and treat `dec` as display
text that a human wrote.

*Alternative considered:* trust `dec` (it is what the UI shows, and `flex_ht_diff` in
`scripts/dev/fixtures.py` originally diffed at that level). Rejected: `dec` loses information in
three measurable ways — gains hold the operator's rounded entry, `0` is printed where the word is
negative zero (26 cases across the corpus), and `Delay_*` holds milliseconds where the word holds
samples.
*Consequence:* a byte-exact round-trip is defined as "every `hex` word reproduced", and value
comparison happens on decoded floats. A writer that regenerates `dec` must not be judged against a
vendor `dec` string.

## Decision 2 — the float encoding is big-endian binary32, nothing clever

`struct.pack(">f", v).hex()`. Verified against 4 272 value/word pairs across the three presets:
4 246 reproduce exactly and the remaining 26 are negative zero, i.e. **zero real mismatches**.
Confirmed on the anchors the ticket asked for: `3f800000` = 1.0, `c1200000` = −10.0, `3f99999a` =
1.2.

*Consequence:* the coefficient codec is three lines of `struct` and cannot drift; the residual
float32-vs-double gap (worst relative gap already recorded in the fixture notes as 4.6e-8) is a
property of the device, not a bug to fix. Filters print the *float64 design* in `dec` — corrected by
`mini-yyl.3`, which compared all 114 slots of each preset: `Flex HTx-settings-2.xml:2515 PEQ_1_4`
prints `0.9853143226242235` where its word `3f7c3d8f` widens to `0.9853143095970154` — so the rule
a writer keeps is `f32hex(float(dec)) == hex`, and a rebuilt slot is compared with `hex` bit for bit
and with `dec` only to a relative ~1e-9 (docs §6).

## Decision 3 — `*_status`, `Delay_*` and `Meter_*` are integers, not floats

A status word `00000002` is 2, not 2.8e-45. `Delay_<n>_0`'s word is a **whole-sample count at
48 kHz** (`round(dec_ms × 48)` reproduces every delay word in the corpus) and is unsigned, so time
alignment must be done relative to the longest path. `Meter_*` is telemetry and is 0 in a saved
file.

*Alternative:* decode everything as float and let the caller notice. Rejected — a denormal that
prints as 2.8e-45 in a device model is a bug farm.
*Consequence:* sample rate is a parameter of the codec, defaulting to 48 kHz, even though the file
never states it; a future 96 kHz preset will need its own evidence.

## Decision 4 — one flat word address space, element type gives the length

`addr` counts 32-bit words, and `<item>` and `<filter>` share the same space: 1 word for an item,
5 for a PEQ slot, 20 for a crossover slot. The 690 elements of a preset tile 0…1655 with no gap and
no overlap, and the same map holds in all three presets.

*Alternative:* two independent tables (one for items, one for filters), which the overlapping
`addr` values suggest at first glance. Rejected: it would leave holes in the middle of the map and
would break the observed interlock where output *n*'s scalars end at `837 + 104(n-1)` and its first
PEQ slot starts at `838 + 104(n-1)`.
*Consequence:* `data/minidsp_addr_map.json` can be validated by a tiling test, which is the closest
thing here to a proof that nothing in the format is unaccounted for. Writers emit items then
filters, each ascending by `addr`.

## Decision 5 — `<bypass>0</bypass>` means the slot is applied

The polarity is inverted from the word's English sense. Forced by: MSO's exported biquads — the
one set of coefficients with independent written provenance — live in six `bypass=0` slots; the
owner's notes say the satellites have **no** PEQ, yet a −8.5 dB cut at 158 Hz sits in
`PEQ_1_4`/`PEQ_1_6` with `bypass=1` (in the earliest preset too); and the bass-management LR4
crossovers that the notes describe as active are `bypass=0`, while the per-output 100 Hz
low/high-pass pair that would band-limit a full-range satellite is `bypass=1`.

*Alternative:* `1` = enabled, which is what the ticket's own phrasing suspected and what a naive
reader produces. Rejected because it makes the reference preset an inaudible configuration (no
crossovers, no sub correction, a hole in the left satellite).
*Consequence:* `applied = (bypass == "0")` in the model; a missing `<bypass>` defaults to *not
applied*; disabling a filter means writing `bypass=1` and leaving its coefficients alone. Empty
slots are `bypass=0` with identity coefficients, so code must not infer "off" from the
coefficients. `scripts/dev/fixtures.py` already encoded this and is unchanged.

## Decision 6 — coefficient order and sign: `[b0, b1, b2, −a1, −a2]`, `a0 = 1`

The denominator is stored negated, i.e. the device runs
`y = b·x − a1′·y[−1] − a2′·y[−2]`. Two proofs: the words of `PEQ_7_1..3`/`PEQ_8_1..3` are
bit-for-bit the values in `mso/Sub Channel 1/2.txt` (which are labelled `b0 b1 b2 a1 a2`), and the
non-negated reading puts the poles of a 100 Hz LR4 low-pass at `|p| = 2.39` — an unstable filter
nobody ships.

*Consequence:* one `to_stored(b, a)` helper shared by design and import; any code that gets this
sign backwards will produce a filter that howls rather than fails quietly, so `mini-yyl.3` must
assert pole radius < 1 for everything it designs.

## Decision 7 — metadata is authoritative for `PK`, decorative for `adv`

For `type=PK`, `freq`/`q`/`boost` regenerate the coefficients **bit-for-bit** with

```
G = 10**(boost/40);  w0 = 2*pi*f0/fs;  alpha = sin(w0)/(2*Q)
b = [1 + alpha*G, -2*cos(w0), 1 - alpha*G]
a = [1 + alpha/G, -2*cos(w0), 1 - alpha/G]        # stored = b/a[0] ++ [-a1/a0, -a2/a0]
```

(the denominator's `alpha/G` is what makes it a peaking filter: the textbook `1 − alpha*G` variant
is an all-pass). For `type=adv` — imported filters, here MSO's — the coefficients are the only
truth; the metadata is the leftover factory ladder and does not describe them for any of the six
slots. `LRLPF_4`/`LRHPF_4` are two identical Butterworth-2 sections (LR4, −6.02 dB at fc) and
`BWLPF_4`/`BWHPF_4` are two distinct Butterworth-2 sections (Q 0.5412 then 1.3066, −3.01 dB at
fc); the stored cascades match those ideals to ≤0.005 dB in band, and sections 3–4 of a 20-word
slot are the identity.

*Consequence:* `mini-yyl.3` can be written as design + quantise + assert-bit-exact against these
two PK slots and the four crossover types; the reader must carry `type` through and not trust
`freq`/`q`/`boost` blindly.

## Decision 8 — anything undetermined is preserved, never synthesised

Routing matrices (`Out_Mixer_*`, `BM_Mixer_*`, all cells zero in every preset), `*_pol`,
`polarity_out_*`, all `*_status` words, all `Meter_*`, and `BM_BPF_ALL_*` are opaque: no rule in
this document reproduces them from the rest of the file (the sharpest example is two matrix cells
with identical value words but different status words). The contract is therefore *copy through*.

*Alternative:* synthesise defaults (zeros for meters, 2/3 for statuses) so a file can be written
from scratch. Deferred: it is a guess about the device's bookkeeping, and a wrong guess is a device
that silently ignores a settings upload. `docs/minidsp-xml.md` §10 lists the fixture that would
settle each one.
*Consequence:* `mini-yyl.2`'s model must keep raw text for elements it did not interpret, and a
from-scratch writer is explicitly out of scope until those questions are answered.

## Consequences

* The reader (`mini-yyl.2`) has a complete, testable contract; the writer's scope is bounded to the
  output blocks plus `BM_DGain`/`BM_BPF`.
* Two device quirks that previously bit people (delay in samples, inverted `bypass`) are now
  assertions in CI rather than folklore.
* The spike's numbers are re-derived on demand: `scripts/dev/minidsp_spike.py` fails non-zero if
  any claim above stops being true, and `tests/test_minidsp_xml_schema.py` also checks that every
  file:line citation in `docs/minidsp-xml.md` names the element it claims to.
* Known-unknowns are recorded rather than papered over, and each is paired with the specific extra
  fixture that would close it.
