"""The miniDSP Flex HT side of minirew: the desktop app's settings XML as a model.

``minirew.minidsp.config_io`` reads a settings XML into a
:class:`~minirew.minidsp.config_io.DeviceConfig` and writes it back byte-for-byte
(``mini-yyl.2``).  The contract those functions implement is
``docs/minidsp-xml.md``, and the evidence is the three presets under
``tests/fixtures/minidsp/``.

The biquad design/quantisation codec (``mini-yyl.3``) and the plan-driven writer
(``mini-yyl.4``) land in this package next to the reader.
"""

from __future__ import annotations

from minirew.errors import (
    AddressMapError,
    HexWordError,
    MalformedSettingsError,
    SettingsXmlError,
    UnknownFilterTypeError,
)

from .config_io import (
    FAMILIES,
    BassManagement,
    Biquad,
    ChannelConfig,
    CompressorParams,
    DeviceConfig,
    Family,
    FilterPair,
    FilterSlot,
    MeterBank,
    MixerMatrix,
    MixerRow,
    RawEntry,
    SettingsDocument,
    dumps,
    find_family,
    loads,
    parse,
)

__all__ = [
    "AddressMapError",
    "FAMILIES",
    "BassManagement",
    "Biquad",
    "ChannelConfig",
    "CompressorParams",
    "DeviceConfig",
    "Family",
    "FilterPair",
    "FilterSlot",
    "MeterBank",
    "MixerMatrix",
    "MixerRow",
    "RawEntry",
    "SettingsDocument",
    "SettingsXmlError",
    "UnknownFilterTypeError",
    "HexWordError",
    "MalformedSettingsError",
    "dumps",
    "find_family",
    "loads",
    "parse",
]
