#!/usr/bin/env python
"""Reverse-engineer the Flex HT settings XML address map from the vendored fixtures.

    scripts/dev/minidsp_addrmap.py            write data/minidsp_addr_map.json
    scripts/dev/minidsp_addrmap.py --check    fail if the committed JSON is stale
    scripts/dev/minidsp_addrmap.py --dump     print the map as a table

The JSON this emits is *derived*, never typed by hand: every address, stride, index
range, observed value and evidence line is read out of the three settings files in
``tests/fixtures/minidsp/`` (see ``tests/fixtures/README.md`` for provenance).  The
human part - what a family *means* (unit, role, whether a writer may touch it) - lives in
:data:`FAMILY_SPEC` below and is the interpretation the ADR
(``docs/adr/0001-flex-ht-settings-xml-schema.md``) argues for.

``tests/test_minidsp_xml_schema.py`` regenerates this file in memory and compares it with
the committed copy, so the address map cannot silently drift away from the fixtures.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
OUT_PATH = REPO / "data" / "minidsp_addr_map.json"

#: The three reference presets, with the short aliases the docs cite them by.
EVIDENCE_FILES = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}

#: Word count of one element.  ``<item>`` is one word; a ``<filter>`` is as many words as
#: it has coefficients (5 per biquad section, 5 words for a PEQ slot, 20 for a BPF slot).
FILTER_WORDS = {"PEQ": 5, "BPF": 20}

SAMPLE_RATE_HZ = 48000

# ---------------------------------------------------------------------------------
# Curated interpretation.  Keys are the family patterns produced by collapsing every
# digit run in a name to "N"; everything else in the emitted JSON is measured.
# ---------------------------------------------------------------------------------
FAMILY_SPEC: dict[str, dict[str, Any]] = {
    "BM_BPF_ALL_N": {
        "unit": "Hz / Q / dB (metadata) + float32 coefficients",
        "role": "template",
        "write": "preserve",
        "meaning": "factory default crossover pair (LP + HP) that the bass-management "
        "editor copies from; bypass=1 in every reference file, i.e. never applied",
    },
    "BM_BPF_N_N": {
        "unit": "Hz / Q / dB (metadata) + float32 coefficients",
        "role": "config",
        "write": "rewrite",
        "meaning": "per-output bass-management crossover pair: _<k>_1 low-pass, _<k>_5 "
        "high-pass, each slot a 4th-order filter stored as two used biquad sections and "
        "two identity sections",
    },
    "BM_DGain_N_status": {
        "unit": "bitfield",
        "role": "flag",
        "write": "preserve",
        "meaning": "bookkeeping word that belongs to BM_DGain_<n>; observed 2 everywhere",
    },
    "BM_DGain_N": {
        "unit": "dB",
        "role": "config",
        "write": "rewrite",
        "meaning": "per-output bass-management digital gain: -10 dB on every output that "
        "takes bass management, 0 on the unused output",
    },
    "BM_Mixer_N_N_status": {
        "unit": "bitfield",
        "role": "flag",
        "write": "preserve",
        "meaning": "bookkeeping word per matrix cell; 1 or 2, and the value word it "
        "belongs to is 0 in every reference file, so the flag is not derivable from it",
    },
    "BM_Mixer_N_N_pol": {
        "unit": "flag",
        "role": "config",
        "write": "preserve",
        "meaning": "per-cell polarity flag; 0 in every reference file",
    },
    "BM_Mixer_N_N": {
        "unit": "unknown (0 in every reference file)",
        "role": "matrix",
        "write": "preserve",
        "meaning": "9x8 bass-management routing matrix; every cell is 0x00000000 in all "
        "three presets, so neither the encoding nor the row/column direction is "
        "determined by the fixtures",
    },
    "Out_Mixer_N_N_status": {
        "unit": "bitfield",
        "role": "flag",
        "write": "preserve",
        "meaning": "bookkeeping word per output-matrix cell; 1 or 2",
    },
    "Out_Mixer_N_N_pol": {
        "unit": "flag",
        "role": "config",
        "write": "preserve",
        "meaning": "per-cell polarity flag; 0 in every reference file",
    },
    "Out_Mixer_N_N": {
        "unit": "unknown (0 in every reference file)",
        "role": "matrix",
        "write": "preserve",
        "meaning": "8x8 output routing matrix (0-based indices); every cell is 0 in all "
        "three presets, so the encoding is undetermined",
    },
    "Meter_In_N": {
        "unit": "dBFS",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "input level meter; 0 in every saved preset (not persisted state)",
    },
    "Meter_D_In_N": {
        "unit": "dBFS",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "meter after the input gain stage; 0 in every saved preset",
    },
    "Meter_D_Out_N": {
        "unit": "dBFS",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "meter before the output gain stage; 0 in every saved preset",
    },
    "Meter_Comp_N": {
        "unit": "dB",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "compressor gain-reduction meter; 0 in every saved preset",
    },
    "Meter_Out_N": {
        "unit": "dBFS",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "output level meter; 0 in every saved preset",
    },
    "Meter_N_N": {
        "unit": "dBFS",
        "role": "telemetry",
        "write": "preserve",
        "meaning": "three per-output meters (slot 0..2) inside the output block; 0 in "
        "every saved preset",
    },
    "DGain_N_N_status": {
        "unit": "bitfield",
        "role": "flag",
        "write": "preserve",
        "meaning": "bookkeeping word that belongs to DGain_<n>_0; observed 2 everywhere",
    },
    "DGain_N_N": {
        "unit": "dB",
        "role": "config",
        "write": "rewrite",
        "meaning": "per-output level trim in 0.1 dB steps (the calibrated preset matches "
        "the SPL trim table in tests/fixtures/expected.json)",
    },
    "COMP_N_N_status": {
        "unit": "bitfield",
        "role": "flag",
        "write": "preserve",
        "meaning": "bookkeeping word for the whole per-output compressor block; observed "
        "3 everywhere",
    },
    "COMP_N_N_threshold": {
        "unit": "dBFS",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor threshold; factory default -30 in every reference file",
    },
    "COMP_N_N_gain": {
        "unit": "dB",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor make-up gain; factory default 0 in every reference file",
    },
    "COMP_N_N_ratio": {
        "unit": "ratio (1:n)",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor ratio; factory default 4 in every reference file",
    },
    "COMP_N_N_knee": {
        "unit": "dB",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor soft-knee width; factory default 20 in every reference file",
    },
    "COMP_N_N_atime": {
        "unit": "ms",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor attack time; factory default 40 in every reference file",
    },
    "COMP_N_N_rtime": {
        "unit": "ms",
        "role": "config",
        "write": "rewrite",
        "meaning": "compressor release time; factory default 100 in every reference file",
    },
    "Delay_N_N": {
        "unit": "whole samples @48 kHz (dec: ms, 2 dp)",
        "role": "config",
        "write": "rewrite",
        "meaning": "per-output delay: hex holds the integer sample count, dec the "
        "millisecond display value; unsigned, so alignment is done against the longest path",
    },
    "polarity_out_N_N": {
        "unit": "flag",
        "role": "config",
        "write": "preserve",
        "meaning": "per-output absolute polarity; 0 in every reference file, so the "
        "active level is undetermined",
    },
    "PEQ_N_N": {
        "unit": "Hz / Q / dB (metadata) + float32 coefficients",
        "role": "config",
        "write": "rewrite",
        "meaning": "one PEQ slot: five words = one biquad [b0,b1,b2,-a1,-a2]; type=PK "
        "means the metadata is authoritative, type=adv (an imported filter, e.g. from "
        "MSO) means only the coefficients are",
    },
    "BPF_N_N": {
        "unit": "Hz / Q / dB (metadata) + float32 coefficients",
        "role": "config",
        "write": "rewrite",
        "meaning": "per-output 4th-order crossover slot on the PEQ page: two used biquad "
        "sections + two identity sections; bypass=1 (not applied) in every reference file",
    },
}

# ---------------------------------------------------------------------------------
# Reading the fixtures
# ---------------------------------------------------------------------------------

RE_ELEMENT = re.compile(r'<(item|filter|label) name="([^"]+)"')


def family_of(name: str) -> str:
    """Collapse every digit run in a name: ``DGain_3_0`` -> ``DGain_N_N``."""
    return re.sub(r"\d+", "N", name)


def line_index(path: Path) -> dict[str, int]:
    """Line number of the opening tag of each named element (1-based)."""
    out: dict[str, int] = {}
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        m = RE_ELEMENT.search(line)
        if m:
            out[m.group(2)] = i
    return out


def words_of(tag: str, count: int) -> int:
    if tag == "item":
        return 1
    return count


def read_file(alias: str) -> list[dict[str, Any]]:
    """Every ``<item>``/``<filter>`` of one fixture, in document order."""
    path = FIXTURE_DIR / EVIDENCE_FILES[alias]
    lines = line_index(path)
    out: list[dict[str, Any]] = []
    for el in ET.parse(path).getroot():
        if el.tag not in ("item", "filter"):
            continue
        kids = {c.tag: (c.text or "").strip() for c in el}
        decs = [s.strip() for s in kids.get("dec", "").split(",")] if "dec" in kids else []
        hexs = [s.strip() for s in kids.get("hex", "").split(",")] if "hex" in kids else []
        out.append(
            {
                "alias": alias,
                "file": EVIDENCE_FILES[alias],
                "tag": el.tag,
                "name": el.get("name") or "",
                "addr": int(el.get("addr") or "0"),
                "words": words_of(el.tag, len(hexs)),
                "dec": decs,
                "hex": hexs,
                "meta": {k: v for k, v in kids.items() if k not in ("dec", "hex")},
                "line": lines.get(el.get("name") or "", 0),
            }
        )
    return out


def read_all() -> dict[str, list[dict[str, Any]]]:
    return {alias: read_file(alias) for alias in sorted(EVIDENCE_FILES)}


# ---------------------------------------------------------------------------------
# Deriving one family entry
# ---------------------------------------------------------------------------------


def index_values(entries: list[dict[str, Any]]) -> dict[str, list[int]]:
    """Per index position, the sorted list of index values the fixtures actually use.

    Index positions can be sparse (the crossover slots are ``_1`` and ``_5``, not ``_1``
    and ``_2``), which is why this lists values rather than a range.
    """
    tuples = [tuple(int(x) for x in re.findall(r"\d+", e["name"])) for e in entries]
    return {f"p{k + 1}": sorted({t[k] for t in tuples}) for k in range(len(tuples[0]))}


def addr_formula(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Fit ``base + s1*(n-n0) + s2*(m-m0)`` over the family and check it exactly.

    The stride for one index position is read off a pair of entries that differ in that
    position only, as a *words per index unit* ratio, so sparse positions (``_1``/``_5``)
    still get an exact fit.  Index positions are named ``n``, ``m``, ``k`` in the emitted
    formula, in the order they appear in the name.
    """
    names = ["n", "m", "k"]
    by_index = {tuple(int(x) for x in re.findall(r"\d+", e["name"])): e["addr"] for e in entries}
    base_entry = min(entries, key=lambda e: e["addr"])
    base = base_entry["addr"]
    base_idx = tuple(int(x) for x in re.findall(r"\d+", base_entry["name"]))
    positions = len(base_idx)
    keys = list(by_index)
    strides: list[int] = []
    for k in range(positions):
        step = 0
        for a in keys:
            for b in keys:
                delta = [b[i] - a[i] for i in range(positions)]
                if delta[k] == 0 or any(d != 0 for i, d in enumerate(delta) if i != k):
                    continue
                step = Fraction(by_index[b] - by_index[a], delta[k])
                break
            if step:
                break
        strides.append(int(step))
    ok = all(
        addr == base + sum(strides[k] * (idx[k] - base_idx[k]) for k in range(positions))
        for idx, addr in by_index.items()
    )
    parts = [str(base)] + [
        f" + {strides[k]}*({names[k]}-{base_idx[k]})" for k in range(positions) if strides[k]
    ]
    sparse = []
    for k in range(positions):
        vals = sorted({idx[k] for idx in by_index})
        if vals != list(range(vals[0], vals[-1] + 1)):
            sparse.append(names[k])
    return {
        "base_addr": base,
        "base_indices": list(base_idx),
        "strides": strides,
        "formula": "".join(parts),
        "all_addresses_predicted": ok,
        "sparse_index_positions": sparse,
        "sparse_note": "strides are words per index unit and only the listed index values exist"
        if sparse
        else None,
        "min_addr": base,
        "max_addr_exclusive": max(e["addr"] + e["words"] for e in entries),
    }


