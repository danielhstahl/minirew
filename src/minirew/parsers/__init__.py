"""Files that come from somewhere else: the codecs that read a stranger's format.

Everything else in this package speaks a format minirew chose.  This subpackage is the
opposite: formats somebody else designed, in the order the workflow meets them.

``minirew.parsers.importers`` (``mini-lu3.9``) reads **REW's measurement export** - the text
file REW writes from *File → Export... → Measurement data (text)*, which opens with
``* Measurement data measured by REW V5.31.1`` and then lists frequency / SPL / phase
rows - and writes the same format back, so a measurement taken in REW can be retuned by
this optimizer and a plan can be handed back to REW to plot.

What deliberately lives elsewhere:

* the flex HT preset reader/writer (``minirew.minidsp.config_io`` / ``config_write``);
* the UMIK / REW *calibration* file (``minirew.calibration.load_calibration``) - a
  microphone correction file, not a room measurement;
* minirew's own response text (``minirew.transfer.read_response_txt``,
  ``TransferFunction.write_csv``) - the plain ``f mag [phase]`` shape, which has no header
  and no provenance;
* REW/MSO *filter* text (``minirew.report.read_rew_peq_file``) - filter lists, not
  measurements.
"""

from __future__ import annotations

from .importers import (
    REW_EXPORT_MAGIC,
    ImportedMeasurement,
    ImportedTiming,
    RewExport,
    RewHeader,
    RewImport,
    channel_from_name,
    format_rew_export,
    import_rew_dir,
    is_rew_export,
    parse_rew_export,
    position_from_name,
    read_rew_export,
    write_rew_export,
)

__all__ = [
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
