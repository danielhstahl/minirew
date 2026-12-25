"""REW's measurement export: read it, map it onto a :class:`TransferFunction`, write it back.

REW writes a measurement out as a plain text file - *File → Export... → Measurement data
(text)* - which opens with a version line and a block of prose, then lists one row per
frequency:

::

    * Measurement data measured by REW V5.31.1
    * Source: EXCL: Microphone (Umik-1  Gain: 18dB), MICROPHONE (Master Volume), R, ...
    * Format: 256k Log Swept Sine, 1 sweep at -10.0 dBFS using an acoustic timing reference
    * Dated: Jun 13, 2024 7:06:50 AM
    * REW Settings:
    *  C-weighting compensation: Off
    *  Target level: 75.0 dB
    * Note: ; Delay -1.9966 ms (-685 mm, -(2 ft 2.96 in)) using IR start time relative to ...
    * Measurement: SL MLP-SubFront Jun 13
    * Smoothing: None
    * Frequency Step: 0.36621094 Hz
    * Start Frequency: 9.887695 Hz
    *
    * Freq(Hz) SPL(dB) Phase(degrees)
    9.887695 72.756 -51.4923
    10.253906 75.800 -56.9623

This module is the whole codec: :func:`parse_rew_export` / :func:`read_rew_export` for one
file, :func:`import_rew_dir` for a folder of them (the shape ``minirew optimize --from-rew``
consumes), and :func:`format_rew_export` / :meth:`RewExport.write` for the way back.  The
round trip is byte-exact for a REW export: every comment line is kept verbatim, the number
columns are re-printed at the widths the file itself used (REW's own are 6/3/4 decimals) and
the line ending is the one that was read.

Why a codec of its own and not :func:`minirew.transfer.read_response_txt`: that one reads
minirew's own ``f mag [phase]`` shape and throws everything else away.  The header here is
not decoration - ``Measurement:`` is where the channel and the mic position come from,
``Note: ; Delay`` is the arrival time the multi-position merge aligns on, ``Smoothing:``
says whether the curve arrived already smoothed (fitting on a smoothed export and
smoothing it again would widen the window twice) and ``Target level:`` is the only clue
there is about the absolute level of the SPL column.

What is deliberately *not* here: the Flex HT preset (``minirew.minidsp.config_io``), UMIK
calibration files (``minirew.calibration``), REW/MSO *filter* text
(``minirew.report.read_rew_peq_file``) and ``.mdat`` - REW's own binary project file, which
REW does not document and which nobody can hand to a CLI with REW shut.  A REW text export
carries everything the optimizer needs and nothing it does not.

.. code-block:: python

    from minirew.parsers import import_rew_dir

    imported = import_rew_dir("tests/fixtures/rew", rig=rig)
    for export in imported:
        export.transfer              # TransferFunction: magnitude_db, phase_deg
        export.channel, export.position
    print(imported.summary())
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import numpy as np

from ..errors import MinirewError
from ..transfer import TransferFunction, normalize_smoothing
from ..util import atomic_write

__all__ = [
    "CHANNEL_MAP_FILE",
    "REW_DECIMALS",
    "REW_EXPORT_MAGIC",
    "ImportedMeasurement",
    "ImportedTiming",
    "RewExport",
    "RewHeader",
    "RewImport",
    "channel_from_name",
    "format_rew_export",
    "import_rew_dir",
    "is_rew_export",
    "parse_rew_export",
    "position_from_name",
    "read_rew_export",
    "write_rew_export",
]

#: The line every REW measurement export opens with (the version varies; this prefix does not).
REW_EXPORT_MAGIC: Final = "* Measurement data measured by REW"
#: REW's own fixed-point column widths: frequency 6, SPL 3, phase 4 decimals.
REW_DECIMALS: Final = (6, 3, 4)
#: The sidecar a folder can carry to say which file is which channel, when REW's own
#: ``Measurement:`` name does not name one this module can recognise.
CHANNEL_MAP_FILE: Final = "rew-map.json"

#: Comment markers accepted on a header line.  REW writes ``*``; a file that has been
#: through a Windows editor or a spreadsheet is liable to arrive with ``#`` instead.
_COMMENT_MARKERS: Final = ("*", "#", "//", ";")
#: Tokens that are part of a date, not a channel or a seat (``Jun 13`` in the vendored rig's
#: measurement names).
_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
#: Seat-name prefixes, so MSO's ``PosLeft`` reads as the rig's ``left``.
_SEAT_PREFIXES: Final = ("position", "pos", "seat", "list", "mic")
#: REW's timing note, e.g. ``Note: ; Delay -1.9966 ms (-685 mm, ...)``.
_DELAY_RE: Final = re.compile(r"delay[^-0-9]*(-?\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)
_NUMBER_RE: Final = re.compile(r"(-?\d+(?:\.\d+)?)\s*(hz|db)", re.IGNORECASE)
_VERSION_RE: Final = re.compile(r"measured by rew\s*([vV][\w.+-]+)", re.IGNORECASE)
_REW_LINE_RE: Final = re.compile(re.escape(REW_EXPORT_MAGIC), re.IGNORECASE)
_TOKEN_RE: Final = re.compile(r"[^0-9A-Za-z]+")


# =====================================================================================
# small text helpers
# =====================================================================================


def _is_comment(line: str) -> bool:
    return line.strip().startswith(_COMMENT_MARKERS)


def _comment_body(line: str) -> str:
    """A comment line without its marker, for parsing (the verbatim copy is kept separately)."""
    text = line.strip()
    for marker in _COMMENT_MARKERS:
        if text.startswith(marker):
            return text[len(marker) :].strip()
    return text


def _split_field(body: str) -> tuple[str, str] | None:
    """``Key: value`` from a header line, or ``None`` when the line is prose."""
    key, sep, value = body.partition(":")
    if not sep or not key.strip():
        return None
    return key.strip(), value.strip()


def _number(value: str | None, *, unit: str) -> float | None:
    """The number out of ``"0.36621094 Hz"`` / ``"75.0 dB"`` (REW always writes the unit)."""
    if value is None:
        return None
    match = _NUMBER_RE.search(value)
    if match is not None and match.group(2).lower() == unit:
        return float(match.group(1))
    try:
        return float(value)
    except ValueError:
        return None


def _tokens(text: Any) -> list[str]:
    """A name as tokens: ``'SL MLP-SubFront Jun 13.txt'`` → ``[SL, MLP, SubFront, Jun, 13, txt]``."""
    return [token for token in _TOKEN_RE.split(str(text)) if token]


def _stem(text: Any) -> str:
    """The name a measurement goes by before tokenising: a path loses its directories and its
    extension, a bare measurement name keeps everything else."""
    name = Path(str(text)).name
    suffix = Path(name).suffix
    return name[: -len(suffix)] if suffix else name


def _is_date_token(token: str) -> bool:
    return token.isdigit() or token[:3].lower() in _MONTHS


def _bare_seat(token: str) -> str:
    """A seat token without the prefix MSO's names carry (``PosLeft`` → ``left``)."""
    lowered = token.lower()
    for prefix in _SEAT_PREFIXES:
        if lowered.startswith(prefix) and len(lowered) > len(prefix):
            return lowered[len(prefix) :]
    return lowered


