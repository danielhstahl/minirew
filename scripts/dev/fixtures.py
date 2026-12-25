#!/usr/bin/env python3
"""The vendored miniDSP / REW / MSO reference fixtures: manifest, verifier, fetch plan.

Ticket ``mini-me4.5`` vendors real user data under ``tests/fixtures/`` so that every later
ticket asserts against measurements somebody actually made instead of invented numbers.
The rules this module enforces:

* **one manifest** - ``tests/fixtures/expected.json`` holds the upstream provenance, the
  sha256 + byte size + derived *shape* of every vendored file, and the known-good outcomes
  transcribed from the upstream READMEs (delays, SPL gains, MSO sub trims, crossover).
* **probes, not prose** - a file's ``shape`` is *computed* by the probe for its ``kind``
  (``--refresh`` records it, ``--check`` recomputes it).  A fixture that drifts is caught
  even if nobody re-reads it.
* **nothing here imports minirew or numpy** - the script has to run on a bare checkout,
  before ``uv sync``, on any machine with python3 + curl.  The tests do the
  minirew-side checks (e.g. ``minirew.calibration.load_calibration`` on the UMIK files).
* **the shell is thin** - ``scripts/dev/fetch_fixtures.sh`` only downloads what
  ``--plan`` prints and then re-runs ``--check`` here.

Commands::

    --check              verify the tree against the manifest (default; exit 1 on drift)
    --refresh            recompute sha256/bytes/shape in the manifest after a deliberate
                         vendoring change, then report what moved
    --plan               print "<url>\\t<destination>" for every fixture (what fetch runs)
    --summary            human-readable dump of the manifest and the derived expectations

The expected-result helpers (:func:`derived_delays_ms`, :func:`derived_spl_gains_db`,
:func:`derived_sub_dgains_db`) are the machine-readable version of the arithmetic the
upstream READMEs do by hand: they recompute the known-good outcome from the raw readings
so a transcription typo in ``expected.json`` fails loudly instead of silently becoming the
new truth.
"""

from __future__ import annotations

import argparse
import cmath
import hashlib
import json
import math
import re
import struct
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
FIXTURES_DIR = REPO / "tests" / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "expected.json"
README_PATH = FIXTURES_DIR / "README.md"

KINDS = (
    "flex_ht_xml",
    "umik_calibration",
    "mso_biquads",
    "target_curve",
    "rew_measurement",
)

#: float32 has ~1.2e-7 relative precision; the settings XML stores both the design value
#: (``dec``, double) and what the device loads (``hex``, one big-endian float32 word per
#: coefficient), so those two may differ by up to a float32 epsilon.
FLOAT32_RTOL = 1e-6

_RAW_URL = "https://raw.githubusercontent.com/{repo}/{ref}/{upstream_path}"


# =================================================================================
# manifest
# =================================================================================


@dataclass(frozen=True)
class Upstream:
    """Where the fixtures came from.  ``commit`` is pinned and named in the README."""

    repo: str
    commit: str
    branch: str = "master"
    committed_at: str = ""
    committed_by: str = ""
    attribution: str = ""
    license_note: str = ""

    @property
    def ref(self) -> str:
        return self.commit or self.branch

    def url(self, upstream_path: str) -> str:
        return _RAW_URL.format(
            repo=self.repo, ref=self.ref, upstream_path=quote_path(upstream_path)
        )


@dataclass
class Fixture:
    """One vendored file: its home in the tree, its home upstream, and its probe output."""

    path: str
    kind: str
    upstream_path: str
    sha256: str = ""
    bytes: int = 0
    shape: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    @property
    def posix(self) -> str:
        return self.path.replace("\\", "/")

    def abs(self, fixtures_dir: Path) -> Path:
        return fixtures_dir / self.path


@dataclass
class Manifest:
    upstream: Upstream
    device: dict[str, Any]
    channels: dict[str, dict[str, Any]]
    expected: dict[str, Any]
    fixtures: list[Fixture]
    schema: int = 1

    def fixture(self, path: str) -> Fixture:
        for fixture in self.fixtures:
            if fixture.posix == path:
                return fixture
        raise KeyError(f"{path} is not in the manifest")

    def paths(self) -> list[str]:
        return [f.posix for f in self.fixtures]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "upstream": {
                "repo": self.upstream.repo,
                "commit": self.upstream.commit,
                "branch": self.upstream.branch,
                "committed_at": self.upstream.committed_at,
                "committed_by": self.upstream.committed_by,
                "license": self.upstream.license_note,
                "attribution": self.upstream.attribution,
                "raw_url_template": _RAW_URL,
            },
            "device": self.device,
            "channels": self.channels,
            "expected": self.expected,
            "fixtures": [
                {
                    "path": f.posix,
                    "kind": f.kind,
                    "upstream_path": f.upstream_path,
                    "sha256": f.sha256,
                    "bytes": f.bytes,
                    "shape": f.shape,
                    "expect": f.expect,
                    "note": f.note,
                }
                for f in self.fixtures
            ],
        }


def load_manifest(path: Path | None = None) -> Manifest:
    """Read ``expected.json``."""
    raw = json.loads(Path(path or MANIFEST_PATH).read_text(encoding="utf-8"))
    up = raw["upstream"]
    upstream = Upstream(
        repo=up["repo"],
        commit=up["commit"],
        branch=up.get("branch", "master"),
        committed_at=up.get("committed_at", ""),
        committed_by=up.get("committed_by", ""),
        attribution=up.get("attribution", ""),
        license_note=up.get("license", ""),
    )
    fixtures = [
        Fixture(
            path=item["path"],
            kind=item["kind"],
            upstream_path=item["upstream_path"],
            sha256=item.get("sha256", ""),
            bytes=int(item.get("bytes", 0)),
            shape=dict(item.get("shape", {})),
            expect=dict(item.get("expect", {})),
            note=item.get("note", ""),
        )
        for item in raw["fixtures"]
    ]
    return Manifest(
        upstream=upstream,
        device=dict(raw.get("device", {})),
        channels=dict(raw.get("channels", {})),
        expected=dict(raw.get("expected", {})),
        fixtures=fixtures,
        schema=int(raw.get("schema", 1)),
    )


