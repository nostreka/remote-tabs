# SPDX-License-Identifier: MPL-2.0
"""Exercise the broker socket and Firefox containers using an offline site."""

import io
import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from remote_tabs import browser, protocol, service, tab
from remote_tabs.home import serve


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""<!doctype html><title>Fixture</title>
          <p id="result"></p><input aria-label="Draft"><button>Increment</button>
          <div style="height:1800px"></div>
          <script>
            let n = Number(localStorage.n || 0)
            const paint = () => document.querySelector("p").textContent = "Count " + n
            document.querySelector("button").onclick = () => { localStorage.n = ++n; paint() }
            paint()
          </script>""")


class HomeTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        site = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        threading.Thread(target=site.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(site.shutdown)
        self.url = f"http://127.0.0.1:{site.server_port}/"
        prefs = browser.preferences
        self.enterContext(
            patch.object(
                browser,
                "preferences",
                lambda base, port: prefs(base, port) | {"network.proxy.no_proxies_on": "127.0.0.1"},
            )
        )
        for module in (protocol, tab, service):
            self.enterContext(patch.object(module, "address", self.only_fixture))

    def only_fixture(self, url):
        if url != self.url:
            raise ValueError()
        return url

    @contextmanager
    def session(self):
        with serve(self.state, os.getenv("FIREFOX", "firefox")) as home, ExitStack() as stack:
            self.assertEqual(os.stat(home.server_address).st_mode & 0o777, 0o600)
            threading.Thread(target=home.serve_forever, args=(0.05,), daemon=True).start()
            stack.callback(home.shutdown)

            def connect(thread, name, env="host"):
                sock = stack.enter_context(socket.socket(socket.AF_UNIX))
                sock.settimeout(10)
                sock.connect(home.server_address)
                source = stack.enter_context(sock.makefile("rb"))
                sock.sendall(
                    protocol.json_bytes(dict(op="bind", environment=env, thread=thread, tab=name))
                    + b"\n"
                )

                def send(op="go", **params):
                    if op == "go":
                        params["url"] = self.url
                    sock.sendall(protocol.json_bytes(dict(op=op, **params)) + b"\n")
                    packet = protocol.read_reply(source)
                    end = 4 + int.from_bytes(packet[:4], "big")
                    self.data = packet[end:]
                    return json.loads(packet[4:end])

                return send

            yield connect

    def increment(self, send):
        scene = send("inspect")
        target = next(x for x in scene["controls"] if x["name"] == "Increment")
        reply = send(
            "point",
            **{k: target[k] for k in ("x", "v", "id")},
            rev=scene["rev"],
            y=scene["y"],
            frame=0,
            metadataOnly=True,
        )
        self.assertNotIn("refused", reply)
        self.assertFalse(self.data)
        self.assertIn("Count 1", send("inspect")["text"])

    def test_scopes(self):
        """Changing the default must leave existing pages alone and preserve both storage partitions on restart."""
        with self.session() as connect:
            first = connect("a", "1")
            self.assertEqual(first("inspect")["url"], "")
            self.assertTrue(first("attach")["empty"])
            self.assertEqual(first(metadataOnly=True)["loginScope"], "thread")
            self.assertFalse(self.data)
            self.increment(first)
            self.assertIn("Count 1", connect("a", "2")()["text"])
            self.assertIn("Count 0", connect("b", "1")()["text"])
            self.assertIn("Count 0", connect("a", "1", "other")()["text"])
            self.assertEqual(first("profile", scope="shared")["loginScope"], "thread")
            shared = connect("b", "3")
            self.assertIn("Count 0", shared()["text"])
            self.increment(shared)
            self.assertIn("Count 1", connect("a", "4")()["text"])
            self.assertEqual(first("inspect")["loginScope"], "thread")
        with self.session() as connect:
            shared = connect("b", "5")
            self.assertEqual(shared("inspect")["loginScope"], "shared")
            self.assertIn("Count 1", shared()["text"])
            shared("profile", scope="thread")
            self.assertIn("Count 1", connect("a", "6")()["text"])
            self.assertIn("Count 0", connect("b", "7")()["text"])

    def test_reconnect(self):
        """Only the current connection may act and a new viewer must see the same document without replay."""
        with self.session() as connect:
            old = connect("a", "1")
            original = old()
            self.assertEqual(original["title"], "Fixture")
            self.increment(old)
            delta = old("sync", rev=original["rev"], y=0, frame=original["frame"])
            self.assertIn("Count 1", delta["text"])
            self.assertEqual(delta["base"], "frame")
            current = connect("a", "1")
            # Watchers cannot scroll locally, so only a controller should receive a second screen.
            scene = current("attach", viewportOnly=True)
            self.assertNotIn("ahead", scene)
            self.assertIn("ahead", current("attach"))
            self.assertTrue(scene["reset"])
            self.assertEqual(scene["rev"], original["rev"])
            self.assertIn("Count 1", scene["text"])
            with self.assertRaises(ConnectionError):
                old("close")
            self.assertEqual(current("snapshot")["rev"], original["rev"])
            with Image.open(io.BytesIO(self.data)) as image:
                self.assertEqual(image.size, (2560, 1600))
                image.verify()
            self.assertTrue(current("close")["closed"])
            self.assertTrue(connect("a", "1")("attach")["empty"])

    def test_service(self):
        """One broker must drive real tabs: containers per host and thread, agent input, owner takeover with pixels and close."""
        with (
            serve(self.state, os.getenv("FIREFOX", "firefox"), service=True) as home,
            ExitStack() as stack,
        ):
            threading.Thread(target=home.serve_forever, args=(0.05,), daemon=True).start()
            stack.callback(home.shutdown)
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.settimeout(30)
            sock.connect(home.server_address)
            source = stack.enter_context(sock.makefile("rb"))
            ids = iter(range(1000))

            def call(op, **params):
                rid = next(ids)
                sock.sendall(protocol.json_bytes(dict(params, id=rid, op=op)) + b"\n")
                packet = protocol.read_reply(source)
                end = 4 + int.from_bytes(packet[:4], "big")
                self.data = packet[end:]
                reply = json.loads(packet[4:end])
                self.assertEqual(reply["id"], rid)
                return reply

            self.assertEqual(call("hello", protocol=1, role="broker")["lastId"], 0)

            def agent(host, thread):
                run = call("run", peer=host, environment="env", thread=thread, run="r")
                who = dict(role="executor", peer=host, environment="env", thread=thread)
                return dict(who, generation=run["generation"])

            def command(who, tab, generation=None, **q):
                return call("command", tab=tab, generation=generation, command=q, **{"as": who})

            first = agent("host", "a")
            opened = call("open", url=self.url, **{"as": first})
            tab = opened["tab"]
            self.assertEqual((opened["title"], opened["record"]["state"]), ("Fixture", "live"))
            self.assertFalse(self.data)
            scene = command(first, tab, op="inspect")
            target = next(x for x in scene["controls"] if x["name"] == "Increment")
            click = dict(op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True)
            click.update({k: target[k] for k in ("x", "v", "id")})
            self.assertEqual(command(first, tab, 1, **click)["outcome"], "done")
            self.assertIn("Count 1", command(first, tab, op="inspect")["text"])

            # The same thread shares its container; the same thread ID on another host does not.
            blank = call("open", **{"as": first})
            self.assertTrue(blank["empty"])
            go = dict(op="go", url=self.url, metadataOnly=True)
            self.assertEqual(command(first, blank["tab"], 1, **go)["title"], "Fixture")
            self.assertIn("Count 1", command(first, blank["tab"], op="inspect")["text"])
            other = agent("other-host", "a")
            elsewhere = call("open", url=self.url, **{"as": other})["tab"]
            self.assertIn("Count 0", command(other, elsewhere, op="inspect")["text"])
            self.assertEqual(command(other, tab, op="inspect")["refused"], "expired")

            owner = dict(role="owner", peer="phone")
            self.assertEqual(
                call("control", tab=tab, controller="owner", **{"as": owner})["record"][
                    "generation"
                ],
                2,
            )
            self.assertEqual(command(first, tab, 1, **click)["refused"], "controller")
            view = command(owner, tab, op="attach", viewportOnly=True)
            self.assertTrue(view["reset"])
            self.assertIn("Count 1", view["text"])
            self.assertTrue(self.data)
            # Attaching a second client must not evict the first client's delta base.
            desktop = {"role": "owner", "peer": "desktop"}
            second = command(desktop, tab, op="attach", jxl=True)
            self.assertTrue(second["reset"])
            for who, frame in ((owner, view), (desktop, second)):
                sync = command(
                    who,
                    tab,
                    op="sync",
                    frame=frame["frame"],
                    y=frame["y"],
                    rev=frame["rev"],
                    force=True,
                )
                self.assertEqual(sync["base"], "frame")
            self.assertTrue(call("close", tab=tab, generation=2, **{"as": owner})["closed"])
            self.assertEqual(command(owner, tab, op="inspect")["refused"], "expired")
            self.assertEqual(len(call("catalog")["catalog"]["tabs"]), 2)
