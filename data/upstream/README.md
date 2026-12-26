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
