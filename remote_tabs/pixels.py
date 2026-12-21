# SPDX-License-Identifier: MPL-2.0
"""Lossless patches. The browser's PNG decoder handles the final upload."""

import ctypes as c
import mmap
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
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


def workspace(size):
    # Reuse scratch space across captures. Untouched capacity costs no RAM.
    return (c.c_char * size).from_buffer(mmap.mmap(-1, size))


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
        self.lz4 = c.CDLL("liblz4.so.1")
        block_args = [c.c_char_p, c.c_void_p, c.c_int, c.c_int]
        self.lz4.LZ4_compress_fast.argtypes = [*block_args, c.c_int]
        self.lz4.LZ4_decompress_safe.argtypes = block_args
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.width = width
        self.height = height
        self.rects = (Rect * (((width + 127) // 128) * ((height + 127) // 128)))()
        self.reset_buffers()

    def reset_buffers(self):
        # Dropping the old mappings returns dirty pages immediately on idle.
        self.rows = workspace((self.width * 4 + 1) * self.height)
        self.output = workspace(len(self.rows) + len(self.rows) // 100 + 4096)

    def pack(self, raw):
        # The network PNG is optimized for bandwidth. Here we want a fast,
        # bounded, private reference cache, using the same two work buffers.
        n = self.lz4.LZ4_compress_fast(raw, self.output, len(raw), len(self.output), 3)
        if n <= 0:
            raise RuntimeError("could not cache strip")
        return self.output[:n]

    def unpack(self, block, offset, count):
        n = self.lz4.LZ4_decompress_safe(block, self.rows, len(block), len(self.rows))
        if n <= 0:
            raise RuntimeError("invalid strip")
        return self.rows[offset : min(n, offset + count)]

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
            # Keep disjoint photos as smaller RGB images. The viewer can decode
            # them concurrently and skip uploading a screen-sized alpha mask.
            if len(patches) <= 24 and sum(r.area() for r in patches) < self.width * h * 0.88:
                rects = patches
            elif sum(c.area() for c in cells) < self.width * h * 0.72:
                mask = base
        # Full captures dominate encode time. Two independent PNGs can run
        # concurrently on both machines, sharing the existing scratch space.
        split = base is None and h >= 256 and self.width * h >= 1_000_000
        if split:
            middle = h // 2
            rects = [Rect(0, 0, self.width, middle), Rect(0, middle, self.width, h - middle)]

        def encode(r):
            cap = len(self.output) // 2 if split else len(self.output)
            start = cap if split and r.y else 0
            rows = c.byref(self.rows, r.y * (self.width * 4 + 1))
            n = self.lib.encode(
                data, mask, self.width, h, r, rows, c.byref(self.output, start), cap
            )
            if not n:
                raise RuntimeError("image encoding failed")
            # End the PNG stream with the zlib checksum in its own IDAT.
            # With a single IDAT, the Gecko 162 decoder on macOS can return
            # a white final row on otherwise lossless Retina-sized bitmaps.
            end = start + n
            return (
                b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack("!IIBBBBB", r.w, r.h, 8, 6 if mask else 2, 0, 0, 0))
                + chunk(b"IDAT", self.output[start : end - 4])
                + chunk(b"IDAT", self.output[end - 4 : end])
                + chunk(b"IEND", b"")
            )

        if split:
            other = self.worker.submit(encode, rects[1])
            try:
                first = encode(rects[0])
            finally:
                # The worker must release its buffers even on failure.
                second = other.result()
            parts = [first, second]
        else:
            parts = [encode(r) for r in rects]
        offsets = [[r.x, r.y + offset, len(png), r.w, r.h] for r, png in zip(rects, parts)]
        return offsets, b"".join(parts)
