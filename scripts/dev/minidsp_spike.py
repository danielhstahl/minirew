#!/usr/bin/env python
"""The Flex HT settings-XML spike: the numerics behind ``docs/minidsp-xml.md``.

    scripts/dev/minidsp_spike.py            print the full verification report
    scripts/dev/minidsp_spike.py --quiet    same, but only the summary lines

This is the scratch code the spike was done in, kept because it *is* the proof: every
claim in ``docs/minidsp-xml.md`` and ``docs/adr/0001-flex-ht-settings-xml-schema.md``
either points at a line of a reference file (see ``data/minidsp_addr_map.json`` for the
address side) or is recomputed here.  ``tests/test_minidsp_xml_schema.py`` asserts the
same facts, so a claim that stops being true fails the suite instead of quietly ageing.

The three reference presets live in ``tests/fixtures/minidsp/`` and are cited as
``A``/``B``/``C`` (``tests/fixtures/README.md`` has the provenance).
"""

from __future__ import annotations

import argparse
import math
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import numpy as np
from scipy import signal

from minirew.minidsp import biquads as bq

REPO = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
MSO_DIR = REPO / "tests" / "fixtures" / "mso"

#: Aliases used by the docs.
EVIDENCE_FILES = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}

#: Sample rate the delay words imply; the file itself never says it.
SAMPLE_RATE_HZ = 48000

#: One biquad slot that does nothing: b0=1, everything else 0.
IDENTITY: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 0.0)

RE_CITATION = re.compile(r"`([\w .\-]+\.xml):(\d+) ([\w]+)`")

# ---------------------------------------------------------------------------------
# float32 word codec
# ---------------------------------------------------------------------------------


def f32hex(value: float) -> str:
    """Encode one coefficient the way the file does: IEEE-754 binary32, big-endian, 8 hex
    digits, lower case."""
    return struct.pack(">f", value).hex()


def hexf32(word: str) -> float:
    """Decode one ``hex`` word back to a Python float (exact: binary32 fits in a double)."""
    return struct.unpack(">f", bytes.fromhex(word))[0]


def decode_words(words: list[str]) -> list[float]:
    return [hexf32(w) for w in words]


def encode_words(values: list[float]) -> list[str]:
    return [f32hex(v) for v in values]


def stages_of(values: list[float]) -> list[list[float]]:
    """Split a slot's coefficient list into its 5-word biquad sections."""
    return [values[i : i + 5] for i in range(0, len(values), 5)]


def is_identity(stage: list[float]) -> bool:
    """True for a pass-through section, with either signed zero."""
    return len(stage) == 5 and float(stage[0]) == 1.0 and all(float(x) == 0.0 for x in stage[1:])


def fold_negative_zero(words: Any) -> list[float]:
    """``words`` with -0.0 folded onto 0.0, for comparisons (docs §3)."""
    return [0.0 if float(word) == 0.0 else float(word) for word in words]


# ---------------------------------------------------------------------------------
# delay codec (the one family that is not a float)
# ---------------------------------------------------------------------------------


def ms_to_samples(ms: float, fs: int = SAMPLE_RATE_HZ) -> int:
    """``hex`` word of a ``Delay_*`` item.

    Round-to-nearest; at 0.01 ms display granularity and 48 kHz a tie is arithmetically
    impossible (``ms * 48`` is always a multiple of 12/25), so the tie-breaking rule is
    not observable from the fixtures.
    """
    return int(math.floor(ms * fs / 1000.0 + 0.5))


def samples_to_ms(samples: int, fs: int = SAMPLE_RATE_HZ) -> float:
    """The ``dec`` value, to the two decimals the file prints."""
    return round(samples * 1000.0 / fs, 2)


# ---------------------------------------------------------------------------------
# biquad design (stored convention: [b0, b1, b2, -a1, -a2], a0 == 1)
# ---------------------------------------------------------------------------------


def to_stored(b: list[float], a: list[float]) -> list[float]:
    """Normalise ``scipy``-style ``(b, a)`` (``a[0] == 1``) into the five stored words."""
    return [b[0], b[1], b[2], -a[1], -a[2]]


