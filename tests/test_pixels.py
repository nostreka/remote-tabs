# SPDX-License-Identifier: MPL-2.0
import io
import random
import shutil
import subprocess
import unittest

from PIL import Image

from remote_tabs.pixels import Encoder


class ImageTransport(unittest.TestCase):
    def test_roundtrip(self):
        """Parallel bands and side-by-side patches must preserve pixels across odd heights and partial cells."""
        size = (1281, 793)
        rng = random.Random(1)
        image = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
        encoder = Encoder(*size)
        raw = None
        target = Image.new("RGB", size)
        for step in range(6):
            if step == 1:
                image.paste(
                    Image.frombytes("RGB", (270, 74), rng.randbytes(270 * 74 * 3)), (11, 99)
                )
            if step == 2:
                for pos in [(0, 0), (128, 127), (1280, 792), (230, 396)]:
                    image.putpixel(pos, (51, 102, 201))
            if step == 3:
                # These updates share scanlines while the encoders run concurrently.
                for x in (4, 850):
                    patch = Image.frombytes("RGB", (410, 700), rng.randbytes(410 * 700 * 3))
                    image.paste(patch, (x, 21))
            if step == 4:
                image = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
            data = image.tobytes("raw", "BGRX")
            patches, packet = encoder.patches(data, raw)
            if step == 5:
                self.assertEqual((patches, packet), ([], b""))
            for x, y, n, _, _ in patches:
                part = Image.open(io.BytesIO(packet[:n]))
                target.paste(part, (x, y), part if part.mode == "RGBA" else None)
                packet = packet[n:]
            self.assertFalse(packet)
            self.assertTrue(target.tobytes() == image.tobytes())
            raw = data

    def test_moved_part(self):
        """A dragged map must move inside its own part only, and patches must complete it exactly."""
        size = (1280, 800)
        rng = random.Random(2)
        tiles = Image.frombytes("RGB", (900, 700), rng.randbytes(900 * 700 * 3))
        encoder = Encoder(*size)
        page = Image.new("RGB", size, "white")
        page.paste(tiles.crop((100, 100, 800, 600)), (200, 150))
        moved = page.copy()
        moved.paste(tiles.crop((140, 80, 840, 580)), (200, 150))
        for image in (page, moved):
            image.paste("navy", (220, 170, 300, 200))  # A button stays over the map.
        raw, base = (bytearray(image.tobytes("raw", "BGRX")) for image in (moved, page))
        self.assertIsNone(encoder.follow(raw, base, [(16, 8)]))
        x, y, w, h, dx, dy = encoder.follow(raw, base, [(16, 8), (-40, 20)])
        self.assertEqual((dx, dy), (-40, 20))
        page.paste(page.crop((x, y, x + w, y + h)), (x + dx, y + dy))
        self.assertTrue(page.tobytes("raw", "BGRX") == bytes(base))
        patches, packet = encoder.patches(raw, base)
        self.assertLess(sum(w * h for *_, w, h in patches), 700 * 500 / 2)
        for x, y, n, _, _ in patches:
            part = Image.open(io.BytesIO(packet[:n]))
            page.paste(part, (x, y), part if part.mode == "RGBA" else None)
            packet = packet[n:]
        self.assertTrue(page.tobytes() == moved.tobytes())

    def test_photo_bands(self):
        """A viewer must opt in before a photographic band can use JPEG XL alongside a PNG."""
        width, height = 1281, 801
        encoder = Encoder(width, height)
        split = height // 2
        row = bytes(v for x in range(width) for v in (253, x % 256, 3))
        data = bytes(width * split * 3) + row * (height - split)
        raw = Image.frombytes("RGB", (width, height), data).tobytes("raw", "BGRX")
        patches, png = encoder.patches(raw)
        offset = patches[0][2]
        self.assertTrue(png[offset:].startswith(b"\x89PNG"))
        encoder.jxl = True
        parts, mixed = encoder.patches(raw)
        if not encoder.photo:
            self.assertTrue(mixed == png)
            return
        self.assertEqual(parts[0], patches[0])
        self.assertTrue(mixed[:offset] == png[:offset])
        self.assertTrue(mixed[offset:].startswith(b"\xff\x0a"))
        if shutil.which("djxl"):
            decoded = subprocess.check_output(
                ["djxl", "-", "-", "--output_format", "ppm", "--quiet"], input=mixed[offset:]
            )
            self.assertTrue(Image.open(io.BytesIO(decoded)).tobytes() == row * (height - split))

    def test_cached_channels(self):
        """Reusing a photograph or flat strip must preserve every channel at partial row boundaries."""
        encoder = Encoder(1003, 83)
        rng = random.Random(7)
        for raw in (bytes(1003 * 81 * 4), rng.randbytes(1003 * 81 * 4)):
            packed = encoder.pack(raw)
            self.assertTrue(encoder.unpack(packed, 0, len(raw) + 1) == raw)
            self.assertTrue(encoder.unpack(packed, 4013, 5506) == raw[4013:9519])
            self.assertEqual(encoder.unpack(packed, len(raw), 1), b"")

    def test_scattered_changes(self):
        """Unchanged pixels must survive a transparent overlay spanning many distant widgets."""
        size = (1280, 1280)
        encoder = Encoder(*size)
        original = Image.new("RGB", size, (93, 113, 139))
        target = original.copy()
        for x in range(0, 1280, 256):
            for y in range(0, 1280, 256):
                target.paste((50, 39, 127), (x, y, x + 64, y + 64))
        changes, packet = encoder.patches(
            target.tobytes("raw", "BGRX"), original.tobytes("raw", "BGRX")
        )
        self.assertEqual(len(changes), 1)
        overlay = Image.open(io.BytesIO(packet))
        self.assertEqual(overlay.mode, "RGBA")
        original.paste(overlay, (0, 0), overlay)
        self.assertTrue(original.tobytes() == target.tobytes())
