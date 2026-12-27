# SPDX-License-Identifier: MPL-2.0
"""A field kept for the person must be the same one when they arrive, or none at all."""

import base64
import io
import json
import os
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageChops

import test_home
from remote_tabs import browser, gecko, protocol, service
from remote_tabs.home import select

STATIC = Path(service.__file__).parent / "static"
KINDS = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".html": "text/html"}
# Everything a person would notice, and everything a site could act on.
WATCH = """<script>
  log = []
  for (const type of ['focusin', 'pointerdown', 'mousedown', 'click', 'keydown', 'input', 'change', 'submit'])
    addEventListener(type, e => log.push(type), true)
</script>"""
STYLE = """<!doctype html><meta charset=utf-8><style>
  html, div { scroll-behavior: smooth } body { margin: 0 } input { width: 200px; height: 30px; box-sizing: border-box }
  .panel { height: 200px; overflow: auto } .space { height: 1500px }</style>"""
STREET = '<label>Street <input name="street" value="Long Lane 5"></label>'
FORM = STYLE + WATCH + f"""<title>Form</title><div class=space></div>
  <div class=panel><div class=space></div><form name=ship action="/post?token=1">{STREET}
  <label>City <input name=city></label><button>Send</button></form><div class=space></div></div>
  <div class=space></div>"""
SIGN_IN = STYLE + WATCH + """<title>Sign in</title><div class=space></div>
  <form><input name=user aria-label=User><input type=password value=hunter2 aria-label="Secret word"></form>
  <div class=space></div><form>""" + "<input maxlength=1 autocomplete=one-time-code style='width:30px'>" * 6 + """</form>
  <div class=space></div><iframe src="%s" style="width:500px;height:300px;border:0"></iframe>
  <div class=space></div>"""
PAY = STYLE + """<div class=space></div><input autocomplete=cc-number aria-label=Card value="4111 1111 1111 1111">
  <input autocomplete=cc-exp><label>Note <input name=note></label><div class=space></div>"""
# The application around the embedded viewer.
PARENT = """<!doctype html><style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style>
<script>
  said = []
  document.addEventListener('DOMContentLoaded', () => {
    const frame = document.createElement('iframe')
    frame.sandbox = 'allow-scripts'
    frame.src = '/embedded.html'
    frame.onload = () => {
      const { port1, port2 } = new MessageChannel()
      ask = (kept, attempt) => port1.postMessage({ type: 'reveal', kept, ...(attempt && { attempt }) })
      port1.onmessage = async ({ data }) => {
        if (data.type) return said.push(data)
        const reply = await fetch('/call', { method: 'POST', body: JSON.stringify(data.command) })
        const raw = await reply.arrayBuffer()
        port1.postMessage({ id: data.id, raw }, [raw])
      }
      frame.contentWindow.postMessage({ type: 'remote-tabs', interactive: true, reveal: true }, '*', [port2])
    }
    document.body.append(frame)
  })
</script>"""


class Site(test_home.Site):
    pages = {}
    moved = {}
    relay = None
    # The end of pages that have not arrived yet, and when each may.
    rest = {}
    # Addresses that answer only when a test lets them.
    slow = {}

    def do_GET(self):
        file = STATIC / self.path[1:]
        if self.path in self.slow:
            self.slow[self.path].wait(10)
        if self.path in self.moved:
            self.send_response(302)
            self.send_header("Location", self.moved[self.path])
            self.end_headers()
        elif self.path in self.pages:
            self.reply(self.pages[self.path].encode(), KINDS.get(file.suffix, "text/html"), *self.rest.get(self.path, ()))
        elif self.path != "/" and file.is_file():
            self.reply(file.read_bytes(), KINDS[file.suffix])
        else:
            super().do_GET()

    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        try:
            self.reply(self.relay(q), "application/octet-stream")
        except test_home.BrokerClosed:
            return

    def reply(self, body, kind, rest=b"", released=None):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body + rest)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
        if rest:
            self.wfile.flush()
            released.wait(10)
            self.wfile.write(rest)


