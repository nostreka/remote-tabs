# SPDX-License-Identifier: MPL-2.0
"""Exercise the broker socket and Firefox containers using an offline site."""

import base64
import datetime
import io
import itertools
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import unittest
import zipfile
import zoneinfo
from contextlib import ExitStack, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageChops

from remote_tabs import browser, gecko, protocol, service, tab
from remote_tabs.home import select, serve
from remote_tabs.viewer import STATIC, TYPES, LocalServer

CHECK_LATENCY = os.getenv("CHECK_LATENCY") == "1"


class BrokerClosed(ConnectionError):
    """The viewer left with a long poll outstanding."""


class Site(BaseHTTPRequestHandler):
    asked, answer = threading.Event(), threading.Event()
    accept_languages = {}
    photos = []
    posts = []

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.accept_languages[self.path] = self.headers.get("Accept-Language")
        if self.path == "/slow":
            self.asked.set()
            self.answer.wait(15)
        elif self.path == "/empty":
            self.send_response(204)
            return self.end_headers()
        elif self.path.startswith("/gallery-zip?ids="):
            ids = [int(x) for x in self.path.split("ids=", 1)[1].split(",") if x.isdigit()]
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                for i in sorted(set(ids)):
                    z.writestr(f"photo-{i:02d}.jpg", f"original-{i:02d}".encode())
            data = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="originals.zip"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        elif self.path == "/photo.php":
            # Every request gets another picture, and nobody may keep one.
            self.photos.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            color = "teal" if len(self.photos) == 1 else "red"
            return Image.new("RGB", (40, 30), color).save(self.wfile, "WEBP", lossless=True)
        elif self.path == "/locale-worker.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            return self.wfile.write(b"""
                const opts = Intl.DateTimeFormat().resolvedOptions();
                postMessage({
                    langs: [...navigator.languages],
                    locale: opts.locale,
                    tz: opts.timeZone,
                    winter: new Date("2026-01-15T12:00:00Z").getTimezoneOffset(),
                    summer: new Date("2026-07-15T12:00:00Z").getTimezoneOffset(),
                });
            """)
        signed_in = "sid=" in (self.headers.get("Cookie") or "")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path in ("/sign-in", "/tracker"):
            self.send_header("Set-Cookie", "sid=secret; Max-Age=86400; Path=/; HttpOnly")
        elif self.path == "/account" and signed_in:
            self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        if self.path in ("/sign-in", "/account", "/tracker"):
            # Real apps store their session again while the page goes away.
            port = self.server.server_port
            frame = "" if self.path == "/tracker" else f"http://ads.tracker.test:{port}/tracker"
            title = "Signed in" if signed_in or self.path == "/sign-in" else "Signed out"
            return self.wfile.write(f"""<!doctype html><title>{title}</title><iframe src="{frame}"></iframe>
                <script>addEventListener("pagehide", () => {{ localStorage.session = 1 }})
                if (document.title === "Signed in") localStorage.session = 1</script>""".encode())
        if self.path == "/canvas":
            return self.wfile.write(b"""<!doctype html><style>body{margin:0}canvas{display:block}</style>
                <canvas width="400" height="240"></canvas><a href="#link">Drag this link</a><input type=password>
                <script>
                const canvas = document.querySelector('canvas')
                const state = {points: [], closed: false, trusted: true, moves: [], clicks: 0}
                let start, corner, moves
                function report() { parent.postMessage(JSON.stringify(state), '*') }
                if (parent === window) onmessage = e => document.title = e.data
                for (const type of ['pointerdown','pointermove','pointerup','mousedown','mouseup','click','dblclick']) {
                  canvas.addEventListener(type, e => {
                    state.trusted &&= e.isTrusted
                    const point = [e.clientX, e.clientY]
                    if (type === 'click') {
                      state.clicks++
                      if (!state.closed && e.detail === 1) state.points.push(point)
                    }
                    if (type === 'dblclick') state.closed = e.shiftKey
                    if (type === 'pointerdown') {
                      state.down = true
                      start = point
                      corner = state.points.findIndex(p => String(p) === String(point))
                      moves = 0
                    }
                    if (type === 'pointermove' && start && e.buttons === 1 && String(point) !== String(start)) {
                      moves++
                      if (corner >= 0) state.points[corner] = point
                      else state.pan = [point[0] - start[0], point[1] - start[1]]
                    }
                    if (type === 'pointerup') {
                      if (moves && !e.buttons) state.moves.push(moves)
                      state.down = false
                      start = null
                    }
                    report()
                  })
                }
                </script>""")
        if self.path == "/drag":
            return self.wfile.write((Path(__file__).parent / "drag.html").read_bytes())
        if self.path == "/locale-frame":
            return self.wfile.write(b"""<!doctype html><script>
                const opts = Intl.DateTimeFormat().resolvedOptions();
                parent.postMessage({
                    kind: "locale",
                    langs: [...navigator.languages],
                    locale: opts.locale,
                    tz: opts.timeZone,
                    winter: new Date("2026-01-15T12:00:00Z").getTimezoneOffset(),
                    summer: new Date("2026-07-15T12:00:00Z").getTimezoneOffset(),
                }, "*");
            </script>""")
        if self.path in ("/locale", "/locale-next"):
            return self.wfile.write(b"""<!doctype html><title>pending</title>
                <iframe src="/locale-frame"></iframe><script>
                const opts = Intl.DateTimeFormat().resolvedOptions();
                const res = {
                    page: {
                        langs: [...navigator.languages],
                        locale: opts.locale,
                        tz: opts.timeZone,
                        winter: new Date("2026-01-15T12:00:00Z").getTimezoneOffset(),
                        summer: new Date("2026-07-15T12:00:00Z").getTimezoneOffset(),
                    },
                    frame: null,
                    worker: null,
                };
                const finish = () => {
                    if (res.frame && res.worker) document.title = JSON.stringify(res);
                };
                window.addEventListener("message", e => {
                    if (e.data && e.data.kind === "locale") { res.frame = e.data; finish(); }
                });
                const w = new Worker("/locale-worker.js");
                w.onmessage = e => { res.worker = e.data; finish(); };
            </script>""")
        if self.path == "/gallery":
            return self.wfile.write(b"""<!doctype html><style>
              body{margin:0;font:14px sans-serif;user-select:none}
              #bar{height:40px;display:flex;align-items:center;gap:8px;padding:0 8px;background:#eee}
              #menu{position:fixed;top:40px;left:8px;background:#fff;border:1px solid #999;padding:4px;z-index:5}
              #scroller{height:280px;overflow:auto;position:relative}
              #spacer{height:1350px;position:relative}
              .tile{position:absolute;width:100px;height:80px;background:#cde;border:2px solid transparent;box-sizing:border-box}
              .tile[aria-selected="true"]{border-color:#06f;background:#9cf}
            </style>
            <div id="bar"><button id="more">More download options</button></div>
            <div id="menu" hidden><button id="orig">Unmodified originals</button></div>
            <div id="scroller"><div id="spacer"></div></div>
            <script>
              const TOTAL = 60, COLS = 4, ROW = 90, COL = 110
              const selected = new Set()
              let anchor = null
              const scroller = document.getElementById('scroller')
              const spacer = document.getElementById('spacer')
              const render = () => {
                const top = scroller.scrollTop
                const firstRow = Math.max(0, Math.floor(top / ROW) - 1)
                const lastRow = Math.min(Math.ceil(TOTAL / COLS) - 1, Math.ceil((top + scroller.clientHeight) / ROW))
                spacer.replaceChildren()
                for (let r = firstRow; r <= lastRow; r++) {
                  for (let c = 0; c < COLS; c++) {
                    const i = r * COLS + c + 1
                    if (i > TOTAL) break
                    const el = document.createElement('div')
                    el.className = 'tile'
                    el.setAttribute('role', 'gridcell')
                    el.setAttribute('aria-selected', selected.has(i) ? 'true' : 'false')
                    el.style.left = (10 + c * COL) + 'px'
                    el.style.top = (10 + r * ROW) + 'px'
                    el.onclick = e => {
                      if (!e.isTrusted) return
                      if (e.shiftKey && anchor !== null) {
                        const [lo, hi] = anchor < i ? [anchor, i] : [i, anchor]
                        for (let k = lo; k <= hi; k++) selected.add(k)
                      } else if (e.ctrlKey || e.metaKey) {
                        if (selected.has(i)) selected.delete(i)
                        else selected.add(i)
                        anchor = i
                      } else {
                        selected.clear()
                        selected.add(i)
                        anchor = i
                      }
                      render()
                    }
                    spacer.append(el)
                  }
                }
              }
              scroller.addEventListener('scroll', render)
              document.getElementById('more').onclick = () => { document.getElementById('menu').hidden = false }
              document.getElementById('orig').onclick = () => {
                const a = document.createElement('a')
                a.href = '/gallery-zip?ids=' + [...selected].sort((a, b) => a - b).join(',')
                a.download = 'originals.zip'
                a.click()
              }
              render()
            </script>""")
        if self.path == "/frame":
            return self.wfile.write(b"""<!doctype html>
              <style>body{margin:0} input,button{display:block;width:160px;height:30px;
                box-sizing:border-box} div{height:60px;overflow:auto}</style>
              <button onclick="this.textContent=event.isTrusted?'Clicked':'Synthetic'">Open</button>
              <input oninput="document.querySelector('p').textContent=this.value">
              <input type=password aria-label="Frame password">
              <input autocomplete=one-time-code aria-label="Frame code">
              <input autocomplete=cc-number aria-label="Frame card">
              <div><p>Heading</p><p style="height:300px">Scroll</p></div>""")
        if self.path.startswith("/drawing"):
            # Changes only when told to: by a message, a click, or all the time.
            return self.wfile.write(b"""<!doctype html><title>Drawing</title>
              <style>body{margin:0} canvas,iframe{display:block;border:0;width:300px;height:200px}
              b{position:fixed;right:0;bottom:0;width:30px;height:30px}</style>
              <canvas role=button tabindex=0 width=600 height=400></canvas><b></b>
              <script>
                const canvas = document.querySelector('canvas'), g = canvas.getContext('2d')
                var n = 0
                var draw = () => {
                  g.fillStyle = `hsl(${n++ * 37 % 360}, 70%, 50%)`
                  g.fillRect(0, 0, 600, 400)
                }
                draw()
                // An ordinary change, without the canvas.
                var write = () => { document.querySelector('b').style.background = `hsl(${n++ * 37 % 360}, 70%, 50%)` }
                onmessage = ({ data }) => window[data]()
                var tell = what => frames[0].postMessage(what, '*')
                canvas.onclick = () => setTimeout(draw, 400)
                const inner = new URLSearchParams(location.search).get('frame')
                if (inner) {
                  const frame = document.createElement('iframe')
                  frame.src = inner
                  document.body.append(frame)
                }
                if (location.search === '?run') setInterval(draw, 16)
                if (location.search === '?tall' || inner) document.body.style.height = '3000px'
                if (location.search === '?noise') {
                  // Pictures of about 3 MB reach the limit of an endless animation.
                  canvas.height = 1600
                  canvas.style.height = '800px'
                  const noise = g.createImageData(600, 1600), bytes = noise.data
                  for (let i = 0; i < bytes.length; i += 65536) crypto.getRandomValues(bytes.subarray(i, i + 65536))
                  for (let i = 3; i < bytes.length; i += 4) bytes[i] = 255
                  setInterval(() => {
                    const y = n++ * 7 % 1600
                    g.putImageData(noise, 0, y)
                    g.putImageData(noise, 0, y - 1600)
                  }, 50)
                }
              </script>""")
        self.wfile.write(b"""<!doctype html><title>Fixture</title>
          <p id="result"></p><input aria-label="Draft"><button>Increment</button>
          <div style="height:1800px"></div>
          <script>
            let n = Number(localStorage.n || 0)
            const paint = () => document.querySelector("p").textContent = "Count " + n
            document.querySelector("button").onclick = () => { localStorage.n = ++n; paint() }
            paint()
          </script>""")

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.posts.append(self.path)
        if self.path == "/redirect":
            self.send_response(303)
            self.send_header("Location", "/sent")
            return self.end_headers()
        self.do_GET()


# What a viewer that can draw any size says about its own.
ROOM = dict(width=900, height=700, density=2)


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
                lambda base, port: prefs(base, port)
                | {
                    "network.proxy.no_proxies_on": "127.0.0.1, .test, .github.io, github.io",
                    "network.dns.localDomains": "app.one.test, www.two.test, ads.tracker.test, github.io, bob.github.io",
                },
            )
        )
        for module in (protocol, tab, service):
            self.enterContext(patch.object(module, "address", self.only_fixture))

    def only_fixture(self, url):
        hosts = ("app.one.test", "www.two.test", "github.io", "bob.github.io")
        if not url.startswith((self.url, *map(self.site, hosts))):
            raise ValueError()
        return url

    def site(self, host):
        return self.url.replace("127.0.0.1", host)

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
            scene = current("attach")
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

    @contextmanager
    def broker(self):
        with (
            serve(self.state, os.getenv("FIREFOX", "firefox"), service=True) as home,
            ExitStack() as stack,
        ):
            threading.Thread(target=home.serve_forever, args=(0.05,), daemon=True).start()
            stack.callback(home.shutdown)
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.connect(home.server_address)
            source = stack.enter_context(sock.makefile("rb"))
            ids = itertools.count()

            replies = {}
            writing, arrived = threading.Lock(), threading.Condition()

            def send(op, **params):
                with writing:
                    rid = next(ids)
                    sock.sendall(protocol.json_bytes(dict(params, id=rid, op=op)) + b"\n")
                    return rid

            def read():
                with suppress(OSError, ValueError):
                    while True:
                        packet = protocol.read_reply(source)
                        end = 4 + int.from_bytes(packet[:4], "big")
                        reply = json.loads(packet[4:end])
                        with arrived:
                            replies[reply["id"]] = reply, packet[end:]
                            arrived.notify_all()

            closed = False

            def close():
                nonlocal closed
                with arrived:
                    closed = True
                    arrived.notify_all()

            def fetch(rid):
                # A viewer can leave a long poll open when the test ends.
                with arrived:
                    self.assertTrue(arrived.wait_for(lambda: rid in replies or closed, 30))
                    if rid not in replies:
                        raise BrokerClosed
                    return replies.pop(rid)

            def receive(rid):
                reply, self.data = fetch(rid)
                return reply

            def call(op, **params):
                return receive(send(op, **params))

            self.send, self.receive, self.fetch = send, receive, fetch
            self.arrived = replies.__contains__
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            stack.callback(reader.join, 5)
            stack.callback(sock.shutdown, socket.SHUT_RDWR)
            stack.callback(close)

            self.assertEqual(call("hello", protocol=1, role="broker")["lastId"], 0)

            def agent(host, thread):
                run = call("run", peer=host, environment="env", thread=thread, run="r")
                who = dict(role="executor", peer=host, environment="env", thread=thread)
                return dict(who, generation=run["generation"])

            def command(who, tab, generation=None, **q):
                return call("command", tab=tab, generation=generation, command=q, **{"as": who})

            yield home, call, agent, command

    def test_download(self):
        """A blob ZIP must survive frame removal without exposing downloads across tabs or handback."""
        with self.broker() as (home, call, agent, command):
            who = agent("mac", "thread")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            archive = io.BytesIO()
            payload = bytes(2 * 1024 * 1024)
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("photo.jpg", payload)
            head, tail = archive.getvalue().split(payload)
            home.browser.content("""
                const frame = document.body.appendChild(document.createElement('iframe'))
                const a = frame.contentDocument.body.appendChild(document.createElement('a'))
                a.download = "photos.zip"
                a.href = URL.createObjectURL(new Blob([new Uint8Array(arguments[0]),
                  new Uint8Array(2097152), new Uint8Array(arguments[1])], {type:'application/zip'}))
                a.click()
            """, list(head), list(tail))

            def files(tab, generation=1):
                return command(who, tab, generation, op="inspect", includeDownloads=True)["downloads"]

            deadline = time.monotonic() + 5
            while not files(tab):
                self.assertLess(time.monotonic(), deadline)
            home.browser.content("document.querySelector('iframe').remove()")
            item, = files(tab)
            self.assertEqual(item["fileName"], "photos.zip")
            self.assertNotIn("path", item)
            self.assertEqual(item["url"], "")
            other = call("open", url=self.url, **{"as": who})["tab"]
            self.assertEqual(files(other), [])
            read = dict(op="download", download=item["id"], offset=0)
            self.assertEqual(command(who, other, 1, **read)["refused"], "expired")
            self.assertNotIn("refused", command(who, tab, 1, **read))
            first = self.data
            self.assertLess(len(first), item["sizeBytes"])
            self.assertNotIn("refused", command(who, tab, 1, **dict(read, offset=len(first))))
            self.assertEqual(first + self.data, archive.getvalue())
            owner = {"role": "owner", "peer": "phone"}
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            self.assertEqual(command(who, tab, 2, **read)["refused"], "private")
            # The agent reads its other tab while Firefox shows the private one.
            with home.lock:
                select(home.browser, home.pages[tab].handle, home.pages[tab].id)
                home.shown(home.pages[tab])
            self.assertEqual(files(other), [])
            call("control", tab=tab, controller="executor", **{"as": owner})
            self.assertEqual(command(who, tab, 3, **read)["refused"], "expired")
            self.assertEqual(files(tab, 3), [])

    def test_idle_firefox_exit(self):
        """A worker without requests must stop advertising a dead Firefox to the supervisor."""
        with serve(self.state, os.getenv("FIREFOX", "firefox"), service=True) as home:
            worker = threading.Thread(target=home.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            try:
                home.browser.process.kill()
                home.browser.process.wait(timeout=5)
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertTrue(home.failed)
            finally:
                home.shutdown()

    def test_firefox_on_demand(self):
        """Firefox must run only for tabs, keep sign-ins that end with it, and prove a new build before anybody needs it."""

        def wait(done):
            deadline = time.monotonic() + 10
            while not done() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(done())

        def status(home):
            return home.maintenance({"action": "status"})

        with self.broker() as (home, *_):
            self.assertTrue(home.browser.running())
        with patch("remote_tabs.home.RELEASE_SECONDS", 0), self.broker() as (home, call, agent, command):
            self.assertIsNone(home.browser)
            self.assertRegex(home.hello()["browser"]["version"], r"^[0-9.]+$")
            self.assertIsNone(status(home)["webgl"])
            who = {"as": agent("host", "a")}
            tab = call("open", url=self.url, **who)["tab"]
            first = home.browser
            self.assertIsNotNone(status(home)["webgl"])
            first.content("document.cookie = 'session=kept'")
            time.sleep(1)
            self.assertIs(home.browser, first)
            call("close", tab=tab, generation=1, **who)
            wait(lambda: not home.browser)
            wait(lambda: not first.running())
            call("open", url=self.url, **who)
            self.assertIsNot(home.browser, first)
            self.assertIn("session=kept", home.browser.content("return document.cookie"))
        ini = self.state / "profile/compatibility.ini"
        ini.write_text(re.sub("LastVersion=.*", "LastVersion=150.0_20260101000000/20260101000000", ini.read_text()))
        with self.broker() as (home, *_):
            self.assertTrue(home.browser.running())

    def test_private_login(self):
        """Only the private holder may edit login fields, with no value echoed or replayed after handback."""
        with self.broker() as (home, call, agent, command):
            first = agent("host", "a")
            tab = call("open", url=self.url, **{"as": first})["tab"]
            owner = {"role": "owner", "peer": "phone"}
            content = home.browser.content
            content("""
                document.body.innerHTML = `<form>
                  <input aria-label="Email" type="email">
                  <input aria-label="Password" type="password">
                  <input aria-label="Code" autocomplete="one-time-code" type="number">
                  <input aria-label="Card" autocomplete="cc-number">
                </form>`
                document.addEventListener("paste", e => {
                    if (e.isTrusted) document.body.dataset.pasted = "yes"
                })
            """)
            public = command(first, tab, op="inspect", privateInput=True, loginEditor="codepoints")
            self.assertEqual([x["name"] for x in public["controls"]], ["Email"])
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            # An earlier viewer would display the draft as ordinary text.
            legacy = command(owner, tab, 2, op="attach")
            self.assertEqual([x["name"] for x in legacy["controls"]], ["Email"])
            earlier = command(owner, tab, 2, op="attach", loginEditor=True)
            self.assertEqual([x["name"] for x in earlier["controls"]], ["Email"])
            view = command(owner, tab, 2, op="attach", loginEditor="codepoints")
            self.assertEqual([x["name"] for x in view["controls"]], ["Email", "Password", "Code", "Card"])

            def act(op, **q):
                return command(
                    owner,
                    tab,
                    2,
                    rev=view["rev"],
                    frame=view["frame"],
                    op=op,
                    loginEditor="codepoints",
                    **q,
                )

            def focus(index):
                target = view["controls"][index]
                return act("point", y=0, **{k: target[k] for k in ("x", "v", "id")})["focus"]

            email = focus(0)
            text = "test@example.org"
            self.assertTrue(
                act("edit", id=email["id"], start=len(text), end=len(text), value=text)["edited"]
            )
            value = secrets.token_hex(10) + "🧪"
            password = focus(1)
            self.assertNotIn("value", password)
            self.assertEqual(password["login"], "password")
            typed = {"id": password["id"], "start": 0, "end": 0, "text": value + "🔧", "length": 0}
            self.assertTrue(act("insert", **typed)["inserted"])
            self.assertEqual(act("insert", **typed)["refused"], "focus")
            # Returning to the field must still let one Backspace remove a
            # whole supplementary character, even after another such character.
            returned = focus(1)
            self.assertNotIn("value", returned)
            self.assertEqual(returned["length"], len(value) + 1)
            self.assertTrue(
                act(
                    "insert",
                    id=returned["id"],
                    length=returned["length"],
                    start=len(value),
                    end=len(value) + 1,
                    text="",
                )["inserted"]
            )
            self.assertEqual(
                act("edit", id=password["id"], value="", start=0, end=0)["refused"], "focus"
            )
            code = focus(2)
            self.assertEqual(code["login"], "otp")
            otp = str(secrets.randbelow(900000) + 100000)
            paste = {
                "id": code["id"],
                "text": otp,
                "start": 0,
                "end": 0,
                "length": 0,
                "paste": True,
            }
            self.assertFalse(act("insert", **paste)["changed"])
            self.assertTrue(
                content(
                    """
                const fields = document.querySelectorAll('input')
                return document.body.dataset.pasted === "yes" &&
                  Array.from(arguments).every((s, i) => fields[i].value === s)
            """,
                    text,
                    value,
                    otp,
                )
            )
            self.assertEqual(command(first, tab, op="snapshot")["refused"], "private")
            catalog = json.dumps(call("catalog"))
            self.assertNotIn(value, catalog)
            self.assertNotIn(json.dumps(otp), catalog)
            content("document.querySelector('[type=password]').type = 'text'")
            call("control", tab=tab, controller="executor", **{"as": owner})
            self.assertEqual(
                command(
                    first,
                    tab,
                    3,
                    op="insert",
                    privateInput=True,
                    loginEditor="codepoints",
                    rev=view["rev"],
                    **paste,
                )["refused"],
                "protected",
            )
            self.assertEqual(
                [x["name"] for x in command(first, tab, op="inspect")["controls"]], ["Email"]
            )

    def test_frame_input(self):
        """Viewer input must reach unnamed fields and refuse clicks after a frame moves or reloads."""
        other = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        threading.Thread(target=other.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(other.shutdown)
        cross = f"http://127.0.0.1:{other.server_port}/frame"
        with (
            patch.object(gecko, "address", lambda url: url if url == cross else self.only_fixture(url)),
            self.broker() as (home, call, agent, command),
        ):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "phone"}
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            content = home.browser.content
            content("""
                const [cross, done] = arguments
                document.body.replaceChildren()
                const add = (doc, src, left, load) => {
                    const el = doc.createElement('iframe')
                    el.style.cssText = 'position:absolute;top:20px;left:'+left+'px;border:0;width:260px;height:250px'
                    el.addEventListener("load", load, {once:true})
                    el.src = src
                    doc.body.append(el)
                }
                add(document, '/frame', 20, () => add(document, cross, 320, () =>
                    add(document, '/', 620, event => {
                        const doc = event.target.contentDocument
                        doc.body.replaceChildren()
                        add(doc, cross, 10, () => done(true))
                    })))
            """, cross, async_=True)
            view = command(owner, tab, 2, op="attach", loginEditor="codepoints")

            names = [c["name"] for c in view["controls"]]
            self.assertEqual(names.count("Frame password"), 3)
            self.assertEqual(names.count("Frame code"), 3)
            self.assertEqual(names.count("Frame card"), 3)

            def act(op, **q):
                return command(
                    owner, tab, 2, op=op, rev=view["rev"], frame=view["frame"],
                    y=0, loginEditor="codepoints", **q,
                )

            def at(x, v, key="boxes"):
                # Like Surface.target, prefer the inner scroller to a larger parent.
                hits = (
                    b for b in view[key]
                    if b[1] <= x < b[1] + b[3] and b[2] <= v < b[2] + b[4]
                )
                return min(hits, key=lambda b: b[3] * b[4])[0]

            for x, y in ((35, 20), (335, 20), (645, 40)):
                with self.subTest(x=x):
                    def click(offset):
                        return act("point", x=x, v=y + offset, id=at(x, y + offset))

                    hit = act("hover", x=x, v=y + 10)["hit"]
                    self.assertEqual(hit["id"], at(x, y + 10))
                    self.assertEqual(hit["box"][1], y)
                    view = click(10)
                    self.assertEqual(view["pointer"]["id"], hit["id"])
                    self.assertEqual(view["pointer"]["box"], hit["box"])
                    self.assertIn(
                        "Clicked", [c["name"] for c in view["controls"] if abs(c["x"] - x) < 160]
                    )
                    word = act("drag", x=x, v=y + 175, word=True)
                    self.assertEqual(word["selection"], "Heading")
                    self.assertGreaterEqual(word["rects"][0][1], y + 150)
                    field = click(40)["focus"]
                    self.assertEqual(field["box"][1], y + 30)
                    self.assertTrue(act("edit", id=field["id"], value="abc", start=3, end=3)["edited"])
                    pasted = act("paste", id=field["id"], value="abc", start=3, end=3, text="d")
                    self.assertEqual(pasted["value"], "abcd")
                    login = act("key", key="Tab", id=field["id"])["focus"]
                    self.assertEqual(login["id"], at(x, y + 70))
                    for offset, kind in ((70, "password"), (100, "otp")):
                        login = click(offset)["focus"]
                        self.assertEqual(login["login"], kind)
                        self.assertNotIn("value", login)
                        reply = act(
                            "insert", id=login["id"], length=0, start=0, end=0,
                            text="1234", paste=kind == "otp",
                        )
                        self.assertFalse(reply["changed"])
                        self.assertEqual(click(offset)["focus"]["length"], 4)
                    self.assertTrue(act("hover", x=x, v=y + 130)["hit"]["field"])
                    view = act("wheel", id=at(x, y + 180, "scrolls"), x=x, v=y + 180, top=50)
                    self.assertEqual(view["inner"], 50)
            view = act("wheel", id=at(840, 30, "scrolls"), x=840, v=30, top=10)
            self.assertEqual(view["inner"], 10)
            point = dict(id=at(35, 30), x=35, v=30)
            content("document.querySelector('iframe').style.left = '25px'")
            self.assertIn("refused", act("point", **point))
            content("""
                const frame = document.querySelector('iframe')
                frame.style.left = '20px'
                frame.onload = () => arguments[0](true)
                frame.src = frame.src
            """, async_=True)
            self.assertIn("refused", act("point", **point))
            self.assertEqual(command(who, tab, op="inspect")["refused"], "private")
            call("control", tab=tab, controller="executor", **{"as": owner})
            public = command(who, tab, op="inspect")
            self.assertNotIn("1234", public["text"])
            public_names = [c["name"] for c in public["controls"]]
            self.assertNotIn("Frame password", public_names)
            self.assertNotIn("Frame code", public_names)
            self.assertNotIn("Frame card", public_names)
            self.assertEqual(public_names.count("Text field"), 3)
            self.assertNotIn("abcd", str(public["controls"]))

    def test_private_cards(self):
        """Handback must mask checkout fields in the page and frame without clearing the form."""
        with (
            patch.object(gecko, "address", self.only_fixture),
            self.broker() as (home, call, agent, command),
        ):
            who = agent("host", "checkout")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            other = {"role": "owner", "peer": "phone"}
            content = home.browser.content
            content("""
                const form = `<style>body{margin:0} input,select{display:block;width:250px;
                    height:30px;box-sizing:border-box;font:16px monospace}</style>
                  <input aria-label=Number autocomplete="billing cc-number" type=tel>
                  <input aria-label=Holder autocomplete=cc-name>
                  <input aria-label=Code autocomplete=cc-csc type=password>
                  <select aria-label=Month autocomplete=cc-exp-month>
                    <option value="">Month<option>07<option>11</select>
                  <select aria-label=Year autocomplete=cc-exp-year>
                    <option value="">Year<option>2031<option>2039</select>`
                document.body.innerHTML = form + '<button>Pay</button>'
                const f = document.createElement('iframe')
                f.style.cssText = 'position:absolute;left:300px;top:0;width:280px;height:180px;border:0'
                f.onload = () => {
                    f.contentDocument.body.innerHTML = form
                    this.docs = [document, f.contentDocument]
                    arguments[0](true)
                }
                f.src = '/'
                document.body.append(f)
            """, async_=True)
            public = command(who, tab, op="snapshot")
            self.assertTrue(self.data)
            self.assertEqual([c["name"] for c in public["controls"]], ["Pay"])
            call("control", tab=tab, controller="owner", **{"as": owner})
            command(owner, tab, 2, op="attach", loginEditor="codepoints")
            for x in (20, 320):
                hit = command(owner, tab, 2, op="hover", x=x, v=10, y=0, rev=public["rev"])
                self.assertEqual(hit["hit"], {"blocked": True, "card": True})
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            view = command(owner, tab, 3, op="attach", loginEditor="codepoints")

            def act(op, **q):
                return command(
                    owner, tab, 3, op=op, rev=view["rev"], frame=view["frame"],
                    loginEditor="codepoints", y=0, **q,
                )

            def click(name, side):
                c = [c for c in view["controls"] if c["name"] == name][side]
                return act("point", id=c["id"], x=c["x"], v=c["v"])

            for side in (0, 1):
                number = "8888 7777 6666" if side else "5555 2222 3333"
                for name, value in (("Number", number), ("Holder", "Test Holder")):
                    field = click(name, side)["focus"]
                    self.assertTrue(act("edit", id=field["id"], value=value, start=0, end=0)["edited"])
                code = click("Code", side)["focus"]
                self.assertEqual(code["login"], "otp")
                self.assertNotIn("value", code)
                self.assertTrue(act("insert", id=code["id"], length=0, text="456", start=0, end=0)["inserted"])
                for name in ("Month", "Year"):
                    choices = click(name, side)["choices"]
                    option = choices["groups"][0]["options"][1]["id"]
                    view = act("select", id=choices["id"], x=choices["x"], v=choices["v"], option=option)
                    self.assertIn("selected", view)
            self.assertEqual(command(who, tab, op="snapshot")["refused"], "private")
            self.assertEqual(command(other, tab, op="attach")["refused"], "private")
            call("control", tab=tab, controller="executor", **{"as": owner})

            def shared(peer):
                reply = command(peer, tab, op="snapshot", loginEditor="codepoints")
                self.assertEqual([c["name"] for c in reply["controls"]], ["Pay"])
                with Image.open(io.BytesIO(self.data)) as image:
                    return image.crop((0, 0, 1160, 300)).tobytes()

            blocked = command(who, tab, 4, op="point", rev=view["rev"], y=0, x=20, v=10, id=1, frame=0)
            self.assertEqual(blocked["refused"], "privateCard")
            before = shared(who)
            self.assertTrue(shared(other) == before)
            self.assertTrue(content("""
                return this.docs.every((doc, i) => Array.from(doc.querySelectorAll('[autocomplete]'),
                    e => e.value).join('|') === (i ? '8888 7777 6666' : '5555 2222 3333') +
                    '|Test Holder|456|07|2031')
            """))
            # Different characters of the same length must paint identical bullets.
            content("""
                for (const doc of this.docs) {
                    const [number, holder, code, month, year] = doc.querySelectorAll('[autocomplete]')
                    number.value = '9999 4444 3333'
                    holder.value = 'Next Person'
                    code.value = '789'
                    month.selectedIndex = year.selectedIndex = 2
                }
            """)
            self.assertTrue(shared(who) == before)

    def test_card_number_in_snapshot(self):
        """Mask full card numbers in snapshots without changing prices or an ordinary editor's value."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "checkout")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                document.title = 'Order 1 — 555522223333'
                document.body.innerHTML = `
                    <select autocomplete=cc-exp-month><option value=1>January</select>
                    <input autocomplete="billing cc-number" value="5555-2222 3333">
                    <p>100 zł on 5555 2222-3333</p>
                    <input aria-label=Street value="ulica 12">
                    <button>Pay 555522223333</button>`
            """)
            view = command(who, tab, op="snapshot")
            self.assertEqual(view["title"], "Order 1 — " + "•" * 12)
            self.assertEqual(view["text"], "100 zł on •••• ••••-••••")
            street, pay = view["controls"]
            self.assertEqual(pay["name"], "Pay " + "•" * 12)
            reply = command(
                who, tab, 1, op="point", rev=view["rev"], y=0, frame=0,
                id=street["id"], x=street["x"], v=street["v"],
            )
            self.assertEqual(reply["focus"]["value"], "ulica 12")

    def test_describe(self):
        """A pick must match the displayed frame without clicking the page or exposing protected values."""
        with (
            patch.object(gecko, "address", self.only_fixture),
            self.broker() as (home, call, agent, command),
        ):
            who = agent("host", "pick")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            call("control", tab=tab, controller="owner", **{"as": owner})
            content = home.browser.content
            content("""
                const done = arguments[0]
                document.body.innerHTML = `
                    <button>Pay<input type=password value=hidden></button>
                    <div contenteditable style="width:85px">Draft text</div>`
                const add = (doc, path, ready) => {
                    const el = doc.createElement('iframe')
                    el.style.cssText = 'position:absolute;left:100px;top:50px;width:460px;height:340px;border:0'
                    el.onload = () => ready(el.contentDocument)
                    el.src = path
                    doc.body.append(el)
                }
                add(document, '/', doc => {
                    doc.body.replaceChildren()
                    add(doc, '/frame', child => {
                        this.child = child
                        for (const input of child.querySelectorAll('input')) input.value = 'hidden'
                        done(true)
                    })
                })
            """, async_=True)
            view = command(owner, tab, 2, op="attach")

            def describe(x, v, end=None, peer=owner, generation=2):
                return command(peer, tab, generation, op="range", describe=True, rev=view["rev"],
                               frame=view["frame"], y=0, x=x, v=v, endX=end or x, endY=v)

            def synced(x, v, end=None):
                nonlocal view
                for _ in range(12):
                    time.sleep(0.08)
                    view = command(owner, tab, 2, op="sync", force=True, scroll=False,
                                   rev=view["rev"], frame=view["frame"], y=0)
                    reply = describe(x, v, end)
                    if reply.get("refused") != "changed":
                        return reply
                self.fail("Page did not settle")

            picked = synced(220, 115)
            self.assertNotIn("draft", picked)
            self.assertFalse(picked["record"]["edited"])
            item = picked["description"]
            self.assertEqual((item["text"], len(item["frames"])), ("Open", 2))
            self.assertEqual(item["box"], [200, 100, 160, 30])
            self.assertEqual(content("return this.child.querySelector('button').innerText"), "Open")
            selected = synced(201, 275, 253)
            self.assertIn("Head", selected["description"]["text"])
            self.assertFalse(selected["record"]["edited"])
            for x, v, name in ((16, 20, "Pay"), (220, 175, "Frame password"),
                               (220, 205, "Frame code"), (220, 235, "Frame card")):
                item = synced(x, v)["description"]
                self.assertEqual(item["text"], name)
                self.assertTrue(item["redacted"])
                self.assertNotIn("hidden", str(item))
            editor = synced(16, 42)["description"]
            self.assertEqual(editor["text"], "Draft text")
            self.assertFalse(editor["redacted"])
            self.assertEqual(describe(220, 115, peer=dict(owner, peer="phone"))["refused"], "controller")
            content("this.child.querySelector('button').textContent = 'New'")
            time.sleep(0.1)
            self.assertEqual(describe(220, 115)["refused"], "changed")
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            self.assertEqual(describe(220, 115, generation=3)["refused"], "protected")

    def test_idle_wake(self):
        """Idling Firefox must preserve the private controller, document and focused password field."""
        with self.broker() as (home, call, agent, command):
            tab = call("open", url=self.url, **{"as": agent("host", "a")})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            home.browser.content(
                'document.body.innerHTML = `<input type="password" aria-label="Password">`'
            )
            view = command(owner, tab, 2, op="attach", loginEditor="codepoints")
            field = view["controls"][0]
            asleep = threading.Event()
            activate = home.set_active

            def observe(visible):
                activate(visible)
                if not visible:
                    asleep.set()

            def act(op, **q):
                return command(
                    owner,
                    tab,
                    2,
                    op=op,
                    rev=view["rev"],
                    id=field["id"],
                    loginEditor="codepoints",
                    **q,
                )

            with (
                patch.object(home, "set_active", observe),
                patch.object(service, "IDLE_SECONDS", 0.1),
            ):
                result = act("point", x=field["x"], v=field["v"], y=0, frame=view["frame"])
                self.assertEqual(result["focus"]["login"], "password")
                self.assertTrue(asleep.wait(3))
            active = "return w.gBrowser.selectedBrowser.docShellIsActive"
            with home.lock:
                self.assertFalse(home.browser.chrome(active))
            self.assertTrue(act("insert", length=0, start=0, end=0, text="x")["inserted"])
            with home.lock:
                self.assertTrue(home.browser.chrome(active))
                self.assertTrue(
                    home.browser.content("return document.activeElement.value.length === 1")
                )

    def test_login_before_focus(self):
        """Typing and leaving a password field before the click reply must neither lose nor redirect the draft."""
        with (
            self.broker() as (home, call, agent, command),
            LocalServer(0, None, 60, thread=True) as server,
            ExitStack() as stack,
        ):
            tab = call("open", url=self.url, **{"as": agent("host", "a")})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            home.browser.content("""
                document.body.innerHTML = `<form>
                  <input aria-label="First" type="password"><input aria-label="Second">
                  <input aria-label="Code" autocomplete="one-time-code" maxlength="1">
                  <input aria-label="Next" autocomplete="one-time-code" maxlength="1">
                  <input aria-label="Other">
                </form>`
                const advance = e => e.target.nextElementSibling.focus()
                for (const input of document.querySelectorAll('[maxlength]')) input.oninput = advance
            """)
            self.enterContext(patch.object(gecko, "address", self.only_fixture))
            home.browser.content("""
                const frame = document.createElement('iframe')
                frame.style.cssText = 'position:absolute;left:100px;top:200px;border:0;height:250px'
                frame.onload = () => arguments[0](true)
                frame.src = '/frame'
                document.body.append(frame)
            """, async_=True)
            # Adapt the loopback viewer to the private device's broker socket.
            edits = []

            def exchange(_, q):
                if q["op"] == "insert":
                    edits.append(q["length"])
                q = dict(q, loginEditor="codepoints")
                rid = self.send("command", tab=tab, generation=2, command=q, **{"as": owner})
                return protocol.packet(*self.fetch(rid))[4:]

            server.bridge.thread = True
            server.bridge.exchange = exchange
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
            stack.callback(server.shutdown)
            viewer = stack.enter_context(browser.firefox(os.getenv("FIREFOX", "firefox")))
            viewer.navigate("go", f"http://127.0.0.1:{server.server_port}/")

            def wait(expr):
                viewer.content(
                    "const done=arguments[0]; const check=()=>("
                    + expr
                    + ") ? done(true) : window.requestAnimationFrame(check); check()",
                    async_=True,
                )

            wait("document.body.dataset.ready")
            value = secrets.token_hex(8) + "ą🧪"
            self.assertTrue(
                viewer.content(
                    """
                const click = this.click = name => {
                    const target = document.querySelector('button[aria-label$=": '+name+'"]')
                    this.clickAt(parseFloat(target.style.left), parseFloat(target.style.top))
                }
                this.clickAt = (left, top) => {
                    const r = document.getElementById("view").getBoundingClientRect()
                    const x=r.left+left*r.width/1280
                    const y=r.top+top*r.width/1280
                    for (const type of ["mousemove", "mousedown", "mouseup"]) {
                        window.synthesizeMouseEvent(type,x,y,{
                          button:0,buttons:type==="mousedown"?1:0,clickCount:1,
                          identifier:window.windowUtils.DEFAULT_MOUSE_POINTER_ID,
                          inputSource:window.MouseEvent.MOZ_SOURCE_MOUSE
                        },{toWindow:true})
                    }
                }
                click("First")
                document.execCommand("insertText", false, arguments[0].slice(0, 3) + "🔧")
                document.execCommand("delete")
                document.execCommand("insertText", false, arguments[0].slice(3))
                const masked = document.activeElement.value === "•".repeat([...arguments[0]].length)
                click("Second")
                return masked
            """,
                    value,
                )
            )
            wait("document.querySelector('#edit.confirmed')?.type === 'text'")
            with home.lock:
                self.assertEqual(edits, [0])
                self.assertTrue(
                    home.browser.content(
                        """
                    const [first, second] = document.querySelectorAll("input")
                    return first.value === arguments[0] && !second.value && document.activeElement === second
                """,
                        value,
                    )
                )
            # A segmented code can move to the next digit. It must stop at an
            # unrelated input, even when a third key arrived before the reply.
            viewer.content('this.click("Code")')
            wait("document.querySelector('#edit.confirmed')?.ariaLabel === 'One-time code'")
            viewer.content("""
                for (const key of "378") {
                    if (document.activeElement.dispatchEvent(new KeyboardEvent(
                        'keydown', {key, bubbles: true, cancelable: true}
                    ))) document.execCommand('insertText', false, key)
                }
            """)
            wait("!document.getElementById('edit')")
            with home.lock:
                self.assertTrue(
                    home.browser.content("""
                    const [, , a, b, other] = document.querySelectorAll("input")
                    return a.value === "3" && b.value === "7" && !other.value
                """)
                )

            viewer.content('this.clickAt(120, 213)')
            wait("document.querySelector('#projection [aria-label=Clicked]')")
            viewer.content('this.clickAt(120, 244)')
            wait("document.querySelector('#edit.confirmed')")
            viewer.content("document.execCommand('insertText', false, 'Travel')")
            wait("document.querySelector('#projection p').textContent.includes('Travel')")

    def test_page_windows(self):
        """A window a page opens must join its thread and holder, keep its opener, and leave the list when it closes itself."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            first = home.pages[tab]

            def page(code, on=first):
                with home.lock:
                    select(home.browser, on.handle, on.id)
                    return home.browser.content("return window.wrappedJSObject.eval(arguments[0])", code)

            def tabs():
                return {r["tab"]: r for r in call("catalog")["catalog"]["tabs"]}

            def press(name, **q):
                scene = command(owner, tab, op="inspect")
                target = next(x for x in scene["controls"] if x["name"] == name)
                q.update({k: target[k] for k in ("x", "v", "id")})
                return command(owner, tab, 2, op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True, **q)

            page("""document.body.innerHTML = '<a href="/frame" target="_blank">New tab</a> <a href="/frame">Same tab</a> <button>Sign in</button>'
                document.querySelector('button').onclick = () => window.open('/frame', 'login', 'width=400,height=300')
                onmessage = e => { document.title = e.data }; 0""")
            def appears(reply, known):
                # Firefox can open it a moment after the click. A later reply says so then.
                until = time.monotonic() + 5
                while not (new := tabs().keys() - known) and time.monotonic() < until:
                    time.sleep(0.05)
                self.assertTrue(reply.get("opened") or command(owner, tab, op="inspect")["opened"])
                (one,) = new
                return one

            popup = appears(press("Sign in"), {tab})
            record = tabs()[popup]
            shared = ("thread", "partition", "controller", "owner", "private")
            self.assertEqual([record[k] for k in shared], [tabs()[tab][k] for k in shared])
            self.assertEqual((record["opener"], record["front"]), (tab, True))
            self.assertEqual(command(who, popup, op="inspect")["refused"], "private")
            deadline = time.monotonic() + 10
            while tabs()[popup]["state"] == "opening" and time.monotonic() < deadline:
                time.sleep(0.05)
            view = command(owner, popup, op="attach")
            self.assertEqual((view["url"], view["reset"]), (self.url + "frame", True))
            page("opener.postMessage('signed in', '*'); setTimeout(close, 300); 0", home.pages[popup])
            while popup in tabs() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual([t["tab"] for t in call("catalog")["catalog"]["closed"]], [popup])
            self.assertEqual(command(owner, popup, op="attach")["refused"], "expired")
            self.assertEqual(command(owner, tab, op="inspect")["title"], "signed in")

            behind = appears(press("Same tab", button="middle"), {tab})
            self.assertFalse(tabs()[behind]["front"])
            deadline = time.monotonic() + 10
            # A click allows windows for some seconds. Here it must be over.
            with home.lock:
                home.browser.window("Services.prefs.setIntPref('dom.user_activation.transient.timeout', 200)")
            page("setTimeout(() => window.open('/frame'), 1500); 0")
            while not (blocked := command(owner, tab, op="attach").get("blocked")) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual((blocked, len(tabs())), (1, 2))
            allowed = appears(command(owner, tab, 2, op="popups"), {tab, behind})

            # The page opens two windows, one from the other, and is handed back at once.
            known = {tab, behind, allowed}
            with home.lock:
                home.browser.window("Services.prefs.setBoolPref('dom.disable_open_during_load', false)")
                select(home.browser, first.handle, first.id)
                home.browser.content(
                    "window.wrappedJSObject.eval('window.open(`about:blank`).eval(`window.open(\"about:blank\")`)')"
                )
                back = self.send("control", tab=tab, controller="executor", generation=2, **{"as": owner})
                time.sleep(0.2)
            self.assertFalse(self.receive(back)["record"]["private"])
            while len(new := tabs().keys() - known) < 2 and time.monotonic() < deadline + 10:
                time.sleep(0.05)
            self.assertEqual([tabs()[t]["private"] for t in new], [True, True])
            with home.guard:
                self.assertNotIn("about:blank", [item["url"] for item in home.addresses.values()])

    def test_context_menu(self):
        """The holder must get the link and the original image under the pointer, and a page with its own menu must keep it."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            call("control", tab=tab, controller="owner", **{"as": owner})
            source = io.BytesIO()
            Image.new("RGB", (40, 30), "teal").save(source, "GIF")
            home.browser.content(
                """
                document.body.innerHTML = `<style>* { margin: 0 } img, a, p { position: absolute; left: 0; width: 200px; height: 100px }</style>
                  <a href="https://example.com/page?x=1" style="top:0">Link</a><a href="https://example.com/photo" style="top:100px"><img></a>
                  <p style="top:200px">Own menu</p>`
                window.wrappedJSObject.eval(`document.querySelector('p').oncontextmenu = e => {
                    e.preventDefault(); document.title = 'own ' + e.isTrusted + e.button }`)
                const image = document.querySelector('img')
                image.onload = () => arguments[1](true)
                image.src = arguments[0]
            """,
                "data:image/gif;base64," + base64.b64encode(source.getvalue()).decode(),
                async_=True,
            )
            scene = command(owner, tab, op="attach")
            self.assertTrue(scene["menus"])

            def act(op, v, **q):
                rev = command(owner, tab, op="inspect")["rev"]
                return command(owner, tab, 2, op=op, rev=rev, x=20, v=v, y=0, **q)

            link = act("menu", 50)["menu"]
            self.assertEqual((link["link"], "image" in link), ("https://example.com/page?x=1", False))
            photo = act("menu", 150)["menu"]
            self.assertEqual(photo["link"], "https://example.com/photo")
            saved = act("image", 150, image=photo["image"]["id"])
            self.assertEqual(saved["image"], dict(name="image.gif", type="image/gif", size=len(source.getvalue())))
            self.assertEqual(self.data, source.getvalue())

            # The page shows another picture in the same place while the menu is open.
            with home.lock:
                home.browser.content(
                    """
                    const image = document.querySelector('img')
                    image.onload = () => arguments[1](true)
                    image.src = arguments[0]
                """,
                    self.url + "photo.php",
                    async_=True,
                )
            self.assertEqual(act("image", 150, image=photo["image"]["id"])["refused"], "moved")
            photo = act("menu", 150)["menu"]
            for name in ("photo.webp", "photo.png"):
                saved = act("image", 150, image=photo["image"]["id"])["image"]
                self.assertEqual((saved["name"], saved["type"]), (name, "image/" + name[6:]))
                self.assertEqual(Image.open(io.BytesIO(self.data)).convert("RGB").getpixel((5, 5)), (0, 128, 128))
                # Without the original, the shown picture has to do.
                with home.lock:
                    home.browser.window("Services.cache2.clear()")
            self.assertEqual(len(Site.photos), 1)
            self.assertTrue(act("menu", 250)["handled"])
            self.assertEqual(command(owner, tab, op="inspect")["title"], "own true2")
            self.assertEqual(command(who, tab, 1, op="menu", rev=1, x=20, v=50, y=0)["refused"], "controller")

    def test_sign_in_fields(self):
        """Only the private holder may read and fill the sign-in fields, and the page must get real input and one submission."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}
            home.browser.content("""
                document.body.innerHTML = `<input type="search" name="q">
                  <form><label>Work email <input type="email" name="login"></label><p style="height:300px"></p>
                  <input type="password" id="pw" autocomplete="current-password" value="old"><button>Go</button></form>
                  <form><input maxlength="1" autocomplete="one-time-code"><input maxlength="1" autocomplete="one-time-code">
                  <input maxlength="1" autocomplete="one-time-code"></form>`
                window.wrappedJSObject.eval(`log = []
                  for (const form of document.forms) form.onsubmit = e => { e.preventDefault(); log.push([e.isTrusted, ...Array.from(form.querySelectorAll('input'), i => i.value)]) }
                  document.querySelector('#pw').oninput = e => log.push(e.isTrusted)`)
            """)

            def act(**q):
                return command(owner, tab, 2, loginEditor="codepoints", **q)

            call("control", tab=tab, controller="owner", **{"as": owner})
            self.assertNotIn("login", command(owner, tab, op="attach", loginEditor="codepoints"))
            value = dict(op="login", rev=1, values=[dict(id=1, text="x")])
            self.assertEqual(act(**value)["refused"], "protected")
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})

            def act(**q):
                return command(owner, tab, 3, loginEditor="codepoints", **q)

            scene = act(op="attach")
            login, rev = scene["login"], scene["rev"]
            self.assertTrue(login["sure"])
            self.assertEqual(login["url"], self.url)
            self.assertEqual([f["kind"] for f in login["fields"]], ["username", "password"])
            self.assertEqual((login["fields"][0]["name"], login["fields"][0]["label"]), ("login", "Work email"))
            self.assertNotIn("old", json.dumps(login))
            name, password = (f["id"] for f in login["fields"])
            values = [dict(id=name, text="ala@example.com"), dict(id=password, text="zażółć 🔑")]
            # A smaller window hides the password field meanwhile.
            small = act(op="attach", room=dict(width=320, height=240, density=1))
            self.assertEqual([f["id"] for f in small["login"]["fields"]], [name])
            sent = act(op="login", rev=rev, shape=scene["shape"], values=values, submit=True)
            self.assertTrue(sent["filled"])
            self.assertNotIn("zażółć", json.dumps(sent))
            with home.lock:
                home.browser.content("document.forms[0].style.display = 'none'")
            (code,) = act(op="attach")["login"]["fields"]
            self.assertEqual(code["kind"], "otp")
            act(op="login", rev=rev, values=[dict(id=code["id"], text="378")])
            with home.lock:
                log = home.browser.content("return window.wrappedJSObject.eval('JSON.stringify(log)')")
                boxes = home.browser.content("return Array.from(document.forms[1].elements, i => i.value).join('')")
            self.assertEqual(json.loads(log), [True, [True, "ala@example.com", "zażółć 🔑"]])
            self.assertEqual(boxes, "378")
            gone = act(op="login", rev=rev, values=[dict(id=999, text="x")])
            self.assertEqual(gone["refused"], "changed")
            # The same form inside a frame of the page.
            self.enterContext(patch.object(gecko, "address", self.only_fixture))
            with home.lock:
                home.browser.content("""
                    document.body.innerHTML = '<iframe style="width:600px;height:300px;border:0"></iframe>'
                    const frame = document.querySelector('iframe')
                    frame.onload = () => {
                      frame.contentDocument.body.innerHTML = '<form><input name="user"><input type="password"></form>'
                      arguments[0](true)
                    }
                    frame.src = '/frame'
                """, async_=True)
            login = act(op="attach")["login"]
            self.assertEqual([f["kind"] for f in login["fields"]], ["username", "password"])
            values = [dict(id=f["id"], text=f["kind"]) for f in login["fields"]]
            sent = act(op="login", rev=rev, values=values)
            self.assertEqual((sent.get("refused"), sent.get("filled")), (None, True))
            with home.lock:
                filled = home.browser.content("""
                    const inputs = document.querySelector('iframe').contentDocument.querySelectorAll('input')
                    return Array.from(inputs, i => i.value)""")
            self.assertEqual(filled, ["username", "password"])

    def test_passkey(self):
        """The holder's answer must reach only the page that asked, in the shape sites expect, and agents must not see the request."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner = {"role": "owner", "peer": "desktop"}

            def page(code):
                with home.lock:
                    return home.browser.content("return window.wrappedJSObject.eval(arguments[0])", code)

            ask = """got = null; stop = new AbortController()
                navigator.credentials.get({ signal: stop.signal, publicKey: { challenge: new Uint8Array([1, 2, 255]), rpId: '127.0.0.1',
                  allowCredentials: [{ type: 'public-key', id: new Uint8Array([7, 8]).buffer }] } }).then(c => {
                    const text = b => Array.from(new Uint8Array(b)).join()
                    got = [c instanceof PublicKeyCredential, c.response instanceof AuthenticatorAssertionResponse, c.id, text(c.rawId),
                      text(c.response.signature), c.response.userHandle, c.toJSON().id, text(c.getClientExtensionResults().prf.results.first)].join('|')
                  }, e => { got = e instanceof DOMException && e.name }); 0"""
            page(ask)
            seen = command(who, tab, op="inspect")["passkey"]
            self.assertEqual(seen, dict(type="get", url=self.url))
            call("control", tab=tab, controller="owner", **{"as": owner})
            asked = command(owner, tab, op="attach")["passkey"]
            self.assertFalse(asked["clicked"])
            self.assertEqual(asked["options"]["challenge"], "AQL_")
            self.assertEqual(asked["options"]["allowCredentials"], [dict(type="public-key", id="Bwg")])
            response = dict(clientDataJSON="e30", authenticatorData="AAE", signature="CQ")
            answer = dict(id="Bwg", rawId="Bwg", type="public-key", response=response)
            answer["clientExtensionResults"] = dict(prf=dict(results=dict(first="AwQ")))
            reply = dict(op="passkey", id=asked["id"], credential=answer)
            self.assertEqual(command(who, tab, 1, **reply)["refused"], "controller")
            # The page goes on waiting for the same answer in a window of another size.
            scene = command(owner, tab, 2, op="attach", room=dict(width=390, height=844, density=3))
            self.assertEqual((scene["size"], scene["passkey"]["id"]), ([390, 844, 3], asked["id"]))
            self.assertNotIn("refused", command(owner, tab, 2, **reply))
            self.assertEqual(page("got"), "true|true|Bwg|7,8|9||Bwg|3,4")
            self.assertEqual(command(owner, tab, 2, **reply)["refused"], "passkey")
            self.assertNotIn("passkey", command(owner, tab, op="attach"))

            page(ask)
            asked = command(owner, tab, op="attach")["passkey"]
            command(owner, tab, 2, op="passkey", id=asked["id"], error="NotAllowedError")
            self.assertEqual(page("got"), "NotAllowedError")
            page(ask)
            page("stop.abort(); 0")
            self.assertNotIn("passkey", command(owner, tab, op="attach"))
            self.assertEqual(page("got"), "AbortError")
            page("""const b = document.createElement('button'); b.textContent = 'Use key'; document.body.prepend(b)
                b.onclick = () => navigator.credentials.get({ publicKey: { challenge: new Uint8Array(4) } }).catch(() => {}); 0""")
            scene = command(owner, tab, op="inspect")
            target = next(x for x in scene["controls"] if x["name"] == "Use key")
            place = {k: target[k] for k in ("x", "v", "id")}
            command(owner, tab, 2, op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True, **place)
            asked = command(owner, tab, op="attach")["passkey"]
            self.assertTrue(asked["clicked"])
            page("navigator.credentials.get({ publicKey: { challenge: new Uint8Array(4) } }).catch(() => {}); 0")
            asked = command(owner, tab, op="attach")["passkey"]
            self.assertFalse(asked["clicked"])
            command(owner, tab, 2, op="passkey", id=asked["id"], error="NotAllowedError")
            # A request ends with its document.
            page(ask)
            old = command(owner, tab, op="attach")["passkey"]
            command(owner, tab, 2, op="go", url=self.url)
            self.assertNotIn("passkey", command(owner, tab, op="attach"))
            late = command(owner, tab, 2, op="passkey", id=old["id"], credential=answer)
            self.assertEqual(late["refused"], "passkey")

    def test_resize(self):
        """Only the view in control may resize a page, which keeps its text, and an earlier position must never click."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            owner, watcher = ({"role": "owner", "peer": peer} for peer in ("desktop", "phone"))
            content = home.browser.content
            content("document.querySelector('input').value = 'draft'")
            pinned = command(who, tab, 1, op="resize", width=700, height=500)
            self.assertEqual((pinned["size"], pinned["pinned"]), ([700, 500, 2], True))
            call("control", tab=tab, controller="owner", **{"as": owner})
            room = dict(width=390, height=844, density=3)
            self.assertEqual(command(watcher, tab, op="attach", room=room)["size"], [700, 500, 2])
            self.assertEqual(command(owner, tab, 2, op="attach", room=room)["size"], [700, 500, 2])
            scene = command(owner, tab, 2, op="attach", room=room, fit=True)
            self.assertEqual((scene["size"], scene["pinned"]), ([390, 844, 3], False))
            self.assertEqual(content("return [innerWidth, innerHeight, devicePixelRatio]"), [390, 844, 3])
            self.assertEqual(content("return document.querySelector('input').value"), "draft")
            self.assertTrue(command(watcher, tab, op="sync", rev=scene["rev"], y=0, frame=1)["reset"])
            box = next(b for b in scene["boxes"] if b[4] < 60)
            point = dict(op="point", rev=scene["rev"], id=box[0], x=int(box[1]) + 2, v=int(box[2]) + 2, y=0, frame=0)
            self.assertEqual(command(owner, tab, 2, **point, shape=1)["refused"], "moved")
            clicked = command(owner, tab, 2, **point, shape=scene["shape"])
            self.assertNotIn("refused", clicked)
            frame = clicked.get("frame", scene["frame"])
            # Pictures after a resize still build on each other without a loss.
            content("document.querySelector('p').textContent = 'changed'")
            delta = command(owner, tab, 2, op="sync", rev=scene["rev"], y=0, frame=frame, force=True)
            self.assertEqual(delta["base"], "frame")
            self.assertLess(sum(p[3] * p[4] for p in delta["patches"]), 390 * 844 * 9)

    def test_dialog(self):
        """A page question must wait for the controller across a takeover instead of being dismissed, and must not hold the click, other tabs or a close."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            owner = {"role": "owner", "peer": "phone"}
            other = call("open", url=self.url, **{"as": who})["tab"]
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                document.querySelector('button').onclick = () => {
                    document.title = 'Name: ' + window.wrappedJSObject.prompt('Name?', 'x')
                }
                window.addEventListener('beforeunload', e => e.preventDefault())
            """)
            scene = command(who, tab, op="inspect")
            target = next(x for x in scene["controls"] if x["name"] == "Increment")
            click = dict(op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True)
            click.update({k: target[k] for k in ("x", "v", "id")})
            clicked = command(who, tab, 1, **click)
            question = clicked["dialog"]
            self.assertEqual(clicked["outcome"], "done")
            self.assertEqual(
                {k: question[k] for k in ("type", "message", "value")},
                dict(type="prompt", message="Name?", value="x"),
            )
            self.assertEqual(command(who, tab, 1, **click)["refused"], "dialog")
            drag = dict(click, op="mouseDrag", endX=150, endY=100)
            self.assertEqual(command(who, tab, 1, **drag)["refused"], "dialog")
            self.assertNotIn("dialog", command(who, other, op="inspect"))
            call("control", tab=tab, controller="owner", **{"as": owner})
            reply = dict(
                op="dialog", rev=scene["rev"], id=question["id"], accept=True, frame=0, metadataOnly=True
            )
            self.assertEqual(command(who, tab, 1, **reply)["refused"], "controller")
            self.assertEqual(command(owner, tab, op="inspect")["dialog"], question)
            answered = command(owner, tab, 2, text="Zażółć", **reply)
            self.assertEqual((answered["title"], answered.get("dialog")), ("Name: Zażółć", None))
            go = dict(op="go", url=self.url, metadataOnly=True)
            leave = command(owner, tab, 2, **go)["dialog"]
            self.assertEqual(leave["type"], "beforeunload")
            reply["id"] = leave["id"]
            stay = command(owner, tab, 2, **dict(reply, accept=False))
            self.assertEqual(stay["rev"], scene["rev"])
            reply["id"] = command(owner, tab, 2, **go)["dialog"]["id"]
            left = command(owner, tab, 2, **reply)
            self.assertEqual((left["title"], left["rev"] == scene["rev"]), ("Fixture", False))
            home.browser.content("window.setTimeout(() => window.wrappedJSObject.alert('x'), 0)")
            self.assertTrue(call("close", tab=tab, generation=2, **{"as": owner})["closed"])
            self.assertEqual(command(who, other, op="inspect")["title"], "Fixture")

    def test_upload(self):
        """A takeover halfway through an upload must attach nothing, and the files of a private answer must reach only the page."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            owner = {"role": "owner", "peer": "phone"}
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                const input = Object.assign(document.createElement('input'), {type: 'file', multiple: true})
                document.querySelector('button').onclick = () => input.click()
                input.onchange = async () => {
                    const files = window.wrappedJSObject.Array.from(input.files)
                    const texts = await window.Promise.all(files.map(file => file.text()))
                    document.title = files.map((file, i) => file.name + '=' + texts[i].length).join()
                }
            """)
            scene = command(who, tab, op="inspect")
            target = next(x for x in scene["controls"] if x["name"] == "Increment")
            click = dict(op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True)
            click.update({k: target[k] for k in ("x", "v", "id")})
            command(who, tab, 1, **click)

            def wait(read):
                deadline = time.monotonic() + 5
                while not (value := read()) and time.monotonic() < deadline:
                    time.sleep(0.02)
                return value

            picker = wait(lambda: command(who, tab, op="inspect").get("picker"))
            self.assertEqual(picker, dict(id=picker["id"], multiple=True, accept=""))
            contents = [b"a" * 70_000, b"b"]
            files = [dict(name=f"{n}.txt", size=len(x)) for n, x in enumerate(contents)]

            def upload(who, generation, step, **q):
                return command(who, tab, generation, op="upload", step=step, **q)

            def piece(at):
                data = contents[at["file"]][at["offset"] :][:65536]
                place = {k: at[k] for k in ("upload", "file", "offset")}
                return dict(place, data=base64.b64encode(data).decode())

            started = upload(who, 1, "start", picker=picker["id"], files=files)
            halfway = upload(who, 1, "data", **piece(started))
            folder = home.uploads.root / tab / started["upload"]
            self.assertTrue(folder.exists())
            self.assertEqual(upload(who, 1, "attach", upload=started["upload"])["refused"], "offset")
            call("control", tab=tab, controller="owner", private=True, **{"as": owner})
            self.assertIn(upload(who, 1, "data", **piece(halfway))["refused"], ("private", "controller"))
            self.assertTrue(wait(lambda: not folder.exists()))
            self.assertNotIn("picker", command(who, tab, op="inspect"))
            self.assertEqual(command(owner, tab, op="inspect")["title"], "Fixture")
            at = upload(owner, 2, "start", picker=picker["id"], files=files)
            while at["file"] < len(files):
                at = upload(owner, 2, "data", **piece(at))
            self.assertEqual(upload(owner, 2, "attach", upload=at["upload"])["attached"], 2)
            title = "0.txt=70000,1.txt=1"
            self.assertTrue(wait(lambda: command(owner, tab, op="inspect")["title"] == title))
            call("close", tab=tab, generation=2, **{"as": owner})
            self.assertTrue(wait(lambda: not (home.uploads.root / tab).exists()))

    def test_upload_unlabelled_file_input(self):
        """An agent must see and use an unlabelled file input and submit button."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                document.body.innerHTML = `<form id="f">
                    <input id="file-upload" type="file" name="file"><br>
                    <input id="file-submit" type="submit" value="Upload">
                </form>`
                document.getElementById('f').onsubmit = async e => {
                    e.preventDefault()
                    const file = document.getElementById('file-upload').files[0]
                    document.title = file ? file.name + ':' + await file.text() : 'empty'
                }
            """)
            scene = command(who, tab, op="inspect")
            names = [c["name"] for c in scene["controls"]]
            self.assertEqual(names, ["Browse\u2026", "Upload"])
            browse, submit = scene["controls"]

            def click(target, rev=scene["rev"], y=scene["y"]):
                return command(
                    who, tab, 1, op="point", rev=rev, y=y, frame=0, metadataOnly=True,
                    **{k: target[k] for k in ("x", "v", "id")},
                )

            click(browse)
            deadline = time.monotonic() + 5
            while not (picker := command(who, tab, op="inspect").get("picker")) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(picker)
            payload = b"hello upload"
            started = command(
                who, tab, 1, op="upload", step="start", picker=picker["id"],
                files=[dict(name="note.txt", size=len(payload))],
            )
            command(
                who, tab, 1, op="upload", step="data", upload=started["upload"],
                file=0, offset=0, data=base64.b64encode(payload).decode(),
            )
            self.assertEqual(
                command(who, tab, 1, op="upload", step="attach", upload=started["upload"])["attached"], 1
            )
            click(submit)
            deadline = time.monotonic() + 5
            while command(who, tab, op="inspect")["title"] != "note.txt:hello upload" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(command(who, tab, op="inspect")["title"], "note.txt:hello upload")

    def test_gesture_targets(self):
        with self.broker() as (home, call, agent, command):
            who = agent("host", "targets")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                document.body.innerHTML = `
                    <style>body{margin:0} input,iframe{position:absolute;left:200px;width:160px;height:40px}</style>
                    <canvas width="400" height="300"></canvas>
                    <input type=password style="top:0">
                    <input autocomplete=cc-number style="top:60px">
                    <iframe style="top:120px"></iframe>
                    <select><option>First</option><option>Second</option></select>`
                this.presses = 0
                window.addEventListener('mousedown', () => this.presses++, true)
                window.addEventListener('mouseup', e => {
                    if (e.target.localName === 'input') document.title = 'released over input'
                }, true)
            """)
            scene = command(who, tab, op="inspect")
            pos = dict(rev=scene["rev"], y=0, x=60, v=50, metadataOnly=True)
            pos["id"] = command(who, tab, 1, op="hover", **pos)["hit"]["id"]

            def drag(y):
                return command(who, tab, 1, op="mouseDrag", endX=230, endY=y, **pos)

            for y, reason in [(20, "protected"), (80, "privateCard"), (140, "protected")]:
                reply = drag(y)
                self.assertEqual((reply["refused"], reply["outcome"]), (reason, "refused"))
            self.assertEqual(home.browser.content("return this.presses"), 0)
            home.browser.content("""
                window.addEventListener('mousemove', e => {
                    if (e.buttons && e.clientX === 230) document.querySelector("input").style.top = '200px'
                })
            """)
            reply = drag(220)
            self.assertEqual((reply["refused"], reply["outcome"]), ("protected", "unknown"))
            self.assertNotEqual(command(who, tab, op="inspect")["title"], "released over input")
            home.browser.content("document.querySelector('canvas').onclick = e => e.target.remove()")
            reply = command(who, tab, 1, op="point", clickCount=2, frame=0, **pos)
            self.assertEqual((reply["refused"], reply["outcome"]), ("moved", "unknown"))
            self.assertEqual(call("outcome", of=reply["id"])["outcome"]["disposition"], "unknown")
            scene = command(who, tab, op="inspect")
            select = next(c for c in scene["controls"] if "options" in c)
            reply = command(who, tab, 1, op="point", rev=scene["rev"], y=0, frame=0, metadataOnly=True,
                            clickCount=2, **{k: select[k] for k in ("id", "x", "v")})
            self.assertEqual(reply["choices"]["id"], select["id"])
            self.assertEqual(reply["outcome"], "unknown")
            self.assertEqual(home.browser.content("return this.presses"), 3)

    def test_interrupted_gestures(self):
        with self.broker() as (home, call, agent, command):
            who = agent("host", "gestures")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                document.body.innerHTML = '<canvas width="400" height="300"></canvas>'
                this.events = []
                for (const type of ['mousedown', 'mousemove', 'mouseup', 'click']) {
                    window.addEventListener(type, e => {
                        if (type === 'mousemove' && !e.buttons) return
                        this.events.push(type)
                        if (this.ask === type) {
                            this.ask = null
                            window.wrappedJSObject.alert('Pause')
                        }
                    }, true)
                }
            """)
            scene = command(who, tab, op="inspect")
            pos = dict(rev=scene["rev"], y=0, x=60, v=50, metadataOnly=True)
            pos["id"] = command(who, tab, 1, op="hover", **pos)["hit"]["id"]
            click = dict(pos, op="point", frame=0)
            drag = dict(pos, op="mouseDrag", endX=200, endY=140)
            for trigger, gesture in [("mousedown", drag), ("mousemove", drag),
                                     ("mousedown", dict(click, clickCount=2)), ("click", dict(click, clickCount=3))]:
                with self.subTest(trigger=trigger, op=gesture["op"]):
                    home.browser.content("this.events = []; this.ask = arguments[0]", trigger)
                    reply = command(who, tab, 1, **gesture)
                    command(who, tab, 1, op="dialog", rev=pos["rev"], id=reply["dialog"]["id"],
                            accept=True, frame=0, metadataOnly=True)
                    events = home.browser.content("""
                        const done = arguments[0]
                        let frames = 12
                        const next = () => --frames ? window.requestAnimationFrame(next) : done(this.events)
                        next()
                    """, async_=True)
                    self.assertEqual([e for e in events[events.index(trigger)+1:] if e != "mouseup"], [], events)
                    self.assertEqual(events.count("mouseup"), 1, events)
                    self.assertEqual(reply["outcome"], "unknown")
                    self.assertEqual(call("outcome", of=reply["id"])["outcome"]["disposition"], "unknown")
                    self.assertNotIn("refused", command(who, tab, 1, **click))
                    self.assertEqual(home.browser.content("return this.events.slice(-3)"), ["mousedown", "mouseup", "click"])

    def test_canvas_input(self):
        cross = self.site("www.two.test") + "canvas"
        with patch.object(gecko, "address", self.only_fixture), self.broker() as (home, call, agent, command):
            who = agent("host", "canvas")
            tab = call("open", url=self.url + "canvas", **{"as": who})["tab"]

            def inspect():
                return command(who, tab, 1, op="inspect")

            def act(x, y, **extra):
                scene = inspect()
                pos = dict(rev=scene["rev"], y=scene["y"], x=left + x, v=top + y, metadataOnly=True)
                hit = command(who, tab, 1, op="hover", **pos)["hit"]
                if hit.get("blocked"):
                    return hit
                if "endX" in extra:
                    extra["endX"] += left
                    extra["endY"] += top
                    return command(who, tab, 1, op="mouseDrag", id=hit["id"], **pos, **extra)
                return command(who, tab, 1, op="point", frame=0, id=hit["id"], **pos, **extra)

            self.assertTrue(inspect()["canvasInput"])
            for left, top in [(0, 0), (40, 30)]:
                if left:
                    home.browser.content("""
                        const [src, done] = arguments
                        const f = document.createElement('iframe')
                        f.style.cssText = 'position:absolute;left:40px;top:30px;width:500px;height:360px;border:0'
                        f.onload = () => done(true)
                        f.src = src
                        document.body.replaceChildren(f)
                    """, cross, async_=True)
                with self.subTest(frame=bool(left)):
                    self.assertTrue(act(140, 250)["blocked"])
                    scene = inspect()
                    blocked = command(who, tab, 1, op="mouseDrag", rev=scene["rev"], y=0, id=1,
                                      x=left + 140, v=top + 250, endX=left + 30, endY=top + 30)
                    self.assertIn("refused", blocked)
                    self.assertNotIn("refused", act(20, 40))
                    self.assertNotIn("refused", act(200, 30))
                    self.assertNotIn("refused", act(80, 190, shift=True, clickCount=2))
                    self.assertEqual(act(20, 40, endX=70, endY=80, endId=9999)["refused"], "moved")
                    self.assertNotIn("refused", act(20, 40, endX=70, endY=80))
                    self.assertNotIn("refused", act(300, 160, endX=260, endY=190))
                    link = act(20, 250, endX=210, endY=205)
                    self.assertEqual((link["refused"], link["outcome"]), ("htmlDrag", "unknown"))
                    self.assertNotIn("refused", act(320, 40))
                    state = json.loads(inspect()["title"])
                    self.assertEqual(state["points"], [[70, 80], [200, 30], [80, 190]])
                    self.assertTrue(state["closed"])
                    self.assertTrue(state["trusted"])
                    self.assertEqual(state["pan"], [-40, 30])
                    self.assertEqual(state["clicks"], 5)
                    self.assertEqual(len(state["moves"]), 2)
                    self.assertGreater(min(state["moves"]), 1)

            scene = inspect()
            pos = dict(rev=scene["rev"], y=0, x=90, v=60, metadataOnly=True)
            hit = command(who, tab, 1, op="hover", **pos)["hit"]
            home.browser.content("document.body.style.height = '3000px'; window.scrollTo(0, 100)")
            for op, args in [("point", dict(frame=0)), ("mouseDrag", dict(endX=200, endY=90))]:
                self.assertEqual(
                    command(who, tab, 1, op=op, id=hit["id"], **pos, **args)["refused"], "moved"
                )
            self.assertEqual(inspect()["y"], 100)

            # A hidden child can no longer run its next animation frame.
            home.browser.content("""
                window.scrollTo(0, 0)
                const hide = e => {
                    if (!JSON.parse(e.data).down) return
                    window.removeEventListener('message', hide)
                    document.querySelector("iframe").hidden = true
                }
                window.addEventListener('message', hide)
            """)
            hidden = act(220, 80, endX=350, endY=140)
            self.assertEqual((hidden.get("refused"), hidden["outcome"]), ("timeout", "unknown"))
            home.browser.content("document.querySelector('iframe').hidden = false")
            self.assertNotIn("refused", act(40, 40))

            # Remove the child during a press. The next click must still work in the parent.
            home.browser.content("""
                window.scrollTo(0, 0)
                window.addEventListener('message', e => {
                    if (!JSON.parse(e.data).down) return
                    document.body.innerHTML = '<button style="width:200px;height:120px">Ready</button>'
                    document.querySelector('button').onclick = e => document.title = 'Clicked ' + e.buttons
                })
            """)
            self.assertIn("refused", act(222, 90, endX=350, endY=140))
            self.assertNotIn("refused", act(40, 40))
            self.assertEqual(inspect()["title"], "Clicked 0")

    @contextmanager
    def drags(self, *, private=False):
        """A page that takes some drags, held by a person. Yields its state and a way to send one drag."""
        with patch.object(gecko, "address", self.only_fixture), self.broker() as (home, call, agent, command):
            tab = call("open", url=self.url + "drag", **{"as": agent("host", "drag")})["tab"]
            owner = dict(role="owner", peer="desktop", view="one")
            held = call("control", tab=tab, controller="owner", private=private, **{"as": owner})
            generation = held["record"]["generation"]
            view = command(owner, tab, op="attach", room=dict(width=1280, height=800, density=2))
            self.assertTrue(view["grabs"])
            holds = itertools.count(1)

            def content(script, *args, frame=False):
                with home.lock:
                    firefox = home.browser
                    select(firefox, home.pages[tab].handle, home.pages[tab].id)
                    if not frame:
                        return firefox.content(script, *args)
                    element = firefox.content("return document.querySelector('iframe')")
                    firefox.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
                    try:
                        return firefox.content(script, *args)
                    finally:
                        firefox.driver("WebDriver:SwitchToParentFrame")

            def state(frame=False):
                script = """return JSON.parse(window.eval('JSON.stringify({ ...state, range: +at("range").value })'))"""
                return content(script, frame=frame)

            def grab(step, hold, who=owner, generation=generation, **q):
                return command(who, tab, generation, op="grab", step=step, hold=hold, rev=view["rev"], **q)

            def drag(x, v, dx, dv, left=0, top=0):
                hold, x, v = next(holds), left + x, top + v
                start = grab("start", hold, y=0, x=x, v=v, endX=x + (6 if dx > 0 else -6), endY=v)
                self.assertIn("taken", start, start)
                grab("move", hold, x=x + dx // 2, v=v + dv // 2)
                return start, grab("end", hold, x=x + dx, v=v + dv)

            def released(seconds=1.0, frame=False):
                late = time.monotonic() + seconds
                while (log := state(frame)["log"]) != "DU" and time.monotonic() < late:
                    time.sleep(0.02)
                self.assertEqual(log, "DU")

            yield dict(
                home=home, call=call, command=command, agent=agent, released=released, tab=tab, owner=owner, generation=generation, view=view,
                content=content, state=state, grab=grab, drag=drag, holds=holds,
            )

    def test_drag(self):
        """The page gets a drag that it handles, with trusted input and no click. Any other drag selects text."""
        cross = self.site("www.two.test") + "drag"
        with self.drags() as d:
            def check(left, top):
                frame = bool(left)
                for name, x, v, dx, dv in [
                    ("map", 200, 150, 60, 30), ("range", 395, 30, 80, 0),
                    ("knob", 350, 90, 70, 5), ("line", 580, 50, 40, 40),
                    ("slides", 580, 250, 50, 0),
                ]:
                    with self.subTest(name, frame=frame):
                        before = d["state"](frame)[name]
                        start, end = d["drag"](x, v, dx, dv, left, top)
                        self.assertTrue(start["taken"])
                        self.assertNotIn("refused", end)
                        self.assertNotEqual(d["state"](frame)[name], before)
                for name, x, v, text in [
                    ("popup", 41, 40, "Text"), ("text", 21, 272, "An ordinary"),
                    ("link", 21, 352, "A link with"), ("rich", 21, 392, "An editor with"),
                ]:
                    with self.subTest(name, frame=frame):
                        start, end = d["drag"](x, v, 40 if name == "popup" else 90, 0, left, top)
                        self.assertFalse(start["taken"])
                        self.assertTrue(end["selection"].startswith(text[:4]), end)
                        if name != "rich":
                            self.assertAlmostEqual(end["rects"][0][0], left + x, delta=6)
                state = d["state"](frame)
                self.assertEqual(state["map"], [60, 30])
                self.assertEqual(state["line"][-1], [60, 70])
                self.assertTrue(state["trusted"])
                self.assertNotIn("C", state["log"])
                self.assertEqual(state["log"].count("D"), state["log"].count("U"))

            check(0, 0)
            # The areas that a finger drags, each with its directions.
            areas = [[20, 20, 300, 200, 3], [340, 20, 200, 20, 1], [560, 240, 200, 60, 1]]
            self.assertCountEqual(d["view"]["drags"], areas)
            # A frame from another site, and one without an address of its own.
            page = (Path(__file__).parent / "drag.html").read_text()
            for left, source, value in [(40, "src", cross), (60, "srcdoc", page)]:
                d["content"]("""document.body.innerHTML = '<iframe style="top:10px;border:0;width:1000px;height:600px"></iframe>'
                    const frame = document.querySelector('iframe')
                    frame.style.left = arguments[0] + 'px'
                    frame[arguments[1]] = arguments[2]""", left, source, value)
                for _ in range(100):
                    view = d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0)
                    if [left + 20, 30, 300, 200, 3] in view.get("drags", []):
                        break
                    time.sleep(0.05)
                self.assertCountEqual(view["drags"], [[x + left, v + 10, *rest] for x, v, *rest in areas])
                check(left, 10)
                # The pointer can leave the frame and the view with the button down.
                hold = next(d["holds"])
                d["grab"]("start", hold, y=0, x=240, v=160, endX=248, endY=160)
                d["grab"]("end", hold, x=1500, v=-90, path=[[300, 100], [1100, 50]])
                self.assertEqual(d["state"](True)["map"], [60 + 1500 - 240, 30 - 90 - 160])
                # It can even leave with its first move.
                d["content"]("document.querySelector('iframe').style.width = '200px'")
                view = d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0)
                # A finger next to the frame scrolls.
                self.assertEqual(view["drags"], [[left + 20, 30, 180, 200, 3]])
                hold = next(d["holds"])
                self.assertTrue(d["grab"]("start", hold, y=0, x=left + 195, v=160, endX=left + 215, endY=160)["taken"])
                d["grab"]("end", hold, x=left + 230, v=160)
                self.assertEqual(d["state"](True)["map"][0], 60 + 1500 - 240 + 35)

    def test_drag_ends(self):
        """The button goes up however a drag ends, and only once."""
        with self.drags() as d:
            call, tab, owner = d["call"], d["tab"], d["owner"]
            other = dict(owner, view="two")

            def press(**who):
                hold = next(d["holds"])
                d["content"]("window.eval('state').log = ''; document.getElementById('knob').style.left = ''")
                self.assertTrue(d["grab"]("start", hold, y=0, x=350, v=90, endX=360, endY=90, **who)["taken"])
                self.assertEqual(d["state"]()["log"], "D")
                return hold

            released = d["released"]

            hold = press()
            self.assertEqual(d["grab"]("cancel", hold)["outcome"], "done")
            released()
            self.assertEqual(d["grab"]("move", hold, x=400, v=90)["refused"], "hold")

            # A viewer that still reports holds on. Silence ends the drag.
            hold = press()
            for _ in range(4):
                time.sleep(1)
                self.assertNotIn("refused", d["grab"]("move", hold, x=370, v=90))
            self.assertEqual(d["state"]()["log"], "D")
            released(4)

            press()
            d["command"](other, tab, d["generation"], op="hover", rev=d["view"]["rev"], x=5, v=5, y=0)
            released()

            press()
            call("disconnect", peer="desktop", view="one")
            released()

            # The page's question takes the input until somebody answers it.
            for when in ("setTimeout(() => alert('?'), 50)", "alert('?')"):
                d["content"]("window.eval(`window.ask = () => { window.ask = null; ${arguments[0]} }`)", when)
                d["content"]("window.eval('state').log = ''; document.getElementById('knob').style.left = ''")
                hold = next(d["holds"])
                d["grab"]("start", hold, y=0, x=350, v=90, endX=360, endY=90)
                time.sleep(0.3)
                asked = d["grab"]("move", hold, x=380, v=90)
                self.assertEqual(asked["refused"], "dialog")
                answer = dict(op="dialog", rev=d["view"]["rev"], id=asked["dialog"]["id"], accept=True, frame=0)
                self.assertNotIn("refused", d["command"](owner, tab, d["generation"], **answer))
                released()

            # Another device takes over, then gives the page back to the agent.
            phone = dict(role="owner", peer="phone")
            press()
            generation = call("control", tab=tab, controller="owner", **{"as": phone})["record"]["generation"]
            released()
            d["command"](phone, tab, op="attach", room=dict(width=1280, height=800, density=2))
            press(who=phone, generation=generation)
            call("control", tab=tab, controller="executor", **{"as": phone})
            released()

    @contextmanager
    def shown(self, d, strip=(), refuse=()):
        """The embedded viewer in a second Firefox, on a line that can forget features or refuse commands."""
        sent, waiting = [], {}
        arrived = threading.Condition()
        test = self

        class Line(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body, kind="text/html"):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/":
                    return self.reply(b"""<!doctype html><style>body{margin:0}iframe{border:0;width:1280px;height:840px}</style>
                        <iframe src="/embedded.html"></iframe><script>
                        // Commands leave in order. Replies come whenever they are ready.
                        let n = 0, line = Promise.resolve()
                        const frame = document.querySelector('iframe')
                        frame.onload = () => {
                          const { port1, port2 } = new MessageChannel()
                          port1.onmessage = async ({ data: { id, command } }) => {
                            const key = ++n
                            await (line = line.then(() => fetch('/' + key, { method: 'POST', body: JSON.stringify(command) })))
                            const raw = await (await fetch('/' + key)).arrayBuffer()
                            port1.postMessage({ id, raw }, [raw])
                          }
                          frame.contentWindow.postMessage({ type: 'remote-tabs', interactive: true }, '*', [port2])
                        }
                        </script>""")
                if file := next((f for f in STATIC.iterdir() if "/" + f.name == self.path), None):
                    return self.reply(file.read_bytes(), TYPES[file.suffix])
                if self.path not in waiting:
                    return self.send_error(404)
                command, rid = waiting.pop(self.path)
                try:
                    meta, data = test.fetch(rid) if rid is not None else ({"refused": "request"}, b"")
                except BrokerClosed:
                    return
                for key in strip:
                    meta.pop(key, None)
                with arrived:
                    sent.append((command, meta))
                    arrived.notify_all()
                # Closing the viewer can abandon the response to a long poll.
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.reply(protocol.packet(meta, data)[4:], "application/octet-stream")

            def do_POST(self):
                command = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                rid = None
                if command["op"] not in refuse and command.get("step") not in refuse:
                    rid = test.send("command", tab=d["tab"], generation=d["generation"], command=command,
                                    **{"as": d["owner"]})
                waiting[self.path] = command, rid
                self.reply(b"")

        line = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Line))
        line.daemon_threads = True
        threading.Thread(target=line.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(line.shutdown)
        prefs = browser.preferences
        more = {"network.http.max-persistent-connections-per-server": 40}
        with patch.object(browser, "preferences", lambda *args: prefs(*args) | more):
            stack = browser.firefox(os.getenv("FIREFOX", "firefox"))
            with stack as viewer:
                viewer.navigate("go", f"http://127.0.0.1:{line.server_port}/")

                def look(script, *args):
                    return viewer.content("const page = document.querySelector('iframe').contentDocument\n" + script, *args)

                def until(script):
                    late = time.monotonic() + 15
                    while not (value := look("return " + script)):
                        self.assertLess(time.monotonic(), late, script)
                        time.sleep(0.03)
                    return value

                until("page.body?.dataset.ready")
                time.sleep(0.5)

                def drag(*points, kind="mouse", ms=200, lift=True, beside=(), wait_for=None):
                    corner = look("const r = page.getElementById('stage').getBoundingClientRect(); return [r.x, r.y]")
                    first, *rest = [
                        dict(type="pointerMove", x=round(corner[0] + x), y=round(corner[1] + v), duration=ms)
                        for x, v in points
                    ]
                    actions = [first, dict(type="pointerDown", button=0), *rest, *([dict(type="pointerUp", button=0)] if lift else [])]
                    with arrived:
                        sent.clear()
                    viewer.switch("content")
                    pointer = dict(type="pointer", id=kind, parameters=dict(pointerType=kind), actions=actions)
                    # What a second finger does at the same time, step by step. None waits.
                    steps = [
                        dict(type="pause") if step is None
                        else dict(type=step, button=0) if isinstance(step, str)
                        else dict(type="pointerMove", x=round(corner[0] + step[0]), y=round(corner[1] + step[1]))
                        for step in beside
                    ]
                    second = [dict(pointer, id="second", actions=steps)] if steps else []
                    viewer.driver("WebDriver:PerformActions", actions=[pointer, *second])
                    if not wait_for:
                        time.sleep(0.5)
                    else:
                        def received():
                            return any(q.get("step", q["op"]) == wait_for for q, _ in sent)

                        with arrived:
                            self.assertTrue(arrived.wait_for(received, 5), wait_for)
                        if beside:
                            # Keep recording through the next heartbeat after both fingers lift.
                            time.sleep(1.5)
                    with arrived:
                        return [(q["op"], q.get("step"), reply) for q, reply in sent]

                yield look, drag

    def assert_exact(self, d, look):
        """The viewer's canvas holds the very pixels of a fresh picture."""
        room = dict(width=1280, height=look("return page.getElementById('live').height / 2"), density=2)
        fresh = d["command"](dict(d["owner"], view="fresh"), d["tab"], op="attach", room=room)
        size = [n * 2 for n in fresh["size"][:2]]
        image, data = Image.new("RGB", size), self.data
        for x, y, n, _, _ in fresh["patches"]:
            image.paste(Image.open(io.BytesIO(data[:n])), (x, y))
            data = data[n:]
        # The end reply can arrive before the viewer paints the final frame.
        deadline = time.monotonic() + 5
        while True:
            shown = look("return page.getElementById('live').toDataURL('image/png').split(',')[1]")
            shown = Image.open(io.BytesIO(base64.b64decode(shown))).convert("RGB")
            self.assertEqual(shown.size, image.size)
            difference = ImageChops.difference(shown, image).getbbox()
            if difference is None:
                return
            self.assertLess(time.monotonic(), deadline, difference)
            time.sleep(0.05)

    def test_drag_in_viewer(self):
        """In the real viewer a map follows without losing a pixel, a stroke keeps its points and text is selected."""
        self.enterContext(patch.object(service, "LOOK_SECONDS", 10))
        with self.drags() as d, self.shown(d) as (look, drag):
            log = drag((200, 150), (120, 100), (260, 170), ms=900, wait_for="end")
            self.assertEqual(d["state"]()["map"], [60, 20])
            self.assertGreater(sum("followed" in reply for _, _, reply in log), 0)
            self.assert_exact(d, look)
            self.assertNotIn("drag", {op for op, _, _ in log})

            # WebDriver can skip most of a long interpolated move on a busy machine.
            stroke = ([(x, 50) for x in range(580, 741, 10)]
                      + [(740, y) for y in range(60, 201, 10)]
                      + [(x, 200) for x in range(730, 579, -10)])
            drag(*stroke, ms=30, wait_for="end")
            line = d["state"]()["line"]
            gaps = [max(abs(a - c), abs(b - e)) for (a, b), (c, e) in zip(line, line[1:])]
            self.assertLess(max(gaps), 40, line)
            self.assertEqual(line[-1], [20, 180])
            self.assert_exact(d, look)

            for ms in (200, 0):
                log = drag((21, 272), (111, 272), ms=ms, wait_for="end")
                self.assertTrue(next(reply for _, step, reply in log if step == "start")["rects"])
                end = next(reply for _, step, reply in log if step == "end")
                self.assertIn("An ordinary", end["selection"])
            # A click stays a click.
            drag((40, 352), wait_for="point")
            self.assertTrue(d["state"]()["log"].endswith("DUC"))
            # A finger drags only what the page takes. Elsewhere it scrolls.
            ways = look("return [...page.querySelectorAll('#fingers i')].map(i => i.style.touchAction).sort().join()")
            self.assertEqual(ways, "none,pan-y,pan-y")
            drag((200, 150), (180, 140), kind="touch", wait_for="end")
            self.assertEqual(d["state"]()["map"], [40, 10])
            before = d["state"]()["range"]
            for away in [((30, 300), (200, 300)), ((395, 30), (400, 200))]:
                self.assertNotIn("grab", {op for op, _, _ in drag(*away, kind="touch")})
            self.assertEqual(d["state"]()["range"], before)
            # Also from the very middle, where a small button for assistive tools lies.
            drag((440, 30), (490, 34), kind="touch", wait_for="end")
            self.assertGreater(d["state"]()["range"], before + 30)

    def test_viewer_lets_go(self):
        """The button goes up when the window loses the pointer in any way, and a failed picture spoils no later one."""
        self.enterContext(patch.object(service, "LOOK_SECONDS", 10))
        with self.drags() as d, self.shown(d) as (look, drag):
            def interrupt(event):
                d["content"]("window.eval('state').log = ''")
                drag((200, 150), (180, 150), (170, 150), lift=False)
                self.assertEqual(d["state"]()["log"], "D")
                look(event)

            for event in (
                "page.defaultView.dispatchEvent(new page.defaultView.Event('blur'))",
                "page.getElementById('view').dispatchEvent(new page.defaultView.PointerEvent('lostpointercapture', { pointerId: 0 }))",
            ):
                with self.subTest(event):
                    interrupt(event)
                    d["released"](0.6)
                    drag((700, 500))
            patches, failed = d["home"].encoder.patches, []

            def fail(raw, base=None, **more):
                if base is not None and len(failed) < 2 and d["home"].pages[d["tab"]].held:
                    failed.append(1)
                    raise browser.BrowserError("capture")
                return patches(raw, base, **more)

            with patch.object(d["home"].encoder, "patches", fail):
                drag((200, 150), (120, 100), (260, 170), ms=500, wait_for="end")
            self.assertEqual(len(failed), 2)
            self.assert_exact(d, look)
            # The page gets the press of the other button only after this one is up.
            interrupt("""page.getElementById('view').dispatchEvent(
                new page.defaultView.MouseEvent('contextmenu', { bubbles: true, clientX: 300, clientY: 300 }))""")
            time.sleep(0.6)
            self.assertEqual(d["state"]()["log"], "DUDU")

    def test_second_finger(self):
        """A second finger neither moves, ends nor orphans the drag of the first, and presses nothing itself."""
        down, up = "pointerDown", "pointerUp"
        with self.drags() as d, self.shown(d) as (look, drag):
            path = [(200, 150), (180, 140), (170, 130), (160, 120), (150, 110), (140, 100)]
            for name, beside in [
                ("taps the map", [None, None, None, (80, 60), down, up]),
                ("taps a link", [None, None, None, (40, 352), down, up]),
                ("moves and lifts first", [None, None, (80, 60), down, (120, 90), up]),
                ("moves and lifts last", [None, None, (80, 60), down, (120, 90), None, None, (150, 60), (90, 200), up]),
                ("presses before the first moves", [(80, 60), None, down, (100, 80), (60, 40), None, None, up]),
            ]:
                with self.subTest(name):
                    d["content"]("window.eval(`state.log = ''; state.map = [0, 0]`)")
                    log = drag(*path, kind="touch", ms=120, beside=beside, wait_for="end")
                    self.assertEqual(d["state"]()["map"], [-60, -50])
                    self.assertEqual(d["state"]()["log"], "DU")
                    self.assertEqual([step for _, step, _ in log if step and step != "move"], ["start", "end"])
                    # Nothing goes on reporting a button that is up.
                    self.assertFalse([1 for op, _, _ in drag((700, 500)) if op == "grab"])

    def test_tap(self):
        """A finger clicks once on anything in the page. A protected field takes no click, also if it appears only after the question."""
        cross = self.site("www.two.test") + "drag"
        with self.drags() as d, self.shown(d) as (look, drag):
            def tap(x, v, frame=False, log="DUC"):
                d["content"]("window.eval('state').log = ''", frame=frame)
                ops = [op for op, _, _ in drag((x, v), kind="touch", ms=0) if op != "sync"]
                self.assertEqual(d["state"](frame)["log"], log)
                return ops

            for name, x, v in [("canvas", 700, 150), ("map", 200, 150), ("text", 60, 272), ("nothing", 900, 600)]:
                with self.subTest(name):
                    tap(x, v)
            with self.subTest("a listed control needs no question"):
                ops = tap(60, 352)
                self.assertNotIn("hover", ops[: ops.index("point")])
            with self.subTest("two taps in a row"):
                d["content"]("window.eval('state').log = ''")
                look("""const view = page.getElementById('view'), r = page.getElementById('stage').getBoundingClientRect()
                    for (const x of [600, 700]) for (const name of ['pointerdown', 'pointerup', 'click'])
                      view.dispatchEvent(new page.defaultView.PointerEvent(name,
                        { bubbles: true, isPrimary: true, pointerType: 'touch', clientX: r.x + x, clientY: r.y + 150 }))""")
                time.sleep(0.5)
                self.assertEqual(d["state"]()["log"], "DUCDUC")

            secret = """document.body.insertAdjacentHTML('beforeend',
                '<input type=password style="z-index:9;left:560px;top:20px;width:200px;height:200px">')
                const secret = document.body.lastChild"""
            asleep = "return document.activeElement === document.body"
            with self.subTest("protected"):
                d["content"](secret)
                time.sleep(0.3)
                self.assertNotIn("point", tap(700, 150, log=""))
                self.assertTrue(d["content"](asleep))
                self.assertTrue(look("return page.getElementById('status').matches('.warn')"))
            with self.subTest("protected after the question"):
                d["content"]("""const secret = document.querySelector('[type=password]')
                    secret.hidden = true
                    document.addEventListener('mousemove', e => e.clientX > 0 && window.setTimeout(() => (secret.hidden = false)))""")
                time.sleep(0.3)
                self.assertIn("point", tap(700, 150, log=""))
                self.assertTrue(d["content"](asleep))

            d["content"]("""document.body.innerHTML = '<iframe style="left:40px;top:10px;border:0;width:1000px;height:600px"></iframe>'
                document.querySelector('iframe').src = arguments[0]""", cross)
            for _ in range(100):
                if d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0).get("drags"):
                    break
                time.sleep(0.05)
            time.sleep(0.5)
            for name, x, v in [("canvas", 700, 150), ("map", 200, 150)]:
                with self.subTest(name, frame=True):
                    tap(40 + x, 10 + v, frame=True)

    def test_no_tap(self):
        """The end of a drag or a scroll and a gesture with two fingers click nothing."""
        down, up = "pointerDown", "pointerUp"
        with self.drags() as d, self.shown(d) as (look, drag):
            def clear():
                d["content"]("window.eval('state').log = ''")

            clear()
            drag((200, 150), (180, 140), (200, 150), kind="touch", wait_for="end")
            self.assertEqual(d["state"]()["log"], "DU")
            for name, first, beside in [
                ("the second on a canvas", (900, 600), [None, None, (700, 150), down, up]),
                ("the second on a link", (900, 600), [None, None, (60, 352), down, up]),
                ("the first on a canvas", (700, 150), [None, None, (900, 600), down, up]),
                ("the second lifts last", (700, 150), [None, None, (900, 600), down, None, None, None, up]),
            ]:
                with self.subTest(name):
                    clear()
                    drag(first, first, first, first, kind="touch", ms=60, beside=beside)
                    self.assertEqual(d["state"]()["log"], "")
            drag((700, 150), kind="touch", ms=0)
            self.assertEqual(d["state"]()["log"], "DUC")

            d["content"]("document.body.style.cssText = 'height:9000px; overflow:visible'")
            time.sleep(0.5)
            # The page still glides when the finger lands, on the empty page, a link and a canvas.
            for x, v in [(900, 600), (60, 352), (700, 150)]:
                with self.subTest("a scroll", x=x):
                    look("page.getElementById('view').scrollTop = 0")
                    time.sleep(0.5)
                    clear()
                    look("""const view = page.getElementById('view')
                        const glide = page.defaultView.setInterval(() => (view.scrollTop += 1), 10)
                        view.addEventListener('pointerdown', () => page.defaultView.clearInterval(glide), { once: true })""")
                    time.sleep(0.2)
                    drag((x, v), kind="touch", ms=0)
                    self.assertGreater(look("return page.getElementById('view').scrollTop"), 0)
                    self.assertEqual(d["state"]()["log"], "")
            drag((900, 600), kind="touch", ms=0)
            self.assertEqual(d["state"]()["log"], "DUC")

    def test_tap_older_worker(self):
        """With a worker that doesn't announce taps, a finger reaches only what the view lists."""
        with self.drags() as d, self.shown(d, strip=("taps",)) as (_, drag):
            d["content"]("window.eval('state').log = ''")
            drag((700, 150), kind="touch", ms=0)
            self.assertEqual(d["state"]()["log"], "")
            drag((60, 352), kind="touch", ms=0)
            self.assertEqual(d["state"]()["log"], "DUC")

    def test_refused_heartbeat(self):
        """A viewer whose reports are refused ends its drag and falls silent."""
        refuse = set()
        with self.drags() as d, self.shown(d, refuse=refuse) as (look, drag):
            drag((200, 150), (180, 150), (170, 150), lift=False)
            self.assertEqual(d["state"]()["log"], "D")
            refuse.add("move")
            d["released"](2)
            time.sleep(0.5)
            self.assertFalse([1 for op, _, _ in drag((170, 150)) if op == "grab"])
            time.sleep(1.5)
            refuse.clear()
            before = d["state"]()["map"][0]
            drag((200, 150), (180, 150), (160, 150), wait_for="end")
            self.assertEqual(d["state"]()["map"][0], before - 40)

    def test_frame_goes_away(self):
        """A frame that the page removes during a drag gets at most one release, and nothing goes on for it."""
        page = (Path(__file__).parent / "drag.html").read_text()
        with self.drags() as d:
            def press():
                d["content"]("""document.body.innerHTML = '<iframe style="border:0;width:900px;height:600px"></iframe>'
                    document.querySelector('iframe').srcdoc = arguments[0]""", page)
                for _ in range(100):
                    if d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0)["drags"]:
                        break
                    time.sleep(0.05)
                hold = next(d["holds"])
                self.assertTrue(d["grab"]("start", hold, y=0, x=350, v=90, endX=360, endY=90)["taken"])
                return hold

            with self.subTest("hidden, then removed"):
                # Hidden first, so that Firefox takes no input for it any more.
                hold = press()
                d["content"]("""const { held } = this.state, { release } = held
                    const tries = (window.parent.tries = [])
                    held.release = () => (tries.push(1), release())""", frame=True)
                d["grab"]("move", hold, x=370, v=90)
                d["content"]("const frame = document.querySelector('iframe'); frame.hidden = true; frame.offsetTop; frame.remove()")
                time.sleep(0.3)
                before = d["content"]("return window.tries.length")
                time.sleep(4)
                self.assertEqual(d["content"]("return window.tries.length"), before)

            with self.subTest("removed by its own mouseup"):
                hold = press()
                d["content"]("window.eval('window.ups = 0')")
                d["content"]("window.eval(`const page = parent; addEventListener('mouseup', () => { page.ups++; frameElement?.remove() }, true)`)", frame=True)
                d["grab"]("end", hold, x=370, v=90)
                time.sleep(0.3)
                self.assertEqual(d["content"]("return window.eval('ups')"), 1)
                self.assertTrue(d["content"]("return !document.querySelector('iframe')"))
                press()

    def test_drag_with_older_parts(self):
        """With an older worker or an older broker a drag selects text as before."""
        for older in (dict(strip=("grabs",)), dict(refuse=("grab",))):
            with self.subTest(**older), self.drags() as d, self.shown(d, **older) as (look, drag):
                for ms in (600, 0):
                    log = drag((21, 272), (60, 272), (111, 272), ms=ms)
                    selected = [reply for op, _, reply in log if op == "drag"]
                    self.assertEqual(len(selected), 1)
                    self.assertIn("An ordinary", selected[0]["selection"])
                    if ms:
                        self.assertIn("range", {op for op, _, _ in log})
                        self.assertLess(sum(op == "grab" for op, _, _ in log), 8)
                self.assertFalse([1 for op, _, _ in log if op == "grab"])
                # Nothing keeps a finger from scrolling.
                self.assertEqual(look("return page.querySelectorAll('#fingers i').length"), 0)
                drag((200, 150), (260, 170))
                self.assertEqual(d["state"]()["map"], [0, 0])

    def test_drag_ends_beside_a_question(self):
        """A takeover while the page waits for an answer must neither block Firefox nor leave the button down."""
        with self.drags() as d:
            d["content"]("window.eval(`window.ask = () => { window.ask = null; setTimeout(() => alert('?'), 50) }`)")
            other = d["call"]("open", url=self.url, **{"as": d["agent"]("host", "other")})["tab"]
            d["grab"]("start", next(d["holds"]), y=0, x=350, v=90, endX=360, endY=90)
            time.sleep(0.3)
            phone = dict(role="owner", peer="phone")
            began = time.monotonic()
            held = d["call"]("control", tab=d["tab"], controller="owner", **{"as": phone})
            self.assertNotIn("refused", d["command"](d["owner"], other, op="attach"))
            self.assertLess(time.monotonic() - began, 3)
            asked = d["command"](phone, d["tab"], op="attach", room=dict(width=1280, height=800, density=2))
            answer = dict(op="dialog", rev=d["view"]["rev"], id=asked["dialog"]["id"], accept=True, frame=0)
            d["command"](phone, d["tab"], held["record"]["generation"], **answer)
            d["released"]()

    def test_drag_survives_other_commands(self):
        """Neither a stray command, nor another size, nor a hidden frame may leave the button down."""
        with self.drags() as d:
            press = dict(y=0, x=350, v=90, endX=360, endY=90)
            # The refusal belongs to another drag. This one still ends with a takeover.
            self.assertTrue(d["grab"]("start", next(d["holds"]), **press)["taken"])
            self.assertEqual(d["grab"]("move", 999, x=5, v=5)["refused"], "hold")
            self.assertEqual(d["state"]()["log"], "D")
            again = d["call"]("control", tab=d["tab"], controller="owner", **{"as": d["owner"]})
            d["released"]()
            now = dict(generation=again["record"]["generation"])

            d["content"]("window.eval('state').log = ''; document.getElementById('knob').style.left = ''")
            hold, other = next(d["holds"]), dict(d["owner"], view="two")
            shape = d["view"]["shape"]
            self.assertTrue(d["grab"]("start", hold, shape=shape, **press, **now)["taken"])
            size = d["command"](other, d["tab"], op="attach", room=dict(width=1000, height=700, density=2))
            self.assertNotEqual(size["shape"], shape)
            self.assertNotIn("refused", d["grab"]("end", hold, shape=shape, x=380, v=90, **now))
            d["released"]()

            page = (Path(__file__).parent / "drag.html").read_text()
            for source, value in [("src", self.site("www.two.test") + "drag"), ("srcdoc", page)]:
                with self.subTest(source):
                    d["content"]("""document.body.innerHTML = '<iframe style="border:0;width:900px;height:600px"></iframe>'
                        document.querySelector('iframe')[arguments[0]] = arguments[1]""", source, value)
                    for _ in range(100):
                        if d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0)["drags"]:
                            break
                        time.sleep(0.05)
                    hold = next(d["holds"])
                    self.assertTrue(d["grab"]("start", hold, **press, **now)["taken"])
                    self.assertEqual(d["grab"]("cancel", 999, **now)["refused"], "hold")
                    self.assertEqual(d["state"](True)["log"], "D")
                    d["content"]("document.querySelector('iframe').hidden = true")
                    d["command"](d["owner"], d["tab"], op="sync", rev=d["view"]["rev"], y=0, frame=0)
                    d["grab"]("end", hold, x=380, v=90, **now)
                    # Firefox gives a hidden frame of the same site no input at all.
                    d["content"]("document.querySelector('iframe').hidden = false")
                    d["released"](4, frame=True)
                    self.assertFalse(d["home"].pages[d["tab"]].viewers["desktop", "one"].tab.gecko.grabbed)

    def test_private_drag(self):
        """Private control drags as well, turning it on ends a drag, and a page that goes away lets go."""
        with self.drags(private=True) as d:
            start, end = d["drag"](200, 150, 60, 30)
            self.assertTrue(start["taken"])
            self.assertEqual((d["state"]()["map"], end["outcome"]), ([60, 30], "done"))
            hold = next(d["holds"])
            press = dict(y=0, x=350, v=90, endX=360, endY=90)
            self.assertTrue(d["grab"]("start", hold, **press)["taken"])
            again = d["call"]("control", tab=d["tab"], controller="owner", private=True, **{"as": d["owner"]})
            self.assertTrue(d["state"]()["log"].endswith("DU"))
            generation = again["record"]["generation"]
            start = dict(op="grab", step="start", hold=hold + 1, rev=d["view"]["rev"], **press)
            self.assertTrue(d["command"](d["owner"], d["tab"], generation, **start)["taken"])
            d["content"]("addEventListener('mouseup', () => sessionStorage.up = 1, true); location.reload()")
            late = time.monotonic() + 3
            while not d["content"]("return sessionStorage.up") and time.monotonic() < late:
                time.sleep(0.05)
            self.assertEqual(d["content"]("return sessionStorage.up"), "1")

    def test_gallery_select_and_download(self):
        """An agent must select unnamed photos across a virtual cross-origin grid with click modifiers and download the ZIP."""
        other = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        threading.Thread(target=other.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(other.shutdown)
        cross = f"http://127.0.0.1:{other.server_port}/gallery"
        with (
            patch.object(gecko, "address", lambda url: url if url == cross else self.only_fixture(url)),
            self.broker() as (home, call, agent, command),
        ):
            who = agent("host", "gallery")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            home.browser.content("""
                const [src, done] = arguments
                document.body.replaceChildren()
                const f = document.createElement('iframe')
                f.style.cssText = 'position:absolute;left:40px;top:30px;width:500px;height:360px;border:0'
                f.onload = () => done(true)
                f.src = src
                document.body.append(f)
            """, cross, async_=True)

            def inspect(**extra):
                return command(who, tab, 1, op="inspect", **extra)

            def click(scene, target, **mods):
                reply = command(
                    who, tab, 1, op="point", rev=scene["rev"], y=scene["y"], frame=0,
                    metadataOnly=True, id=target["id"], x=target["x"], v=target["v"], **mods,
                )
                self.assertNotIn("refused", reply)
                return reply

            scene = inspect()
            self.assertTrue(scene["clickModifiers"])
            tiles = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            self.assertGreaterEqual(len(tiles), 8)
            # Coordinates in the unnamed grid item label must match the top-level viewport.
            self.assertEqual(tiles[0]["name"], f'Grid item ({tiles[0]["x"]}, {tiles[0]["v"]})')
            self.assertGreater(tiles[0]["x"], 40)
            self.assertGreater(tiles[0]["v"], 70)

            # Select 5 photos: plain click #1, Shift-click #4 (1..4), Ctrl-click #6.
            click(scene, tiles[0])
            scene = inspect()
            tiles = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            click(scene, tiles[3], shift=True)
            scene = inspect()
            tiles = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            click(scene, tiles[5], ctrl=True)
            scene = inspect()
            tiles = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            self.assertEqual([i for i, t in enumerate(tiles) if t.get("selected")], [0, 1, 2, 3, 5])

            # Scroll the virtual grid down by 450px (5 rows = 20 photos) and add 2 more with Ctrl-click.
            self.assertGreater(
                command(
                    who, tab, 1, op="wheel", rev=scene["rev"], y=scene["y"], frame=0,
                    metadataOnly=True, id=tiles[0]["id"], x=tiles[0]["x"], v=tiles[0]["v"], deltaY=450,
                )["inner"],
                0,
            )
            scene = inspect()
            scrolled = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            self.assertFalse(any(t.get("selected") for t in scrolled))
            click(scene, scrolled[0], ctrl=True)
            scene = inspect()
            scrolled = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            click(scene, scrolled[3], ctrl=True)
            scene = inspect()
            scrolled = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
            self.assertEqual([i for i, t in enumerate(scrolled) if t.get("selected")], [0, 3])

            # Open "More download options" menu and click "Unmodified originals".
            more = next(c for c in scene["controls"] if c["name"] == "More download options")
            click(scene, more)
            scene = inspect()
            orig = next(c for c in scene["controls"] if c["name"] == "Unmodified originals")
            click(scene, orig)

            deadline = time.monotonic() + 5
            while not (downloads := inspect(includeDownloads=True)["downloads"]):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            item, = downloads
            self.assertEqual(item["fileName"], "originals.zip")
            self.assertNotIn("refused", command(who, tab, 1, op="download", download=item["id"], offset=0))
            with zipfile.ZipFile(io.BytesIO(self.data)) as z:
                names = z.namelist()
                self.assertEqual(len(names), 7)
                self.assertEqual(names[:5], ["photo-01.jpg", "photo-02.jpg", "photo-03.jpg", "photo-04.jpg", "photo-06.jpg"])
                self.assertEqual(names[5:], ["photo-21.jpg", "photo-24.jpg"])
                for name in names:
                    num = int(name.split("-")[1].split(".")[0])
                    self.assertEqual(z.read(name), f"original-{num:02d}".encode())

    def test_slow_page(self):
        """A site that does not answer must not hold other tabs or its own takeover, and a response without a page must keep the current one."""
        with self.broker() as (_, call, agent, command):
            who = agent("host", "a")
            owner = {"role": "owner", "peer": "phone"}
            tab = call("open", url=self.url, **{"as": who})["tab"]
            slow = self.send("open", url=self.url + "slow", **{"as": who})
            self.assertTrue(Site.asked.wait(10))
            start = time.monotonic()
            self.assertEqual(command(who, tab, op="inspect")["title"], "Fixture")
            call("control", tab=tab, controller="owner", **{"as": owner})
            (row,) = [t for t in call("catalog")["catalog"]["tabs"] if t["state"] == "opening"]
            taken = call("control", tab=row["tab"], controller="owner", **{"as": owner})
            self.assertEqual(taken["record"]["generation"], 2)
            self.assertLess(time.monotonic() - start, 3)
            Site.answer.set()
            opened = self.receive(slow)
            self.assertEqual((opened["outcome"], opened["record"]["title"]), ("done", "Fixture"))
            go = dict(op="go", url=self.url + "empty", metadataOnly=True)
            kept = command(owner, tab, 2, **go)
            self.assertEqual((kept["outcome"], kept["url"]), ("done", self.url))

    def test_webgl_state(self):
        """An agent must learn that pages cannot use WebGL here, also if that turns out late, and nobody else, and nobody if they can."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            owner = dict(role="owner", peer="desktop")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            file = self.state / "driver"
            for state, result, age, process, works in (
                (None, None, 0, 1, False),
                (file, None, 0, 1, False),
                (file, "?", 99, 1, True),
                (file, "?", 99, None, False),
                (file, "", 0, 1, True),
                (file, "", 9, 1, False),
                (file, "0", 0, 1, False),
                (file, "1", 99, 1, True),
                (file, "1", 99, None, False),
            ):
                with self.subTest(state=bool(state), result=result, age=age, process=process):
                    home.browser.driver_state = state
                    home.browser.graphics_process = lambda process=process: process
                    if result is not None:
                        file.write_text(result)
                        os.utime(file, (time.time() - age,) * 2)
                    for op in ("inspect", "snapshot"):
                        self.assertNotIn("errors", command(owner, tab, op=op))
                        errors = command(who, tab, op=op).get("errors", [])
                        self.assertEqual([e["text"] for e in errors], [] if works else [service.NO_WEBGL])
                        for error in errors:
                            self.assertEqual(error["level"], "warn")
                            self.assertRegex(error["timestamp"], r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                    self.assertIs(home.admit({"action": "status"})["webgl"], works)

    def test_waiting_view(self):
        """A quiet view must get a page's changes by itself, in order and from a background tab, until another device goes private."""
        with self.broker() as (home, call, agent, command):
            opened = call("open", url=self.url, **{"as": agent("host", "a")})
            tab, owner = opened["tab"], dict(role="owner", peer="desktop")
            call("control", tab=tab, controller="owner", **{"as": owner})
            view = command(owner, tab, op="attach")
            self.assertTrue(view["push"])
            sync = dict(op="sync", rev=view["rev"], y=0, chain=True, wait=8000)
            while not (r := command(owner, tab, **dict(sync, frame=view["frame"], wait=0))).get("unchanged"):
                view["frame"] = r["frame"]
            # Opening another tab puts this one in the background.
            other = call("open", url=self.url, **{"as": agent("host", "b")})["tab"]

            def ask():
                return self.send(
                    "command", tab=tab, command=dict(sync, frame=view["frame"]), **{"as": owner}
                )

            first, second = ask(), ask()
            time.sleep(1.5)
            page = home.pages[tab]
            with home.lock:
                select(home.browser, page.handle, page.id, focus=False)
                self.assertFalse(home.browser.content("return document.hidden"))
            for color in ("red", "blue"):
                with home.lock:
                    select(home.browser, page.handle, page.id, focus=False)
                    home.browser.content("document.body.style.background=arguments[0]", color)
                changed = self.receive(first)
                self.assertEqual((changed["base"], changed["on"]), ("frame", view["frame"]))
                self.assertTrue(self.data)
                view["frame"], first = changed["frame"], second
            self.assertIs(home.selected, home.pages[other])
            # A question paints nothing. The viewer must hear about it as well.
            waiting = ask()
            with home.lock:
                select(home.browser, page.handle, page.id, focus=False)
                home.browser.content("setTimeout(() => confirm('Sure?')); return true")
            self.assertEqual(self.receive(waiting)["dialog"]["message"], "Sure?")
            last = ask()
            phone = dict(role="owner", peer="phone")
            call("control", tab=tab, controller="owner", private=True, **{"as": phone})
            self.assertIn(self.receive(last)["refused"], ("private", "controller"))

    def wait_for_view(self, home, rid):
        # A sync already in flight could pick up the change without a paint notification.
        deadline = time.monotonic() + 4
        while True:
            with home.guard:
                for job in home.waiting:
                    if job.rid == rid and job.started is not None:
                        return job.until
            self.assertLess(time.monotonic(), deadline, "sync did not park")
            time.sleep(0.02)

    def test_drawing(self):
        """A viewer must see at once what a page only draws on a canvas, also in a frame from another site, and a still canvas must cost no picture."""
        captures = []
        capture = gecko.Gecko.capture
        if not CHECK_LATENCY:
            # Put the fallback poll beyond the request deadline. Only a paint can wake it.
            self.enterContext(patch.object(service, "LOOK_SECONDS", 10))

        def counted(*args, **params):
            captures.append(time.monotonic())
            return capture(*args, **params)

        self.enterContext(patch.object(gecko.Gecko, "capture", counted))
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        owner = dict(role="owner", peer="desktop")
        top, other = self.site("app.one.test") + "drawing", self.site("www.two.test") + "drawing"
        with self.broker() as (home, call, agent, command):
            for place, url in (("page", top), ("same site", top + "?frame=/drawing"), ("other site", top + "?frame=" + other)):
                with self.subTest(place):
                    tab = call("open", url=url, **{"as": agent("host", place)})["tab"]
                    call("control", tab=tab, controller="owner", **{"as": owner})
                    view = command(owner, tab, op="attach")
                    page = home.pages[tab]

                    def ask(wait=8000):
                        sync = dict(op="sync", rev=view["rev"], y=0, frame=view["frame"], chain=True, wait=wait)
                        return self.send("command", tab=tab, command=sync, **{"as": owner})

                    def settle():
                        time.sleep(0.3)
                        while not (reply := self.receive(ask(0))).get("unchanged"):
                            view.update(reply)

                    settle()
                    waiting = ask()
                    before = len(captures)
                    time.sleep(1.5)
                    self.assertEqual(len(captures), before)
                    delays = []
                    for i in range(3):
                        deadline = self.wait_for_view(home, waiting)
                        time.sleep(0.2 * i)
                        with home.lock:
                            select(home.browser, page.handle, page.id, focus=False)
                            home.browser.content(f"window.wrappedJSObject.{'draw()' if place == 'page' else 'tell(`draw`)'}")
                        start = time.monotonic()
                        reply = self.receive(waiting)
                        self.assertLess(time.monotonic(), deadline)
                        delays.append(time.monotonic() - start)
                        self.assertTrue(reply["patches"])
                        view.update(reply)
                        settle()
                        waiting = ask()
                    if CHECK_LATENCY:
                        self.assertLess(sorted(delays)[1], 0.25, delays)

                    # The page draws a moment after the click. Its reply cannot show that.
                    deadline = self.wait_for_view(home, waiting)
                    generation = home.records[tab]["generation"]
                    x, v = 40, 40 if place == "page" else 240
                    target = next(b[0] for b in view["boxes"] if b[1] <= x < b[1] + b[3] and b[2] <= v < b[2] + b[4])
                    clicked = command(
                        owner, tab, generation, op="point", frame=view["frame"], rev=view["rev"], id=target, x=x, v=v, y=0
                    )
                    self.assertNotIn("refused", clicked)
                    start = time.monotonic()
                    view.update(clicked)
                    shown = self.receive(waiting)
                    if not shown.get("patches"):
                        deadline = time.monotonic() + 8
                        shown = self.receive(ask())
                    self.assertLess(time.monotonic(), deadline)
                    self.assertTrue(shown.get("patches"))
                    if CHECK_LATENCY:
                        self.assertLess(time.monotonic() - start, 0.75)

    @contextmanager
    def watching(self, url):
        """A person's view of one page, with functions to run a script in it, to settle, and to time the next picture."""
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        owner = {"as": dict(role="owner", peer="desktop")}
        with self.broker() as (home, call, agent, command):
            tab = call("open", url=url, **{"as": agent("host", "a")})["tab"]
            generation = call("control", tab=tab, controller="owner", **owner)["record"]["generation"]
            page = home.pages[tab]
            view = command(owner["as"], tab, op="attach")

            def run(script):
                with home.lock:
                    select(home.browser, page.handle, page.id, focus=False)
                    home.browser.content(script)

            def act(op, **params):
                reply = command(owner["as"], tab, generation, op=op, rev=view["rev"], **params)
                self.assertNotIn("refused", reply)
                return reply

            def ask(wait):
                q = dict(op="sync", rev=view["rev"], y=0, frame=view["frame"], chain=True, wait=wait)
                return self.send("command", tab=tab, command=q, **owner)

            def settle():
                time.sleep(0.5)
                while not (reply := self.receive(ask(0))).get("unchanged"):
                    view.update(reply)

            def shows(script):
                """The seconds until a view that waits gets the change."""
                settle()
                waiting = ask(4000)
                deadline = self.wait_for_view(home, waiting)
                run(script)
                start = time.monotonic()
                reply = self.receive(waiting)
                self.assertLess(time.monotonic(), deadline, script)
                self.assertTrue(reply.get("patches"), script)
                view.update(reply)
                return time.monotonic() - start

            yield view, run, act, ask, settle, shows

    def test_changes_after_navigation(self):
        """Canvas and ordinary changes must keep showing at once after a reload, a link and Back, at the top and in a frame from another site."""
        url = self.site("app.one.test") + "drawing?frame=" + self.site("www.two.test") + "drawing"
        scripts = [f"window.wrappedJSObject.{s}" for s in ("draw()", "write()", "tell('draw')", "tell('write')")]
        again = "const f = document.querySelector('iframe'); f.src = f.src"
        if not CHECK_LATENCY:
            self.enterContext(patch.object(service, "LOOK_SECONDS", 10))
        with self.watching(url) as (view, run, act, _, _, shows):
            for step in ("reload", "go", "back", "frame"):
                if step == "frame":
                    run(again)
                else:
                    view.update(act(step, **({"url": url + "?2"} if step == "go" else {})))
                delays = {s: shows(s) for s in scripts}
                if CHECK_LATENCY:
                    self.assertLess(max(delays.values()), 0.5, (step, delays))

    def test_strip_keeps_change(self):
        """A strip fetched ahead must not make a view miss what changed meanwhile in a visible frame from another site."""
        url = self.site("app.one.test") + "drawing?frame=" + self.site("www.two.test") + "drawing"
        with self.watching(url) as (view, run, act, ask, settle, _):
            for _ in range(3):
                settle()
                run("window.wrappedJSObject.tell('draw')")
                time.sleep(0.4)
                self.assertTrue(act("strip", y=800, frame=view["frame"])["strip"])
                reply = self.receive(ask(0))
                self.assertTrue(reply.get("patches"))
                view.update(reply)

    def test_endless_canvas(self):
        """A canvas that never stops must keep showing, no slower than the stream limit asks, however many requests its viewer keeps open."""
        for requests in (1, 2):
            with self.subTest(requests), self.watching(self.site("app.one.test") + "drawing?noise") as (view, _, _, ask, _, _):
                waiting = [ask(8000) for _ in range(requests)]
                end = time.monotonic() + 8
                last, gaps, size = time.monotonic(), [], 0
                while time.monotonic() < end:
                    reply = self.receive(waiting.pop(0))
                    if reply.get("patches"):
                        view.update(reply)
                        size = max(size, len(self.data))
                        gaps.append(time.monotonic() - last)
                        last = time.monotonic()
                    time.sleep(0.04)
                    waiting.append(ask(8000))
                self.assertGreater(size, 2_000_000)
                # One picture can follow another at once. Then both have to be paid for.
                self.assertLess(max(gaps), 2 * size / service.STREAM_BYTES + 0.7, gaps)

    def test_service(self):
        """One broker must drive real tabs: containers per host and thread, agent input, owner takeover with pixels and close."""
        with self.broker() as (_, call, agent, command):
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
            view = command(owner, tab, op="attach")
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

    def test_personal(self):
        """A personal page must keep its document and storage through an invitation, keep its windows from the agent, and leave nothing behind once closed."""
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            owner = {"role": "owner", "peer": "phone"}
            mine = {"as": owner}
            call("settings", scope="shared", revision=0, **mine)
            shared = call("open", url=self.url, **{"as": who})["tab"]

            def page(tab, code):
                with home.lock:
                    select(home.browser, home.pages[tab].handle, home.pages[tab].id)
                    return home.browser.content("return window.wrappedJSObject.eval(arguments[0])", code)

            def tabs():
                return {r["tab"]: r for r in call("catalog")["catalog"]["tabs"]}

            def containers():
                with home.lock:
                    return home.browser.window(
                        """return w.ContextualIdentityService.getPublicIdentities().map(x => x.name)
                            .filter(x => x?.startsWith("remote-tabs-personal-")).length"""
                    )

            def cookies():
                with home.lock:
                    return home.browser.window("return Services.cookies.cookies.filter(c => c.name === 'mine').length")

            page(shared, "localStorage.n = 5; 0")
            tab = call("personal", ref="open", url=self.url, **mine)["tab"]
            view = command(owner, tab, op="attach")
            self.assertIn("Count 0", view["text"])
            self.assertEqual((view["loginScope"], view["record"]["partition"]), ("thread", "thread"))
            document = "document.querySelector('input,textarea').value"
            page(tab, "document.cookie = 'mine=1'; window.kept = 7; " + document + " = 'Half a sentence'; scrollTo(0, 300); 0")
            self.assertEqual(command(who, tab, op="inspect")["refused"], "expired")

            target = dict(peer="host", environment="env", thread="a")
            invite = lambda generation, to: call("invite", tab=tab, generation=generation, target=to, **mine)
            self.assertEqual(invite(1, target)["record"]["generation"], 2)
            self.assertEqual(command(who, tab, op="inspect")["y"], 300)
            call("control", tab=tab, controller="executor", generation=2, **mine)
            page(tab, """scrollTo(0, 0); document.body.insertAdjacentHTML('afterbegin', '<button id=w>Window</button>')
                document.getElementById('w').onclick = () => window.open('/frame'); 0""")
            scene = command(who, tab, op="inspect")
            button = next(x for x in scene["controls"] if x["name"] == "Window")
            click = dict(op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True)
            reply = command(who, tab, 3, **click, **{k: button[k] for k in ("x", "v", "id")})
            self.assertEqual(reply["outcome"], "done", reply)
            until = time.monotonic() + 5
            while not (new := tabs().keys() - {tab, shared}) and time.monotonic() < until:
                time.sleep(0.05)
            (popup,) = new
            record = tabs()[popup]
            self.assertEqual(
                [record[k] for k in ("peer", "controller", "owner", "opener", "personal")],
                ["@personal", "owner", "phone", tab, True],
            )
            self.assertEqual(command(who, popup, op="inspect")["refused"], "expired")
            self.assertEqual(page(popup, "document.cookie"), "mine=1")

            record = invite(3, None)["record"]
            self.assertEqual((record["controller"], record["owner"], record["peer"]), ("owner", "phone", "@personal"))
            self.assertEqual(command(who, tab, op="inspect")["refused"], "expired")
            self.assertEqual(page(tab, "[kept, " + document + "].join()"), "7,Half a sentence")

            # Text that only the page knows keeps it in Firefox. Without any it can go and come back.
            def sleep(on):
                home.pages[on].recheck = "asked"
                home.sleep(service.Job(service.Nobody, None, "sleep", on, page=home.pages[on]))
                return home.pages[on].handle is None

            while tabs()[popup]["state"] != "live" and time.monotonic() < until + 10:
                time.sleep(0.05)
            self.assertTrue(sleep(popup))
            self.assertIn(popup, tabs())
            again = command(owner, popup, op="attach")
            self.assertEqual((again["url"], again["reset"]), (self.url + "frame", True))
            self.assertEqual(page(popup, "document.cookie"), "mine=1")
            page(tab, "setTimeout(() => confirm('Leave?'), 0); 0")
            time.sleep(0.3)
            self.assertFalse(sleep(tab))

            # The storage goes with the last page that uses it.
            self.assertEqual((containers(), cookies()), (1, 1))
            call("close", tab=tab, **mine)
            self.assertEqual((containers(), cookies()), (1, 1))
            call("close", tab=popup, **mine)
            until = time.monotonic() + 5
            while cookies() and time.monotonic() < until:
                time.sleep(0.05)
            self.assertEqual((containers(), cookies()), (0, 0))
            self.assertEqual(page(shared, "localStorage.n"), "5")

    def test_kept_sign_ins(self):
        """A sign-in must reach every thread only after the person chose to keep it, survive a restart, and end for one site or all without touching a thread's own logins."""
        one, two = self.site("app.one.test"), self.site("www.two.test")
        owner = dict(role="owner", peer="desktop")
        kept = lambda call: call("signins", **{"as": owner})["sites"]

        def title(command, who, tab, expected):
            for _ in range(100):
                scene = command(who, tab, op="inspect")
                if scene.get("title") == expected:
                    return scene
                time.sleep(0.05)
            self.fail(f"Expected {expected}, got {scene}")

        with self.broker() as (_, call, agent, command):
            first, second = agent("host", "a"), agent("host", "b")
            for op in ("signins", "signout", "signoutall"):
                self.assertEqual(call(op, site="one.test", **{"as": first})["refused"], "request")
            # A thread's own login stays there and is not listed.
            own = call("open", url=two + "sign-in", **{"as": first})["tab"]
            self.assertEqual(kept(call), [])

            # The page was open before the choice. It moves without leaving the person's private control.
            tab = call("open", url=one + "account", **{"as": first})["tab"]
            self.assertEqual(call("stay", tab=tab, generation=1, **{"as": owner})["refused"], "controller")
            self.assertEqual(call("stay", tab=tab, generation=1, **{"as": first})["refused"], "request")
            sized = command(first, tab, 1, op="resize", width=700, height=500)
            self.assertEqual(sized["size"][:2], [700, 500])
            call("control", tab=tab, controller="owner", private=True, generation=1, **{"as": owner})
            reply = call("stay", tab=tab, generation=2, **{"as": owner})
            record = reply["record"]
            self.assertEqual(
                [record[k] for k in ("partition", "controller", "owner", "private", "generation")],
                ["shared", "owner", "desktop", True, 3],
            )
            self.assertEqual(reply["settings"]["scope"], "shared")
            self.assertEqual(command(first, tab, op="inspect")["refused"], "private")
            self.assertEqual(command(owner, tab, op="attach", room=ROOM)["size"], sized["size"])
            title(command, owner, tab, "Signed out")
            command(owner, tab, 3, op="go", url=one + "sign-in")
            self.assertEqual(kept(call), ["one.test"])
            other = call("open", url=one + "account", **{"as": second})
            self.assertEqual(other["title"], "Signed in")

        with self.broker() as (_, call, agent, command):
            first, second = agent("host", "a"), agent("host", "b")
            here = call("open", url=one + "account", **{"as": second})
            self.assertEqual(here["title"], "Signed in")
            there = call("open", url=two + "sign-in", **{"as": first})["tab"]
            self.assertEqual(kept(call), ["one.test", "two.test"])
            # Somebody watching must not be left with the signed-in picture.
            sized = command(second, here["tab"], 1, op="resize", width=700, height=500)
            view = command(owner, here["tab"], op="attach", room=ROOM)
            seen = {k: view[k] for k in ("rev", "y", "frame")}
            sync = dict(op="sync", wait=8000, **seen)
            watching = self.send("command", tab=here["tab"], command=sync, **{"as": owner})
            self.assertEqual(call("signout", site="one.test", **{"as": owner})["sites"], ["two.test"])
            shown = self.receive(watching)
            self.assertEqual((shown.get("reset"), shown.get("title")), (True, "Signed out"))
            self.assertEqual(shown["size"], sized["size"])
            self.assertEqual(command(first, there, op="inspect")["title"], "Signed in")
            command(first, there, 1, op="go", url=two + "account", metadataOnly=True)
            self.assertEqual(call("signoutall", **{"as": owner})["sites"], [])
            title(command, first, there, "Signed out")
            call("settings", scope="thread", revision=1, **{"as": owner})
            back = call("open", url=two + "account", **{"as": first})
            self.assertEqual((back["title"], back["record"]["partition"]), ("Signed in", "thread"))

    def test_sign_out_edges(self):
        """Signing out of a shared hosting domain must spare the sites under it, and a page that was loading must open again and answer whoever loaded it."""
        owner = {"as": dict(role="owner", peer="desktop")}
        with self.broker() as (_, call, agent, command):
            who = agent("host", "a")
            call("settings", scope="shared", revision=0, **owner)
            for host in ("github.io", "bob.github.io"):
                tab = call("open", url=self.site(host) + "sign-in", **{"as": who})["tab"]
                call("close", tab=tab, generation=1, **owner)
            self.assertEqual(call("signins", **owner)["sites"], ["bob.github.io", "github.io"])
            self.assertEqual(call("signout", site="github.io", **owner)["sites"], ["bob.github.io"])
            for host, title in (("github.io", "Signed out"), ("bob.github.io", "Signed in")):
                page = call("open", url=self.site(host) + "account", **{"as": who})
                self.assertEqual((host, page["title"]), (host, title))

            slow = self.site("app.one.test") + "slow"
            tab = call("open", url=self.site("app.one.test") + "sign-in", **{"as": who})["tab"]

            def interrupt(start, meanwhile=lambda: None):
                Site.asked.clear()
                Site.answer.clear()
                loading = start()
                self.assertTrue(Site.asked.wait(10))
                out = self.send("signout", site="one.test", **owner)
                meanwhile()
                self.receive(out)
                Site.answer.set()
                return self.receive(loading)

            def load(caller, generation, **q):
                return lambda: self.send("command", tab=tab, generation=generation, command=q, **caller)

            # The person takes over while the agent's page loads. The agent
            # gets a refusal, the person gets the page.
            take = dict(tab=tab, controller="owner", private=True)
            agent_go = load({"as": who}, 1, op="go", url=slow, metadataOnly=True)
            reply = interrupt(agent_go, lambda: call("control", **take, **owner))
            self.assertIn(reply["refused"], ("private", "controller"))
            view = command(owner["as"], tab, op="attach")
            self.assertEqual((view.get("url"), view["loginScope"]), (slow, "shared"))

            reply = interrupt(load(owner, 2, op="reload", rev=view["rev"]))
            self.assertEqual((reply.get("url"), reply.get("reset")), (slow, True))
            self.assertTrue(reply["frame"] and self.data)

    def test_update_keeps_unused_tabs(self):
        """An update must never drop a submitted form, a question, a file or typed text, and must return other tabs to their address and storage."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        Site.posts.clear()
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            tab = call("open", url=self.url, **{"as": who})["tab"]
            page = home.pages[tab]
            size = command(who, tab, 1, op="resize", width=700, height=500)["size"]

            def run(script):
                with home.lock:
                    select(home.browser, page.handle, page.id)
                    return home.browser.content(script)

            def settle(done):
                until = time.monotonic() + 5
                while time.monotonic() < until:
                    with suppress(browser.BrowserError):  # The page is changing.
                        if done():
                            return
                    time.sleep(0.02)
                self.fail(look())

            def ready(expected):
                # A page takes a moment to load, ask or receive its file.
                settle(lambda: look() == expected)

            def look():
                with home.lock, suppress(browser.BrowserError):
                    return home.leave(page)

            ready(self.url)
            run("localStorage.n = 7; history.pushState(null, '', '/moved?q=1#x')")
            ready(self.url + "moved?q=1#x")

            submit = """const f = document.body.appendChild(document.createElement('form'))
                f.method = 'post'; f.action = '%s'; f.submit()"""
            run(submit % "/post")
            settle(lambda: run("return location.pathname + document.readyState") == "/postcomplete")
            ready(None)
            run(submit % "/redirect")
            ready(self.url + "sent")

            run("setTimeout(() => confirm('Leave?'), 0)")
            ready(None)
            with home.lock:
                select(home.browser, page.handle, page.id, focus=False)
                home.browser.answer(home.browser.dialog(), False)
            ready(self.url + "sent")

            run("""const a = document.body.appendChild(document.createElement('a'))
                a.download = 'a.txt'; a.href = URL.createObjectURL(new Blob(['file'])); a.click()""")

            def finished():
                with home.lock:
                    select(home.browser, page.handle, page.id)
                    return home.browser.chrome("return w.remoteTabDownloads(tab, 0).length")

            settle(finished)
            ready(None)
            listed = command(who, tab, 1, op="inspect", includeDownloads=True)
            self.assertTrue(listed.get("downloads"), listed)
            ready(self.url + "sent")

            scene = command(who, tab, op="inspect")
            field = next(x for x in scene["controls"] if x["name"] == "Draft")
            click = {k: field[k] for k in ("x", "v", "id")}
            command(who, tab, 1, op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True, **click)
            for value in ("Note", ""):
                typed = dict(op="edit", id=field["id"], value=value, start=0, end=0)
                reply = command(who, tab, 1, rev=scene["rev"], frame=0, metadataOnly=True, **typed)
                self.assertTrue(reply.get("edited"), reply)
                ready(None if value else self.url + "sent")

            call("run", peer="host", environment="env", thread="a", run=None)
            self.assertTrue(home.maintenance(dict(action="drain", unused=True))["draining"])

        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            text = command(who, tab, op="inspect")
            self.assertEqual((text["url"], text["size"]), (self.url + "sent", size))
            self.assertIn("Count 7", text["text"])
        self.assertEqual(Site.posts, ["/post", "/redirect"])

    def test_forced_update_names_what_is_lost(self):
        """A forced update must bring back every page at its address, never send a form again, name what is gone, and begin at 3:00 where the owner is."""
        Site.posts.clear()
        owner = {"role": "owner", "peer": "phone"}
        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            plain, typed, sent = [call("open", url=self.url, **{"as": who})["tab"] for _ in range(3)]
            scene = command(who, typed, op="inspect")
            field = next(x for x in scene["controls"] if x["name"] == "Draft")
            click = {k: field[k] for k in ("x", "v", "id")}
            command(who, typed, 1, op="point", rev=scene["rev"], y=scene["y"], frame=0, metadataOnly=True, **click)
            edit = dict(op="edit", id=field["id"], value="Note", start=0, end=0)
            self.assertTrue(command(who, typed, 1, rev=scene["rev"], frame=0, metadataOnly=True, **edit).get("edited"))
            page = home.pages[sent]
            with home.lock:
                select(home.browser, page.handle, page.id)
                home.browser.content("""const f = document.body.appendChild(document.createElement('form'))
                    f.method = 'post'; f.action = '/post'; f.submit()""")
            until = time.monotonic() + 5
            while command(who, sent, op="inspect").get("url") != self.url + "post" and time.monotonic() < until:
                time.sleep(0.05)
            for zone in ("Europe/Warsaw", "Asia/Kolkata", "Not/AZone"):
                home.locale, home.night = dict(home.locale, timeZone=zone), None
                home.look_ahead()
                known = zoneinfo.ZoneInfo("UTC" if zone.startswith("Not") else zone)
                night = datetime.datetime.fromtimestamp(home.night, known)
                self.assertEqual((night.hour, night.minute), (3, 0))
                self.assertTrue(0 < home.night - time.time() <= 25 * 3600)
            self.assertFalse(home.maintenance(dict(action="drain", unused=True))["draining"])
            self.assertTrue(home.maintenance(dict(action="drain", unused=True, force=True))["draining"])

        with self.broker() as (home, call, agent, command):
            who = agent("host", "a")
            for tab, url, lost in ((plain, "", None), (typed, "", "text"), (sent, "post", "page")):
                seen = command(who, tab, op="inspect")
                self.assertEqual(seen["url"], self.url + url)
                notes = [e["text"] for e in seen.get("errors", []) if e["text"] in service.LOST.values()]
                self.assertEqual(notes, [service.LOST[lost]] if lost else [])
                shown = command(owner, tab, op="attach").get("lost")
                self.assertEqual(shown and shown["what"], lost)
        self.assertEqual(Site.posts, ["/post"])

    def test_locale_and_time_zone(self):
        """Pages must see the owner's whole language list and time zone in requests, frames and workers, also after a worker restart, while open tabs keep their time zone."""

        def report(command, who, tab):
            for _ in range(100):
                title = command(who, tab, op="inspect")["title"]
                if title.startswith("{"):
                    return json.loads(title)
                time.sleep(0.05)
            self.fail("The page did not report its locale")

        def check(call, command, who, languages, header):
            Site.accept_languages.clear()
            tab = call("open", url=self.url + "locale", **{"as": who})["tab"]
            result = report(command, who, tab)
            for path, part in (("", "page"), ("-frame", "frame"), ("-worker.js", "worker")):
                self.assertEqual(Site.accept_languages["/locale" + path], header)
                got = {k: result[part][k] for k in ("langs", "tz", "winter", "summer")}
                want = dict(langs=languages, tz="Europe/Warsaw", winter=-60, summer=-120)
                self.assertEqual(got, want)

        english = (["en-US", "en", "pl"], "en-US,en;q=0.9,pl;q=0.8")
        owner = {"as": {"role": "owner", "peer": "desktop"}}
        with self.broker() as (_, call, agent, command):
            who = agent("host", "a")
            early = call("open", url=self.url + "locale", **{"as": who})["tab"]
            zone = report(command, who, early)["page"]["tz"]
            polish = dict(languages=["pl", "en-US", "en"], timeZone="Europe/Warsaw")
            for caller, change in (({"as": who}, polish), (owner, {"languages": ["a, b"]})):
                self.assertEqual(call("settings", revision=0, **change, **caller)["refused"], "request")
            self.assertEqual(call("settings", revision=0, **polish, **owner)["outcome"], "done")
            check(call, command, who, polish["languages"], "pl,en-US;q=0.9,en;q=0.8")
            command(who, early, 1, op="go", url=self.url + "locale-next", metadataOnly=True)
            self.assertEqual(report(command, who, early)["page"]["tz"], zone)
            changed = call("settings", revision=1, languages=english[0], **owner)
            self.assertEqual(changed["settings"]["timeZone"], "Europe/Warsaw")
        with self.broker() as (_, call, agent, command):
            check(call, command, agent("host", "a"), *english)
