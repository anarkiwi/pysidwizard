"""PSID/RSID (``.sid``) container-header parsing.

This module knows only about the outer SID *container* — the big-endian
header documented at https://www.hvsc.c64.org/download/C64Music/DOCUMENTS/SID_file_format.txt
— not about SID-Wizard's tune data. :func:`parse_psid_header` decodes the
header fields and resolves the real C64 load address; :func:`is_sidwizard_sid`
is a cheap predicate used to gate the SID-Wizard reader in
:mod:`pysidwizard.sidreader`.

:func:`sid_chips` and :func:`sid_format` give the chip count the header
advertises and the work-file format of the embedded module.
"""

from __future__ import annotations

from typing import Optional

from pypsid import PSID_MAGIC, RSID_MAGIC, SidHeader, parse_sid_header, write_psid
from pypsid import SidFormatError as PsidFormatError
from pysidtracker import CodePattern, SidError, SidFormatError, SidImage, find_code_first

from .constants import SWM_FORMATS, SWMFormat
from .errors import SIDFormatError

# The decoded SID-container header is :class:`pypsid.SidHeader`
# (``magic`` / ``version`` / ``real_load_address`` / ``data_start`` /
# ``is_psid`` / ``is_rsid`` / ``is_multi_sid`` etc.); re-exported under the
# historical name for callers importing it from this module.
PsidHeader = SidHeader

# SID-Wizard's "packed" (SWP) export keeps an ``SWP1`` magic instead of (or in
# addition to) the ``SWM1`` tune header. Some packed tunes carry no ``SWM1``
# header at all, so the predicate below accepts either magic.
_SWP_MAGIC = b"SWP1"

# SID-Wizard 1.x player-code signature (the fragment ``sidid`` matches for
# ``Hermit/SidWizard_V1.x``). Anchors magic-less exports that carry neither an
# ``SWM1`` nor an ``SWP1`` magic; the player relocates as one block so this
# opcode skeleton is present regardless of load address.
PLAYER_SIGNATURE = CodePattern("F0 04 C0 60 90 03 4C ?? ?? BC")


def find_player_signature(image: SidImage) -> Optional[int]:
    """Return the address of the SID-Wizard 1.x player-code signature, or ``None``."""
    match = find_code_first(image, PLAYER_SIGNATURE)
    return match.addr if match is not None else None


def sid_chips(header: SidHeader) -> int:
    """SID chips the container header advertises (v3 adds a 2nd, v4 a 3rd)."""
    second = header.version >= 3 and header.second_sid != 0
    return 1 + second + (header.version >= 4 and header.third_sid != 0)


def sid_format(data: bytes, header: Optional[SidHeader] = None) -> SWMFormat:
    """The work-file format of the module in ``.sid`` ``data``: its tune header's magic (the first
    in the image), else the format of the chip count the container header advertises."""
    header = header or parse_psid_header(data)
    found = [(data.find(f.magic, header.data_start), f) for f in SWM_FORMATS.values()]
    found = [(pos, f) for pos, f in found if pos >= 0]
    if found:
        return min(found, key=lambda pf: pf[0])[1]
    return SWM_FORMATS[sid_chips(header)]


def parse_psid_header(data: bytes) -> SidHeader:
    """Decode the SID-container header at the start of ``data``.

    Thin wrapper over :func:`pypsid.parse_sid_header` that re-raises its
    :class:`pypsid.SidFormatError` as this package's :class:`SIDFormatError`.
    The returned :class:`pypsid.SidHeader` resolves ``real_load_address`` /
    ``data_start`` (handling the ``loadAddress == 0`` embedded-address case).
    """
    try:
        return parse_sid_header(data)
    except PsidFormatError as exc:
        raise SIDFormatError(str(exc)) from exc


def is_sidwizard_sid(data: bytes) -> bool:
    """Return True if ``data`` looks like a SID-Wizard tune.

    Cheap predicate: a ``PSID`` or ``RSID`` magic, and a work-file tune-header
    magic (``SWM1`` / ``SWMS`` / ``SWMT`` / ``SWMQ``) driving every chip the
    container advertises, an ``SWP1`` packed-export magic, or the SID-Wizard
    1.x player-code signature (magic-less exports) somewhere in the memory
    image. Both container types carry the same SID-Wizard tune-data layout, so
    both are accepted. Does not attempt a full parse.
    """
    try:
        data = as_container(data)
        header = parse_psid_header(data)
    except SIDFormatError:
        return False
    if not (header.is_psid or header.is_rsid):
        return False
    if sid_format(data, header).sid_amount < sid_chips(header):
        return False
    if (
        any(data.find(f.magic, header.data_start) >= 0 for f in SWM_FORMATS.values())
        or data.find(_SWP_MAGIC, header.data_start) >= 0
    ):
        return True
    try:
        return find_player_signature(SidImage.from_sid(data)) is not None
    except (SidFormatError, ValueError):
        return False


# EXEsrcL..EXEcopy's bcs (exporter.asm): the EXE starter's backward copy of the SIDHEADER image.
EXE_COPY = CodePattern(
    "A9 {sl} 85 ?? A9 {sh} 85 ?? A9 {tl} 85 ?? A9 {th} 85 ?? A0 00 B1 ?? 91 ?? "
    "A5 ?? D0 02 C6 ?? C6 ?? A5 ?? D0 02 C6 ?? C6 ?? A5 ?? C9 {el} A5 ?? E9 {eh} B0 ??"
)
_CONTAINERS = (PSID_MAGIC, RSID_MAGIC)


def _exe_container(image: SidImage) -> Optional[bytes]:
    """The ``.sid`` ExpoSID saves from the SIDHEADER image an EXE starter copies, or ``None``."""
    m = find_code_first(image, EXE_COPY)
    if m is None:
        return None
    c = m.captures
    lo = c["el"] | c["eh"] << 8
    body = image.slice(lo, (c["sl"] | c["sh"] << 8) - lo)
    if body[:4] not in _CONTAINERS:
        return None
    off = body[7]
    load = int.from_bytes(body[off : off + 2], "little")
    init = int.from_bytes(body[10:12], "big")
    if body[:4] == PSID_MAGIC and init > load:
        return body[:off] + body[10:12][::-1] + body[off + 2 + init - load :]
    if not load <= init < load + len(body) - off - 2:
        return body[:10] + load.to_bytes(2, "big") + body[12:]
    return body


def as_container(data: bytes) -> bytes:
    """The PSID/RSID a SID-Maker ``.sid``, EXE or bare ``.prg`` export stands for; else ``data``."""
    container = data[:4] in _CONTAINERS
    if container:
        parse_psid_header(data)
    try:
        image = SidImage.from_bytes(data)
    except SidError:
        return data
    exe = _exe_container(image)
    if exe is not None:
        return exe
    if container or (
        all(image.find(f.magic) < 0 for f in SWM_FORMATS.values())
        and image.find(_SWP_MAGIC) < 0
        and find_player_signature(image) is None
    ):
        return data
    return write_psid(load=0, init=image.load, play=image.load + 3, image=data)