def design_peq(f0_hz: float, q: float, boost_db: float, fs: int = SAMPLE_RATE_HZ) -> list[float]:
    """The device's ``type=PK`` slot, reproduced bit-for-bit.

    The formula lives in :func:`minirew.minidsp.biquads.peaking` and this is a thin
    wrapper over it: with ``G = 10**(boost/40)``, ``w0 = 2*pi*f0/fs``,
    ``alpha = sin(w0)/(2*Q)`` and

        b = [1 + alpha*G, -2*cos(w0), 1 - alpha*G]
        a = [1 + alpha/G, -2*cos(w0), 1 - alpha/G]

    divided through by ``a[0]``.  ``|H(f0)| == boost_db`` and ``|H| -> 0 dB`` away from
    ``f0``.  Note the denominator uses ``alpha/G``: the textbook ``a = [1 - alpha*G, ...]``
    variant makes ``b`` the reverse of ``a`` and is therefore an all-pass, i.e. wrong.
    """
    return list(bq.peaking(f0_hz, q, boost_db, sample_rate_hz=fs).words)


def butter_sections(
    fc_hz: float, ftype: str, order: int, fs: int = SAMPLE_RATE_HZ
) -> list[list[float]]:
    """Second-order sections of a Butterworth / Linkwitz-Riley low- or high-pass.

    Thin wrapper over :func:`minirew.minidsp.biquads.butterworth`: ``order=2`` gives the
    single section a 4th-order Linkwitz-Riley is made of (LR4 = two identical
    Butterworth-2 sections, so a caller duplicates this one); ``order=4`` gives the two
    sections of a 4th-order Butterworth, lowest pole radius - lowest ``Q`` - first, which
    is the order the reference files use.

    The section gain matters more than it looks: the device normalises each section to
    unity gain in its own passband (``b0 = (1 +- a1 + a2)/4``), and that is what reproduces
    the reference words bit-for-bit.  ``scipy``'s own habit of splitting the overall gain
    evenly across the two sections leaves each section of a 4th-order Butterworth ~0.5 %
    off - a difference far below any audible tolerance and large enough to fail a
    bit-exact comparison, which is the trap this ticket fell into first.
    """
    sections = bq.butterworth(
        fc_hz, order, ftype="lowpass" if ftype == "low" else "highpass", sample_rate_hz=fs
    )
    return [list(section.words) for section in sections]


def designed(kind: str, fc_hz: float, _freqs: np.ndarray | None = None) -> list[list[float]]:
    """Sections the codec would generate for ``kind``/``fc`` (LR4 duplicates butter2)."""
    designer = bq.linkwitz_riley if kind.startswith("LR") else bq.butterworth
    sections = designer(
        fc_hz, int(kind.rsplit("_", 1)[1]), ftype="lowpass" if "LPF" in kind else "highpass"
    )
    return [list(section.words) for section in sections]


def cascade_response_dB(stages: list[list[float]], freqs: np.ndarray, fs: int = SAMPLE_RATE_HZ):
    """Magnitude in dB of the cascade of stored-convention sections."""
    out = np.ones(len(freqs), dtype=complex)
    for stage in stages:
        _, h = signal.freqz(
            stage[0:3], [1.0, -stage[3], -stage[4]], worN=np.asarray(freqs, float), fs=fs
        )
        out *= h
    return 20.0 * np.log10(np.maximum(np.abs(out), 1e-15))


def ideal_response_dB(
    kind: str, fc_hz: float, freqs: np.ndarray, fs: int = SAMPLE_RATE_HZ
) -> np.ndarray:
    """Reference magnitude for a filter ``type``: ``LR*PF_4`` -> butter2 squared,
    ``BW*PF_4`` -> butter4."""
    ftype = "low" if "LPF" in kind else "high"
    if kind.startswith("LR"):
        b, a = signal.butter(2, fc_hz, ftype, fs=fs)
        order = 2
    else:
        b, a = signal.butter(4, fc_hz, ftype, fs=fs)
        order = 1
    _, h = signal.freqz(b, a, worN=np.asarray(freqs, float), fs=fs)
    return 20.0 * np.log10(np.maximum(np.abs(h) ** order, 1e-15))


def pole_radii(stage: list[float]) -> list[float]:
    return sorted(round(float(abs(z)), 6) for z in np.roots([1.0, -stage[3], -stage[4]]))


# ---------------------------------------------------------------------------------
# fixture access
# ---------------------------------------------------------------------------------


def element_lines(path: Path) -> dict[str, int]:
    """Line number of the opening tag of every named element (1-based)."""
    out: dict[str, int] = {}
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        m = re.search(r'<(item|filter|label) name="([^"]+)"', line)
        if m:
            out.setdefault(m.group(2), i)
    for tag in ("timestamp", "lastsaved", "dspversion", "link", "setting"):
        for i, line in enumerate(path.read_text().splitlines(), start=1):
            if line.lstrip().startswith(f"<{tag}"):
                out.setdefault(tag, i)
                break
    return out


