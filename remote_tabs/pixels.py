# SPDX-License-Identifier: MPL-2.0
"""Lossless patches decoded by the viewer’s native image decoders."""

import ctypes as c
import math
import mmap
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple


# Move pixels only if this many samples need it. Each stands for 64 pixels.
MOVED = 64


# An estimate of the lossless size decides about an original. Leave a margin.
WORTH = 1.25


class Photo(NamedTuple):
    """The original file of a photo and what the viewer will make of it."""

    file: bytes
    pixels: memoryview
    x: int
    y: int
    w: int
    h: int
    # Where the whole photo goes, relative to its visible part above, and
    # whether the decoder scales it.
    draw: list


def entropy(histogram):
    total = sum(histogram)
    return sum(n * math.log2(total / n) for n in histogram if n) / 8


class Block(NamedTuple):
    data: bytes
    planar: bool


class Rect(c.Structure):
    _fields_ = [(name, c.c_int) for name in ("x", "y", "w", "h")]

    def area(self):
        return self.w * self.h

    def union(self, b):
        x, y = min(self.x, b.x), min(self.y, b.y)
        return Rect(x, y, max(self.x + self.w, b.x + b.w) - x, max(self.y + self.h, b.y + b.h) - y)


def chunk_parts(tag, data):
    # Keep the compressed payload as a view until the final PNG is assembled.
    crc = zlib.crc32(data, zlib.crc32(tag))
    return struct.pack("!I4s", len(data), tag), data, struct.pack("!I", crc)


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


def pointer(data):
    # Pass shared and retained frames to C without copying them.
    return data if isinstance(data, bytes) else (c.c_char * len(data)).from_buffer(data)


def workspace(size):
    # Reuse scratch space across captures. Untouched capacity costs no RAM.
    return (c.c_char * size).from_buffer(mmap.mmap(-1, size))


