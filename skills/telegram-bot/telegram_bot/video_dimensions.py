"""Best-effort integer display dimensions for one MP4-style video track, without reading media samples."""

from __future__ import annotations

import pathlib
import struct
from typing import BinaryIO, Iterator, Optional, Tuple


_BOX_LIMIT = 4096  # Across the file, including nested headers. Large payloads are skipped by seeking.
_MAX_SIDE = 10_000  # Bot API Client::MAX_LENGTH; Telegram clamps each axis separately above this.
_UNIT = 1 << 16
_IDENTITY = (_UNIT, 0, 0, 0, _UNIT, 0, 0, 0, 1 << 30)


class _UnusableMetadata(ValueError):
    pass


class _Boxes:
    def __init__(self, stream: BinaryIO):
        self.stream = stream
        self.remaining = _BOX_LIMIT

    def read(self, start: int, size: int, end: int) -> bytes:
        if start + size > end:
            raise _UnusableMetadata
        self.stream.seek(start)
        value = self.stream.read(size)
        if len(value) != size:
            raise _UnusableMetadata
        return value

    def children(self, start: int, end: int, *, top_level: bool = False) -> Iterator[Tuple[bytes, int, int]]:
        while start < end:
            self.remaining -= 1
            if self.remaining < 0:
                raise _UnusableMetadata
            size, kind = struct.unpack(">I4s", self.read(start, 8, end))
            header = 8
            if size == 1:
                size, = struct.unpack(">Q", self.read(start + 8, 8, end))
                header = 16
            elif size == 0 and top_level:
                size = end - start  # ISO BMFF: a zero-size box ends at EOF, not at an arbitrary parent boundary.
            if kind == b"uuid":
                header += 16
            if size < header or start + size > end:
                raise _UnusableMetadata
            yield kind, start + header, start + size
            start += size

    def one(self, kind: bytes, start: int, end: int, *, top_level: bool = False) -> Optional[Tuple[int, int]]:
        result = None
        for name, lower, upper in self.children(start, end, top_level=top_level):
            if name == kind:
                if result is not None:
                    raise _UnusableMetadata
                result = lower, upper
        return result

    def matrix_start(self, box: Tuple[int, int], v0: int, v1: int) -> int:
        start, end = box
        version = self.read(start, 1, end)[0]
        if version not in (0, 1):
            raise _UnusableMetadata
        return start + (v1 if version else v0)


def _track_size(boxes: _Boxes, start: int, end: int) -> Optional[Tuple[int, int]]:
    media = boxes.one(b"mdia", start, end)
    handler = None if media is None else boxes.one(b"hdlr", *media)
    if handler is None:
        raise _UnusableMetadata
    data = boxes.read(handler[0], 24, handler[1])
    if data[:4] != bytes(4):
        raise _UnusableMetadata
    if data[8:12] != b"vide":
        return None

    track = boxes.one(b"tkhd", start, end)
    if track is None:
        raise _UnusableMetadata
    flags = boxes.read(track[0] + 3, 1, track[1])[0]
    if not flags & 1:  # track_enabled
        return None
    if flags & 8:  # track_size_is_aspect_ratio: the two values are not pixel dimensions
        raise _UnusableMetadata
    matrix_at = boxes.matrix_start(track, 40, 52)
    a, b, u, c, d, v, _x, _y, w, width, height = struct.unpack(
        ">9i2I", boxes.read(matrix_at, 44, track[1])
    )
    # A translation does not change extents. Reject scales, shear, reflections and perspective rather than guessing.
    if u or v or w != 1 << 30:
        raise _UnusableMetadata
    if a == d and abs(a) == _UNIT and not (b or c):
        pass  # 0 or 180 degrees
    elif b == -c and abs(b) == _UNIT and not (a or d):
        width, height = height, width  # ±90 degrees
    else:
        raise _UnusableMetadata

    # tkhd dimensions describe presentation (which may differ from the coded size, e.g. anamorphic video).
    # Telegram's fields are integers; round the unsigned 16.16 dimensions to the nearest pixel.
    dimensions = (width + _UNIT // 2) // _UNIT, (height + _UNIT // 2) // _UNIT
    if not all(0 < side <= _MAX_SIDE for side in dimensions):
        raise _UnusableMetadata
    return dimensions


def video_display_size(path: pathlib.Path) -> Optional[Tuple[int, int]]:
    """Return (width, height) from a single unambiguous video track, or leave both unspecified."""
    try:
        with path.open("rb") as stream:
            boxes = _Boxes(stream)
            movie = boxes.one(b"moov", 0, stream.seek(0, 2), top_level=True)
            if movie is None:
                return None
            # A movie-level transformation is outside this reader's scope. Allow absent or identity only.
            header = boxes.one(b"mvhd", *movie)
            if header is not None:
                matrix_at = boxes.matrix_start(header, 36, 48)
                if struct.unpack(">9i", boxes.read(matrix_at, 36, header[1])) != _IDENTITY:
                    return None
            found = None
            for kind, lower, upper in boxes.children(*movie):
                if kind != b"trak":
                    continue
                size = _track_size(boxes, lower, upper)
                if size is not None:
                    if found is not None:
                        return None
                    found = size
            return found
    except (OSError, _UnusableMetadata):
        return None
