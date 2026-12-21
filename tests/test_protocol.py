# SPDX-License-Identifier: MPL-2.0
import io
import unittest

from remote_tabs.gateway import public_address
from remote_tabs.protocol import address, command, packet, read_reply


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
        ):
            with self.assertRaises(ValueError):
                command(q | args)

    def test_framing(self):
        """A short read must fail the operation instead of applying an incomplete patch."""
        body = packet({"id": 1}, b"binary")
        self.assertEqual(read_reply(io.BytesIO(body)), body[4:])
        with self.assertRaises(ConnectionError):
            read_reply(io.BytesIO(body[:-1]))