def observed_values(entries: list[dict[str, Any]]) -> dict[str, Any]:
    decs = sorted({e["dec"][0] for e in entries if e["tag"] == "item"})
    hexes = sorted({e["hex"][0] for e in entries if e["tag"] == "item"})
    out: dict[str, Any] = {"distinct_dec": decs, "distinct_hex": hexes}
    if len(decs) == 1:
        out["constant_dec"] = decs[0]
    return out


def encoding_of(entries: list[dict[str, Any]], spec: dict[str, Any]) -> str:
    if spec["role"] == "flag" or "samples" in spec["unit"]:
        return "uint32_be"
    if any(e["tag"] == "filter" for e in entries):
        return "float32_be (one word per coefficient)"
    return "float32_be"


def build_family(
    pattern: str, entries: list[dict[str, Any]], first: dict[str, Any]
) -> dict[str, Any]:
    spec = FAMILY_SPEC[pattern]  # KeyError would mean the family set drifted: checked in build()
    entry = {
        "pattern": pattern,
        "regex": "^" + pattern.replace("N", r"(\d+)") + "$",
        "element": first["tag"],
        "count_per_file": len(entries),
        "index_values": index_values(entries),
        "words_per_entry": first["words"],
        "metadata_children": sorted(first["meta"]) if first["tag"] == "filter" else [],
        "addr": addr_formula(entries),
        "encoding": encoding_of(entries, spec),
        "unit": spec["unit"],
        "role": spec["role"],
        "write_policy": spec["write"],
        "meaning": spec["meaning"],
        "evidence": {
            "file": first["file"],
            "line": first["line"],
            "name": first["name"],
            "addr": first["addr"],
            "dec": ",".join(first["dec"]),
            "hex": ",".join(first["hex"]),
        },
    }
    if first["tag"] == "item":
        entry["values"] = observed_values(entries)
    else:
        entry["types_observed"] = sorted({e["meta"]["type"] for e in entries})
        entry["bypass_values_observed"] = sorted({e["meta"]["bypass"] for e in entries})
    return entry


