# SPDX-License-Identifier: MPL-2.0
import io
import random
import unittest

from PIL import Image

from remote_tabs.pixels import Encoder


class ImageTransport(unittest.TestCase):
    def test_roundtrip(self):
        """A sparse update crossing partial 128px cells must reconstruct the exact RGB pixels."""
        size = (529, 391)
        image = Image.new("RGB", size, "white")
        encoder = Encoder(*size)
        rng = random.Random(1)
        raw = None
        target = Image.new("RGB", size)
        for step in range(5):
            if step == 1:
                image.paste(
                    Image.frombytes("RGB", (270, 74), rng.randbytes(270 * 74 * 3)), (11, 99)
                )
            if step == 2:
                for pos in [(0, 0), (128, 127), (528, 390), (230, 327)]:
                    image.putpixel(pos, (51, 102, 201))
            if step == 3:
                image = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
            data = image.tobytes("raw", "BGRX")
            patches, packet = encoder.patches(data, raw)
            if step == 4:
                self.assertEqual((patches, packet), ([], b""))
            for x, y, n in patches:
                target.paste(Image.open(io.BytesIO(packet[:n])), (x, y))
                packet = packet[n:]
            self.assertFalse(packet)
            self.assertTrue(target.tobytes() == image.tobytes())
            raw = data
