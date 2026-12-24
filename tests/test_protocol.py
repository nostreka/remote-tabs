# SPDX-License-Identifier: MPL-2.0
import io
import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from remote_tabs.gateway import public_address
from remote_tabs.protocol import MAX_PIXELS, address, command, fitted, packet, read_reply
from remote_tabs.viewer import Bridge, failure


class Boundaries(unittest.TestCase):
    def test_https(self):
        """A page or pasted URL must not turn the preview into a route to private services."""
        for url in (
            "file:///tmp/x",
            "https://name@site.test/",
            "https://a.com:3000",
            "http://a.org",
            "https://a.org\\@test.net",
            "https://a.org\n",
        ):
            with self.assertRaises(ValueError):
                address(url)
        for ip in (
            "127.0.0.1",
            "169.254.169.254",
            "10.1.1.1",
            "192.168.1.1",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fc00::1",
            "::ffff:127.0.0.1",
            "fe80::a",
            "ff02::1",
        ):
            self.assertFalse(public_address((ip, 443)))
        self.assertTrue(public_address(("1.1.1.1", 443)))
        self.assertTrue(public_address(("2606:4700:4700::1111", 443)))

    def test_sizes(self):
        """No view may make Firefox draw more than one frame can carry, or a page of another shape than the view."""
        for view, size in {
            (1512, 860, 2): (1512, 860, 2),
            (390, 844, 2.625): (390, 844, 3),
            (1920, 1080, 3): (1920, 1080, 2),
            (2560, 1440, 2): (1920, 1080, 2),
            (3840, 2160, 1): (2560, 1440, 1),
            (200, 400, 1): (320, 640, 1),
        }.items():
            self.assertEqual(fitted(*view), size)
            self.assertLessEqual(size[0] * size[1] * size[2] ** 2, MAX_PIXELS)
            room = dict(zip(("width", "height", "density"), view))
            q = command(dict(op="attach", room=room))
            self.assertEqual(command(q), q)

    def test_input(self):
        """Missing identities, unbounded coordinates and out-of-range UTF-16 offsets cannot reach Gecko."""
        q = dict(op="point", rev=1, x=20, v=15, y=0, frame=0, id=1)
        for args in (
            dict(id=0),
            dict(op="key", key="Enter", id=0),
            dict(x=True),
            dict(y=float("nan")),
            dict(x=1280),
            dict(v=-1),
            dict(op="edit", start=0, end=3, value="🔎"),
            dict(op="select", option=True),
            dict(op="select", option=0),
        ):
            with self.assertRaises(ValueError):
                command(q | args)
        move = dict(op="grab", step="move", hold=7, rev=1, x=-40, v=2000)
        self.assertEqual(command(move | dict(path=[[1, 2]])), move | dict(path=[[1, 2]]))
        for args in (
            dict(step="press"),
            dict(hold=0),
            dict(x=1.5),
            dict(x=10**6),
            dict(path=[[1, 2]] * 33),
            dict(path=[[1]]),
            dict(step="start", y=0, endX=5, endY=5),
        ):
            with self.assertRaises(ValueError):
                command(move | args)

    def test_kept_fields(self):
        """Only the Browser service knows who may keep a field and who may see it."""
        for q in (dict(op="keep", rev=1, y=0, id=1), dict(op="reveal", rev=1, y=0, kept="x")):
            with self.assertRaises(ValueError):
                command(q)

    def test_edit_from(self):
        q = dict(op="edit", rev=1, id=1, value="ab", start=2, end=2)
        self.assertNotIn("from", command(q))
        self.assertEqual(command(q | {"from": ""})["from"], "")
        for bad in (None, 1, "a" * 16001):
            with self.assertRaises(ValueError):
                command(q | {"from": bad})

    def test_pipelined_replies(self):
        """Two commands can overlap, but a truncated reply must never be given to the next caller."""
        with ThreadPoolExecutor(2) as pool:
            for truncate in (False, True):
                client, host = socket.socketpair()
                with client, host:
                    client.settimeout(3)
                    host.settimeout(3)
                    with (
                        client.makefile("rb") as source,
                        client.makefile("wb") as sink,
                        host.makefile("rb") as reader,
                    ):
                        bridge = Bridge(lambda: nullcontext((source, sink)))
                        first = pool.submit(bridge.exchange, "a", {"op": "sample"})
                        self.assertEqual(json.loads(reader.readline()), {"op": "sample"})
                        second = pool.submit(bridge.exchange, "a", {"op": "strip", "y": 800})
                        self.assertEqual(json.loads(reader.readline())["y"], 800)
                        a, b = packet({"frame": 1}, b"first"), packet({"strip": 2}, b"second")
                        host.sendall(a[:-1] if truncate else a + b)
                        host.shutdown(socket.SHUT_WR)
                        if truncate:
                            self.assertEqual(first.result(), failure("connection"))
                            self.assertEqual(second.result(), failure("connection"))
                            self.assertIsNone(bridge.owner)
                        else:
                            self.assertEqual(first.result(), a[4:])
                            self.assertEqual(second.result(), b[4:])
                            bridge.release("a")

    def test_framing(self):
        """A short read must fail the operation instead of applying an incomplete patch."""
        body = packet({"id": 1}, b"binary")
        self.assertEqual(read_reply(io.BytesIO(body)), body[4:])
        with self.assertRaises(ConnectionError):
            read_reply(io.BytesIO(body[:-1]))