def save_manifest(manifest: Manifest, path: Path | None = None) -> Path:
    """Write the manifest back out, sorted keys so a refresh diff is only real change."""
    target = Path(path or MANIFEST_PATH)
    text = json.dumps(manifest.to_dict(), indent=2, sort_keys=True, ensure_ascii=False)
    target.write_text(text + "\n", encoding="utf-8")
    return target


# =================================================================================
# hashing + probes (the "shape" of a fixture)
# =================================================================================


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def quote_path(upstream_path: str) -> str:
    """Percent-encode the path segments of an upstream path (they contain spaces)."""
    from urllib.parse import quote

    return "/".join(quote(segment) for segment in upstream_path.split("/"))


def probe(path: Path, kind: str) -> dict[str, Any]:
    """Compute the shape record for one vendored file."""
    if kind == "flex_ht_xml":
        return read_flex_ht(path).shape()
    if kind == "umik_calibration":
        return probe_umik(path)
    if kind == "mso_biquads":
        return probe_mso_biquads(path)
    if kind == "target_curve":
        return probe_curve(path)
    if kind == "rew_measurement":
        return probe_rew_measurement(path)
    raise ValueError(f"unknown fixture kind {kind!r} (expected one of {', '.join(KINDS)})")


# ---------------------------------------------------------------------------------
# Flex HT settings XML (deliberately a probe, not a codec - see the mini-yyl epic)
# ---------------------------------------------------------------------------------


#: device filter type strings that mean "low-pass / high-pass of a crossover pair".
_BM_LOW = "LRLPF_4"
_BM_HIGH = "LRHPF_4"


def float32_word(word: str) -> float:
    """Decode one big-endian float32 hex word (how the settings XML stores a coefficient)."""
    return struct.unpack(">f", bytes.fromhex(word.strip()))[0]


def dec_matches_float32_words(
    decimals: Sequence[float], words: Sequence[str], rtol: float = FLOAT32_RTOL
) -> bool:
    """Do the ``dec`` design values round-trip through the ``hex`` float32 words?

    The settings XML prints every filter coefficient twice: the double the designer
    asked for, and the float32 the device loads.  They must agree to within one float32
    epsilon - that gap is exactly what a biquad codec has to reproduce.
    """
    if len(decimals) != len(words) or not decimals:
        return False
    for value, word in zip(decimals, words, strict=True):
        decoded = float32_word(word)
        scale = max(abs(value), abs(decoded))
        if scale == 0.0:
            continue
        if abs(value - decoded) > rtol * scale:
            return False
    return True


def _dec_list(text: str | None) -> list[float]:
    if not text:
        return []
    return [float(token) for token in text.split(",") if token.strip()]


@dataclass
class Biquad:
    """One second-order section as REW/MSO export it: ``b0 b1 b2 a1 a2``, a0 = 1.

    The DSP (and therefore the MSO export) writes the denominator with flipped signs:
    ``y[n] = b0 x[n] + b1 x[n-1] + b2 x[n-2] + a1 y[n-1] + a2 y[n-2]``, i.e. the
    denominator polynomial is ``1 - a1 z^-1 - a2 z^-2``.  ``mini-yyl.3`` owns the full
    codec; this is only enough to check what the vendored exports do.
    """

    b0: float
    b1: float
    b2: float
    a1: float
    a2: float
    label: str = ""

    @property
    def numerator(self) -> tuple[float, float, float]:
        return (self.b0, self.b1, self.b2)

    @property
    def denominator(self) -> tuple[float, float, float]:
        return (1.0, -self.a1, -self.a2)

    def keys(self) -> dict[str, float]:
        return {"b0": self.b0, "b1": self.b1, "b2": self.b2, "a1": self.a1, "a2": self.a2}

    def poles(self) -> list[complex]:
        """Roots of the denominator - the pair ``1 - a1 z^-1 - a2 z^-2``."""
        return solve_quadratic(1.0, -self.a1, -self.a2)

    def is_stable(self) -> bool:
        return all(abs(pole) < 1.0 for pole in self.poles())

    def gain_db(self, freq: float, samplerate: float) -> float:
        """|H(f)| in dB at ``freq`` Hz, evaluated exactly (no FFT)."""
        z = cmath.exp(-2j * math.pi * freq / samplerate)
        num = self.b0 + self.b1 * z + self.b2 * z * z
        den = 1.0 - self.a1 * z - self.a2 * z * z
        return 20.0 * math.log10(abs(num / den))

    def band_db(self, freqs: Sequence[float], samplerate: float) -> tuple[float, float, float]:
        """(max, min, freq_at_min) in dB over ``freqs``, refined to the true extremes."""
        return band_extremes(lambda freq: self.gain_db(freq, samplerate), freqs)


