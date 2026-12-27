# Reference fixtures: a real 5.2 Flex HT rig, measured by a real user

Everything in this directory is **vendored user data**, not synthetic test data.  Later
tickets assert against it so that "the delay is right" means *right for somebody's room*,
not right for a number invented in a test file.

Source repository: **[`danielhstahl/minidsp_configurations`](https://github.com/danielhstahl/minidsp_configurations)**
("Store and version minidsp configurations"), pinned to commit

```
e5be10340152b1cd7972d7d4e9c36ec5033decf7
```

(`master`, last commit 2024-06-15T19:42:59Z, "added extra db bump right", author Daniel
Stahl <danstahl1138@gmail.com>).  Every file below is byte-identical to that commit, and
`tests/fixtures/expected.json` records the sha256 of each one.

## Attribution and licence

The upstream repository publishes **no licence file** and no README licence statement.  The
material is a hobbyist's published measurement log: Flex HT presets, UMIK calibration
files, MSO exports and the READMEs that explain them.  It is vendored here on an
attribution basis, unmodified, for research and interoperability testing (reading a
vendor's file format correctly, checking a tool reproduces a calibration a human did), and
every file is credited to its author - Daniel Stahl, `danielhstahl/minidsp_configurations`,
commit `e5be10340152b1cd7972d7d4e9c36ec5033decf7`.  If upstream adds a licence, or asks for
this to stop, replace the fixtures and update this file plus the `upstream` block in
`expected.json`.

Do not treat the numbers as *recommendations*.  They are one rig, one room, one set of
speakers.  They are the reference because they are real and self-consistent, not because
they are optimal.

## The rig behind the numbers

miniDSP **Flex HTx** - `minirew device probe` reads it as `hw_id 32, dsp_version 115` on firmware
MCU 1.91 / DSP 1.14 with console 1.2.5 - driving five satellites plus two subwoofers, measured with
a **UMIK-1 (serial 7103798)** through REW, with the subwoofers optimised in **MiniDSP MSO**. The
files below were exported before that firmware update, so they stamp `version="1.1.17"
defn="2.0"` and `<dspversion>113</dspversion>`: the box has been an HTx throughout, `113` is the
settings generation the console of that date wrote, and
[`data/upstream/README.md`](../../data/upstream/README.md) is the same box exported at `115` by
console 1.2.5. ADR 0004's
[2026-12-27 amendment](../../docs/adr/0004-minidsp-transport.md) is where this repo's earlier
"Flex HT, firmware 113" reading of these files was corrected.
The workflow upstream documents, in order:

1. **gains by speaker** - REW SPL calibration against an arbitrary 68 dB reference, at
   -10 dBFS pink noise and -34 dB on the Flex HT, no filters at all;
2. **delays by speaker** - REW time alignment relative to the left channel;
3. **MSO** - the two subs optimised as one entity, which sets their relative gain, relative
   delay and their PEQs;
4. **channel + bass management** - LR4 crossovers, satellites' bass to the subs, +10 dB
   undone on the LFE;
5. **PEQ** - deliberately none on the satellites (head-room beat accuracy here).

## What is vendored

Paths are relative to this directory; `expected.json` is the machine-readable manifest of
the same information (provenance, sha256, size, derived shape, expected outcomes) and is
the only place those numbers live for code.

| file | upstream path | what it is |
| --- | --- | --- |
| `minidsp/channel_and_bm.xml` | `preset_2/channel_and_bm.xml` | Flex HT preset at the bass-management stage (2024-06-08): routing + LR4 crossovers, C still at 80 Hz, no delays, no trims, no PEQ |
| `minidsp/Flex HTx-settings-2.xml` | `preset_2/Flex HTx-settings-2.xml` | **the calibrated preset** (2024-06-14): delays, level trims, crossovers at 100 Hz everywhere, MSO's sub filters loaded as `adv` PEQs |
| `minidsp/Flex HTx-settings-2-extradbbumpright.xml` | `preset_2/Flex HTx-settings-2-extradbbumpright.xml` | the same preset with +1 dB more on the right satellite (upstream's last commit) |
| `mic/7103798.txt` | `REW/umik1-calibration/7103798.txt` | UMIK-1 s/n 7103798, 0 deg (on-axis) correction file as shipped |
| `mic/7103798_90deg.txt` | `REW/umik1-calibration/7103798_90deg.txt` | same mic, 90 deg file ("Auto-generated 90-degree calibration file"); upstream's `REW/umik1-calibration/README.md` says *this* is the one it used, mic pointed at the ceiling |
| `target/harman_target_curve.txt` | `REW/MSO/target_curve.txt` | the MSO target curve - a Harman-style shelf: +6 dB at 20 Hz, flat from ~400 Hz up (renamed from `target_curve.txt` to say what it is) |
| `mso/Sub Channel 1.txt` | `REW/MSO/exported_biquads/Sub Channel 1.txt` | MSO's exported biquads for the first sub channel (loaded as `PEQ_7_*` = the output labelled `SubFront`) |
| `mso/Sub Channel 2.txt` | `REW/MSO/exported_biquads/Sub Channel 2.txt` | MSO's exported biquads for the second sub channel (loaded as `PEQ_8_*` = `SubBack`) |
| `rew/SL MLP-SubFront Jun 13.txt` | `REW/MSO/SL MLP-SubFront Jun 13.txt` | REW's own measurement export of the **front sub** at the **MLP** (driven from the `SL` output) - one of the six files MSO was fed |
| `rew/SL PosLeft-SubFront Jun 13.txt` | `REW/MSO/SL PosLeft-SubFront Jun 13.txt` | front sub at the **left** seat (0.6 m off-axis), same sweep settings |
| `rew/SL PosRight-SubFront Jun 13.txt` | `REW/MSO/SL PosRight-SubFront Jun 13.txt` | front sub at the **right** seat |
| `rew/SR MLP-SubBack Jun 13.txt` | `REW/MSO/SR MLP-SubBack Jun 13.txt` | **rear sub** at the MLP, driven from the `SR` output |
| `rew/SR PosLeft-SubBack Jun 13.txt` | `REW/MSO/SR PosLeft-SubBack Jun 13.txt` | rear sub at the left seat |
| `rew/SR PosRight-SubBack Jun 13.txt` | `REW/MSO/SR PosRight-SubBack Jun 13.txt` | rear sub at the right seat |

Channel to Flex HT output map, taken from the output labels of the calibrated preset:
`L`→1 (`Sat Left`), `R`→2 (`Sat Right`), `C`→4 (`Sat C`), `SL`→5 (`Sat SL`),
`SR`→6 (`Sat SR`), `SubFront`→7, `SubBack`→8.  Output 3 is unused and keeps its factory
label in every preset.

## The known-good outcomes (`expected.json`)

Transcribed from the upstream READMEs
(`REW/delays_by_speaker/README.md`, `REW/gains_by_speaker/README.md`,
`REW/MSO/README.md`, `REW/README.md`) and cross-checked against the XML by
`tests/test_fixtures.py`:

| channel | REW offset (ms) | **delay (ms)** | Flex HT delay (samples @48k) | measured SPL (dB) | **SPL trim (dB)** | Flex HT DGain (dB) |
| --- | --- | --- | --- | --- | --- | --- |
| L        | 0.0     | **12.0**    | 576 | 67.6 | **+0.4**  | 0.4 |
| R        | +0.3    | **12.3**    | 590 | 66.8 | **+1.2**  | 1.2 |
| C        | -0.6475 | **11.3525** | 545 | 70.2 | **-2.2**  | -2.2 |
| SL       | -2.3968 | **9.6032**  | 461 | 68.3 | **-0.3**  | -0.3 |
| SR       | -1.9335 | **10.0665** | 483 | 68.6 | **-0.6**  | -0.6 |
| SubFront | -1.9887 (pre-MSO) | **1.3387** | 64 | 73.8 | -5.8 (not used) | **0.7** |
| SubBack  | -6.6748 (pre-MSO) | **13.1187** | 630 | 73.3 | -5.3 (not used) | **4.9** |

and the rules that tie the columns together (each one is asserted in code, not prose):

* `delay[c] = 12 ms reference + REW offset`, for the five satellites.  The +12 ms offset
  exists because Flex HT delays are unsigned and the subs need head-room.
* The subs are **re-measured after MSO**: `SubFront = 12 - 10.6613 = 1.3387 ms`, and
  `SubBack = SubFront + 11.78 ms = 13.1187 ms`, because MSO owns the sub-to-sub delay.
* `trim[c] = 68 dB reference - measured SPL`.  Positive trims are deliberate: bass
  management already puts the satellites 10 dB down, which is where the LFE's +10 dB comes
  from.
* MSO's relative sub trims are **-9.30 dB (front) and -5.09 dB (rear)** - the rear's
  -5.09 plus the front's extra -4.21 - and the Flex HT DGain is that trim **+10 dB**
  (LFE is mixed 10 dB low), rounded to the device's 0.1 dB step: **0.7 and 4.9 dB**.
* Crossover: **100 Hz, Linkwitz-Riley 4th order** (`LRLPF_4`/`LRHPF_4`) for every satellite
  and both subs in the calibrated preset; `channel_and_bm.xml` is the earlier stage where
  C was still at 80 Hz.
* No PEQ on the satellites.  The only active non-trivial PEQs in the preset are MSO's three
  sections per sub output, and they are *bit-for-bit* the contents of
  `mso/Sub Channel 1.txt` / `mso/Sub Channel 2.txt` (MSO exports `b0 b1 b2 a1 a2`, which is
  the order and the sign convention - denominator `1 - a1 z⁻¹ - a2 z⁻²` - the device uses).
* MSO's config 1 floors the PEQ size to leave head-room for the subs, so every exported
  section is a cut exactly **6.0 dB** deep and nothing in the cascade boosts.

Two device quirks worth knowing before writing a codec (both asserted in the test):

* **Delays are whole samples.**  `Delay_N`'s `hex` word is an integer sample count at
  48 kHz and its `dec` word is the same delay in ms rounded to 2 dp, so 11.3525 ms and
  545 samples are the same setting.
* **Every filter coefficient appears twice, and the two copies differ.**  `dec` is the
  double the tool designed, `hex` is the big-endian float32 the device loads (worst
  relative gap in these files: 4.6e-8).

## The REW measurement exports (`rew/`)

These six are a different kind of fixture from the presets and the calibration files: they
are **optimizer input**, and they are what makes "the plan is right" testable against a room
somebody actually sits in rather than a room written in a test file.  Each is the text REW
writes from *Export... -> Measurement data*: a `* Measurement data measured by REW V5.31.1`
header block (sweep format and level, target level, smoothing, frequency step, start
frequency, and a `Note: ; Delay` timing line) followed by 384 `freq SPL phase` rows on a
uniform 0.36621094 Hz grid from 9.887695 Hz - the 256k log sweep REW played, up to ~150 Hz.

The naming is MSO's, not minirew's: `<output driven> <seat>-<sub> <date>`, e.g.
`SL MLP-SubFront Jun 13` is *the front sub, driven from the SL output, measured at the main
listening position*.  `minirew.parsers.importers` reads that back as `SubFront` @ `mlp`
(the longest channel mention wins, because the sub is what was measured; `PosLeft`/`PosRight`
map onto the reference rig's `left`/`right` seats).  Upstream weighed these files for MSO as
"MLP weight of 1, Left and Right of .5" (``REW/MSO/README.md``), which is what
`expected.json` records per file under `expect.mso_seat_weight`.

Two numbers out of them are worth quoting, because a test pins both:

* every header carries `Target level: 75.0 dB` and the sweep at -10 dBFS, and the SPL column
  runs around 75 dB - the absolute level survives in the export, which is why an import does
  not re-normalise it;
* the `Note: ; Delay` figures differ by seat exactly as the mic movement predicts
  (`SL`: -1.9966 / -1.3449 / -3.3482 ms), and the rear sub's are ~5.3 ms later again, which
  is why merging seats has to align on them: mean seat-to-seat coherence over the front sub is
  0.93 aligned, 0.87 unaligned and 0.71 aligned the wrong way round.

Run against the reference rig, `minirew optimize --from-rew tests/fixtures/rew` plans the
pair the way MSO was asked to: the sub pair solve lands its relative delay within a few ms
of the **11.78 ms** upstream recorded for `SubBack` relative to `SubFront`, and the joint PEQ
improves its own in-band RMS.  That is the check that an import can stand in for a
re-measurement when the operator wants a first answer offline.

## The format itself

The file *format* - the flat 32-bit word address map, which families are float32 and which are
integers, the inverted `<bypass>` polarity (0 = applied), the `[b0,b1,b2,-a1,-a2]` coefficient
convention and the ranges a rewrite must leave untouched - is written up in
[`docs/minidsp-xml.md`](../../docs/minidsp-xml.md), with [ADR
0001](../../docs/adr/0001-flex-ht-settings-xml-schema.md) recording the interpretation choices and
`data/minidsp_addr_map.json` (generated by `scripts/dev/minidsp_addrmap.py`) carrying the machine-readable
map.  `tests/test_minidsp_xml_schema.py` re-derives all of it from the files in this directory.

## Re-vendoring

```bash
scripts/dev/fetch_fixtures.sh --list     # what would be fetched, and from where
scripts/dev/fetch_fixtures.sh            # re-pull the pinned commit, then verify
scripts/dev/fetch_fixtures.sh --check    # verify the tree without touching the network
.venv/bin/python scripts/dev/fixtures.py --refresh   # after an intentional upstream bump
```

`fetch_fixtures.sh` takes every URL, destination, sha256 and shape from `expected.json`;
it hardcodes nothing.  A hash mismatch is an error, never a silent update, so the only way
to change a fixture is to change the manifest deliberately and commit the diff.
`tests/test_fixtures.py` runs the same verification on every test run.

## Adding a fixture

1. drop the file in the right subdirectory (keep the upstream filename),
2. add an entry to `expected.json` - `path`, `kind`, `upstream_path`, `expect`, `note`,
3. run `scripts/dev/fixtures.py --refresh` to record sha256, size and the derived shape,
4. describe it in the table above,
5. add the assertion you actually care about to `tests/test_fixtures.py` - a fixture nobody
   asserts against is dead weight.

Known kinds: `flex_ht_xml`, `umik_calibration`, `mso_biquads`, `target_curve`,
`rew_measurement`
(see `probe()` in `scripts/dev/fixtures.py`).
