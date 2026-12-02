"""Minimal reader for the duration of a StarCraft: Remastered `.rep` file.

Only the header frame count is read (stdlib `zlib` + `struct`); command
streams, chat and player data are never parsed.

Modern `.rep` layout: a sequence of sections, each `<II` (checksum, num_chunks)
followed by `num_chunks` chunks of `<I` size + payload. A chunk starting with
0x78 is zlib-compressed, otherwise raw. Section 0 is the magic (`seRS` for
1.21+, `reRS` for 1.18-1.20; `seRS` is followed by a uint32 length field),
and section 1 is the 633-byte header whose uint32 at offset 1 is the frame count.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import BinaryIO

SECONDS_PER_FRAME = 0.042
_MAGIC_WITH_LENGTH = b"seRS"
_MAGIC_NO_LENGTH = b"reRS"
_ZLIB_FIRST_BYTE = 0x78
_MAX_SECTION_BYTES = 1 << 20


class _InvalidReplay(Exception):
    pass


def _read_exact(fp: BinaryIO, size: int) -> bytes:
    data = fp.read(size)
    if len(data) != size:
        raise _InvalidReplay("truncated")
    return data


def _read_section(fp: BinaryIO) -> bytes:
    _checksum, num_chunks = struct.unpack("<II", _read_exact(fp, 8))
    parts: list[bytes] = []
    total = 0
    for _ in range(num_chunks):
        (size,) = struct.unpack("<I", _read_exact(fp, 4))
        chunk = _read_exact(fp, size)
        if chunk[:1] == bytes([_ZLIB_FIRST_BYTE]):
            decomp = zlib.decompressobj()
            chunk = decomp.decompress(chunk, _MAX_SECTION_BYTES)
            if decomp.unconsumed_tail:
                raise _InvalidReplay("section too large")
        total += len(chunk)
        if total > _MAX_SECTION_BYTES:
            raise _InvalidReplay("section too large")
        parts.append(chunk)
    return b"".join(parts)


def read_replay_duration(path: str | Path) -> float | None:
    """Return the replay length in seconds, or None if it cannot be determined.

    Never raises for unreadable, legacy (PKWare), truncated or corrupt files.
    """
    try:
        with open(path, "rb") as fp:
            magic = _read_section(fp)
            if magic == _MAGIC_WITH_LENGTH:
                _read_exact(fp, 4)
            elif magic != _MAGIC_NO_LENGTH:
                return None
            header = _read_section(fp)
        if len(header) < 5:
            return None
        frames = struct.unpack_from("<I", header, 1)[0]
        return frames * SECONDS_PER_FRAME
    except (_InvalidReplay, zlib.error, struct.error, OSError, ValueError, MemoryError):
        return None