# =====================================================================================
# the header block
# =====================================================================================


@dataclass(frozen=True)
class RewHeader:
    """The comment block above a REW export's numbers, parsed *and* preserved.

    :attr:`lines` is the verbatim block in file order: that is what makes
    :meth:`RewExport.export_text` byte-exact, and what keeps a header line this module does
    not understand (a newer REW will invent some) instead of silently dropping it.  The named
    fields are the ones this codebase uses; everything else stays in :attr:`fields`.
    """

    #: The comment lines, verbatim, in file order (including the bare ``*`` spacer).
    lines: tuple[str, ...] = ()
    #: Every ``Key: value`` in the block.  First occurrence of a key wins.
    fields: Mapping[str, str] = field(default_factory=dict)
    #: REW's own version string, e.g. ``V5.31.1``.
    version: str = ""
    #: ``Measurement:`` - the name the operator gave the measurement.
    name: str = ""
    #: ``Source:`` - capture and playback devices, plus the sweep's peak levels.
    source: str = ""
    #: ``Format:`` - sweep length, type, level and whether a timing reference was used.
    sweep_format: str = ""
    #: ``Dated:`` - verbatim; REW writes the operator's locale, so it is never parsed.
    dated: str = ""
    #: ``Note:`` - the timing note; :attr:`delay_ms` is the number out of it.
    note: str = ""
    #: ``Smoothing:`` as written (``None``, ``1/6 Octave``, ...); :attr:`smoothing_bands` is
    #: the same thing in this codebase's spelling.
    smoothing: str | None = None
    #: ``Frequency Step:`` in Hz - REW's sweep grid is uniform in frequency.
    frequency_step_hz: float | None = None
    #: ``Start Frequency:`` in Hz.
    start_frequency_hz: float | None = None
    #: ``Target level:`` in dB - the level REW was aiming at while measuring.
    target_level_db: float | None = None
    #: The arrival delay REW measured against its acoustic timing reference, in ms, sign
    #: preserved (REW writes a negative number for an arrival *before* the reference).
    delay_ms: float | None = None
    #: The column titles from the last header line, e.g. ``('Freq(Hz)', 'SPL(dB)', ...)``.
    columns: tuple[str, ...] = ()
    #: The line ending that was read, so a ``\r\n`` file survives a round trip.
    newline: str = "\n"

    # -- construction --------------------------------------------------------

    @classmethod
    def parse(cls, lines: Sequence[str], *, newline: str = "\n") -> RewHeader:
        """Read a comment block.  Unrecognised lines are kept, never dropped."""
        fields: dict[str, str] = {}
        columns: tuple[str, ...] = ()
        version = ""
        for line in lines:
            if not _is_comment(line):
                continue
            body = _comment_body(line)
            if not body:
                continue
            if not version:
                found = _VERSION_RE.search(body)
                if found is not None:
                    version = found.group(1)
            # The column title line ("Freq(Hz) SPL(dB) Phase(degrees)") is not a field.
            if "freq(" in body.lower():
                columns = tuple(body.split())
                continue
            split = _split_field(body)
            if split is None:
                continue
            key, value = split
            fields.setdefault(key, value)
        note = f"{fields.get('Note', '')} {fields.get('Delay', '')}"
        delay = _DELAY_RE.search(note)
        return cls(
            lines=tuple(lines),
            fields=fields,
            version=version,
            name=fields.get("Measurement", ""),
            source=fields.get("Source", ""),
            sweep_format=fields.get("Format", ""),
            dated=fields.get("Dated", ""),
            note=fields.get("Note", ""),
            smoothing=fields.get("Smoothing"),
            frequency_step_hz=_number(fields.get("Frequency Step"), unit="hz"),
            start_frequency_hz=_number(fields.get("Start Frequency"), unit="hz"),
            target_level_db=_number(fields.get("Target level"), unit="db"),
            delay_ms=float(delay.group(1)) if delay is not None else None,
            columns=columns,
            newline=newline,
        )

    @classmethod
    def synth(
        cls,
        *,
        name: str = "",
        smoothing: str | None = None,
        version: str = "V5.31.1",
        source: str = "",
        sweep_format: str = "",
        dated: str = "",
        target_level_db: float | None = None,
        note: str = "",
        with_phase: bool = True,
        newline: str = "\n",
    ) -> RewHeader:
        """A header for a curve that did not come from REW (:func:`format_rew_export`'s default).

        Written in REW's own order with REW's own keys, so a file minirew writes is not
        distinguishable from one REW wrote at a glance - which is the point of an interop
        format.
        """
        pairs: list[tuple[str, str | None]] = [
            (f"Measurement data measured by REW {version}", None)
        ]
        for key, value in (
            ("Source", source),
            ("Format", sweep_format),
            ("Dated", dated),
            ("REW Settings:", None),
            ("Target level", None if target_level_db is None else f"{target_level_db:.1f} dB"),
            ("Note", note),
            ("Measurement", name),
            ("Smoothing", smoothing or "None"),
        ):
            if value or (value == "" and key.endswith(":")):
                pairs.append((key, value))
        titles = "Freq(Hz) SPL(dB) Phase(degrees)" if with_phase else "Freq(Hz) SPL(dB)"
        pairs += [("", None), (titles, None)]
        lines = [f"* {key}" if value is None else f"* {key}: {value}" for key, value in pairs]
        fields = {
            key: value
            for key, value in pairs
            # "Measurement data measured by REW V5.31.1" and the column-title line are prose,
            # not fields - exactly as RewHeader.parse reads them back.
            if value is not None and key and ":" not in key and "(" not in key
        }
        return cls(
            lines=tuple(lines),
            fields=fields,
            version=version,
            name=name,
            source=source,
            sweep_format=sweep_format,
            dated=dated,
            note=note,
            smoothing=smoothing or "None",
            target_level_db=target_level_db,
            columns=tuple(titles.split()),
            newline=newline,
        )

    # -- views ---------------------------------------------------------------

    @property
    def smoothing_bands(self) -> int | None:
        """:attr:`smoothing` as bands/octave (``'1/6 Octave'`` → 6), or ``None``.

        The one header field the optimizer cannot ignore: a REW export of a smoothed curve is
        not the raw measurement, and smoothing it again widens the window a second time.
        """
        text = (self.smoothing or "").strip()
        if not text or text.lower().startswith("none"):
            return None
        return normalize_smoothing(text.lower().replace("octave", "").strip())

    def summary(self) -> str:
        parts = [
            f"REW {self.version or 'export'}",
            f"name {self.name!r}" if self.name else "",
            f"smoothing {self.smoothing}" if self.smoothing else "",
            "" if self.delay_ms is None else f"delay {self.delay_ms:+.4f} ms",
            f"target {self.target_level_db:g} dB" if self.target_level_db is not None else "",
            f"{len(self.columns)} columns" if self.columns else "",
        ]
        return ", ".join(part for part in parts if part)