# ---------------------------------------------------------------------------------
# Whole-space checks and regions
# ---------------------------------------------------------------------------------


def tile_check(entries: list[dict[str, Any]]) -> dict[str, Any]:
    covered: dict[int, list[str]] = defaultdict(list)
    for e in entries:
        for w in range(e["words"]):
            covered[e["addr"] + w].append(e["name"])
    lo = min(covered)
    hi = max(e["addr"] + e["words"] for e in entries)
    overlaps = {a: names for a, names in covered.items() if len(names) > 1}
    gaps = [a for a in range(lo, hi) if a not in covered]
    return {
        "word_bits": 32,
        "shared_by_element_types": True,
        "first_addr": lo,
        "last_addr_exclusive": hi,
        "words": hi - lo,
        "elements": len(entries),
        "gaps": gaps,
        "overlaps": overlaps,
        "tiles_exactly": not gaps and not overlaps,
        "note": "one flat 32-bit word address space: <item> and <filter> elements share "
        "it, the element type says how many words the entry occupies (1 for an item, "
        "5 or 20 for a filter slot)",
    }


def document_order_check(entries: list[dict[str, Any]]) -> dict[str, Any]:
    items = [e["addr"] for e in entries if e["tag"] == "item"]
    filts = [e["addr"] for e in entries if e["tag"] == "filter"]
    return {
        "items_in_ascending_addr_order": items == sorted(items),
        "filters_in_ascending_addr_order": filts == sorted(filts),
        "prologue": ["timestamp", "lastsaved", "dspversion", "label x16"],
        "epilogue": ["link (empty element)"],
        "note": "document order is: prologue, every <item> sorted by addr, every "
        "<filter> sorted by addr, <link/>.  A writer that emits that order cannot be "
        "detected as having reordered anything.",
    }


