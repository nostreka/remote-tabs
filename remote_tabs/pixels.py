# SPDX-License-Identifier: MPL-2.0
"""Lossless patches. The browser's PNG decoder handles the final upload."""

import ctypes as c
import struct
import zlib
from pathlib import Path


class Rect(c.Structure):
    _fields_ = [(name, c.c_int) for name in ("x", "y", "w", "h")]

    def area(self):
        return self.w * self.h

    def union(self, b):
        x, y = min(self.x, b.x), min(self.y, b.y)
        return Rect(x, y, max(self.x + self.w, b.x + b.w) - x, max(self.y + self.h, b.y + b.h) - y)


def chunk(tag, data):
    return (
        struct.pack("!I", len(data))
        + tag
        + data
        + struct.pack("!I", zlib.crc32(data, zlib.crc32(tag)))
    )


def group(rects):
    # Join changes on the same line or in the same widget. A small gap is
    # cheaper to transmit than decoding and uploading many tiny PNGs.
    groups = []
    for rect in rects:
        for i in range(len(groups) - 1, -1, -1):
            box = groups[i].union(rect)
            if box.area() <= (groups[i].area() + rect.area()) * 1.35 + 8192:
                groups[i] = box
                break
        else:
            groups.append(rect)
    return groups


class Encoder:
    def __init__(self, width, height):
        self.lib = c.CDLL(str(Path(__file__).with_name("libpixels.so")))
        self.lib.changed.argtypes = [
            c.c_char_p,
            c.c_char_p,
            c.c_int,
            c.c_int,
            c.POINTER(Rect),
            c.c_int,
        ]
        self.lib.changed.restype = c.c_int
        self.lib.encode.argtypes = [
            c.c_char_p,
            c.c_char_p,
            c.c_int,
            c.c_int,
            Rect,
            c.c_void_p,
            c.c_void_p,
            c.c_size_t,
        ]
        self.lib.encode.restype = c.c_size_t
        self.width = width
        self.height = height
        self.rects = (Rect * (((width + 127) // 128) * ((height + 127) // 128)))()
        self.rows = c.create_string_buffer((width * 4 + 1) * height)
        self.output = c.create_string_buffer(len(self.rows) + len(self.rows) // 100 + 4096)

    def patches(self, data, base=None, *, offset=0):
        h, rest = divmod(len(data), self.width * 4)
        if rest or not 1 <= h <= self.height or (base is not None and len(base) != len(data)):
            raise ValueError("invalid frame size")
        rects = [Rect(0, 0, self.width, h)]
        mask = None
        if base is not None:
            count = self.lib.changed(data, base, self.width, h, self.rects, len(self.rects))
            if count < 0:
                raise RuntimeError("damage overflow")
            if count == 0:
                return [], b""
            cells = self.rects[:count]
            patches = group(cells)
            if len(patches) <= 14 and sum(r.area() for r in patches) < self.width * h * 0.76:
                rects = patches
            elif sum(c.area() for c in cells) < self.width * h * 0.72:
                mask = base
        parts = []
        offsets = []
        for r in rects:
            n = self.lib.encode(
                data, mask, self.width, h, r, self.rows, self.output, len(self.output)
            )
            if not n:
                raise RuntimeError("image encoding failed")
            png = (
                b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack("!IIBBBBB", r.w, r.h, 8, 6 if mask else 2, 0, 0, 0))
                + chunk(b"IDAT", self.output[:n])
                + chunk(b"IEND", b"")
            )
            offsets.append([r.x, r.y + offset, len(png), r.w, r.h])
            parts.append(png)
        return offsets, b"".join(parts)