def read_alias(alias: str) -> list[dict[str, Any]]:
    """Every ``<item>``/``<filter>`` of one preset, in document order."""
    path = FIXTURE_DIR / EVIDENCE_FILES[alias]
    lines = element_lines(path)
    out: list[dict[str, Any]] = []
    for el in ET.parse(path).getroot():
        if el.tag not in ("item", "filter"):
            continue
        kids = {c.tag: (c.text or "").strip() for c in el}
        dec = kids.get("dec", "")
        hexs = kids.get("hex", "")
        out.append(
            {
                "alias": alias,
                "file": EVIDENCE_FILES[alias],
                "tag": el.tag,
                "name": el.get("name") or "",
                "addr": int(el.get("addr") or "0"),
                "line": lines.get(el.get("name") or "", 0),
                "dec": [s.strip() for s in dec.split(",")] if dec else [],
                "hex": [s.strip() for s in hexs.split(",")] if hexs else [],
                "freq": float(kids.get("freq", "0") or 0),
                "q": float(kids.get("q", "0") or 0),
                "boost": float(kids.get("boost", "0") or 0),
                "type": kids.get("type", ""),
                "bypass": kids.get("bypass", ""),
            }
        )
    return out


def read(alias: str = "A") -> list[dict[str, Any]]:
    return read_alias(alias)


def items_of(alias: str = "A") -> list[dict[str, Any]]:
    return [e for e in read_alias(alias) if e["tag"] == "item"]


def filters_of(alias: str = "A") -> list[dict[str, Any]]:
    return [e for e in read_alias(alias) if e["tag"] == "filter"]


def find(alias: str, name: str) -> dict[str, Any]:
    for entry in read_alias(alias):
        if entry["name"] == name:
            return entry
    raise KeyError(f"{alias}:{name}")


def is_applied(entry: dict[str, Any]) -> bool:
    """``<bypass>0</bypass>`` means the slot is applied; ``1`` means it is bypassed."""
    return entry["bypass"] == "0"


def mso_sections(which: int) -> list[list[float]]:
    """MSO's exported biquads as ``[[b0,b1,b2,a1,a2], ...]`` in file order."""
    text = (MSO_DIR / f"Sub Channel {which}.txt").read_text()
    values = [float(tok.split("=")[1]) for tok in text.replace(",", " ").split() if "=" in tok]
    return stages_of(values)


def float32_pairs(alias: str = "A") -> list[tuple[str, str, str]]:
    """``(name, dec, hex)`` for every value the file states twice as a float32."""
    out = []
    for e in read_alias(alias):
        if e["tag"] == "item":
            fam = re.sub(r"\d+", "N", e["name"])
            if fam.endswith("_status") or fam.startswith(("Delay", "Meter")):
                continue
            out.append((e["name"], e["dec"][0], e["hex"][0]))
        else:
            out.extend(zip([e["name"]] * len(e["dec"]), e["dec"], e["hex"], strict=True))
    return out


def citation_pairs() -> list[tuple[str, str, str]]:
    """Every float32 pair across all three presets (the >=50 the acceptance criterion asks
    for is ~4 200)."""
    return [pair for alias in sorted(EVIDENCE_FILES) for pair in float32_pairs(alias)]


# ---------------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------------