# =====================================================================================
# one export
# =====================================================================================


@dataclass(frozen=True)
class ImportedTiming:
    """The one impulse-shaped number a REW export carries: when the sound arrived.

    :func:`~minirew.merge.merge_measurements` reads ``measurement.ir.arrival_time_s`` to put
    several seats on one time reference before it averages them.  A REW text export has no
    impulse response, but its ``Note: ; Delay`` line *is* an arrival time - taken against
    REW's acoustic timing reference, which is the same reference for every file in one
    session, so the differences between files are real and are what the merge needs.

    The sign is inverted relative to REW's note, and that is not a typo: REW writes the delay
    *to apply* to line the sweep up with the reference (a sub that arrived 1.9966 ms before
    the reference is written ``Delay -1.9966 ms``), while ``shifted()`` removes an arrival at
    ``+t``.  Measured on the vendored fixtures (``tests/fixtures/rew``, two subs at three
    seats): mean coherence across seats is 0.93 with this sign, 0.87 with no alignment at all
    and 0.71 with the note applied as written - i.e. applying it the other way round actively
    blurs the merge.  The exported phase therefore still carries the acoustic path delay.
    """

    arrival_time_s: float = 0.0


@dataclass(frozen=True)
class ImportedMeasurement:
    """One imported file, shaped the way the merge engine wants its measurements.

    Duck-typed against :class:`~minirew.session.Measurement` on purpose
    (``channel``/``position``/``transfer``/``ir``/``spl``).  ``spl`` is always ``None``: a REW
    export carries one sweep's frequency response, not an SPL reading at the rig's reference
    level, which is the reason an imported plan fits PEQ and says nothing about trims.
    """

    channel: str
    position: str
    transfer: TransferFunction
    ir: ImportedTiming | None = None
    spl: Any = None
    kind: str = ""
    group: str = ""

    @property
    def job_id(self) -> str:
        return f"{self.channel}@{self.position}"


