# SPDX-License-Identifier: MPL-2.0
import io
import random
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