def report(quiet: bool = False) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    pairs = citation_pairs()
    exact = [p for p in pairs if f32hex(float(p[1])) == p[2]]
    signed_zero = [p for p in pairs if p[2] == "80000000" and float(p[1]) == 0.0]
    facts["float32_values_checked"] = len(pairs)
    facts["float32_exact"] = len(exact)
    facts["float32_signed_zero_only"] = len(signed_zero)
    facts["float32_other_mismatch"] = len(pairs) - len(exact) - len(signed_zero)

    delays = [e for e in items_of("A") if re.fullmatch(r"Delay_\d+_0", e["name"])]
    facts["delay_words_match_round_ms_x_48"] = all(
        ms_to_samples(float(e["dec"][0])) == int(e["hex"][0], 16) for e in delays
    )
    facts["delay_items_checked"] = len(delays)

    # tiling of the address space
    entries = read("A")
    covered: dict[int, int] = {}
    for e in entries:
        words = 1 if e["tag"] == "item" else len(e["hex"])
        for w in range(words):
            covered[e["addr"] + w] = covered.get(e["addr"] + w, 0) + 1
    hi = max(e["addr"] + (1 if e["tag"] == "item" else len(e["hex"])) for e in entries)
    facts["address_words"] = hi
    facts["address_tiles_exactly"] = set(covered.values()) == {1} and len(covered) == hi

    # bypass polarity, the four independent lines of evidence
    proofs = []
    for alias, name, why in (
        (
            "A",
            "PEQ_7_1",
            "MSO's exported biquad, loaded and live (bit-for-bit equal to 'mso/Sub Channel 1.txt')",
        ),
        ("A", "PEQ_7_3", "third MSO section on the same output"),
        ("A", "PEQ_8_1", "MSO's first section on the other sub output"),
        ("A", "BM_BPF_1_1", "the 100 Hz LR4 low-pass the satellites need to be crossed at"),
        ("A", "BM_BPF_1_5", "its high-pass partner"),
        ("A", "PEQ_1_1", "an empty slot: identity coefficients"),
        ("A", "PEQ_1_2", "another empty slot"),
        ("A", "PEQ_1_4", "a -8.5 dB cut that upstream documents as switched off"),
        ("A", "BPF_1_1", "a 100 Hz low-pass that would band-limit a full-range satellite"),
        ("C", "PEQ_1_4", "the same leftover cut, present in the earliest preset too"),
        ("C", "BM_BPF_3_5", "the one crossover slot of the unused output 3"),
    ):
        e = find(alias, name)
        proofs.append(
            {
                "cite": f"{EVIDENCE_FILES[alias]}:{e['line']} {name}",
                "type": e["type"],
                "freq": e["freq"],
                "q": e["q"],
                "boost": e["boost"],
                "bypass": e["bypass"],
                "coefficients_are_identity": is_identity(stages_of(decode_words(e["hex"]))[0]),
                "reading": "applied" if is_applied(e) else "bypassed",
                "why_it_decides_the_direction": why,
            }
        )
    facts["bypass_evidence"] = proofs

    # PK metadata is authoritative: recompute and compare the words
    pk = []
    for e in filters_of("A"):
        if e["type"] != "PK":
            continue
        stage = stages_of(decode_words(e["hex"]))[0]
        if is_identity(stage):
            continue
        want = encode_words(design_peq(e["freq"], e["q"], e["boost"]))
        pk.append(
            {
                "cite": f"{EVIDENCE_FILES[e['alias']]}:{e['line']} {e['name']}",
                "freq": e["freq"],
                "q": e["q"],
                "boost": e["boost"],
                "bypass": e["bypass"],
                "bit_exact": want == e["hex"],
            }
        )
    facts["pk_slots_recomputed"] = pk

    # Every rebuildable slot of every preset, from its own metadata: hex bit-for-bit and
    # dec as a float64 design (docs §6).  This is mini-yyl.3's contract, run through the
    # shipped codec rather than a copy of its arithmetic.
    rebuilds = []
    worst_dec_rel = 0.0
    for alias in sorted(EVIDENCE_FILES):
        for e in filters_of(alias):
            spec = bq.FILTER_TYPES.get(e["type"])
            if spec is None or not spec.rebuildable:
                continue  # 'adv' carries imported words; its metadata is decoration
            got = bq.design(e["type"], e["freq"], e["q"], e["boost"], slot=e["name"])
            stored = decode_words(e["hex"])
            reference = [float(text) for text in e["dec"]]
            rel = max(
                (
                    abs(a - b) / abs(b) if b else abs(a - b)
                    for a, b in zip(got.coefficients, reference, strict=True)
                ),
                default=0.0,
            )
            worst_dec_rel = max(worst_dec_rel, rel)
            rebuilds.append(
                {
                    "cite": f"{EVIDENCE_FILES[alias]}:{e['line']} {e['name']}",
                    "type": e["type"],
                    "words": len(stored),
                    "hex_bit_exact": got.hex_text == ",".join(e["hex"]),
                    "apart_from_signed_zero": fold_negative_zero(got.quantized_coefficients)
                    == fold_negative_zero(stored),
                    "dec_worst_rel": rel,
                    "dec_text_verbatim": got.dec_text == ",".join(e["dec"]),
                }
            )
    facts["slot_rebuilds"] = rebuilds
    facts["slot_rebuild_count"] = len(rebuilds)
    facts["slot_rebuild_bit_exact"] = sum(1 for r in rebuilds if r["hex_bit_exact"])
    facts["slot_rebuild_signed_zero_only"] = sum(1 for r in rebuilds if r["apart_from_signed_zero"])
    facts["slot_rebuild_worst_dec_rel"] = worst_dec_rel
    facts["slot_rebuild_pk_dec_text_verbatim"] = all(
        r["dec_text_verbatim"] for r in rebuilds if r["type"] == "PK"
    )

    # 4th-order designs: response of the stored cascade against the ideal response
    kinds = []
    freqs = np.logspace(0, math.log10(20000), 400)
    for e in filters_of("A"):
        if e["type"] not in ("LRLPF_4", "LRHPF_4", "BWLPF_4", "BWHPF_4"):
            continue
        sections = [s for s in stages_of(decode_words(e["hex"])) if not is_identity(s)]
        got = cascade_response_dB(sections, freqs)
        ideal = ideal_response_dB(e["type"], e["freq"], freqs)
        band = ideal > -60.0
        kinds.append(
            {
                "cite": f"{EVIDENCE_FILES[e['alias']]}:{e['line']} {e['name']}",
                "type": e["type"],
                "freq": e["freq"],
                "bypass": e["bypass"],
                "used_sections": len(sections),
                "sections_identical": len(sections) == 2 and sections[0] == sections[1],
                "max_dev_dB_in_band": float(np.max(np.abs(got[band] - ideal[band]))),
                "max_dev_dB_vs_designed": float(
                    np.max(
                        np.abs(
                            got[band]
                            - cascade_response_dB(designed(e["type"], e["freq"], freqs), freqs)[
                                band
                            ]
                        )
                    )
                ),
                "pole_radii_first_section": pole_radii(sections[0]),
                "gain_at_fc_dB": float(cascade_response_dB(sections, np.array([e["freq"]]))[0]),
            }
        )
    facts["cascade_checks"] = kinds

    # MSO cross-fixture proof
    mso = []
    for which, peq in ((1, "PEQ_7"), (2, "PEQ_8")):
        for i, section in enumerate(mso_sections(which), start=1):
            slot = find("A", f"{peq}_{i}")
            mso.append(
                {
                    "cite": f"{EVIDENCE_FILES['A']}:{slot['line']} {slot['name']}",
                    "type": slot["type"],
                    "bypass": slot["bypass"],
                    "bit_exact_to_mso_export": encode_words(section) == slot["hex"],
                }
            )
    facts["mso_cross_check"] = mso

    # 'adv' slots: the coefficients are authoritative, the metadata is not
    adv = []
    ladder: dict[int, list[float]] = {}
    for e in filters_of("A"):
        if e["type"] == "adv":
            stored = stages_of(decode_words(e["hex"]))[0]
            adv.append(
                {
                    "cite": f"{EVIDENCE_FILES[e['alias']]}:{e['line']} {e['name']}",
                    "freq": e["freq"],
                    "q": e["q"],
                    "boost": e["boost"],
                    "bypass": e["bypass"],
                    "metadata_matches_stored_coefficients": design_peq(
                        e["freq"], e["q"], e["boost"]
                    )
                    == stored,
                }
            )
        elif is_identity(stages_of(decode_words(e["hex"]))[0]):
            slot = int(re.findall(r"\d+", e["name"])[-1])
            ladder.setdefault(slot, []).append(e["freq"])
    facts["adv_slots"] = adv
    facts["empty_slot_default_freq_hz"] = {k: sorted(set(v)) for k, v in sorted(ladder.items())}

    if not quiet:
        for key, value in facts.items():
            if isinstance(value, list):
                if len(value) > 40:
                    print(f"\n== {key} ({len(value)} rows - see the aggregate facts above)")
                    continue
                print(f"\n== {key} ({len(value)} rows)")
                for row in value:
                    print("  " + "  ".join(f"{k}={v}" for k, v in row.items()))
            else:
                print(f"{key}: {value}")
    return facts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quiet", action="store_true", help="summary lines only")
    args = ap.parse_args(argv)
    facts = report(quiet=args.quiet)
    ok = (
        facts["float32_other_mismatch"] == 0
        and facts["float32_values_checked"] >= 50
        and facts["delay_words_match_round_ms_x_48"]
        and facts["address_tiles_exactly"]
        and all(row["bit_exact"] for row in facts["pk_slots_recomputed"])
        and facts["slot_rebuild_count"] == 330
        and facts["slot_rebuild_signed_zero_only"] == facts["slot_rebuild_count"]
        and facts["slot_rebuild_worst_dec_rel"] <= 1e-9
        and facts["slot_rebuild_pk_dec_text_verbatim"]
        and all(row["bit_exact_to_mso_export"] for row in facts["mso_cross_check"])
        and all(row["max_dev_dB_in_band"] < 0.01 for row in facts["cascade_checks"])
        and all(row["max_dev_dB_vs_designed"] < 0.01 for row in facts["cascade_checks"])
        and facts["adv_slots"]
        and not any(row["metadata_matches_stored_coefficients"] for row in facts["adv_slots"])
    )
    print("report:", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