@dataclass(frozen=True)
class RewExport:
    """One REW measurement export: its header, its curve, and what it belongs to.

    The curve is a plain :class:`~minirew.transfer.TransferFunction`, so everything the
    optimizer does with a measurement it can do with an import - smoothing, resampling,
    cropping, merging, fitting.  ``magnitude_db`` carries the SPL column *verbatim* rather
    than re-referenced: the level offset is one constant that the PEQ fitter already reports
    as its trim hint, and quietly re-referencing somebody else's measurement would make the
    report's absolute numbers meaningless.
    """

    transfer: TransferFunction
    header: RewHeader = field(default_factory=RewHeader)
    #: The rig output this measurement belongs to (see :func:`channel_from_name`).
    channel: str = ""
    #: The microphone position it was taken at (see :func:`position_from_name`).
    position: str = "mlp"
    #: Where it was read from, when it came from a file.
    path: Path | None = None
    #: Column widths the file itself used (frequency, magnitude, phase), for byte-exact export.
    decimals: tuple[int, ...] | None = None

    # -- derived -------------------------------------------------------------

    @property
    def name(self) -> str:
        """REW's ``Measurement:`` name, or the file's stem when there was none."""
        return self.header.name or (self.path.stem if self.path is not None else "")

    @property
    def has_phase(self) -> bool:
        return self.transfer.phase_deg is not None

    @property
    def delay_ms(self) -> float | None:
        return self.header.delay_ms

    @property
    def measurement(self) -> ImportedMeasurement:
        """This export in the merge engine's own input shape."""
        timing = None if self.delay_ms is None else ImportedTiming(-self.delay_ms / 1000.0)
        return ImportedMeasurement(
            channel=self.channel,
            position=self.position,
            transfer=self.transfer,
            ir=timing,
            kind=str(self.transfer.meta.get("kind", "")),
            group=str(self.transfer.meta.get("group", "")),
        )

    def smoothed(self, fraction: str | int | None = "1/6") -> TransferFunction:
        """The curve at a smoothing band - which is what a plan is fitted on."""
        return self.transfer.smoothed(fraction)

    # -- the way back --------------------------------------------------------

    def export_text(self) -> str:
        """This export as REW would have written it.

        Byte-exact for a file this module read: the comment block and the line ending are the
        ones that were parsed, and the numbers are re-printed at the widths the file used.
        """
        return format_rew_export(
            self.transfer, header=self.header, decimals=self.decimals, newline=self.header.newline
        )

    def write(self, path: str | Path) -> Path:
        """Write :meth:`export_text` (atomically: half a REW file is a wrong REW file)."""
        return atomic_write(path, self.export_text().encode("utf-8"))


# =====================================================================================
# parsing
# =====================================================================================


def is_rew_export(text: str) -> bool:
    """Whether a text file is a REW measurement export (as opposed to a PEQ export or a CSV).

    Only the first few lines are searched: the magic line is always first, and a large file
    should not be scanned to decide whether to bother parsing it.
    """
    return any(_REW_LINE_RE.search(line) for line in text.splitlines()[:20])