def output_block(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The per-output block: base, stride and the ordered slot layout."""
    dgain = {
        e["addr"]: e["name"] for e in entries if re.fullmatch(r"DGain_\d+_0_status", e["name"])
    }
    base = min(dgain)
    stride = sorted(dgain)[1] - base
    block = sorted(
        (e["addr"], e["name"], e["words"]) for e in entries if base <= e["addr"] < base + stride
    )
    slots = [
        {
            "offset": a - base,
            "name": n,
            "words": w,
            "write_policy": FAMILY_SPEC[family_of(n)]["write"],
        }
        for a, n, w in block
    ]
    return {
        "base_addr": base,
        "stride": stride,
        "count": len(dgain),
        "slots": slots,
        "note": f"every output owns {stride} consecutive words starting at {base}; the "
        "block holds the 14 scalar words, then 10 PEQ slots (5 words each), then 2 BPF "
        "slots (20 words each); the two crossover slots keep sections 3 and 4 as the "
        "identity, and only ``write_policy: rewrite`` slots may change",
    }


def regions_tile_word_space(regions: list[dict[str, Any]], words: int) -> bool:
    """The region list must cover every word exactly once."""
    covered: list[int] = []
    for region in sorted(regions, key=lambda r: r["addr"][0]):
        covered.extend(range(region["addr"][0], region["addr"][1]))
    return covered == list(range(words))


#: A complete partition of the word space ``[0, 1656)``.  ``policy`` is the contract for a
#: writer: ``rewrite`` = this is what a codec is for, ``preserve`` = copy the element through
#: byte-for-byte, ``mixed`` = contains both, see ``output_block`` for the slot-level split.
REGIONS: list[dict[str, Any]] = [
    {
        "name": "BM_BPF_ALL template crossover pair",
        "addr": [0, 40],
        "policy": "preserve",
        "families": ["BM_BPF_ALL_N"],
        "why": "the factory crossover pair the editor copies from; bypass=1 in every reference "
        "file, so nothing here proves writing it does anything",
    },
    {
        "name": "BM_DGain status words",
        "addr": [40, 48],
        "policy": "preserve",
        "families": ["BM_DGain_N_status"],
        "why": "bookkeeping word per bass-management gain; observed 2 on every output",
    },
    {
        "name": "BM_DGain gains",
        "addr": [48, 56],
        "policy": "rewrite",
        "families": ["BM_DGain_N"],
        "why": "the -10 dB bass-management level; a documented configuration value",
    },
    {
        "name": "BM_Mixer status matrix",
        "addr": [56, 128],
        "policy": "preserve",
        "families": ["BM_Mixer_N_N_status"],
        "why": "the 1/2 flags are not a function of the value cells they belong to (two cells, "
        "same 00000000 value, different flags)",
    },
    {
        "name": "BM_Mixer value matrix",
        "addr": [128, 200],
        "policy": "preserve",
        "families": ["BM_Mixer_N_N"],
        "why": "all 72 cells are 00000000 in every reference file: encoding undetermined",
    },
    {
        "name": "BM_Mixer polarity matrix",
        "addr": [200, 272],
        "policy": "preserve",
        "families": ["BM_Mixer_N_N_pol"],
        "why": "all cells 0 in every reference file: active level undetermined",
    },
    {
        "name": "bass-management crossovers",
        "addr": [272, 592],
        "policy": "rewrite",
        "families": ["BM_BPF_N_N"],
        "why": "8 outputs x (low-pass + high-pass) 4th-order slots - the crossover a codec sets",
    },
    {
        "name": "Out_Mixer status matrix",
        "addr": [592, 656],
        "policy": "preserve",
        "families": ["Out_Mixer_N_N_status"],
        "why": "1/2 bookkeeping flags, not derivable from the matrix cells",
    },
    {
        "name": "Out_Mixer value matrix",
        "addr": [656, 720],
        "policy": "preserve",
        "families": ["Out_Mixer_N_N"],
        "why": "all 64 cells 00000000 in every reference file: encoding undetermined",
    },
    {
        "name": "Out_Mixer polarity matrix",
        "addr": [720, 784],
        "policy": "preserve",
        "families": ["Out_Mixer_N_N_pol"],
        "why": "all cells 0 in every reference file: active level undetermined",
    },
    {
        "name": "global meters",
        "addr": [784, 824],
        "policy": "preserve",
        "families": ["Meter_In_N", "Meter_D_In_N", "Meter_D_Out_N", "Meter_Comp_N", "Meter_Out_N"],
        "why": "live telemetry that reads 0 in a saved file and is overwritten the moment the "
        "device runs",
    },
    {
        "name": "per-output blocks",
        "addr": [824, 1656],
        "policy": "mixed",
        "families": [
            "DGain_N_N",
            "DGain_N_N_status",
            "COMP_N_N_status",
            "COMP_N_N_threshold",
            "COMP_N_N_gain",
            "COMP_N_N_ratio",
            "COMP_N_N_knee",
            "COMP_N_N_atime",
            "COMP_N_N_rtime",
            "Delay_N_N",
            "Meter_N_N",
            "polarity_out_N_N",
            "PEQ_N_N",
            "BPF_N_N",
        ],
        "why": "the payload a codec exists for: gains, delays, compressor scalars, 10 PEQ slots "
        "and 2 crossover slots per output - but the block's two status words, its three meters "
        "and its polarity cell are preserve-only (see output_block slots)",
    },
]


def build() -> dict[str, Any]:
    files = read_all()
    reference = files["A"]
    by_family: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in reference:
        by_family[family_of(e["name"])].append(e)
    unknown = sorted(set(by_family) - set(FAMILY_SPEC))
    missing = sorted(set(FAMILY_SPEC) - set(by_family))
    if unknown or missing:
        raise SystemExit(f"family set drifted: unknown={unknown} missing={missing}")

    families = [
        build_family(p, by_family[p], min(by_family[p], key=lambda e: e["addr"]))
        for p in sorted(by_family, key=lambda p: min(e["addr"] for e in by_family[p]))
    ]

    # every family must address identically in all three presets
    reference_map = sorted((e["name"], e["addr"], e["words"]) for e in reference)
    for alias, entries in files.items():
        if alias == "A":
            continue
        theirs = sorted((e["name"], e["addr"], e["words"]) for e in entries)
        if reference_map != theirs:
            raise SystemExit(f"{alias}: address layout differs from A")

    word_space = tile_check(reference)
    return {
        "schema": "minidsp-addr-map/1",
        "generated_by": "scripts/dev/minidsp_addrmap.py",
        "hand_edit": "no - regenerate with `scripts/dev/minidsp_addrmap.py`",
        "device": {
            "model": "miniDSP 2x4x9 Flex HTx",
            "settings_version": "1.1.17",
            "settings_defn": "2.0",
            "dspversion": "113",
            "sample_rate_hz": SAMPLE_RATE_HZ,
            "sample_rate_note": "not stated in the file; derived from Delay_* whose hex "
            "word is round(dec_ms * 48) samples",
            "input_count": 8,
            "output_count": 8,
        },
        "evidence_files": {k: f"tests/fixtures/minidsp/{v}" for k, v in EVIDENCE_FILES.items()},
        "word_space": word_space,
        "document_order": document_order_check(reference),
        "output_block": output_block(reference),
        "regions": REGIONS,
        "regions_tile_word_space": regions_tile_word_space(REGIONS, word_space["words"]),
        "families": families,
    }


def dump_table(doc: dict[str, Any]) -> None:
    print(
        f"word space {doc['word_space']['first_addr']}..{doc['word_space']['last_addr_exclusive']}"
        f" = {doc['word_space']['words']} words, tiles_exactly="
        f"{doc['word_space']['tiles_exactly']}"
    )
    print(f"{'pattern':<22}{'elem':<8}{'n':>4} {'addr formula':<30} {'words':>5}  unit")
    for f in doc["families"]:
        print(
            f"{f['pattern']:<22}{f['element']:<8}{f['count_per_file']:>4} "
            f"{f['addr']['formula']:<30} {f['words_per_entry']:>5}  {f['unit']}"
            f"  [{'OK' if f['addr']['all_addresses_predicted'] else 'MISFIT'}]"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed JSON is stale")
    ap.add_argument("--dump", action="store_true", help="print a table instead of writing")
    ap.add_argument("--stdout", action="store_true", help="print the JSON to stdout")
    args = ap.parse_args(argv)
    doc = build()
    text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if args.dump:
        dump_table(doc)
        return 0
    if args.stdout:
        sys.stdout.write(text)
        return 0
    if args.check:
        if not OUT_PATH.exists():
            print(f"{OUT_PATH}: missing", file=sys.stderr)
            return 1
        if OUT_PATH.read_text() != text:
            print(f"{OUT_PATH} is stale: run scripts/dev/minidsp_addrmap.py", file=sys.stderr)
            return 1
        print(f"{OUT_PATH}: up to date")
        return 0
    OUT_PATH.write_text(text)
    print(f"wrote {OUT_PATH} ({len(doc['families'])} families, {doc['word_space']['words']} words)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
