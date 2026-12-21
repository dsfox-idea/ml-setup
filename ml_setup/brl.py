"""Reading .brl braille animations, as ascii-video's brlenc writes them: BRL2, and BRL3 that holds several sizes.

BRL2 (little-endian): header `BRL2`, width and height in cells (u16), fps numerator and denominator (u32), hysteresis
delta (u8), cells per color (u8, 0 without color), bits per color channel (u8); then blocks: dots length and colors
length (u32), frame count (u16), the dots and the colors, each xz. A frame is width * height bytes, a byte holds the
8 dots of a cell (the glyph is U+2800 + byte); colors are a grid of ceil(width / N) x ceil(height / N) RGB triples.
BRL3: header `BRL3`, variant count (u8), offset and length (u64 each) of every variant, a whole BRL2 stream.
"""
from __future__ import annotations

import lzma
import struct
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Iterator

HEADER = struct.Struct("<4sHHIIBBB")
BLOCK = struct.Struct("<IIH")
VARIANT = struct.Struct("<QQ")
COLOR_BITS = 4


class BrlError(Exception):
    pass


@dataclass(frozen=True)
class Variant:
    offset: int
    length: int
    width: int
    height: int
    fps: Fraction
    color_cells: int

    @property
    def grid(self) -> tuple[int, int]:
        cells = self.color_cells
        return (-(-self.width // cells), -(-self.height // cells)) if cells else (0, 0)


def _variant(data: bytes, offset: int, length: int) -> Variant:
    if length < HEADER.size or offset + HEADER.size > len(data):
        raise BrlError("corrupted header")
    magic, width, height, numerator, denominator, _delta, cells, bits = HEADER.unpack_from(data, offset)
    if magic != b"BRL2" or not (width and height and numerator and denominator) or cells not in (0, 2, 4) \
            or (cells and bits != COLOR_BITS):
        raise BrlError("not a BRL2 stream")
    return Variant(offset, length, width, height, Fraction(numerator, denominator), cells)


def variants(path: Path) -> list[Variant]:
    """Every size the file holds: one for BRL2, several for BRL3."""
    data = path.read_bytes()
    if data[:4] == b"BRL2":
        return [_variant(data, 0, len(data))]
    if data[:4] != b"BRL3" or len(data) < 5 or not data[4]:
        raise BrlError(f"{path.name} is not a BRL2 or BRL3 file")
    count = data[4]
    if len(data) < 5 + VARIANT.size * count:
        raise BrlError("corrupted header")
    found = []
    for index in range(count):
        offset, length = VARIANT.unpack_from(data, 5 + index * VARIANT.size)
        if offset + length > len(data):
            raise BrlError("a variant runs past the end of the file")
        found.append(_variant(data, offset, length))
    return found


def fitting(path: Path, columns: int, rows: int) -> Variant | None:
    """The largest variant whose frame fits columns x rows, None when none does."""
    fits = [variant for variant in variants(path) if variant.width <= columns and variant.height <= rows]
    return max(fits, key=lambda variant: variant.width * variant.height, default=None)


def frames(path: Path, variant: Variant) -> Iterator[tuple[bytes, bytes]]:
    """(cells, colors) frame by frame; colors is b"" without color. One block is in memory at a time."""
    frame_size = variant.width * variant.height
    color_size = variant.grid[0] * variant.grid[1] * 3
    with open(path, "rb") as file:
        file.seek(variant.offset + HEADER.size)
        end = variant.offset + variant.length
        while file.tell() < end:
            head = file.read(BLOCK.size)
            if len(head) < BLOCK.size:
                raise BrlError("truncated block")
            dots_length, colors_length, count = BLOCK.unpack(head)
            packed = file.read(dots_length + colors_length)
            try:
                dots = lzma.decompress(packed[:dots_length], format=lzma.FORMAT_XZ)
                colors = lzma.decompress(packed[dots_length:], format=lzma.FORMAT_XZ) if colors_length else b""
            except lzma.LZMAError as error:
                raise BrlError(f"corrupted block: {error}") from None
            if len(dots) != count * frame_size or (colors and len(colors) != count * color_size):
                raise BrlError("a block has a wrong size")
            for index in range(count):
                yield (dots[index * frame_size:(index + 1) * frame_size],
                       colors[index * color_size:(index + 1) * color_size] if colors else b"")
