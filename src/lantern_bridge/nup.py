# SPDX-FileCopyrightText: 2026 JigSawFr
# SPDX-License-Identifier: MIT
"""Read what a ``.nup`` file says of itself (the NX Package format, version 1 draft).

A NUP holds the *decrypted* ExeFS and RomFS of a Switch or Switch 2 dump, for emulators. No console installs it
and the Lantern catalogue has no format for it, so the bridge never serves one: it only recognises the file and
shows its metadata in the pages. Only the superblock, the table of contents and the small meta blocks are read
(never the blob region), each bounds-checked against the file size; the file name is a label, never a path.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path

from lantern_bridge.identify import SWITCH_2, console_of

#: The largest table of contents read. A dump of a big game holds some tens of thousands of files (a few MiB).
MAX_TOC = 64 * 1024 * 1024
#: The largest meta block read for one package (icons are a few hundred KiB at most).
MAX_META = 16 * 1024 * 1024

_MAGIC = b"NUP\x01"
_SUPERBLOCK = struct.Struct("<4sHHQQ32sQQII16s32s")  # 0x80 bytes
_TOC_HEAD = struct.Struct("<4sIQQQQQ")  # 0x30 bytes
_PACKAGE = struct.Struct("<QIIIIBBHIQI20s")  # 0x40 bytes
_TLV = struct.Struct("<HHI")
_KINDS = {0: "base", 1: "update", 2: "addon"}
_NAME, _DISPLAY_VERSION, _PUBLISHER = 0x0005, 0x0004, 0x0006


class NupError(ValueError):
    """The file is not a NUP this reader accepts (the message says why, without any content of the file)."""


@dataclass(frozen=True, slots=True)
class NupPackage:
    title_id: str  # 16 hex digits, upper case
    kind: str  # base, update or addon
    version: int  # the NCM version, opaque
    standalone_update: bool


@dataclass(frozen=True, slots=True)
class NupInfo:
    packages: tuple[NupPackage, ...]
    name: str = ""
    display_version: str = ""
    publisher: str = ""

    @property
    def title_id(self) -> str:
        """The base title id, else the first package's."""
        for package in self.packages:
            if package.kind == "base":
                return package.title_id
        return self.packages[0].title_id

    @property
    def switch2(self) -> bool:
        """Whether the title id is of a Switch 2 title (its ids start with 04, Switch 1's with 01)."""
        return console_of(self.title_id) == SWITCH_2


def _text(payload: bytes) -> str:
    return payload.decode("utf-8", errors="replace").replace("\x00", "").strip()[:200]


def _meta(handle, offset: int, size: int, file_size: int) -> dict[int, bytes]:  # type: ignore[no-untyped-def]
    """The TLV records of a meta block that matter here; unknown ones are skipped, a broken block gives none."""
    if size == 0 or size > MAX_META or offset + size > file_size:
        return {}
    handle.seek(offset)
    block = handle.read(size)
    found: dict[int, bytes] = {}
    at = 0
    while at + _TLV.size <= len(block):
        kind, _, length = _TLV.unpack_from(block, at)
        at += _TLV.size
        if at + length > len(block):
            break
        if kind in (_NAME, _DISPLAY_VERSION, _PUBLISHER):
            found.setdefault(kind, block[at : at + length])
        at += length
    return found


def read_nup(path: Path) -> NupInfo:
    """What a NUP file says: its packages (title id, kind, version) and the name, version and publisher of its base.

    Raises `NupError` for anything that is not a valid v1 container; the table of contents is verified against
    its SHA-256 before any of it is used. Raises OSError when the file cannot be read.
    """
    with path.open("rb") as handle:
        size = path.stat().st_size
        head = handle.read(_SUPERBLOCK.size)
        if len(head) < _SUPERBLOCK.size:
            raise NupError("too short")
        (magic, header_size, _, toc_offset, toc_size, toc_sha, blob_offset, file_size, count, flags, _, _) = (
            _SUPERBLOCK.unpack(head)
        )
        if magic != _MAGIC:
            raise NupError("not a NUP (version 1) file")
        if flags != 0:
            raise NupError("unknown flags")
        if header_size < _SUPERBLOCK.size or toc_offset != header_size or blob_offset % 16:
            raise NupError("bad layout")
        if file_size != size or blob_offset < toc_offset + toc_size or blob_offset > size:
            raise NupError("sizes do not match the file")
        if count < 1 or toc_size < _TOC_HEAD.size + count * _PACKAGE.size or toc_size > MAX_TOC:
            raise NupError("bad table of contents")
        handle.seek(toc_offset)
        toc = handle.read(toc_size)
        if len(toc) != toc_size or hashlib.sha256(toc).digest() != toc_sha:
            raise NupError("table of contents does not match its hash")
        toc_magic, toc_count, *_ = _TOC_HEAD.unpack_from(toc)
        if toc_magic != b"TOC\x01" or toc_count != count:
            raise NupError("bad table of contents")
        packages: list[NupPackage] = []
        meta: dict[int, bytes] = {}
        picked = False  # the metadata is the base's, else the first package's
        for n in range(count):
            (title_id, _, _, _, version, kind, pflags, _, _, meta_offset, meta_size, _) = _PACKAGE.unpack_from(
                toc, _TOC_HEAD.size + n * _PACKAGE.size
            )
            if kind not in _KINDS:
                raise NupError("unknown package kind")
            packages.append(NupPackage(f"{title_id:016X}", _KINDS[kind], version, bool(pflags & 1)))
            if (kind == 0 and not picked) or n == 0:
                meta = _meta(handle, meta_offset, meta_size, size)
                picked = picked or kind == 0
        return NupInfo(
            tuple(packages),
            name=_text(meta.get(_NAME, b"")),
            display_version=_text(meta.get(_DISPLAY_VERSION, b"")),
            publisher=_text(meta.get(_PUBLISHER, b"")),
        )
