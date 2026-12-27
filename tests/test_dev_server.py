# SPDX-License-Identifier: MPL-2.0
"""A real broker-authorized page under Firefox's normal proxy policy."""

import os
import secrets
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from remote_tabs.home import select, serve
from test_service import Peer


class Broker(Peer):
    def read(self):
        while True:
            meta, data = super().read()
            if "devClosed" not in meta:
                return meta, data
            self.closed_origin = meta["devClosed"]


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.headers.get("x-nostreka-preview") != self.server.proof:
            self.send_error(403)
            return
        self.server.requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""<title>Local project</title><p>Local</p>
          <script>fetch('/asset').then(() => document.title = 'Fetched')</script>""")


class Development(unittest.TestCase):
    def test_scoped_listener(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        site = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        site.proof = secrets.token_urlsafe(32)
        site.requests = []
        home = self.enterContext(serve(state, os.getenv("FIREFOX", "firefox"), service=True))
        for server in (home, site):
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
            self.addCleanup(server.shutdown)
        peer = Broker(home.server_address)
        self.addCleanup(peer.close)
        self.assertTrue(peer.hello()["devServers"])
        key = dict(peer="host", environment="env", thread="thread")
        run = peer.call("run", **key, run="run")
        acting = {"as": dict(role="executor", **key, generation=run["generation"])}
        origin = f"http://nostreka-{uuid.uuid4()}.localhost:{site.server_port}"
        dev = dict(origin=origin, proof=site.proof, path="/test?q=1")
        for bad in (dict(origin="http://127.0.0.1:8080"), dict(path="/\\other"), dict(proof="")):
            self.assertEqual(peer.call("open", dev=dev | bad, **acting)["refused"], "request")
        self.assertEqual(peer.call("open", url=origin, **acting)["refused"], "request")
        page = peer.call("open", dev=dev, **acting)
        self.assertEqual(page.get("url"), origin + "/test?q=1", page)
        self.assertIn("/test?q=1", site.requests)
        self.assertEqual(page["record"]["origin"], origin)
        self.assertNotIn(site.proof, str(page))
        self.assertNotIn(page["tab"], home.addresses)
        self.assertEqual(page["record"]["partition"], "thread")
        moved = peer.call("command", tab=page["tab"], generation=1,
                          command=dict(op="go", url=origin + "/other"), **acting)
        self.assertEqual(moved["url"], origin + "/other")
        owner = {"as": dict(role="owner", peer="phone")}
        take = peer.call("control", tab=page["tab"], generation=1, controller="owner", **owner)
        self.assertEqual(take["record"]["controller"], "owner")
        view = peer.call("command", tab=page["tab"], generation=2, command=dict(op="inspect"), **owner)
        self.assertIn("Local", view["text"])
        self.assertEqual(view["url"], moved["url"])
        self.assertIn("/asset", site.requests)
        # A second tab in the very same container cannot load this one's URL.
        other = dict(dev, origin=f"http://nostreka-{uuid.uuid4()}.localhost:{site.server_port}", path="/second")
        second = peer.call("open", dev=other, **acting)
        self.assertEqual(second["record"]["origin"], other["origin"])
        bad = peer.call("command", tab=second["tab"], generation=1,
                        command=dict(op="go", url=origin + "/wrong"), **acting)
        self.assertEqual(bad["refused"], "request")
        with home.lock:
            tab = home.pages[second["tab"]]
            select(home.browser, tab.handle, tab.id)
            denied = home.browser.content(
                """const done = arguments[1]
                fetch(arguments[0], {mode:'no-cors'}).then(() => done(false), () => done(true))""",
                origin + "/cross-tab", async_=True,
            )
        self.assertTrue(denied)
        self.assertNotIn("/cross-tab", site.requests)
        peer.call("close", tab=second["tab"], generation=1, **acting)
        self.assertEqual(peer.closed_origin, other["origin"])
        peer.call("control", tab=page["tab"], generation=2, controller="owner", private=True, **owner)
        self.assertEqual(peer.closed_origin, origin)
        with home.lock:
            tab = home.pages[page["tab"]]
            select(home.browser, tab.handle, tab.id)
            denied = home.browser.content(
                """const done = arguments[0]
                fetch('/private').then(() => done(false), () => done(true))""", async_=True,
            )
        self.assertTrue(denied)
        self.assertNotIn("/private", site.requests)