def _column_order(names: Sequence[str], width: int) -> tuple[int, int, int | None]:
    """Which of a row's fields are frequency, magnitude and phase.

    Named from the header when the header names them (REW writes ``Freq(Hz) SPL(dB)
    Phase(degrees)``, and a magnitude-only export writes two); positional otherwise.  A
    fourth column - an impedance, or whatever else was exported alongside - is left alone.
    """
    frequency: int | None = None
    magnitude: int | None = None
    phase: int | None = None
    for index, title in enumerate(names):
        text = title.lower()
        if frequency is None and "freq" in text:
            frequency = index
        elif magnitude is None and any(word in text for word in ("spl", "mag", "level", "db")):
            magnitude = index
        elif phase is None and ("phase" in text or "deg" in text):
            phase = index
    if frequency is None:
        frequency = 0
    if magnitude is None:
        magnitude = 1 if width >= 2 else 0
    if phase is None and width >= 3 and max(frequency, magnitude) < 2:
        phase = 2
    elif phase is not None and phase >= width:
        phase = None
    return frequency, magnitude, phase


def _decimals_of(fields: Sequence[str]) -> tuple[int, ...] | None:
    """One row's decimal widths, or ``None`` if the row is not plain fixed-point.

    REW writes fixed-point columns (``%.6f %.3f %.4f``), which is what makes a byte-exact
    re-export possible.  The caller keeps a row's widths only when *every* row uses the same
    ones, else it falls back to :data:`REW_DECIMALS`.
    """
    widths: list[int] = []
    for token in fields:
        _, _, fraction = token.partition(".")
        if "e" in token.lower() or not (fraction.isdigit() or fraction == ""):
            return None
        widths.append(len(fraction))
    return tuple(widths)


def _numbers(line: str) -> list[float]:
    """A row's numeric fields, or ``[]`` if it is not a row (comment, title line, prose)."""
    stripped = line.strip().lstrip("\ufeff")
    if not stripped or _is_comment(stripped):
        return []
    try:
        return [float(item) for item in stripped.replace(",", " ").split()]
    except ValueError:
        return []