def band_extremes(fn, freqs: Sequence[float]) -> tuple[float, float, float]:
    """Peak, trough and trough frequency of ``fn`` over a log grid.

    The coarse grid is refined by ternary search, so "this section is exactly a 6.0 dB
    cut" is a measured statement rather than an artefact of grid resolution.
    """
    gains = [fn(freq) for freq in freqs]
    low = min(range(len(gains)), key=lambda i: gains[i])
    high = max(range(len(gains)), key=lambda i: gains[i])
    minimum, centre = _refine(
        fn, freqs[max(0, low - 1)], freqs[min(len(freqs) - 1, low + 1)], "min"
    )
    maximum, _ = _refine(fn, freqs[max(0, high - 1)], freqs[min(len(freqs) - 1, high + 1)], "max")
    return maximum, minimum, float(centre)


def _refine(fn, f_lo: float, f_hi: float, want: str, iterations: int = 90) -> tuple[float, float]:
    """Ternary search for the extreme of a unimodal ``fn`` on ``[f_lo, f_hi]``."""
    for _ in range(iterations):
        if f_hi - f_lo <= 1e-7 * max(1.0, f_lo):
            break
        first = f_lo + (f_hi - f_lo) / 3.0
        second = f_hi - (f_hi - f_lo) / 3.0
        left, right = fn(first), fn(second)
        better = left < right if want == "min" else left > right
        # The extreme cannot lie in the third we just ruled out.
        f_lo, f_hi = (f_lo, second) if better else (first, f_hi)
    centre = 0.5 * (f_lo + f_hi)
    return fn(centre), centre


def cascade_gain_db(
    biquads: Iterable[Biquad], freqs: Sequence[float], samplerate: float
) -> list[float]:
    """Total gain of a cascade of sections, in dB, at each frequency."""
    sections = list(biquads)
    out = []
    for freq in freqs:
        total = 0.0
        for biquad in sections:
            total += biquad.gain_db(freq, samplerate)
        out.append(total)
    return out


def solve_quadratic(a: float, b: float, c: float) -> list[complex]:
    """Both roots of ``a z^2 + b z + c`` (complex, stable sort by (re, im))."""
    disc = b * b - 4.0 * a * c
    root: complex = math.sqrt(disc) if disc >= 0 else cmath.sqrt(disc)
    return sorted([(-b + root) / (2 * a), (-b - root) / (2 * a)], key=lambda z: (z.real, z.imag))


def log_grid(fmin: float, fmax: float, points: int = 240) -> list[float]:
    """``points`` frequencies, log spaced from ``fmin`` to ``fmax`` inclusive."""
    if points < 2:
        raise ValueError("need at least two points")
    if fmin <= 0 or fmax <= fmin:
        raise ValueError(f"bad band {fmin}-{fmax}")
    step = math.log(fmax / fmin) / (points - 1)
    return [fmin * math.exp(step * i) for i in range(points)]


