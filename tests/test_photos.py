# SPDX-License-Identifier: MPL-2.0
"""Original photo files instead of their pixels: the same picture, fewer bytes."""

import base64
import contextlib
import hashlib
import io
import os
import random
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

from remote_tabs import browser, host
from remote_tabs.pixels import Encoder, Photo
from remote_tabs.protocol import command
from remote_tabs.tab import Tab
from remote_tabs.viewer import LocalServer


def picture(size, seed=1):
    """Soft shapes with some grain, like a photo."""
    rng = random.Random(seed)
    small = Image.frombytes("RGB", (24, 16), rng.randbytes(24 * 16 * 3)).resize(size, Image.Resampling.BICUBIC)
    grain = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
    return Image.blend(small, grain, 0.06)


def packed(image, kind, **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def source(data, kind):
    return f"data:image/{kind};base64," + base64.b64encode(data).decode()


def page():
    # One is scaled down, one up and one cropped. The last costs less as pixels.
    down = source(packed(picture((1500, 1000)), "JPEG", quality=70), "jpeg")
    up = source(packed(picture((400, 260), 2), "WEBP", quality=70), "webp")
    crop = source(packed(picture((900, 500), 3), "JPEG", quality=70), "jpeg")
    flat = source(packed(Image.new("RGB", (900, 600), "teal"), "PNG", compress_level=0), "png")
    return f"""<style>body {{ margin: 0; font: 20px sans-serif }} img {{ position: absolute }}</style>
        <img src="{down}" style="left: 20px; top: 20.5px; width: 500px; height: 333.3px">
        <img src="{up}" style="left: 560px; top: 20px; width: 420px; height: 273px; border-radius: 12px">
        <img src="{crop}" style="left: 20px; top: 400px; width: 300px; height: 300px; object-fit: cover">
        <img src="{flat}" style="left: 560px; top: 400px; width: 300px; height: 200px">
        <p style="position: absolute; left: 60px; top: 60px; color: white">A caption over the photo</p>"""


SHOW = """const done = arguments[arguments.length - 1]
    document.body.innerHTML = arguments[0]
    Promise.all(Array.from(document.images, el => el.decode())).then(() => done(true))"""


class PhotoChoice(unittest.TestCase):
    def test_worth(self):
        """Only a photo that brings enough missing pixels may be sent, and only once."""
        size = (640, 480)
        encoder = Encoder(*size)
        shown = picture(size)
        raw = shown.tobytes("raw", "BGRX")
        raw = Image.frombytes("RGB", size, raw, "raw", "BGRX").convert("RGBA").tobytes("raw", "BGRA")
        pixels = memoryview(bytearray(shown.convert("RGBA").tobytes()))
        other = memoryview(bytearray(picture(size, 5).convert("RGBA").tobytes()))

        def chosen(file, pixels, base=None):
            photo = Photo(file, pixels, 0, 0, *size, [0, 0, *size, False])
            return len(encoder.originals(raw, base, [photo, photo]))

        self.assertEqual(chosen(bytes(50_000), pixels), 1)
        self.assertEqual(chosen(bytes(5_000_000), pixels), 0)
        self.assertEqual(chosen(bytes(50_000), other), 0)
        self.assertEqual(chosen(bytes(50_000), pixels, raw), 0)


class PhotoViewer(unittest.TestCase):
    def setUp(self):
        binary = os.environ.get("FIREFOX", "firefox")
        self.browser = self.enterContext(browser.firefox(binary))
        self.tab = Tab(self.browser)
        self.lock = threading.Lock()
        self.sent = []
        render = host.render

        def record(tab, line):
            reply = render(tab, line)
            self.sent.append(reply)
            return reply

        @contextlib.contextmanager
        def connection():
            (source, request), (reply, sink) = (
                (os.fdopen(r, "rb"), os.fdopen(w, "wb")) for r, w in (os.pipe(), os.pipe())
            )

            def run():
                with source, sink:
                    while (line := source.readline(128 * 1024 + 1)).endswith(b"\n"):
                        with self.lock:
                            answer = record(self.tab, line)
                        host.send(sink, *answer)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                yield reply, request
            finally:
                request.close()
                reply.close()
                thread.join(timeout=5)

        server = self.enterContext(LocalServer(0, connection, 60))
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        defaults = browser.preferences
        local = lambda base, port: defaults(base, port) | {"network.proxy.no_proxies_on": "127.0.0.1"}
        with patch.object(browser, "preferences", local):
            self.viewer = self.enterContext(browser.firefox(binary))
        self.viewer.navigate("go", f"http://127.0.0.1:{server.server_port}/#sample")
        self.until(lambda: self.viewer.content("return document.body.dataset.ready"))

    def until(self, check):
        deadline = time.monotonic() + 15
        while not check():
            if time.monotonic() > deadline:
                self.fail("timed out")
            time.sleep(0.05)

    def same(self):
        """Whether every pixel of the view equals the picture of the host."""
        with self.lock:
            if self.tab.raw is None:
                return False
            width, height, density = self.browser.layout.size
            size = (width * density, height * density)
            image = Image.frombytes("RGB", size, bytes(self.tab.raw), "raw", "BGRX").convert("RGBA")
            wanted = base64.b64encode(hashlib.sha256(image.tobytes()).digest()).decode()
        return wanted == self.viewer.content(
            """const live = document.getElementById('live')
            const { data } = live.getContext('2d').getImageData(0, 0, live.width, live.height)
            const sum = Cc['@mozilla.org/security/hash;1'].createInstance(Ci.nsICryptoHash)
            sum.init(sum.SHA256)
            sum.update(data, data.length)
            return sum.finish(true)"""
        )

    def photos(self):
        return [p for reply in self.sent for p in reply[0].get("patches", ()) if len(p) > 5]

    def show(self):
        with self.lock:
            self.browser.content(SHOW, page(), async_=True)

    def test_same_picture(self):
        """The view must equal the host in every pixel after it drew the original files."""
        self.assertTrue(self.tab.photos)
        self.show()
        self.until(self.photos)
        self.until(self.same)
        self.assertEqual(len(self.photos()), 3)
        self.assertTrue(self.tab.photos)

        # A new viewer has no picture yet, so everything has to arrive again.
        with self.lock:
            q = command(dict(op="sync", rev=self.tab.rev, frame=0, y=0, force=True))
            meta, data = self.tab.request(q)
            self.tab.photos = False
            plain = self.tab.request(q)[1]
        self.assertEqual(sum(len(p) > 5 for p in meta["patches"]), 3)
        self.assertLess(len(data), len(plain) / 2)

    def test_another_result(self):
        """A photo that comes out differently must be replaced with pixels, and no other may follow."""
        encode = Encoder.with_originals

        def wrong(*args):
            patches, data = encode(*args)
            for item in patches:
                if len(item) > 5:
                    item[5][-1] ^= 1
            return patches, data

        with patch.object(Encoder, "with_originals", wrong):
            self.show()
            self.until(self.photos)
            self.until(lambda: not self.tab.photos)
            self.until(self.same)


if __name__ == "__main__":
    unittest.main()