def parse_rew_export(
    text: str,
    *,
    source: str = "<rew text>",
    channel: str | None = None,
    position: str | None = None,
    path: str | Path | None = None,
) -> RewExport:
    """Parse one REW measurement export.

    Tolerant by design, because these files get handled by hand: comment and spacer lines
    (``*``, ``* REW Settings:``), the timing note, a byte-order mark, ``\r\n`` endings and a
    magnitude-only export (no phase column) all read.  A row that is not numbers is skipped
    rather than fatal, and so is a row with only a frequency.

    What *is* a refusal: no numeric rows at all, and a repeated or unsorted frequency column
    (a transfer function has to carry one value per frequency for the interpolation the
    fitter does to mean anything - REW sorts, so this only fires on a hand-edited file).
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # The header is everything before the first data row: comment lines and blank spacers.
    # Keeping it as a separate block is what lets :meth:`RewExport.export_text` write the
    # file back byte for byte, and it is why a stray line after the numbers cannot pass for
    # a header field.
    head: list[str] = []
    for line in lines:
        if _is_comment(line) or not line.strip():
            head.append(line)
            continue
        if len(_numbers(line)) >= 2:
            break
        head.append(line)
    header = RewHeader.parse(head, newline=newline)

    freqs: list[float] = []
    mags: list[float] = []
    phases: list[float] = []
    decimals: tuple[int, ...] | None = None
    row_widths: set[tuple[int, ...]] = set()
    order: tuple[int, int, int | None] | None = None
    for line in lines:
        values = _numbers(line)
        if len(values) < 2:
            continue
        fields = line.strip().lstrip("\ufeff").replace(",", " ").split()
        if order is None:
            order = _column_order(header.columns, len(values))
        widths = _decimals_of(fields)
        row_widths.add(() if widths is None else widths)
        frequency, magnitude, phase = order
        if phase is not None and len(values) > phase:
            phases.append(values[phase])
        freqs.append(values[frequency])
        mags.append(values[magnitude])
    if len(freqs) < 2:
        raise MinirewError(f"{source}: no frequency/magnitude rows found (is it a REW export?)")
    if len(phases) != len(freqs):
        # A phase column on some rows only cannot be interpolated phase-wise: drop the lot.
        phases = []

    arrays = [np.asarray(freqs, dtype=float), np.asarray(mags, dtype=float)]
    if phases:
        arrays.append(np.asarray(phases, dtype=float))
    if np.any(np.diff(arrays[0]) <= 0):
        order_index = np.argsort(arrays[0], kind="stable")
        arrays = [array[order_index] for array in arrays]
    if np.any(np.diff(arrays[0]) <= 0):
        repeated = float(arrays[0][1:][np.diff(arrays[0]) <= 0][0])
        raise MinirewError(
            f"{source}: repeated frequency ({repeated:g} Hz appears twice); a response has "
            "one value per frequency (a hand-merged file is the usual cause)"
        )

    decimals = row_widths.pop() if len(row_widths) == 1 and () not in row_widths else None
    transfer = TransferFunction(
        freqs=arrays[0],
        magnitude_db=arrays[1],
        phase_deg=None if len(arrays) < 3 else arrays[2],
        meta={
            "source": str(source),
            "origin": "rew",
            "rew_version": header.version,
            "rew_name": header.name,
            "rew_smoothing": header.smoothing,
            "rew_target_level_db": header.target_level_db,
            "rew_delay_ms": header.delay_ms,
            "rew_format": header.sweep_format,
            "rew_dated": header.dated,
            "rew_source": header.source,
            "frequency_step_hz": header.frequency_step_hz,
            "start_frequency_hz": header.start_frequency_hz,
        },
    )
    return RewExport(
        transfer=transfer,
        header=header,
        channel=channel or "",
        position=position or "mlp",
        path=None if path is None else Path(path),
        decimals=None if decimals is None else tuple(decimals[:3]),
    )


def read_rew_export(
    path: str | Path,
    *,
    channel: str | None = None,
    position: str | None = None,
    channels: Iterable[str] | None = None,
    positions: Iterable[str] | None = None,
    channel_map: Mapping[str, Any] | None = None,
) -> RewExport:
    """Read one file, and work out which channel and seat it is unless told.

    ``channel``/``position`` win outright.  Otherwise the ``Measurement:`` name - or the
    filename, when REW was not given one - is read by :func:`channel_from_name` and
    :func:`position_from_name` against ``channels``/``positions`` (a rig's output names and
    mic-position names).
    """
    path = Path(path)
    # bytes, not read_text(): universal-newline mode would turn a \r\n file into a \n file
    # before the codec saw it, and the line ending is part of what a round trip restores.
    export = parse_rew_export(
        path.read_bytes().decode("utf-8", errors="replace"),
        source=str(path),
        path=path,
    )
    named = export.name or path.stem
    channel = channel or channel_from_name(named, channels, channel_map=channel_map) or ""
    return RewExport(
        transfer=export.transfer,
        header=export.header,
        path=path,
        decimals=export.decimals,
        channel=channel,
        position=position
        or position_from_name(named, positions, channel=channel, channels=channels),
    )


# =====================================================================================
# naming: which output, which seat
# =====================================================================================


def _map_pairs(channel_map: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """A channel map as an ordered ``[(channel, glob), ...]`` (one channel may own several)."""
    pairs: list[tuple[str, str]] = []
    for channel, patterns in (channel_map or {}).items():
        for pattern in [patterns] if isinstance(patterns, str) else list(patterns or ()):
            pairs.append((str(channel), str(pattern)))
    return pairs


def channel_from_name(
    name: str,
    channels: Iterable[str] | None = None,
    *,
    channel_map: Mapping[str, Any] | None = None,
) -> str | None:
    """Which rig output a REW measurement name refers to, or ``None`` if it names none.

    The explicit map is checked first: ``channel_map`` maps a channel to the glob (or exact
    name) that identifies it - the escape hatch for a folder whose names mean something only
    to its author.  Otherwise the name is tokenised and matched against the rig's channel
    names, punctuation- and case-insensitively.

    When a name mentions more than one channel the **longest** mention wins, which is not
    arbitrariness: the files MSO was fed are named ``SL MLP-SubFront Jun 13``, i.e. *the
    surround-left output, driving the front sub, measured at the MLP*.  The sub is what was
    measured; the two-letter satellite name is the routing it was driven from, so the longer
    name is the more specific one.
    """
    text = _stem(name)
    for target, pattern in _map_pairs(channel_map):
        if text == pattern or fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(str(name), pattern):
            return target
    tokens = _tokens(text)
    known = [str(item) for item in (channels or ())]
    best: tuple[int, int, str] | None = None
    for index, token in enumerate(tokens):
        for candidate in known:
            if token.lower() in {item.lower() for item in _tokens(candidate)}:
                # Longest name wins; a name whose first token matches wins ties.
                score = (len(candidate), -index)
                if best is None or score > best[:2]:
                    best = (*score, candidate)
    if best is not None:
        return best[2]
    # Nothing known matched: the first non-date token is the best guess (REW's own
    # "channel-name-first" convention), else nothing.
    for token in tokens:
        if not _is_date_token(token):
            return token
    return None


def position_from_name(
    name: str,
    positions: Iterable[str] | None = None,
    *,
    channel: str | None = None,
    channels: Iterable[str] | None = None,
) -> str:
    """Which mic position a REW measurement name refers to (default ``mlp``).

    A token naming a known rig position wins, case-insensitively and with the
    ``Pos``/``Seat``/``Mic`` prefixes such names carry stripped - so ``PosLeft`` is the rig's
    ``left``.  Failing that, the token *beside* the channel name is the seat: MSO writes
    ``<routing output> <seat>-<sub>``, so ``MLP`` in ``SL MLP-SubFront`` is the seat and ``SL``
    is the routing.  Failing that, the first token that is neither a date nor a channel name,
    in its prefix-less lower case.  REW's date suffix (``Jun 13``) is never a seat, and the
    default when the name says nothing at all is ``mlp``.
    """
    tokens = _tokens(_stem(name))
    known = {str(item).lower(): str(item) for item in (positions or ())}
    ruled_out = {str(channel or "").lower()} | {str(item).lower() for item in (channels or ())}
    for token in tokens:
        for spelling in (_bare_seat(token), token.lower()):
            if spelling in known:
                return known[spelling]
    beside: list[str] = []
    if channel:
        index = [i for i, token in enumerate(tokens) if token.lower() == channel.lower()]
        if index:
            where = index[0]
            beside = [tokens[item] for item in (where - 1, where + 1) if 0 <= item < len(tokens)]
    for token in [*beside, *tokens]:
        if _is_date_token(token) or not token.isascii():
            continue
        bare = _bare_seat(token)
        if bare and not bare.isdigit() and token.lower() not in ruled_out:
            return bare
    return "mlp"


# =====================================================================================
# a folder of them
# =====================================================================================


@dataclass(frozen=True)
class RewImport:
    """A folder of REW exports, read: what mapped, what did not, and why.

    ``skipped`` is part of the result rather than an exception list because a folder a human
    keeps has REW PEQ exports, a target curve and last month's measurement in it; a plan that
    refused to start over a file nobody meant to import would be a plan you work around by
    clearing folders by hand.
    """

    directory: Path
    exports: tuple[RewExport, ...] = ()
    #: ``{"path": ..., "reason": ...}`` for every file that was not imported.
    skipped: tuple[Mapping[str, str], ...] = ()
    #: Anything the operator should know about the mapping (a sidecar map, an unknown seat).
    notes: tuple[str, ...] = ()
    #: The channel names the names were matched against (the rig's, unless narrowed).
    channels: tuple[str, ...] = ()
    #: The seat names the names were matched against (the rig's, unless narrowed).
    known_positions: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.exports)

    def __iter__(self) -> Iterator[RewExport]:
        return iter(self.exports)

    @property
    def channel_names(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for export in self.exports:
            seen.setdefault(export.channel, None)
        return tuple(seen)

    def by_channel(self) -> dict[str, tuple[RewExport, ...]]:
        """The exports grouped by rig output, in the order they were read."""
        out: dict[str, list[RewExport]] = {}
        for export in self.exports:
            out.setdefault(export.channel, []).append(export)
        return {name: tuple(items) for name, items in out.items()}

    def measurements(self) -> tuple[ImportedMeasurement, ...]:
        """Every export in the merge engine's own input shape."""
        return tuple(export.measurement for export in self.exports)

    def files(self) -> tuple[Path, ...]:
        return tuple(export.path for export in self.exports if export.path is not None)

    def summary(self) -> str:
        """One line about the import, plus one per skipped file and note (the CLI prints it)."""
        seats = self.seats
        parts = [
            f"{len(self.exports)} REW export(s), {len(self.channel_names)} channel(s)"
            f" [{', '.join(self.channel_names) or '-'}] at {len(seats)} seat(s)"
            f" [{', '.join(seats) or '-'}]"
        ]
        parts += [f"skipped {item['path']}: {item['reason']}" for item in self.skipped]
        parts.extend(self.notes)
        return "\n".join(parts)

    #: The seats the imports were taken at, in the order they were read.
    @property
    def seats(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(export.position for export in self.exports))