class KeptFields(unittest.TestCase):
    only_fixture, site, broker = (
        getattr(test_home.HomeTest, name) for name in ("only_fixture", "site", "broker")
    )
    owner = {"role": "owner", "peer": "phone"}

    def setUp(self):
        with patch.object(test_home, "Site", Site):
            test_home.HomeTest.setUp(self)
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        sign_in = SIGN_IN % (self.site("app.one.test") + "pay")
        pages = {"/form": FORM, "/sign-in": sign_in, "/pay": PAY, "/parent": PARENT}
        self.enterContext(patch.object(Site, "pages", pages))

    def start(self, home, call, agent, command, path):
        self.home, self.call, self.command = home, call, command
        self.agent = agent("host", "a")
        self.tab = call("open", url=self.url + path, **{"as": self.agent})["tab"]
        self.generation = 1
        # A frame that is still arriving makes a search uncertain.
        self.settle("document.readyState === 'complete'")

    def control(self, who="owner", **params):
        reply = self.call("control", tab=self.tab, controller=who, **{"as": self.owner}, **params)
        self.generation = reply["record"]["generation"]

    def page(self, script, *args):
        with self.home.lock:
            page = self.home.pages[self.tab]
            select(self.home.browser, page.handle, page.id)
            return self.home.browser.content(script, *args)

    def load(self, action, url=None):
        with self.home.lock:
            page = self.home.pages[self.tab]
            select(self.home.browser, page.handle, page.id)
            self.home.browser.navigate(action, url)
        self.settle("document.readyState === 'complete'")

    def settle(self, expr):
        until = time.monotonic() + 10
        while not self.page("return " + expr):
            self.assertLess(time.monotonic(), until, expr)
            time.sleep(0.03)

    def act(self, op, **q):
        return self.command(self.agent, self.tab, self.generation, op=op, **q)

    def keep(self, name):
        scene = self.act("inspect")
        target = next(c for c in scene["controls"] if c["name"] == name)
        reply = self.act("keep", id=target["id"], rev=scene["rev"], y=scene["y"])
        self.assertIn("kept", reply)
        return reply

    def reveal(self, kept, **q):
        q = dict(metadataOnly=True, loginEditor="codepoints") | q
        return self.command(self.owner, self.tab, self.generation, op="reveal", kept=kept, **q)

    def assert_missing(self, kept):
        reply = self.reveal(kept)
        self.assertEqual((reply.get("found"), reply.get("reason")), (False, "changed"), reply)
        self.assertFalse({"box", "target"} & reply.keys())

    def middle(self, reply):
        self.assertTrue(reply.get("found"), reply)
        x, v, w, h = reply["box"]
        self.assertTrue(0 <= x and x + w <= 1280 and 0 <= v and v + h <= 800, reply["box"])
        return x + w / 2, v + h / 2

    def under(self, reply):
        return self.page("return document.elementFromPoint(...arguments).name", *self.middle(reply))

    def assert_untouched(self):
        log, active = self.page("return [window.wrappedJSObject.log.join(), document.activeElement.localName]")
        self.assertEqual((log, active), ("", "body"))

    @contextmanager
    def viewer(self, stack, **extra):
        """The person's viewer inside an application, in a Firefox of its own."""

        def relay(q):
            caller = {"tab": self.tab, "generation": self.generation, "as": self.owner}
            return protocol.packet(*self.fetch(self.send("command", command=q, **caller)))[4:]

        prefs = browser.preferences
        with patch.object(Site, "relay", staticmethod(relay)):
            with patch.object(browser, "preferences", lambda base, port: prefs(base, port) | extra):
                viewer = stack.enter_context(browser.firefox(os.getenv("FIREFOX", "firefox")))

            def wait(expr, seconds=15):
                until = time.monotonic() + seconds
                while not (value := viewer.content("return " + expr)):
                    if time.monotonic() > until:
                        self.fail("Timed out: " + expr)
                    time.sleep(0.03)
                return value

            def outside(script, *args):
                viewer.driver("WebDriver:SwitchToFrame", id=None)
                try:
                    return viewer.content(script, *args)
                finally:
                    element = viewer.content("return document.querySelector('iframe')")
                    viewer.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))

            def said():
                return json.loads(outside("return JSON.stringify(window.wrappedJSObject.said)"))

            def ask(field, attempt=None, seconds=15):
                before = len(said())
                if field:
                    outside("window.wrappedJSObject.ask(...arguments)", field, attempt)
                until = time.monotonic() + seconds
                while len(said()) == before:
                    self.assertLess(time.monotonic(), until, "No answer")
                    time.sleep(0.05)
                return said()[before:]

            def enter():
                viewer.driver("WebDriver:SwitchToFrame", id=None)
                viewer.navigate("go", self.url + "parent")
                wait("JSON.stringify(window.wrappedJSObject.said).includes('revealReady')")
                outside("return true")

            enter()
            yield SimpleNamespace(
                driver=viewer.driver, content=viewer.content, wait=wait, ask=ask, said=said, tell=outside, enter=enter
            )

    def test_same_field(self):
        """A kept field is the same node, then the only one that fits after a reload, and never a guess."""
        with self.broker() as parts:
            self.start(*parts, "form")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            reply = self.keep("Street")
            self.assertEqual(reply["origin"], self.url.rstrip("/"))
            for secret in ("Street", "street", "Lane", "ship", "form"):
                self.assertNotIn(secret, json.dumps(reply))
            stored = json.dumps(self.home.pages[self.tab].fields)
            self.assertIn("Street", stored)
            for secret in ("Lane", "token"):
                self.assertNotIn(secret, stored)
            kept, city = reply["kept"], self.keep("City")["kept"]

            # A twin before it, another label and other text change nothing in the same document.
            self.page("""
                window.scrollTo({ top: 0, behavior: 'instant' })
                const panel = document.querySelector('.panel')
                panel.scrollTo({ top: 0, behavior: 'instant' })
                const label = document.querySelector('label')
                label.before(label.cloneNode(true))
                label.firstChild.data = 'Road'
                label.control.value = 'Other'
                label.control.id = 'original'
            """)
            self.control()
            self.assertEqual(self.page("return document.querySelector('.panel').scrollTop + scrollY"), 0)
            found = self.reveal(kept)
            under = "return document.elementFromPoint(...arguments).id"
            self.assertEqual(self.page(under, *self.middle(found)), "original")
            self.assert_untouched()
            self.load("reload")
            self.assertEqual(self.under(self.reveal(kept)), "street")
            self.assertEqual(self.under(self.reveal(city)), "city")
            self.assert_untouched()
            once = Site.pages["/form"]
            Site.pages["/form"] = once.replace(STREET, STREET * 2)
            self.load("reload")
            self.assert_missing(kept)
            self.assertEqual(self.under(self.reveal(city)), "city")
            # One of two was kept. After a reload nobody knows which one is left.
            self.control("executor")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            twin = self.keep("Street")["kept"]
            self.control()
            self.assertEqual(self.under(self.reveal(twin)), "street")
            Site.pages["/form"] = once
            self.load("reload")
            self.assert_missing(twin)
            for other in ("type=email name=", 'aria-label="Alley" name=', "autocomplete=postal-code name="):
                Site.pages["/form"] = once.replace('<input name="street"', "<input " + other + '"street"')
                self.load("reload")
                self.assert_missing(kept)
            # The second one of two is still on its way.
            second = f"<form name=ship action='/post'>{STREET}<button>Send</button></form>"
            Site.pages["/form"] = once
            released = threading.Event()
            with patch.object(Site, "rest", {"/form": (second.encode(), released)}):
                self.page("window.wrappedJSObject.old = true; location.reload()")
                self.settle("!window.wrappedJSObject.old && !!document.querySelector('[name=street]')")
                self.assertEqual(self.page("return document.readyState"), "loading")
                self.assert_missing(kept)
                released.set()
                self.settle("document.readyState === 'complete'")
                self.assert_missing(kept)
            self.load("go", self.site("app.one.test") + "form")
            self.assert_missing(kept)
            self.assert_untouched()
            self.load("go", self.url + "form")
            self.assertEqual(self.under(self.reveal(kept)), "street")

    def test_replaced_field(self):
        """A field that the site rendered again must be found if it is the only one, never one that is hidden, doubled or in another form."""
        with self.broker() as parts:
            self.start(*parts, "form")
            self.page("""
                const form = document.querySelector('form')
                form.scrollIntoView({ behavior: 'instant', block: 'center' })
                form.removeAttribute('name')
                form.removeAttribute('action')
            """)
            kept = self.keep("Street")["kept"]
            self.control()
            render = "const form = document.querySelector('form'); const old = form.innerHTML; form.innerHTML = old;"
            self.page(render)
            self.assertEqual(self.under(self.reveal(kept)), "street")
            self.page(render + "form.innerHTML += old")
            self.assert_missing(kept)
            self.page(render + "form.querySelectorAll('label, button').forEach((el, i) => i > 2 && el.remove())")
            self.assertEqual(self.under(self.reveal(kept)), "street")

            # This one is only hidden, so the visible copy is another field.
            self.page("""
                const label = document.querySelector('label')
                label.after(label.cloneNode(true))
                label.style.display = 'none'
            """)
            self.assert_missing(kept)
            self.page("""
                const [label, copy] = document.querySelectorAll('label')
                label.remove()
                const form = document.querySelector('form').cloneNode()
                form.append(copy)
                form.insertAdjacentHTML('beforeend', '<button>Subscribe</button>')
                document.querySelector('form').after(form)
            """)
            self.assertEqual(self.page("return document.querySelectorAll('[name=street]').length"), 1)
            self.assert_missing(kept)

            # Nobody can say which of two was meant, even when one is left.
            self.load("reload")
            self.control("executor")
            self.page("""
                const label = document.querySelector('label')
                label.after(label.cloneNode(true))
                label.scrollIntoView({ behavior: 'instant', block: 'center' })
            """)
            twin = self.keep("Street")["kept"]
            self.control()
            self.assertEqual(self.under(self.reveal(twin)), "street")
            self.page("document.querySelector('label').remove()")
            self.assert_missing(twin)
            self.page("document.querySelector('label').remove()")
            self.assert_missing(twin)
            self.assert_untouched()

    def test_open_again(self):
        """A tab lost in a restart must bring its kept field back, but not on the site that its address leads to now."""
        with self.broker() as parts:
            self.start(*parts, "form")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            kept = [self.keep("Street")["kept"], self.act("keep", kind="password")["kept"]]

        def again():
            reply = self.call("reopen", tab=self.tab, **{"as": self.owner})
            self.assertNotEqual(reply["tab"], self.tab)
            self.tab = reply["tab"]
            self.control()
            self.settle("document.readyState === 'complete'")

        with self.broker() as (self.home, self.call, _, self.command):
            again()
            self.assertEqual(self.under(self.reveal(kept[0])), "street")
            self.assert_missing(kept[1])
            self.assert_untouched()
        moved = {"/form": self.site("app.one.test") + "sign-in"}
        with patch.object(Site, "moved", moved), self.broker() as (self.home, self.call, _, self.command):
            again()
            self.assertEqual(self.page("return document.querySelectorAll('[type=password]').length"), 1)
            for one in kept:
                self.assert_missing(one)

    def test_private_fields(self):
        """An agent must not learn whether a page has a password, code or card, and the owner must get the only one."""
        with self.broker() as parts:
            self.start(*parts, "form")
            common = {"kept", "origin", "id", "tab", "record", "outcome", "loginScope", "newTabScope", "ms"}
            for path in ("form", "sign-in"):
                self.load("go", self.url + path)
                kept = {kind: self.act("keep", kind=kind) for kind in ("password", "code", "card")}
                for reply in kept.values():
                    self.assertEqual(reply.keys(), common)
                    self.assertEqual(reply["origin"], self.url.rstrip("/"))
            kept = {kind: reply["kept"] for kind, reply in kept.items()}
            self.assertEqual(self.act("reveal", kept=kept["password"])["refused"], "protected")
            self.control()
            password = self.reveal(kept["password"])
            middle = self.middle(password)
            self.assertEqual(self.page("return document.elementFromPoint(...arguments).type", *middle), "password")
            for secret in ("hunter2", "Secret word", "login"):
                self.assertNotIn(secret, json.dumps({k: v for k, v in password.items() if k != "loginScope"}))
            code = self.reveal(kept["code"])
            self.middle(code)
            self.assertGreaterEqual(code["box"][2], 6 * 30)
            # A full look also maps the frames for the pointer.
            card = self.reveal(kept["card"], metadataOnly=False)
            x, v = self.middle(card)
            hit = self.command(
                self.owner, self.tab, self.generation, op="hover", rev=card["rev"], y=card["y"], x=int(x), v=int(v)
            )["hit"]
            self.assertTrue(hit.get("card"), hit)
            self.assert_untouched()

            # An agent that guesses the number of a protected field gets the answer for none at all.
            self.control("executor")
            self.page("document.querySelector('[type=password]').scrollIntoView({ behavior: 'instant' })")
            scene = self.act("inspect")
            place = dict(rev=scene["rev"], y=scene["y"])
            answers = [self.act("keep", id=n, **place) for n in (password["target"], 10**6, card["target"])]
            self.assertEqual([a.get("refused") for a in answers], ["moved"] * 3)

            self.control(private=True)
            self.assertEqual(self.middle(self.reveal(kept["code"]))[0], code["box"][0] + code["box"][2] / 2)
            self.page("""
                const [first, second] = document.forms
                second.after(second.cloneNode(true))
                first.after(first.cloneNode(true))
            """)
            self.assert_missing(kept["password"])
            self.assert_missing(kept["code"])
            self.middle(self.reveal(kept["card"]))
            # The same page on another site has one password field, too.
            self.load("go", self.site("app.one.test") + "sign-in")
            self.assert_missing(kept["password"])
            self.load("go", self.url + "sign-in")
            self.middle(self.reveal(kept["password"]))

    def test_field_in_frame(self):
        """A field in another site's frame must be found after the frame or the whole page loads again."""
        with self.broker() as parts:
            self.start(*parts, "sign-in")
            frame = "document.querySelector('iframe')"
            self.page(f"{frame}.scrollIntoView({{ behavior: 'instant', block: 'center' }})")
            self.act("inspect")
            # Scroll inside the frame as an agent does, by the control at the pointer.
            with self.home.lock:
                element = self.home.browser.content(f"return {frame}")
                self.home.browser.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
                self.home.browser.content("window.scrollTo({ top: 1400, behavior: 'instant' })")
                self.home.browser.driver("WebDriver:SwitchToParentFrame")
            kept = self.keep("Note")
            self.assertEqual(kept["origin"], self.url.rstrip("/"))
            kept = kept["kept"]
            self.control()

            def check():
                x, v = self.middle(self.reveal(kept))
                box = self.page(f"const r = {frame}.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]")
                self.assertTrue(box[0] < x < box[2] and box[1] < v < box[3], (x, v, box))

            self.page("window.scrollTo({ top: 0, behavior: 'instant' })")
            check()
            Site.pages["/pay?2"] = PAY
            self.page(f"{frame}.onload = () => window.wrappedJSObject.again = true; {frame}.src += '?2'")
            self.settle("!!window.wrappedJSObject.again")
            check()
            self.load("reload")
            check()
            self.page(f"""
                const frame = {frame}, next = frame.cloneNode()
                next.onload = () => window.wrappedJSObject.swapped = true
                frame.replaceWith(next)""")
            self.settle("!!window.wrappedJSObject.swapped")
            check()
            self.page(f"const f = {frame}; f.after(f.cloneNode())")
            self.load("reload")
            check()
            self.page(f"{frame}.remove()")
            self.assert_missing(kept)

    def test_update(self):
        """A kept field must still be found after an update opened its tab again."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        with self.broker() as parts:
            self.start(*parts, "form")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            kept = self.keep("Street")["kept"]
            self.call("run", peer="host", environment="env", thread="a", run=None)
            self.assertTrue(self.home.maintenance(dict(action="drain", unused=True))["draining"])
        with self.broker() as (self.home, self.call, _, self.command):
            self.control()
            self.assertEqual(self.under(self.reveal(kept)), "street")
            self.assert_untouched()

    def test_outline(self):
        """The person's viewer must outline the field until a tap, typing or scrolling away, without animation if unwanted."""
        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "form")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            kept = self.keep("Street")["kept"]
            password = self.act("keep", kind="password")["kept"]
            self.page("window.scrollTo({ top: 0, behavior: 'instant' })")
            self.control()

            viewer = stack.enter_context(self.viewer(stack, **{"ui.prefersReducedMotion": 1}))
            ask, wait = lambda field: viewer.ask(field)[0], viewer.wait
            # The application can ask before the page is there.
            self.assertEqual(ask(kept), {"type": "revealed", "kept": kept, "found": True})
            shown = "!document.getElementById('kept').hidden"
            self.assertTrue(viewer.content("return " + shown))
            self.assertEqual(viewer.content("return getComputedStyle(document.getElementById('kept')).animationName"), "none")
            left, top, width, height = viewer.content("""
                const stage = document.getElementById('stage').getBoundingClientRect()
                const box = document.getElementById('kept').getBoundingClientRect()
                const scale = stage.width / 1280
                return [box.x - stage.x, box.y - stage.y, box.width, box.height].map(n => n / scale)
            """)
            name = self.page("return document.elementFromPoint(...arguments).name", left + width / 2, top + height / 2)
            self.assertEqual((name, round(width), round(height)), ("street", 200, 30))

            # Labels often sit two pixels above their field. Nothing out there may change, nor the text inside.
            def picture(visibility):
                viewer.content("document.getElementById('kept').style.visibility = arguments[0]", visibility)
                left, top, right, bottom, density = viewer.content("""
                    const box = document.getElementById('kept').getBoundingClientRect()
                    return [box.left - 40, box.top - 40, box.right + 40, box.bottom + 40, devicePixelRatio]""")
                # Firefox pictures the whole window, also from inside a frame.
                data = viewer.driver("WebDriver:TakeScreenshot", full=False)["value"]
                image = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
                return image.crop([round(n * density) for n in (left, top, right, bottom)]), density

            (plain, density), (outlined, _) = picture("hidden"), picture("visible")
            change = ImageChops.difference(plain, outlined)
            near, far = round(38 * density) - 1, round(42 * density) + 1
            width, height = change.size
            self.assertIsNone(change.crop((far, far, width - far, height - far)).getbbox())
            left, top, right, bottom = change.getbbox()
            self.assertTrue(near <= min(left, top) and max(right - width, bottom - height) <= -near, change.getbbox())

            # The outline moves with its field, also when the page grows above it.
            before = viewer.content("return parseFloat(document.getElementById('kept').style.top)")
            self.page("document.querySelector('.space').style.height = '1540px'")
            wait(f"Math.abs(parseFloat(document.getElementById('kept').style.top) - {before} - 40) < 1")

            touch = """
                const box = document.getElementById('kept').getBoundingClientRect()
                const at = { clientX: box.x + box.width / 2, clientY: box.y + box.height / 2, bubbles: true }
                for (const type of arguments) document.getElementById('view')
                  .dispatchEvent(new window.PointerEvent(type, { ...at, pointerType: 'touch' }))"""
            viewer.content(touch, "pointerdown", "pointercancel")
            viewer.content("document.getElementById('view').scrollTop += 30")
            self.assertTrue(viewer.content("return " + shown))
            viewer.content(touch, "pointerdown", "pointerup")
            self.assertFalse(viewer.content("return " + shown))
            self.assert_untouched()

            self.assertTrue(ask(kept)["found"])
            viewer.content("document.getElementById('view').scrollTop = 0")
            wait("document.getElementById('kept').hidden")
            self.assertTrue(ask(kept)["found"])
            viewer.content("""document.getElementById('view')
                .dispatchEvent(new window.KeyboardEvent('keydown', { key: 'a', bubbles: true }))""")
            self.assertFalse(viewer.content("return " + shown))

            self.assertEqual(ask(password), {"type": "revealed", "kept": password, "found": False})
            self.assertFalse(viewer.content("return " + shown))


    def test_slow_frame(self):
        """While a searched frame has not arrived, the only field so far may not be the only one, but the page itself must not wait."""
        first, second = threading.Event(), threading.Event()
        slow = {"/pay": first, "/pay?2": second}
        with self.broker() as parts:
            self.start(*parts, "sign-in")
            self.page("document.querySelector('form').scrollIntoView({ behavior: 'instant', block: 'center' })")
            user = self.keep("User")["kept"]
            password = self.act("keep", kind="password")["kept"]
            self.control()
            self.enterContext(patch.object(Site, "slow", slow))
            self.page("window.wrappedJSObject.old = true; location.reload()")
            self.settle("!window.wrappedJSObject.old && document.readyState === 'interactive'")
            self.assertEqual(self.under(self.reveal(user)), "user")
            self.assert_missing(password)
            first.set()
            self.settle("document.readyState === 'complete'")
            self.middle(self.reveal(password))
            # The frame leaves for another page that can hold a password, too.
            Site.pages["/pay?2"] = PAY + "<input type=password>"
            self.page("""const frame = document.querySelector('iframe')
                frame.onload = () => window.wrappedJSObject.again = true
                frame.src += '?2'""")
            self.assert_missing(password)
            second.set()
            self.settle("!!window.wrappedJSObject.again")
            self.assert_missing(password)
            self.page("document.querySelector('iframe').remove()")
            self.middle(self.reveal(password))

    def test_unrelated_frame(self):
        """A slow page of another site must cost neither the description nor the result, but a frame that can still become the right one must."""
        ad, late = threading.Event(), threading.Event()
        self.addCleanup(ad.set)
        self.addCleanup(late.set)
        note = STYLE + WATCH + "<label>Note <input name=note></label>"
        Site.pages.update({"/note": note, "/note?2": note, "/ad": STYLE + "<p>Buy now</p>"})
        frame = "<iframe style='width:400px;height:200px;border:0' src='%s'></iframe>"
        Site.pages["/shop"] = STYLE + frame % (self.site("app.one.test") + "note") + frame % (self.site("www.two.test") + "ad")
        with patch.object(Site, "rest", {"/ad": (b"<p>More</p>", ad)}), patch.object(Site, "slow", {"/note?2": late}):
            with self.broker() as parts:
                self.start(*parts, "form")
                self.page("location.href = '/shop'")

                def arrived():
                    with self.home.lock, suppress(browser.BrowserError):
                        return self.home.browser.chrome("""return tab.browsingContext.children
                            .map(child => child.currentWindowGlobal?.documentURI.filePath).join()""") == "/note,/ad"

                def until(done):
                    end = time.monotonic() + 8
                    while not (value := done()):
                        self.assertLess(time.monotonic(), end)
                        time.sleep(0.05)
                    return value

                until(arrived)
                until(lambda: any(c["name"] == "Note" for c in self.act("inspect")["controls"]))
                kept = self.keep("Note")["kept"]
                self.assertTrue(self.home.pages[self.tab].fields[kept]["field"]["details"])
                self.control()
                again = "const f = document.querySelector('iframe'); f.replaceWith(f.cloneNode())"
                self.page(again)
                until(lambda: self.reveal(kept).get("found"))
                self.assertEqual(self.page("return document.readyState"), "interactive")
                self.assertFalse(ad.is_set())
                # Nobody knows yet what a frame without an answer will show.
                self.page("document.body.insertAdjacentHTML('beforeend', arguments[0])", frame % (self.site("app.one.test") + "note?2"))
                self.page(again)
                time.sleep(0.5)
                self.assert_missing(kept)

    def test_failed_reveal_keeps_view(self):
        """A search that fails after its picture must not cost the viewer its document, and a size that it never saw must still reach it."""
        with self.broker() as parts:
            self.start(*parts, "form")
            kept = self.act("keep", kind="password")["kept"]
            self.page("document.body.insertAdjacentHTML('afterbegin', '<input type=password>')")
            self.control()
            view = lambda **q: self.command(self.owner, self.tab, self.generation, loginEditor="codepoints", **q)
            scene = view(op="attach", room=dict(width=1280, height=800, density=2))
            measure, resized = gecko.Gecko.reveal, []

            def moved(self_, *args, **more):
                still = args[4]
                if resized == [True] and not still:
                    resized.append(self.home.browser.layout.shape)
                    self.home.browser.layout.shape += 1
                return None if still else measure(self_, *args, **more)

            def look():
                with patch.object(gecko.Gecko, "reveal", moved):
                    self.assertFalse(self.reveal(kept, metadataOnly=False, frame=scene["frame"])["found"])
                return view(op="sync", rev=scene["rev"], y=0, frame=scene["frame"], wait=500)

            reply = look()
            self.assertNotIn("refused", reply)
            self.assertNotIn("reset", reply)
            self.assertGreater(reply["frame"], scene["frame"])
            self.assertIsNone(reply["base"])
            resized.append(True)
            reply = look()
            self.assertEqual((reply.get("reset"), reply["shape"]), (True, resized[1] + 1))

    def test_twin_in_another_frame(self):
        """A field with a twin in another frame must be the node itself or nothing."""
        with self.broker() as parts:
            self.start(*parts, "form")
            frame = f"<iframe src='{self.site('app.one.test')}pay' style='width:500px;height:300px;border:0'></iframe>"
            Site.pages["/two"] = STYLE + WATCH + frame + "<div class=space></div>" + frame
            Site.pages["/one"] = STYLE + WATCH + frame
            self.load("go", self.url + "two")
            with self.home.lock:
                element = self.home.browser.content("return document.querySelector('iframe')")
                self.home.browser.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
                self.home.browser.content("window.scrollTo({ top: 1400, behavior: 'instant' })")
                self.home.browser.driver("WebDriver:SwitchToParentFrame")
            kept = self.keep("Note")["kept"]
            self.control()
            self.middle(self.reveal(kept))
            self.page("document.querySelector('iframe').remove()")
            self.assert_missing(kept)
            self.load("go", self.url + "one")
            self.assert_missing(kept)

    def test_page_leaves(self):
        """A page that loads another one when it scrolls must never get the place of the old field on the new page."""
        with self.broker() as parts:
            self.start(*parts, "form")
            Site.pages["/leaves"] = STYLE + WATCH + "<div class=space></div>" + STREET + """<div class=space></div>
                <script>addEventListener('scroll', () => scrollY > 500 && location.replace('/arrived'))</script>"""
            Site.pages["/arrived"] = STYLE + WATCH + "<div style='height:700px'></div>" + STREET + "<div class=space></div>"
            self.load("go", self.url + "leaves")
            self.page("window.scrollTo({ top: 0, behavior: 'instant' })")
            self.page("document.querySelector('.space').style.height = '300px'")
            kept = self.keep("Street")["kept"]
            self.control()
            for _ in range(3):
                self.load("go", self.url + "leaves")
                reply = self.reveal(kept)
                if reply.get("found"):
                    # It can still win the race. Then its place is the one on that page.
                    top = 700 if reply["url"].endswith("/arrived") else 1500
                    self.assertAlmostEqual(reply["box"][1] + reply["y"], top, delta=5)
                self.settle("location.pathname === '/arrived' && document.readyState === 'complete'")
                self.assertEqual(self.under(self.reveal(kept)), "street")

    def test_many_fields(self):
        """A huge form must not hold up the other tabs, and a search that takes too long finds nothing."""
        with self.broker() as parts:
            self.start(*parts, "form")
            last = "<label>Last <input></label>"
            plain, named = "<input>" * 3000, "".join(f"<label>Row {i} <input></label>" for i in range(3000))
            for name, rows in (("plain", plain), ("named", named)):
                Site.pages["/" + name] = STYLE + WATCH + f"<form>{last}<div class=space></div>{rows}<button>Send</button></form>"
                self.load("go", self.url + name)
                scene = self.act("inspect")
                target = next(c for c in scene["controls"] if c["name"] == "Last")
                reply = self.act("keep", id=target["id"], rev=scene["rev"], y=scene["y"])
                kept, took = reply["kept"], [reply["ms"]]
                self.control()
                self.load("reload")
                found = self.reveal(kept)
                self.middle(found)
                took.append(found["ms"])
                print(f"3,000 {name} inputs: keep {took[0]} ms, reveal {took[1]} ms")
                if test_home.CHECK_LATENCY:
                    with self.subTest(form=name):
                        self.assertLess(max(took), 500)
                if name == "plain":
                    self.control("executor")
                    continue
                self.load("reload")
                with patch.object(gecko, "SOUGHT_SECONDS", 0.0001):
                    self.assert_missing(kept)
                # What it had counted by then says nothing.
                field = self.home.pages[self.tab].fields[kept]["field"]
                rev = self.act("inspect")["rev"]
                with self.home.lock:
                    look = dict(op="seek", rev=rev, kept="", live=[kept], field=field, depth=0, left=64)
                    seek = lambda ms: self.home.pages[self.tab].tab.gecko.content(dict(look, ms=ms))
                    self.assertEqual(seek(1000)["count"], 1)
                    self.assertNotIn("count", seek(0.001))
                self.control("executor")
            # Too many frames to search are refused before anyone measures them.
            password = self.act("keep", kind="password")["kept"]
            self.control()
            self.page("""document.querySelector('form').innerHTML = '<input type=password>'
                document.body.insertAdjacentHTML('beforeend', '<iframe style="width:50px;height:50px"></iframe>'.repeat(arguments[0]))""", 65)
            self.assert_missing(password)
            self.page("document.querySelectorAll('iframe').forEach((el, i) => i >= 2 && el.remove())")
            self.middle(self.reveal(password))
            # Nobody looks into hidden ones, so they don't count.
            self.page("document.body.insertAdjacentHTML('beforeend', '<iframe style=\"display:none\"></iframe>'.repeat(70))")
            self.middle(self.reveal(password))

    def test_collapsed_field(self):
        """A field in a collapsed section is not there for the person, and one in a scrolling panel is."""
        with self.broker() as parts:
            self.start(*parts, "sign-in")
            password = self.act("keep", kind="password")["kept"]
            self.control()
            self.page("""document.querySelector('form').insertAdjacentHTML('beforebegin',
                '<div id=shut style="height:0;overflow:hidden"><p>More</p><input type=password id=second></div>')""")
            under = "return document.elementFromPoint(...arguments).id"
            self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "")
            self.page("document.querySelectorAll('[type=password]')[1].remove()")
            self.assert_missing(password)
            self.page("document.querySelector('#shut').style.cssText = 'height:80px;overflow:auto'")
            self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "second")
            # An absolute box is not cut off by a box that does not hold it.
            self.page("""const shut = document.querySelector('#shut')
                shut.style.cssText = 'height:0;overflow:hidden'
                document.querySelector('#second').style.cssText = 'position:absolute;top:2000px'""")
            self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "second")
            # Neither is a fixed one, unless a transform makes that box its container.
            fixed = "document.querySelector('#second').style.cssText = 'position:fixed;top:40px;left:40px';"
            self.page(fixed)
            self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "second")
            for style in ("transform:translateZ(0)", "will-change:transform", "contain:paint"):
                self.page(f"document.querySelector('#shut').style.cssText = 'position:fixed;top:100px;width:400px;height:0;overflow:hidden;{style}'")
                self.assert_missing(password)
                self.page("document.querySelector('#shut').style.height = '90px'")
                self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "second")
            # An element without a box cuts nothing off.
            self.page("""document.querySelector('#second').style.cssText = ''
                document.querySelector('#shut').style.cssText = 'height:0;overflow:hidden'""")
            self.assert_missing(password)
            self.page("document.querySelector('#shut').style.cssText = 'display:contents;overflow:hidden'")
            self.assertEqual(self.page(under, *self.middle(self.reveal(password))), "second")

    def test_refused_keep(self):
        """A refused ninth field must leave the first one, and a refusal must look the same for a protected field."""
        with self.broker() as parts:
            self.start(*parts, "form")
            self.page("""const label = document.querySelector('label')
                label.after(label.cloneNode(true))
                label.scrollIntoView({ behavior: 'instant', block: 'center' })""")
            kept = self.keep("Street")["kept"]
            for _ in range(7):
                self.act("keep", kind="code")
            scene = self.act("inspect")
            self.assertEqual(self.act("keep", id=10**6, rev=scene["rev"], y=scene["y"])["refused"], "moved")
            self.control()
            self.assertEqual(self.under(self.reveal(kept)), "street")

            # The site shows a password. Asking for its number must not use up another one.
            self.page("""document.body.insertAdjacentHTML('afterbegin',
                '<div id=top style="position:fixed;top:0"><input type=password></div>')""")
            password = self.act_as_owner_password()
            self.page("document.querySelector('[type=password]').type = 'text'")
            self.control("executor")

            def fresh():
                self.page("document.querySelector('#top').insertAdjacentHTML('beforeend', '<button>New</button>')")
                return max(c["id"] for c in self.act("inspect")["controls"] if c["name"] == "New")

            numbers = [fresh()]
            for probe in (10**6, password):
                scene = self.act("inspect")
                self.assertEqual(self.act("keep", id=probe, rev=scene["rev"], y=scene["y"])["refused"], "moved")
                numbers.append(fresh())
            self.assertEqual(numbers[2] - numbers[1], numbers[1] - numbers[0])

    def act_as_owner_password(self):
        self.control("executor")
        kept = self.act("keep", kind="password")["kept"]
        self.control()
        return self.reveal(kept)["target"]

    def test_search_ends(self):
        """Every request must get one answer in time, on an empty tab, a page that never rests and a lost connection."""
        source = (STATIC / "kept.js").read_text()
        self.assertIn("LIMIT = 15000", source)
        Site.pages["/kept.js"] = source.replace("LIMIT = 15000", "LIMIT = 6000")
        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "form")
            kept = self.act("keep", kind="password")["kept"]
            other = self.act("keep", kind="card")["kept"]
            blank = self.call("open", **{"as": self.agent})["tab"]
            self.control()
            viewer = stack.enter_context(self.viewer(stack))
            viewer.wait("document.body.dataset.ready")

            # Asking twice starts one new search. The field is there a second later.
            before = len(viewer.said())
            for attempt in (1, 2):
                viewer.tell("window.wrappedJSObject.ask(...arguments)", kept, attempt)
            time.sleep(1)
            self.assertEqual(len(viewer.said()), before)
            self.page("document.body.insertAdjacentHTML('afterbegin', '<input type=password>')")
            self.assertEqual(viewer.ask(None), [{"type": "revealed", "kept": kept, "found": True, "attempt": 2}])

            # Another field takes over, and only that one gets an answer, with no number of its own.
            viewer.tell("window.wrappedJSObject.ask(...arguments)", other, 3)
            self.assertEqual(viewer.ask(kept), [{"type": "revealed", "kept": kept, "found": True}])

            Site.pages["/restless"] = STYLE + "<p>Again</p><script>setTimeout(() => location.reload(), 900)</script>"
            self.load("go", self.url + "restless")
            viewer.wait("document.getElementById('url').value.endsWith('/restless')")
            began = time.monotonic()
            self.assertEqual(
                viewer.ask(kept, 4, seconds=9), [{"type": "revealed", "kept": kept, "found": False, "attempt": 4}]
            )
            self.assertGreater(time.monotonic() - began, 3)
            # The superseded searches have expired by now. Neither got a late reply.
            self.assertEqual(len(viewer.said()), before + 3)

            self.load("go", self.url + "form")
            viewer.wait("document.getElementById('url').value.endsWith('/form')")
            lost = protocol.packet({"refused": "expired"})[4:]
            with patch.object(Site, "relay", staticmethod(lambda q: lost)):
                self.assertFalse(viewer.ask(kept, seconds=9)[0]["found"])
            # A short interruption only delays a search that was still queued.
            viewer.enter()
            viewer.wait("document.body.dataset.ready")
            self.page("document.body.insertAdjacentHTML('afterbegin', '<input type=password>')")
            relay = Site.relay

            def cut(q):
                if q["op"] != "escape":
                    return relay(q)
                time.sleep(1)
                return lost

            with patch.object(Site, "relay", staticmethod(cut)):
                viewer.content("""document.getElementById('view')
                    .dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))""")
                self.assertTrue(viewer.ask(kept, seconds=9)[0]["found"])

            self.tab, self.generation = blank, None
            self.control()
            viewer.enter()
            began = time.monotonic()
            self.assertFalse(viewer.ask(kept, seconds=9)[0]["found"])
            self.assertLess(time.monotonic() - began, 5.3)  # Nothing can appear there.

    def test_outline_on_pinned_part(self):
        """The outline must stay on a field in a fixed or sticky part of the page while the person scrolls."""
        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "form")
            Site.pages["/pinned"] = STYLE + """<div style="height:300px"></div>
              <div style="position:sticky;top:120px;height:60px;background:#eee"><label>Town <input name=town></label></div>
              <div style="position:fixed;top:40px;left:400px;padding:10px;background:#ddd">
              <label>Shop <input name=shop></label><input type=password></div><div style="height:4000px"></div>"""
            self.load("go", self.url + "pinned")
            kept = [self.keep("Shop")["kept"], self.act("keep", kind="password")["kept"], self.keep("Town")["kept"]]
            self.control()
            viewer = stack.enter_context(self.viewer(stack))
            for field, name in zip(kept, ("shop", "", "town")):
                self.assertTrue(viewer.ask(field)[0]["found"])
                for y in (150, 700):
                    viewer.content("""const view = document.getElementById('view')
                        view.scrollTop = arguments[0] * document.getElementById('stage').getBoundingClientRect().width / 1280""", y)
                    self.settle(f"Math.abs(scrollY - {y}) < 2")
                    time.sleep(0.4)
                    left, top, width, height = viewer.content("""
                        const kept = document.getElementById('kept')
                        const stage = document.getElementById('stage').getBoundingClientRect()
                        const box = kept.getBoundingClientRect(), scale = stage.width / 1280
                        return [box.x - stage.x, box.y - stage.y, box.width, box.height].map(n => n / scale)""")
                    self.assertGreater(height, 0, (name, y))
                    box = self.page(f"""const r = document.querySelector('[name={name}]').getBoundingClientRect()
                        return [r.x, r.y]""" if name else """const r = document.querySelector('[type=password]').getBoundingClientRect()
                        return [r.x, r.y]""")
                    self.assertAlmostEqual(left, box[0], delta=1.5, msg=(name, y))
                    self.assertAlmostEqual(top, box[1], delta=1.5, msg=(name, y))

    def test_reveal_during_drag(self):
        """The outline must move with a map that the person drags, a search must wait for the end of a drag, and a drag of the field itself ends the outline."""
        source = (STATIC / "kept.js").read_text()
        Site.pages["/kept.js"] = source.replace("LIMIT = 15000", "LIMIT = 4000")
        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "form")
            Site.pages["/map"] = STYLE + """<div id=map style="position:relative;width:400px;height:300px;overflow:hidden;background:#dde">
              <div style="position:absolute;left:50px;top:200px"><input name=pin aria-label=Pin></div></div>
              <input type=range name=volume aria-label=Volume max=200 value=50 style="position:absolute;left:500px;top:100px">
              <div class=space></div><label>Street <input name=street></label><div class=space></div><script>
              log = ''
              let from
              const map = document.getElementById('map')
              map.onmousedown = e => (from = [e.clientX, e.clientY])
              addEventListener('mousemove', e => {
                if (from) map.firstElementChild.style.transform = `translate(${e.clientX - from[0]}px,${e.clientY - from[1]}px)`
              })
              for (const type of ['mousedown', 'mouseup', 'click']) addEventListener(type, () => (log += type + ' '), true)
              addEventListener('mouseup', () => (from = null))</script>"""
            self.load("go", self.url + "map")
            pin = self.keep("Pin")["kept"]
            volume = self.keep("Volume")["kept"]
            password = self.act("keep", kind="password")["kept"]
            self.control()
            viewer = stack.enter_context(self.viewer(stack, **{"network.http.max-persistent-connections-per-server": 40}))
            # Commands reach the worker in the order they left the viewer, as in the application.
            Site.pages["/parent"] = PARENT.replace("said = []", "said = []; let n = 0").replace(
                "JSON.stringify(data.command)", "JSON.stringify({ ...data.command, n: ++n })"
            )
            turn, sent, slow = threading.Condition(), [], threading.Event()

            def relay(q):
                n = q.pop("n")
                with turn:
                    turn.wait_for(lambda: len(sent) == n - 1, 10)
                    sent.append(q)
                    caller = {"tab": self.tab, "generation": self.generation, "as": self.owner}
                    rid = self.send("command", command=q, **caller)
                    turn.notify_all()
                reply = self.fetch(rid)
                if q["op"] == "escape":
                    slow.wait(10)
                return protocol.packet(*reply)[4:]

            self.enterContext(patch.object(Site, "relay", staticmethod(relay)))
            viewer.enter()
            viewer.wait("document.body.dataset.ready")

            def pointer(*steps):
                left, top, scale = viewer.content("""
                    const r = document.getElementById('stage').getBoundingClientRect()
                    return [r.x, r.y, r.width / 1280]""")
                actions = [
                    dict(type=step, button=0) if isinstance(step, str)
                    else dict(type="pointerMove", duration=200, x=round(left + step[0] * scale), y=round(top + step[1] * scale))
                    for step in steps
                ]
                mouse = dict(type="pointer", id="mouse", parameters=dict(pointerType="mouse"), actions=actions)
                viewer.driver("WebDriver:PerformActions", actions=[mouse])

            def outlined(name):
                until = time.monotonic() + 5
                while True:
                    box = self.page(f"const r = document.querySelector('[name={name}]').getBoundingClientRect(); return [r.x, r.y]")
                    shown = viewer.content("""
                        const kept = document.getElementById('kept'), r = kept.getBoundingClientRect()
                        const stage = document.getElementById('stage').getBoundingClientRect()
                        return !kept.hidden && [r.x - stage.x, r.y - stage.y].map(n => n * 1280 / stage.width)""")
                    if shown and all(abs(a - b) < 1.5 for a, b in zip(box, shown)):
                        return box
                    self.assertLess(time.monotonic(), until, (name, box, shown))
                    time.sleep(0.05)

            self.assertTrue(viewer.ask(volume)[0]["found"])
            x, y = outlined("volume")
            pointer((x + 60, y + 8), "pointerDown", (x + 90, y + 8))
            viewer.wait("document.getElementById('kept').hidden")
            pointer((x + 90, y + 200), "pointerUp")
            self.settle("window.wrappedJSObject.log.endsWith('mouseup ')")
            self.assertTrue(viewer.content("return document.getElementById('kept').hidden"))
            self.page("window.wrappedJSObject.log = ''")
            first = len(sent)

            log = "window.wrappedJSObject.log"
            self.assertTrue(viewer.ask(pin)[0]["found"])
            before = outlined("pin")
            pointer((200, 60), "pointerDown", (230, 50), (260, 30))
            self.settle(f"{log} === 'mousedown '")
            self.settle("document.querySelector('#map > div').style.transform.includes('-30px')")
            after = outlined("pin")
            self.assertEqual([round(b - a) for a, b in zip(before, after)], [60, -30])

            pointer("pointerUp")
            self.settle(f"{log} === 'mousedown mouseup '")
            self.page("window.wrappedJSObject.log = ''")

            # A search that is already queued waits longer than it may look.
            answers, before = len(viewer.said()), len(sent)
            viewer.content("""document.getElementById('view')
                .dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))""")
            viewer.tell("window.wrappedJSObject.ask(arguments[0])", password)
            pointer((200, 60), "pointerDown", (230, 60))
            self.settle(f"{log} === 'mousedown '")
            slow.set()
            time.sleep(4.5)
            self.assertEqual((self.page("return " + log), len(viewer.said())), ("mousedown ", answers))
            self.assertNotIn("reveal", [q["op"] for q in sent[before:]])
            # The same drag goes on, and the button goes up once.
            pointer((250, 40))
            self.settle("document.querySelector('#map > div').style.transform === 'translate(50px, -20px)'")
            pointer("pointerUp")
            until = time.monotonic() + 8
            time.sleep(1)
            self.page("document.querySelector('[name=street]').insertAdjacentHTML('afterend', '<input type=password name=secret>')")
            while len(viewer.said()) == answers:
                self.assertLess(time.monotonic(), until)
                time.sleep(0.05)
            self.assertTrue(viewer.said()[-1]["found"])
            outlined("secret")
            self.assertGreater(self.page("return scrollY"), 500)
            self.assertEqual(self.page("return " + log), "mousedown mouseup ")
            steps = [q["step"] for q in sent[first:] if q["op"] == "grab" and q["step"] != "move"]
            self.assertEqual(steps, ["start", "end"] * 2)


if __name__ == "__main__":
    unittest.main()
