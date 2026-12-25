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