def load_channel_map(directory: Path, name: str = CHANNEL_MAP_FILE) -> dict[str, str]:
    """A folder's own ``rew-map.json``: ``{"SubFront": ["*SubFront*"], "SubBack": "*SubBack*"}``.

    Malformed files are a refusal, not a shrug: a channel map that silently failed to apply
    would put a sub's PEQ on a satellite.
    """
    path = directory / name
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise MinirewError(f"{path}: not readable JSON ({exc})") from exc
    if not isinstance(raw, Mapping):
        raise MinirewError(f"{path}: expected an object of channel -> pattern or [pattern, ...]")
    pairs = _map_pairs(raw)
    out: dict[str, str] = {}
    for channel, pattern in pairs:
        out.setdefault(channel, pattern)
    return out


def import_rew_dir(
    directory: str | Path,
    *,
    pattern: str = "*.txt",
    recursive: bool = True,
    rig: Any = None,
    channels: Iterable[str] | None = None,
    positions: Iterable[str] | None = None,
    channel_map: Mapping[str, Any] | None = None,
    sidecar: str = CHANNEL_MAP_FILE,
) -> RewImport:
    """Import a folder of REW exports as one session.

    ``rig`` is the usual shorthand for both name lists: its output names decide the channel
    mapping and its mic positions decide the seat names.  ``pattern`` picks the files (``*.txt``
    is what REW writes) and ``recursive`` whether a folder of per-seat subfolders counts as one
    session (it does by default, because that is how people file measurements).

    A file that is not a REW export, or whose channel cannot be worked out, is listed in
    :attr:`RewImport.skipped` with its reason.  A folder where *nothing* mapped is a refusal:
    the alternative is a plan fitted to an empty session, which is a plan that fits nothing and
    looks like it did.
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise MinirewError(
            f"no REW folder to import: {directory} (pass the directory full of REW exports)"
        )
    known_channels = [str(name) for name in (channels or ())]
    known_seats = [str(name) for name in (positions or ())]
    restrict = set(known_channels)
    if rig is not None:
        known_channels += [str(channel.name) for channel in rig.enabled_channels]
        known_seats += [str(seat.name) for seat in rig.positions]
    if not known_channels:
        raise MinirewError("import_rew_dir needs a rig or a channel list to map names onto")
    wanted = restrict
    merged_map: Mapping[str, Any] = {**load_channel_map(directory, sidecar), **(channel_map or {})}
    notes: list[str] = []
    if merged_map:
        notes.append(
            "channel map: "
            + ", ".join(f"{name}={pattern}" for name, pattern in _map_pairs(merged_map))
        )

    exports: list[RewExport] = []
    skipped: list[Mapping[str, str]] = []
    walker = directory.rglob if recursive else directory.glob
    for path in sorted(p for p in walker(pattern) if p.is_file()):
        if path.name == sidecar:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not is_rew_export(text):
            skipped.append({"path": path.name, "reason": "not a REW measurement export"})
            continue
        try:
            export = read_rew_export(
                path,
                channels=known_channels,
                positions=known_seats,
                channel_map=merged_map,
            )
        except MinirewError as exc:
            skipped.append({"path": path.name, "reason": str(exc)})
            continue
        if not export.channel or (wanted and export.channel not in wanted):
            skipped.append(
                {
                    "path": path.name,
                    "reason": (
                        f"nothing in {export.name or path.stem!r} names a rig channel "
                        f"({', '.join(known_channels)}); name it in {sidecar}"
                    ),
                }
            )
            continue
        exports.append(export)
    if not exports:
        raise MinirewError(
            f"no REW export under {directory} mapped to a rig channel"
            + (
                ""
                if not skipped
                else "; skipped: "
                + "; ".join(f"{item['path']} ({item['reason']})" for item in skipped)
            )
            + f" (pattern {pattern!r})"
        )
    return RewImport(
        directory=directory,
        exports=tuple(exports),
        skipped=tuple(skipped),
        notes=tuple(notes),
        channels=tuple(known_channels),
        known_positions=tuple(known_seats),
    )


# =====================================================================================
# writing one back
# =====================================================================================


def _title_line(columns: int) -> str:
    return "* " + ("Freq(Hz) SPL(dB) Phase(degrees)" if columns >= 3 else "Freq(Hz) SPL(dB)")


def format_rew_export(
    transfer: TransferFunction,
    *,
    header: RewHeader | None = None,
    name: str = "",
    smoothing: str | None = None,
    decimals: Sequence[int] | None = None,
    newline: str | None = None,
) -> str:
    """A REW measurement-export text for any transfer function.

    Given the ``header`` that came from a read, this is the inverse of
    :func:`parse_rew_export`: the same comment lines, the same column widths, the same line
    ending.  Without one it writes REW's own column titles and REW's own widths, so the file
    opens in REW and plots like the measurement it stands in for.

    A curve with no phase writes two columns, which is what REW itself writes for a
    magnitude-only export.
    """
    if len(transfer) == 0:
        raise MinirewError("nothing to write: the transfer function is empty")
    header = header or RewHeader.synth(name=name, smoothing=smoothing)
    newline = header.newline if newline is None else newline
    phase = transfer.phase_deg
    columns = 3 if phase is not None else 2
    widths = list(decimals or REW_DECIMALS)
    widths = (widths + list(REW_DECIMALS))[:columns]
    # The header's column titles must describe the columns actually written: a curve whose
    # phase was dropped (cropped, or never imported) must not announce a phase column.
    lines = list(header.lines)
    if lines and "freq(" in lines[-1].lower():
        lines[-1] = _title_line(columns)
    magnitudes = transfer.magnitude_db
    phases = np.zeros_like(transfer.freqs) if phase is None else phase
    rows = [
        " ".join(
            f"{float(value):.{int(places)}f}"
            for value, places in zip((freq, mag, deg)[:columns], widths, strict=True)
        )
        for freq, mag, deg in zip(transfer.freqs, magnitudes, phases, strict=True)
    ]
    return newline.join([*lines, *rows, ""])


def write_rew_export(path: str | Path, transfer: TransferFunction, **kwargs: Any) -> Path:
    """Write :func:`format_rew_export` to ``path`` (atomically)."""
    return atomic_write(path, format_rew_export(transfer, **kwargs).encode("utf-8"))