@dataclass
class FlexHT:
    """The parts of a Flex HT settings file this repo needs to assert on.

    Not a codec: it reads output labels, output delay (device units: whole samples),
    output digital gain, the bass-management crossover filters and which PEQ slots are
    actually doing something.  ``mini-yyl.2`` will build the real ``DeviceConfig``.
    """

    path: Path
    version: str = ""
    defn: str = ""
    dspversion: str = ""
    lastsaved: str = ""
    counts: dict[str, Any] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    delays_samples: dict[int, int] = field(default_factory=dict)
    delays_ms: dict[int, float] = field(default_factory=dict)
    dgains_db: dict[int, float] = field(default_factory=dict)
    bm_dgain_db: dict[int, float] = field(default_factory=dict)
    crossovers: dict[int, dict[str, dict[str, Any]]] = field(default_factory=dict)
    peq_slots: dict[int, int] = field(default_factory=dict)
    active_peq: dict[int, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def output_count(self) -> int:
        return len(self.labels)

    def output_label(self, output: int) -> str:
        return self.labels[f"Output{output}"]

    def shape(self) -> dict[str, Any]:
        return {
            "root": "setting",
            "version": self.version,
            "defn": self.defn,
            "dspversion": self.dspversion,
            "elements": self.counts.get("elements", 0),
            "items": self.counts.get("item", 0),
            "filters": self.counts.get("filter", 0),
            "labels": self.counts.get("label", 0),
            "other_element_tags": sorted(self.counts.get("other", [])),
            "output_count": self.output_count,
            "output_labels": {f"Output{k}": v for k, v in sorted(self.labels.items())},
            "peq_slots_per_output": sorted(set(self.peq_slots.values())),
            "active_peq_per_output": {str(k): len(v) for k, v in sorted(self.active_peq.items())},
            "delay_samples": {str(k): v for k, v in sorted(self.delays_samples.items())},
            "delay_ms_text": {str(k): v for k, v in sorted(self.delays_ms.items())},
            "dgain_db": {str(k): v for k, v in sorted(self.dgains_db.items())},
            "bm_dgain_db": {str(k): v for k, v in sorted(self.bm_dgain_db.items())},
            "crossover": {
                str(out): {
                    slot: {
                        "type": info["type"],
                        "freq_hz": info["freq_hz"],
                        "active": info["active"],
                    }
                    for slot, info in sorted(slots.items())
                }
                for out, slots in sorted(self.crossovers.items())
            },
            "coefficients_with_both_encodings": sum(
                len(b["coefficients"]) for b in self.coefficient_blocks()
            ),
            "dec_within_float32_of_hex": all(
                dec_matches_float32_words(block["coefficients"], block["words"])
                for block in self.coefficient_blocks()
            ),
        }

    def crossover_of(self, output: int, slot: str) -> dict[str, Any]:
        """``slot`` is ``lp`` (satellite low-pass) or ``hp`` (sub high-pass)."""
        return self.crossovers.get(output, {}).get(slot, {})

    def coefficient_blocks(self) -> list[dict[str, Any]]:
        """Every filter block this probe read that carries both ``dec`` and ``hex``."""
        blocks: list[dict[str, Any]] = []
        for pair in self.crossovers.values():
            blocks.extend(pair.values())
        for sections in self.active_peq.values():
            blocks.extend(sections)
        return [block for block in blocks if block.get("coefficients") and block.get("words")]


def read_flex_ht(path: Path) -> FlexHT:
    root = ET.parse(str(path)).getroot()
    settings = FlexHT(path=Path(path))
    settings.version = root.attrib.get("version", "")
    settings.defn = root.attrib.get("defn", "")

    counts: dict[str, Any] = {}
    other_tags: set[str] = set()
    for element in root:
        counts[element.tag] = counts.get(element.tag, 0) + 1
        if element.tag not in ("item", "filter", "label"):
            other_tags.add(element.tag)
    counts["elements"] = len(list(root))
    counts["other"] = sorted(other_tags)
    settings.counts = counts

    delays_samples: dict[int, int] = {}
    delays_ms: dict[int, float] = {}
    dgains: dict[int, float] = {}
    bm_dgain: dict[int, float] = {}
    crossovers: dict[int, dict[str, dict[str, Any]]] = {}
    peq_slots: dict[int, int] = {}
    active_peq: dict[int, list[dict[str, Any]]] = {}

    for element in root:
        name = element.attrib.get("name", "")
        children = {child.tag: (child.text or "") for child in element}
        if element.tag == "label" and name.startswith("Output"):
            settings.labels[name] = element.attrib.get("text", "")
        elif element.tag == "lastsaved":
            settings.lastsaved = children.get("lastsaved") or (element.text or "")
        elif element.tag == "dspversion":
            settings.dspversion = element.text or ""
        elif element.tag == "item" and re.fullmatch(r"Delay_\d+(_0)?", name):
            output = int(re.findall(r"\d+", name)[0])
            # The device stores output delay as whole samples, in the same hex field the
            # coefficients use: 0x221 = 545 samples = 11.3542 ms at 48 kHz.
            delays_samples[output] = int(children.get("hex") or "0", 16)
            delays_ms[output] = float(children.get("dec", "0") or 0.0)
        elif element.tag == "item" and re.fullmatch(r"DGain_\d+_0", name):
            output = int(name.split("_")[1])
            dgains[output] = float(children.get("dec", "0") or 0.0)
        elif element.tag == "item" and re.fullmatch(r"BM_DGain_\d+", name):
            output = int(name.split("_")[2])
            bm_dgain[output] = float(children.get("dec", "0") or 0.0)
        elif element.tag == "filter":
            _absorb_filter(name, children, crossovers, peq_slots, active_peq)

    settings.delays_samples = delays_samples
    settings.delays_ms = delays_ms
    settings.dgains_db = dgains
    settings.bm_dgain_db = bm_dgain
    settings.crossovers = crossovers
    settings.peq_slots = peq_slots
    settings.active_peq = active_peq
    return settings


def _absorb_filter(
    name: str,
    children: dict[str, str],
    crossovers: dict[int, dict[str, dict[str, Any]]],
    peq_slots: dict[int, int],
    active_peq: dict[int, list[dict[str, Any]]],
) -> None:
    """Fold one ``<filter>`` into the crossover / PEQ buckets of a :class:`FlexHT`."""
    match = re.fullmatch(r"BM_BPF_(ALL|\d+)_([15])", name)
    info = {
        "type": children.get("type", ""),
        "freq_hz": float(children.get("freq", "0") or 0.0),
        "active": children.get("bypass", "1") == "0",
        "q": float(children.get("q", "0") or 0.0),
        "boost_db": float(children.get("boost", "0") or 0.0),
        "coefficients": _dec_list(children.get("dec")),
        "words": children.get("hex", "").split(",") if children.get("hex") else [],
    }
    if match:
        channel = match.group(1)
        if channel == "ALL":
            return
        output = int(channel)
        slot = "lp" if match.group(2) == "1" else "hp"
        crossovers.setdefault(output, {})[slot] = info
        return
    match = re.fullmatch(r"PEQ_(\d+)_(\d+)", name)
    if match:
        output = int(match.group(1))
        peq_slots[output] = peq_slots.get(output, 0) + 1
        trivial = info["coefficients"] in ([1.0, 0.0, 0.0, 0.0, 0.0], [])
        if info["active"] and not trivial:
            active_peq.setdefault(output, []).append({"slot": int(match.group(2)), **info})


def flex_ht_diff(a: FlexHT, b: FlexHT) -> dict[str, tuple[Any, Any]]:
    """Value-level differences between two settings files (``dec`` level, not bytes).

    Timestamps and the sign-of-zero difference in unused float32 filter words are noise;
    what a reader cares about is which *value* moved.
    """
    out: dict[str, tuple[Any, Any]] = {}
    for output in sorted(set(a.dgains_db) | set(b.dgains_db)):
        old, new = a.dgains_db.get(output), b.dgains_db.get(output)
        if old != new:
            out[f"DGain_{output}"] = (old, new)
    for output in sorted(set(a.delays_samples) | set(b.delays_samples)):
        old, new = a.delays_samples.get(output), b.delays_samples.get(output)
        if old != new:
            out[f"Delay_{output}"] = (old, new)
    for output in sorted(set(a.crossovers) | set(b.crossovers)):
        for slot in ("lp", "hp"):
            left, right = a.crossover_of(output, slot), b.crossover_of(output, slot)
            for key in ("freq_hz", "type", "active"):
                if left.get(key) != right.get(key):
                    out[f"BM_BPF_{output}_{slot}.{key}"] = (left.get(key), right.get(key))
    return out


# ---------------------------------------------------------------------------------
# UMIK calibration files
# ---------------------------------------------------------------------------------

_UMIK_HEADER_RE = re.compile(
    r"sens\w*\s*factor\s*=\s*(-?\d+(?:\.\d+)?)\s*dB"
    r"|again\s*=\s*(-?\d+(?:\.\d+)?)\s*dB"
    r"|serno\s*:\s*([A-Za-z0-9-]+)",
    re.IGNORECASE,
)


@dataclass
class UmiReading:
    """A UMIK ``.txt`` calibration file: header metadata + ``freq<TAB>correction_dB`` rows."""

    path: Path
    header: str = ""
    header_lines: list[str] = field(default_factory=list)
    lines: int = 0
    serial: str = ""
    sensitivity_factor_db: float = 0.0
    analog_gain_db: float = 0.0
    freqs: list[float] = field(default_factory=list)
    correction_db: list[float] = field(default_factory=list)

    @property
    def band_hz(self) -> tuple[float, float]:
        return (self.freqs[0], self.freqs[-1]) if self.freqs else (0.0, 0.0)

    def spacing_ratios(self) -> list[float]:
        return [self.freqs[i + 1] / self.freqs[i] for i in range(len(self.freqs) - 1)]

    def correction_at(self, freq: float) -> float:
        """Nearest-row correction in dB (the grid is dense: ~1/58 octave)."""
        if not self.freqs:
            raise ValueError(f"{self.path}: no rows")
        index = min(range(len(self.freqs)), key=lambda i: abs(self.freqs[i] - freq))
        return self.correction_db[index]


def read_umik(path: Path) -> UmiReading:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    reading = UmiReading(path=Path(path))
    rows = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        reading.lines += 1
        match = _UMIK_HEADER_RE.search(line)
        if match:
            reading.header = line
            reading.header_lines.append(line)
            for found in _UMIK_HEADER_RE.finditer(line):
                sens, again, serno = found.groups()
                if sens is not None:
                    reading.sensitivity_factor_db = float(sens)
                elif again is not None:
                    reading.analog_gain_db = float(again)
                elif serno is not None:
                    reading.serial = serno
            continue
        fields = line.split()
        try:
            freq = float(fields[0])
            correction = float(fields[1])
        except (ValueError, IndexError):
            reading.header_lines.append(line)
            continue
        reading.freqs.append(freq)
        reading.correction_db.append(correction)
        rows += 1
    if rows < 2:
        raise ValueError(f"{path}: no calibration rows found")
    return reading


def probe_umik(path: Path) -> dict[str, Any]:
    reading = read_umik(path)
    ratios = reading.spacing_ratios()
    lo, hi = reading.band_hz
    return {
        "lines": reading.lines,
        "points": len(reading.freqs),
        "band_hz": [round(lo, 3), round(hi, 3)],
        "header_lines": reading.header_lines,
        "serial": reading.serial,
        "sensitivity_factor_db": reading.sensitivity_factor_db,
        "analog_gain_db": reading.analog_gain_db,
        "log_spacing_ratio_spread": round(max(ratios) - min(ratios), 9) if ratios else 0.0,
        "max_abs_correction_db": round(max(abs(x) for x in reading.correction_db), 4),
        "correction_at_1khz_db": round(reading.correction_at(1000.0), 4),
    }


# ---------------------------------------------------------------------------------
# MSO exported biquads
# ---------------------------------------------------------------------------------

_BIQUAD_HEAD_RE = re.compile(r"^\s*biquad\s*(\d+)\s*,?\s*$", re.IGNORECASE | re.MULTILINE)
_BIQUAD_VALUE_RE = re.compile(r"\b([ab][012])\s*=\s*(-?\d+\.\d+(?:[eE][-+]?\d+)?)")


def parse_mso_biquads(path: Path) -> list[Biquad]:
    """Parse an MSO ``exported biquads`` text file (``biquadN,`` + ``b0=...,`` lines)."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    blocks = _BIQUAD_HEAD_RE.split(text)
    out: list[Biquad] = []
    # re.split keeps the captured section number: [pre, "1", body, "2", body, ...]
    for index in range(1, len(blocks) - 1, 2):
        label, body = f"biquad{blocks[index]}", blocks[index + 1]
        values = {key: float(value) for key, value in _BIQUAD_VALUE_RE.findall(body)}
        missing = {"b0", "b1", "b2", "a1", "a2"} - set(values)
        if missing:
            raise ValueError(f"{path}: {label} is missing {sorted(missing)}")
        out.append(Biquad(label=label, **values))
    if not out:
        raise ValueError(f"{path}: no biquad sections found")
    return out


def probe_mso_biquads(path: Path, samplerate: float = 48_000.0) -> dict[str, Any]:
    biquads = parse_mso_biquads(path)
    grid = log_grid(20.0, 20_000.0, 600)
    per_section = [biquad.band_db(grid, samplerate) for biquad in biquads]
    cascade = band_extremes(
        lambda freq: sum(biquad.gain_db(freq, samplerate) for biquad in biquads), grid
    )
    return {
        "sections": len(biquads),
        "labels": [biquad.label for biquad in biquads],
        "keys": sorted(biquads[0].keys()),
        "b1_equals_minus_a1": all(biquad.b1 == -biquad.a1 for biquad in biquads),
        "all_stable": all(biquad.is_stable() for biquad in biquads),
        "max_section_gain_db": round(max(top for top, _, _ in per_section), 4),
        "min_section_gain_db": round(min(low for _, low, _ in per_section), 4),
        "section_centres_hz": [round(centre, 1) for _, _, centre in per_section],
        "cascade_max_gain_db": round(cascade[0], 4),
        "cascade_min_gain_db": round(cascade[1], 4),
        "cascade_min_hz": round(cascade[2], 1),
    }


# ---------------------------------------------------------------------------------
# target / house curves
# ---------------------------------------------------------------------------------


@dataclass
class Curve:
    """A REW/MSO curve file: ``# Freq(Hz) Magnitude(dB) Phase(degrees)`` + rows."""

    path: Path
    header: str = ""
    columns: int = 0
    freqs: list[float] = field(default_factory=list)
    mag_db: list[float] = field(default_factory=list)
    phase_deg: list[float] = field(default_factory=list)

    def gain_at(self, freq: float) -> float:
        """Nearest-row magnitude in dB (the grid is dense: 1/93 octave here)."""
        if not self.freqs:
            raise ValueError(f"{self.path}: empty curve")
        index = min(range(len(self.freqs)), key=lambda i: abs(self.freqs[i] - freq))
        return self.mag_db[index]


def read_curve(path: Path) -> Curve:
    curve = Curve(path=Path(path))
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            curve.header = line
            continue
        fields = line.split()
        try:
            numbers = [float(field) for field in fields]
        except ValueError:
            continue
        curve.columns = max(curve.columns, len(numbers))
        curve.freqs.append(numbers[0])
        curve.mag_db.append(numbers[1])
        curve.phase_deg.append(numbers[2] if len(numbers) > 2 else 0.0)
    if len(curve.freqs) < 2:
        raise ValueError(f"{path}: no curve rows found")
    return curve


def probe_curve(path: Path) -> dict[str, Any]:
    curve = read_curve(path)
    ratios = [curve.freqs[i + 1] / curve.freqs[i] for i in range(len(curve.freqs) - 1)]
    steps = [curve.mag_db[i + 1] - curve.mag_db[i] for i in range(len(curve.mag_db) - 1)]
    return {
        "header": curve.header,
        "columns": curve.columns,
        "rows": len(curve.freqs),
        "band_hz": [round(curve.freqs[0], 3), round(curve.freqs[-1], 3)],
        "log_spacing_ratio_spread": round(max(ratios) - min(ratios), 9),
        "non_increasing": all(step <= 1e-9 for step in steps),
        "gain_at_band_start_db": round(curve.mag_db[0], 5),
        "gain_at_band_end_db": round(curve.mag_db[-1], 5),
        "phase_range_deg": [round(min(curve.phase_deg), 5), round(max(curve.phase_deg), 5)],
    }


# ---------------------------------------------------------------------------------
# REW measurement exports (``mini-lu3.9``)
# ---------------------------------------------------------------------------------

_REW_VERSION_RE = re.compile(r"measured by rew\s*(v[\w.+-]+)", re.IGNORECASE)
_REW_DELAY_RE = re.compile(r"delay[^-0-9]*(-?\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)


def read_rew_measurement(path: Path) -> dict[str, Any]:
    """Read a REW measurement export well enough to describe it.

    A second implementation on purpose, next to ``minirew.parsers.importers``: this script
    has to run on a bare checkout with no numpy and no installed package, and a probe that
    shares a codec with the code it checks would agree with a broken codec.  The two are
    pinned against each other by ``tests/test_fixtures.py``.
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    fields: dict[str, str] = {}
    rows: list[list[float]] = []
    widths: list[tuple[int, ...]] = []
    columns = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("*"):
            body = stripped[1:].strip()
            if ":" in body and "freq(" not in body.lower():
                key, _, value = body.partition(":")
                fields.setdefault(key.strip(), value.strip())
            continue
        if not stripped:
            continue
        tokens = stripped.split()
        try:
            numbers = [float(token) for token in tokens]
        except ValueError:
            continue
        if len(numbers) < 2:
            continue
        columns = len(numbers)
        rows.append(numbers)
        widths.append(tuple(len(token.partition(".")[2]) for token in tokens))
    if len(rows) < 2:
        raise ValueError(f"{path}: no frequency/magnitude rows found")
    freqs = [row[0] for row in rows]
    mags = [row[1] for row in rows]
    phases = [row[2] for row in rows if len(row) > 2]
    note = f"{fields.get('Note', '')} {fields.get('Delay', '')}"
    delay = _REW_DELAY_RE.search(note)
    version = _REW_VERSION_RE.search(text)
    step = _number_with_unit(fields.get("Frequency Step"), "hz")
    start = _number_with_unit(fields.get("Start Frequency"), "hz")
    target = _number_with_unit(fields.get("Target level"), "db")
    uniform = len(set(widths)) == 1
    return {
        "version": version.group(1) if version else "",
        "measurement": fields.get("Measurement", ""),
        "smoothing": fields.get("Smoothing", ""),
        "sweep_format": fields.get("Format", ""),
        "dated": fields.get("Dated", ""),
        "delay_ms": float(delay.group(1)) if delay else None,
        "step_hz": step,
        "start_hz": start,
        "target_level_db": target,
        "columns": columns,
        "rows": len(rows),
        "band_hz": [round(freqs[0], 3), round(freqs[-1], 3)],
        "uniform_decimals": list(widths[0]) if uniform else None,
        "spl_range_db": [round(min(mags), 3), round(max(mags), 3)],
        "spl_mean_db": round(sum(mags) / len(mags), 3),
        "phase_range_deg": [round(min(phases), 4), round(max(phases), 4)] if phases else None,
        "sorted": all(b > a for a, b in zip(freqs, freqs[1:], strict=False)),
    }


def _number_with_unit(value: str | None, unit: str) -> float | None:
    """``"0.36621094 Hz"`` -> 0.36621094 (``None`` when the field is missing or prose)."""
    if not value:
        return None
    match = re.search(r"(-?\d+(?:\.\d+)?)\s*(\w+)", value)
    if match is None:
        return None
    if match.group(2).lower() != unit:
        return None
    return float(match.group(1))


def probe_rew_measurement(path: Path) -> dict[str, Any]:
    """The shape of a REW measurement export: what REW said, and what its rows are."""
    return read_rew_measurement(path)


# =================================================================================
# derived expectations (the arithmetic the upstream READMEs do by hand)
# =================================================================================


def _round_step(value: float, step: float) -> float:
    """Round ``value`` to the device's own quantum (e.g. a 0.1 dB gain step)."""
    return round(math.floor(value / step + 0.5 + 1e-9) * step, 9)


def derived_delays_ms(expected: dict[str, Any]) -> dict[str, float]:
    """Rebuild the absolute output delays from the raw REW time-alignment readings.

    Upstream aligns everything to a 12 ms reference on the left channel (delays on the
    Flex HT can only be positive and the subs need head-room), then *re-measures* the sub
    after MSO merged the two of them into one logical sub, and adds MSO's own
    sub-to-sub delay on top for the rear sub.
    """
    alignment = expected["time_alignment"]
    reference = float(alignment["reference_delay_ms"])
    offsets = {k: float(v) for k, v in alignment["measured_offset_ms"].items()}
    out = {
        channel: round(reference + offsets[channel], 4) for channel in satellite_channels(expected)
    }
    subfront = round(reference + float(alignment["post_mso_sub_offset_ms"]), 4)
    out["SubFront"] = subfront
    out["SubBack"] = round(subfront + float(alignment["mso_subback_delay_ms"]), 4)
    return out


def derived_spl_gains_db(expected: dict[str, Any]) -> dict[str, float]:
    """Level trim that pulls each speaker to the SPL reference: ``reference - measured``."""
    spl = expected["spl"]
    reference = float(spl["reference_spl_db"])
    return {
        channel: round(reference - float(value), 4)
        for channel, value in spl["measured_spl_db"].items()
    }


def derived_sub_dgains_db(expected: dict[str, Any]) -> dict[str, float]:
    """What the sub DGains must be on the device after MSO.

    MSO optimised the two subs as one entity and exported *relative* trims; the LFE the
    Flex HT receives is mixed 10 dB low, so the device value is the trim plus that 10 dB,
    at the device's own gain quantum.
    """
    mso = expected["mso"]
    step = float(mso.get("dgain_quantum_db", 0.1))
    trims = {k: float(v) for k, v in mso["sub_trims_db"].items()}
    boost = float(mso["lfe_compensation_db"])
    return {channel: _round_step(trim + boost, step) for channel, trim in trims.items()}


def derived_sub_trims_db(expected: dict[str, Any]) -> dict[str, float]:
    """MSO's own relative sub trims: the common sub gain, plus the front sub's extra cut."""
    mso = expected["mso"]
    common = float(mso["sub_peq_gain_db"])
    return {
        "SubBack": common,
        "SubFront": round(common + float(mso["subfront_extra_gain_db"]), 4),
    }


def satellite_channels(expected: dict[str, Any]) -> list[str]:
    """Channel names whose ``role`` is ``satellite`` (the five that cross over to the subs)."""
    return [
        name
        for name, info in expected.get("channels", {}).items()
        if isinstance(info, dict) and info.get("role") == "satellite"
    ]


def derived_problems(manifest: Manifest) -> list[str]:
    """Every place where a transcribed value and its own derivation disagree."""
    expected = dict(manifest.expected)
    expected["channels"] = manifest.channels
    problems: list[str] = []

    def compare(name: str, derived: dict[str, float], transcribed: dict[str, Any]) -> None:
        for channel, value in sorted(transcribed.items()):
            if channel not in derived:
                problems.append(f"{name}: {channel} is transcribed but has no derivation")
                continue
            if abs(float(value) - derived[channel]) > 5e-4:
                problems.append(
                    f"{name}: {channel} is transcribed as {value} but derives to {derived[channel]}"
                )
        for channel in sorted(set(derived) - set(transcribed)):
            problems.append(
                f"{name}: {channel} derives to {derived[channel]} but is not transcribed"
            )

    compare(
        "time_alignment.delays_ms",
        derived_delays_ms(expected),
        expected["time_alignment"]["delays_ms"],
    )
    compare("spl.gains_db", derived_spl_gains_db(expected), expected["spl"]["gains_db"])
    compare("mso.sub_trims_db", derived_sub_trims_db(expected), expected["mso"]["sub_trims_db"])
    compare(
        "mso.device_dgain_db",
        derived_sub_dgains_db(expected),
        expected["mso"]["device_dgain_db"],
    )
    return problems


# =================================================================================
# checking + refreshing + fetching
# =================================================================================


def check(manifest: Manifest, fixtures_dir: Path | None = None) -> list[str]:
    """Every way the tree disagrees with the manifest (empty list means all good)."""
    fixtures_dir = Path(fixtures_dir or FIXTURES_DIR)
    problems: list[str] = []
    problems.extend(derived_problems(manifest))

    listed: set[str] = set()
    for fixture in manifest.fixtures:
        listed.add(fixture.posix)
        target = fixture.abs(fixtures_dir)
        if not target.is_file():
            problems.append(f"{fixture.posix}: missing from {fixtures_dir}")
            continue
        if fixture.kind not in KINDS:
            problems.append(f"{fixture.posix}: unknown kind {fixture.kind!r}")
            continue
        actual_bytes = target.stat().st_size
        if actual_bytes != fixture.bytes:
            problems.append(
                f"{fixture.posix}: {actual_bytes} bytes on disk, manifest says {fixture.bytes}"
            )
        actual_sha = sha256_file(target)
        if actual_sha != fixture.sha256:
            problems.append(
                f"{fixture.posix}: sha256 {actual_sha[:16]}... is not the manifest's {fixture.sha256[:16]}..."
            )
        try:
            shape = probe(target, fixture.kind)
        except Exception as error:  # a fixture that will not probe is a broken fixture
            problems.append(f"{fixture.posix}: probe failed ({type(error).__name__}: {error})")
            continue
        for key, value in sorted(fixture.shape.items()):
            if shape.get(key) != value:
                problems.append(
                    f"{fixture.posix}: shape.{key} is {shape.get(key)!r}, manifest says {value!r}"
                )
        for key in sorted(set(shape) - set(fixture.shape)):
            problems.append(f"{fixture.posix}: shape.{key} is not recorded in the manifest")

    for path in sorted(fixtures_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(fixtures_dir).as_posix()
        if relative in {"expected.json", "README.md"}:
            continue
        if relative not in listed:
            problems.append(f"{relative}: present in the tree but not in the manifest")
    return problems


def refresh(manifest: Manifest, fixtures_dir: Path | None = None) -> list[str]:
    """Re-record sha256 + bytes + shape from the tree (only after a deliberate change)."""
    fixtures_dir = Path(fixtures_dir or FIXTURES_DIR)
    changed: list[str] = []
    for fixture in manifest.fixtures:
        target = fixture.abs(fixtures_dir)
        if not target.is_file():
            raise FileNotFoundError(f"{target} does not exist - nothing to refresh")
        shape = probe(target, fixture.kind)
        digest = sha256_file(target)
        moved = []
        if digest != fixture.sha256:
            moved.append(f"sha256 {fixture.sha256[:12]}... -> {digest[:12]}...")
            fixture.sha256 = digest
        if target.stat().st_size != fixture.bytes:
            moved.append(f"bytes {fixture.bytes} -> {target.stat().st_size}")
            fixture.bytes = target.stat().st_size
        if shape != fixture.shape:
            moved.append(f"shape {sorted(set(shape) ^ set(fixture.shape)) or 'replaced'}")
            fixture.shape = shape
        if moved:
            changed.append(f"{fixture.posix}: " + "; ".join(moved))
    return changed


def fetch_plan(manifest: Manifest, fixtures_dir: Path | None = None) -> list[tuple[str, Path]]:
    """``(url, destination)`` for every fixture, pinned to ``upstream.commit``."""
    fixtures_dir = Path(fixtures_dir or FIXTURES_DIR)
    return [
        (manifest.upstream.url(fixture.upstream_path), fixture.abs(fixtures_dir))
        for fixture in manifest.fixtures
    ]


def summary(manifest: Manifest) -> str:
    lines = [
        f"upstream   {manifest.upstream.repo}@{manifest.upstream.commit[:12]} "
        f"({manifest.upstream.branch}, {manifest.upstream.committed_at})",
        f"device     {manifest.device}",
        f"fixtures   {len(manifest.fixtures)} files",
    ]
    for fixture in manifest.fixtures:
        lines.append(
            f"  {fixture.posix:48s} {fixture.kind:18s} {fixture.bytes:7d} B  sha256 {fixture.sha256[:12]}..."
        )
        lines.append(f"    upstream   {fixture.upstream_path}")
    problems = derived_problems(manifest)
    lines.append(f"derivations {'OK' if not problems else 'BROKEN'} ({len(problems)} problems)")
    lines.extend(f"  ! {problem}" for problem in problems)
    return "\n".join(lines)


# =================================================================================
# cli
# =================================================================================


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="verify the tree against the manifest")
    parser.add_argument("--refresh", action="store_true", help="re-record hashes and shapes")
    parser.add_argument("--plan", action="store_true", help="print the fetch plan (url<TAB>dest)")
    parser.add_argument("--summary", action="store_true", help="dump the manifest")
    parser.add_argument("--manifest", default=str(MANIFEST_PATH), help="manifest to read/write")
    parser.add_argument("--fixtures-dir", default=str(FIXTURES_DIR), help="fixture tree")
    args = parser.parse_args(argv)

    manifest = load_manifest(Path(args.manifest))
    fixtures_dir = Path(args.fixtures_dir)

    if args.plan:
        for url, destination in fetch_plan(manifest, fixtures_dir):
            print(f"{url}\t{destination}")
        return 0
    if args.summary:
        print(summary(manifest))
        return 0
    if args.refresh:
        changed = refresh(manifest, fixtures_dir)
        save_manifest(manifest, Path(args.manifest))
        print(f"refreshed {len(manifest.fixtures)} fixtures, {len(changed)} changed")
        for line in changed:
            print(f"  {line}")
        problems = check(manifest, fixtures_dir)
        if problems:
            print("still not consistent:", file=sys.stderr)
            for problem in problems:
                print(f"  ! {problem}", file=sys.stderr)
            return 1
        return 0

    problems = check(manifest, fixtures_dir)
    if problems:
        print(f"fixtures: {len(problems)} problem(s)", file=sys.stderr)
        for problem in problems:
            print(f"  ! {problem}", file=sys.stderr)
        return 1
    print(
        f"fixtures: {len(manifest.fixtures)} files match the manifest ({manifest.upstream.commit[:12]})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
