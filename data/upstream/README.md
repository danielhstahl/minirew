# Vendored upstream data

Reference material from other projects, kept so that a claim this repo makes about a
*foreign* implementation can be re-checked without a network.  Nothing here is used at
runtime; the tests read it.

## `minidsp-rs-flexhtx-codegen-config.xml`

| | |
| --- | --- |
| project | [mrene/minidsp-rs](https://github.com/mrene/minidsp-rs) (Apache-2.0, © Mathieu Rene and contributors) |
| path | `devtools/src/codegen/flexhtx/config.xml` |
| branch / commit | `dev` @ `8e987f9d16c580482eda1b52692b3238c18d7ab8` (2026-06-18) |
| last touched by | `5c5d91bee1d84c5032d78fe3c30990a340310b12` — "Fix Flex HTx Input PEQ mapping and device detection", dashcam88, 2026-04-15 |
| vendored | byte-identical, unmodified, 2026-12-25 (`mini-yyl.6`) |
| sha256 | `814869f6f021312d988c7d6da983dba7ad0d40f73d63330233326f66f8d67653` (114 276 bytes) |

**Why it is here.** minidsp-rs generates its device definitions from a settings XML per
device; this is the one for the **Flex HTx** (`<dspversion>115</dspversion>`, 770 named
elements).  It is the only independently-derived map of the same memory our Flex HT preset
dumps, so it is the cross-check behind
[ADR 0004](../../docs/adr/0004-minidsp-transport.md): all 690 named elements of
`tests/fixtures/minidsp/Flex HTx-settings-2.xml` (dspversion **113**, the Flex **HT**) are
reproduced at the same word addresses by this file - 490 under the same element name, 200
under the rule that the HTx writes an output's index as `n + 8`.
`tests/test_minidsp_transport_evidence.py` recomputes that sentence from the two files, so
the ADR's central piece of evidence is a test and not a memory.

**Licence and attribution.** Apache-2.0; the file is a data dump of a vendor's XML schema
with no author attribution inside it.  The project, its authors and the commit above are
credited here, the file is unmodified, and it is used for interoperability testing.  The
rest of minidsp-rs is *not* vendored - the ADR cites it by URL and commit because the
points it makes (the probe table, the HTTP API, the frame opcodes) are ones a reader should
check at the source.

## `minidsp-rs-source-mapping.rs`

| | |
| --- | --- |
| project | [mrene/minidsp-rs](https://github.com/mrene/minidsp-rs) (Apache-2.0, © Mathieu Rene and contributors) |
| path | `protocol/src/source.rs` |
| branch / commit | `dev` @ `8e987f9d16c580482eda1b52692b3238c18d7ab8` (2026-06-18) |
| vendored | byte-identical, unmodified, 2026-12-26 (`mini-pep.7`) |
| sha256 | `81f3e3288245ecfbaf5202b74a71df14028ec673040f2f3f2409151decef74b2` (2 313 bytes) |

**Why it is here.** `Source::mapping(device_info)` is the table that says which input sources a
given box can be switched between, keyed on the *probed* `hw_id`. It is the whole evidence for the
input-source half of [ADR 0004](../../docs/adr/0004-minidsp-transport.md) Decision 4 and of
`mini-pep.7`: the row for `hw_id 32` (Flex **HTx**) is `(Analog, Toslink, Spdif, Usb, Hdmi)` and
**there is no row for `hw_id 31`**, the Flex **HT** - everything unmapped falls through to
`&[(NotInstalled, 0)]`, and `to_id` answers a name it does not know with `0`. That is the
mechanical reason a Flex HT cannot change source ("source is always listed `NotInstalled` and
can't be changed", issue #698) - not a firmware limit, a missing row - and why `minirew`
refuses to send a source name to a box with no table rather than write a silent `0`.
`minirew.device.SOURCE_TABLES` is this table transcribed, and
`tests/test_minidsp_transport_evidence.py` reparses the file and compares, so a transcription
error or an upstream change is a failing test rather than a plausible-looking control.

**Licence and attribution.** Apache-2.0, same project and commit as above, file unmodified, used
for interoperability testing.

## `factory-config.xml`

| | |
| --- | --- |
| what it is | a Flex **HTx** settings export in its **factory state**: `<setting version="1.2.5" defn="2.0">`, `<dspversion>115</dspversion>`, 770 named elements (each carrying its own `addr`), 16 labels |
| whose box | the same Flex **HTx** the `tests/fixtures/minidsp/` reference presets came from - `minirew device probe` reads it as `hw_id 32, dsp_version 115`; the 2024 exports of that box stamp `1.1.17` / `113`, this one stamps `1.2.5` / `115` |
| firmware at export | MCU **1.91**, DSP **1.14**, miniDSP Console **1.2.5** |
| exported | in its factory state on 2026-12-27 (`<lastsaved>` 1798375541905 = 2026-12-27T12:45:41Z) |
| sha256 | `6c0319c79bfe22223a0f1471b1705ebb70c4b65916b076c009515454d58ff904` (113 407 bytes) |
| licence | not third-party code: a device owner's own settings dump, kept for interoperability, with no upstream project or commit to cite |

**One consequence that reaches past this file: it settled what the rig is.**
[ADR 0004](../../docs/adr/0004-minidsp-transport.md) Decision 4 used to call the reference rig a Flex
**HT**, because its `<dspversion>` is 113 and issue #698's Flex HT is `31 / 113`. Evidence row **E3**
of that ADR had already undercut the inference - upstream's probe table read
`(32, 113) => FlexHtx` until commit `5c5d91be` moved it to `(32, 115)`, so a `113` export could
always have been this box - and `minirew device probe` has now closed it: **`hw_id 32`,
`dsp_version 115`**. The rig is an HTx at both generations, `dspversion` is a settings-generation
stamp rather than a product id, and the pages that had inherited the old reading -
`tests/fixtures/README.md`, ADR 0004's Decision 4 table and its hardware gate, `docs/cli.md`'s
probe page, [docs/quickstart.md §5](../../docs/quickstart.md) telling everyone to pass
`--force-kind flexhtx`, and `deploy/udev/99-minirew-audio.rules` matching the product string
`"Flex HT"` exactly - are corrected in ADR 0004's 2026-12-27 amendment and the commits with it. The
box upstream supports natively needs no force; the box the force is written for is the `31 / 113`
Flex HT.

**Two generations of the same box, both in this repo.** That is what makes this file more than a
second copy of the schema - it is the *later* export of the box whose *earlier* export is the
reference preset every number in this repo is checked against:

| | the 2024 reference preset | this file |
| --- | --- | --- |
| `<setting version>` | `1.1.17` | `1.2.5` - the Console's own version, so the file stamps the app that wrote it |
| `<dspversion>` | `113` | `115` - and the Console calls the current DSP firmware **1.14**, so the stamped number is a format/generation id, not the firmware string |
| named elements | 690 | 770 |
| output naming | `DGain_1_0` … `DGain_8_0` | `DGain_9_0` … `DGain_16_0` (the `n + 8` rule [ADR 0004](../../docs/adr/0004-minidsp-transport.md) rests on) |
| `PEQ_*_*` slots | 80, one bank, indices `1..8` = outputs | 160, two banks: `9..16` = outputs, `1..8` = **inputs** |

**The arithmetic, recomputed here rather than remembered.** Three facts fall out of the two files,
all verified with `named_elements()` from
[`tests/test_minidsp_transport_evidence.py`](../../tests/test_minidsp_transport_evidence.py):

* the name **and** `addr` of all 770 elements agree with `minidsp-rs-flexhtx-codegen-config.xml` -
  **0 disagreements**. That is a device-side witness of upstream's map, where ADR 0004 could only
  check its 690-element overlap with ours;
* all 690 elements of the 2024 preset appear in this file at the same word address - **490 under
  the same name, 200 under the `n + 8` name, 0 unexplained**, which is the ADR's own split
  recomputed against a second, independently obtained file;
* the 200 names this file has that the 2024 file does not are the `9…16` half of the output
  families - 80 of them `PEQ_9_1 … PEQ_16_10`, the output PEQ bank under its HTx names, and 120
  more (`BPF_9_* … BPF_16_*`, `polarity_out_9_0 … polarity_out_16_0`, …). The 160 PEQ slots sort
  themselves: `9…16` are the outputs, `1…8` the inputs.

**The trap in that last row, spelled out.** The nastier half is the names that did *not* change. In
the 2024 preset `PEQ_1_1` is output 1's first slot at word 838; in this file `PEQ_1_1` is **input**
1's first slot at word 1656, and output 1's first slot has moved to `PEQ_9_1` (still word 838). So
the same name means two different things in the two generations, at different addresses, and the
address is the one that stayed put. Any tool that keys off element names across both generations will
read the input bank as the output bank and never notice. `TestWhichBoxTheRigIs` pins both halves of
that pair (`PEQ_1_1`'s word moves, `PEQ_9_1`'s does not), and
`TestTheTwoMapsAreOneMap::test_the_one_name_that_means_two_things_is_the_peq_prefix` pins the prefix
against upstream's map.

**What "factory state" means in the file** (read from the file, not assumed): every `DGain_*` and
`Delay_*` word is `0`, every `BM_DGain_*` is `0`, every crossover - `BM_BPF_<out>_<slot>`, `BPF_*`
and the `BM_BPF_ALL_*` template pair - carries `bypass=1`, and all 160 PEQ slots are `bypass=0`
with the identity coefficients `1,0,0,0,0`, so the filters are "applied" and do nothing. The
compressor blocks are at the factory `-30` dBFS threshold, 4:1, 20 dB knee - the same numbers the
three 2024 presets carry ([docs/minidsp-xml.md §4](../../docs/minidsp-xml.md)) - and the mixer
`*_status` words carry the default routing (8 `BM_Mixer_*` and 8 `Out_Mixer_*` cells set to `2`,
value cells all `00000000` as always). Output labels are `Output 1` … `Output 8`; input labels are
the app's own 7.1 names.

**Why it is worth keeping next to the codegen map.** The codegen file is upstream's device
definition rather than a box's state: same 770 names and the same addresses, but the values are
whatever the dump happened to carry (its compressor threshold reads `-5` where a factory box writes
`-30`, and 48 elements differ in all). This is a device export, and it is the first file in this repo
where the input PEQ bank exists as words a real box wrote.

**What it is *not* (yet): something `minirew` can read.** The address map in
`data/minidsp_addr_map.json` was derived from the `1.1.17` / `113` generation, so the strict
reader refuses this file at the first name whose index that generation did not have:

```console
$ minirew xml validate data/upstream/factory-config.xml
data/upstream/factory-config.xml: FAIL - 1 error, 0 warnings

  error [address-map] Meter_Comp_9 (line 1814): uses index values outside Meter_Comp_N: (9,)
```

200 of the 770 names are outside the map's index ranges, all of them the `9..16` half of the
output families. So today this is reference material - the shape of a factory export, and a
cross-check on the numbering - not a `--template`
([docs/quickstart.md §8.1](../../docs/quickstart.md#81-starting-from-a-factory-fresh-box)).
Reading and writing it needs a second device profile: index ranges widened to `9..16` for the
output families, both PEQ banks, `1.2.5` / `115` added to the known version stamps, and output
addressing in the writer mapped through `minirew.device.OUTPUT_INDEX_OFFSET` (which already
carries the rule ADR 0004 uses).

**What this file is *not* evidence for: what the box is called.** It is a box with an HTx address
map exported by a `1.2.5` console, which does not by itself separate "HTx on newer firmware" from
"HT on newer firmware" - `dspversion` moves when the console assigns a new definition (`113` in
upstream's 2024 snapshot, `115` here, and upstream's own vendored map is `1.2.3` / `115`), and a
product id comes from the hardware, not from a stamp. That is why the claim above cites a probe
rather than this file: `minirew device probe` reports `hw_id` and `dsp_version` straight from the
box, and `minirew.device.classify` keys its verdicts on them - `(32, 115)` comes back `flex_htx`,
"upstream's device matrix matches this box: minidspd needs no `--force-kind` for it".