class Encoder:
    def __init__(self, width, height):
        self.lib = c.CDLL(str(Path(__file__).with_name("libpixels.so")))
        self.lib.changed.argtypes = [
            c.c_void_p,
            c.c_void_p,
            c.c_int,
            c.c_int,
            c.POINTER(Rect),
            c.c_int,
        ]
        self.lib.changed.restype = c.c_int
        self.lib.encode.argtypes = [
            c.c_void_p,
            c.c_void_p,
            c.c_int,
            c.c_int,
            Rect,
            c.c_void_p,
            c.c_void_p,
            c.c_size_t,
        ]
        self.lib.encode.restype = c.c_size_t
        self.jxl = False
        self.photo = getattr(self.lib, "encode_photo", None)
        if self.photo:
            self.photo.argtypes = [c.c_void_p, *self.lib.encode.argtypes[2:]]
            self.photo.restype = c.c_size_t
        self.lib.moved.argtypes = [*self.lib.changed.argtypes[:4], c.c_int, c.c_int, c.POINTER(Rect)]
        self.lib.moved.restype = c.c_int
        self.lib.move.argtypes = [c.c_void_p, c.c_int, Rect, c.c_int, c.c_int]
        self.lib.move.restype = None
        self.lib.gain.argtypes = [
            c.c_void_p, c.c_void_p, c.c_int, c.c_void_p, Rect, c.POINTER(c.c_uint32)
        ]
        self.lib.gain.restype = c.c_int
        self.lib.place.argtypes = [c.c_void_p, c.c_int, c.c_void_p, Rect]
        self.lib.place.restype = c.c_uint32
        self.lib.clear.argtypes = [c.c_void_p, c.c_int, Rect]
        self.lib.clear.restype = None
        self.lib.separate.argtypes = [c.c_void_p, c.c_void_p, c.c_size_t]
        self.lib.combine.argtypes = [*self.lib.separate.argtypes, c.c_size_t, c.c_size_t]
        self.lib.separate.restype = c.c_int
        self.lib.combine.restype = None
        self.lz4 = c.CDLL("liblz4.so.1")
        block_args = [c.c_void_p, c.c_void_p, c.c_int, c.c_int]
        self.lz4.LZ4_compress_fast.argtypes = [*block_args, c.c_int]
        self.lz4.LZ4_decompress_safe.argtypes = block_args
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.capacity = 0
        self.fit(width, height)

    def fit(self, width, height):
        """Encode images of this width from now on, up to this height."""
        if self.capacity and (width, height) == (self.width, self.height):
            return
        self.width, self.height = width, height
        self.rects = (Rect * (((width + 127) // 128) * ((height + 127) // 128)))()
        if (needed := (width * 4 + 1) * height) > self.capacity:
            self.capacity = needed
            self.reset_buffers()

    def reset_buffers(self):
        # Dropping the old mappings returns dirty pages immediately on idle.
        self.rows = workspace(self.capacity)
        self.output = workspace(len(self.rows) + len(self.rows) // 100 + 4096)

    def release(self):
        self.reset_buffers()
        # The host may sit idle for minutes. glibc can keep freed frames
        # and codec allocations in its arenas after the workspaces are gone.
        trim = getattr(c.CDLL(None), "malloc_trim", None)
        if trim:
            trim(c.c_size_t(0))

    def pack(self, raw):
        # The wire format is optimized for bandwidth. Here we want a fast,
        # bounded, private reference cache, using the same two work buffers.
        if not raw or len(raw) > self.width * self.height * 4 or len(raw) % 4:
            raise ValueError("invalid strip size")
        raw = pointer(raw)
        planar = bool(self.lib.separate(raw, self.rows, len(raw) // 4))
        source = self.rows if planar else raw
        n = self.lz4.LZ4_compress_fast(source, self.output, len(raw), len(self.output), 3)
        if n <= 0:
            raise RuntimeError("could not cache strip")
        return Block(self.output[:n], planar)

    def unpack(self, block, offset, count):
        n = self.lz4.LZ4_decompress_safe(block.data, self.rows, len(block.data), len(self.rows))
        if n <= 0 or n % 4:
            raise RuntimeError("invalid strip")
        end = min(n, offset + count)
        if offset < 0 or end <= offset:
            return b""
        if block.planar:
            # Only restore rows needed for the current viewport.
            self.lib.combine(self.rows, self.output, n // 4, offset // 4, (end + 3) // 4)
            return self.output[offset:end]
        return self.rows[offset:end]

    def follow(self, data, base, ways):
        """Move the part of base that followed the pointer in one of these ways.

        Returns it as [x, y, w, h, dx, dy], or None if too little of the picture moved.
        """
        now, old = pointer(data), pointer(base)
        best, found = MOVED, None
        for dx, dy in ways:
            to = Rect()
            gain = self.lib.moved(now, old, self.width, self.height, dx, dy, to)
            if gain > best:
                # Only pixels that stay inside the part have a source and a place.
                x, y = max(to.x, to.x - dx), max(to.y, to.y - dy)
                w = min(to.x + to.w, to.x + to.w - dx) - x
                h = min(to.y + to.h, to.y + to.h - dy) - y
                if w > 0 and h > 0:
                    best, found = gain, [x, y, w, h, dx, dy]
        if found:
            *part, dx, dy = found
            self.lib.move(old, self.width, Rect(*part), dx, dy)
        return found

    def originals(self, data, base, photos):
        """The photos whose files are smaller than the pixels they bring."""
        raw, seen = pointer(data), None if base is None else pointer(base)
        chosen = []
        for photo in photos:
            counts = (c.c_uint32 * 768)()
            gain = self.lib.gain(raw, seen, self.width, pointer(photo.pixels), Rect(*photo[2:6]), counts)
            found = sum(counts[:256])
            if gain <= 0 or not found or any(photo[2:6] == other[2:6] for other in chosen):
                continue
            size = 4 * sum(entropy(counts[i : i + 256]) for i in (0, 256, 512)) * min(1, gain / found)
            if size > len(photo.file) * WORTH:
                chosen.append(photo)
        return chosen

    def with_originals(self, data, base, photos):
        # First everything around the photos, then the files, then whatever
        # differs from them, such as a caption.
        around, images = [], b""
        drawn = bytearray(data if base is None else base)
        if base is None:
            for photo in photos:
                self.lib.clear(pointer(drawn), self.width, Rect(*photo[2:6]))
            around, images = self.patches(drawn)
            drawn[:] = data
        files = []
        for photo in photos:
            total = self.lib.place(pointer(drawn), self.width, pointer(photo.pixels), Rect(*photo[2:6]))
            files.append([photo.x, photo.y, len(photo.file), photo.w, photo.h, [*photo.draw, total]])
        rest, more = self.patches(data, drawn)
        return around + files + rest, b"".join([images, *(photo.file for photo in photos), more])

    def patches(self, data, base=None, *, offset=0, single_png=False, photos=()):
        if photos and (photos := self.originals(data, base, photos)):
            return self.with_originals(data, base, photos)
        h, rest = divmod(len(data), self.width * 4)
        if rest or not 1 <= h <= self.height or (base is not None and len(base) != len(data)):
            raise ValueError("invalid frame size")
        data = pointer(data)
        base = None if base is None else pointer(base)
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
        # Split a large first paint so it can also decode in parallel.
        if not single_png and base is None and h >= 256 and self.width * h >= 1_000_000:
            middle = h // 2
            rects = [Rect(0, 0, self.width, middle), Rect(0, middle, self.width, h - middle)]

        # Each worker gets half of both scratch buffers. Patches can share
        # scanlines, so their vertical positions cannot decide where to write.
        parallel = (
            mask is None
            and len(rects) > 1
            and sum(r.area() for r in rects) >= 500_000
            and all((r.w * 3 + 1) * r.h <= len(self.rows) // 2 for r in rects)
        )
        cap = len(self.output) // 2 if parallel else len(self.output)

        def encode(r, worker):
            start = worker * cap
            rows = c.byref(self.rows, worker * (len(self.rows) // 2))
            args = (self.width, h, r, rows, c.byref(self.output, start), cap)
            if not single_png and self.jxl and self.photo and mask is None and r.area() >= 65536:
                n = self.photo(data, *args)
                if n:
                    return self.output[start : start + n]
            n = self.lib.encode(data, mask, *args)
            if not n:
                raise RuntimeError("image encoding failed")
            # End the PNG stream with the zlib checksum in its own IDAT.
            # With a single IDAT, the Gecko 162 decoder on macOS can return
            # a white final row on otherwise lossless Retina-sized bitmaps.
            end = start + n
            output = memoryview(self.output)
            header = struct.pack("!IIBBBBB", r.w, r.h, 8, 6 if mask else 2, 0, 0, 0)
            return b"".join(
                (
                    b"\x89PNG\r\n\x1a\n",
                    *chunk_parts(b"IHDR", header),
                    *chunk_parts(b"IDAT", output[start : end - 4]),
                    *chunk_parts(b"IDAT", output[end - 4 : end]),
                    *chunk_parts(b"IEND", b""),
                )
            )

        parts = [None] * len(rects)

        def encode_group(worker):
            for i in range(worker, len(rects), 2 if parallel else 1):
                parts[i] = encode(rects[i], worker)

        if parallel:
            other = self.worker.submit(encode_group, 1)
            try:
                encode_group(0)
            finally:
                other.result()
        else:
            encode_group(0)
        offsets = [[r.x, r.y + offset, len(part), r.w, r.h] for r, part in zip(rects, parts)]
        return offsets, b"".join(parts)
