# SPDX-License-Identifier: MPL-2.0
"""A field kept for the person must be the same one when they arrive, or none at all."""

import base64
import io
import json
import os
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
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
      ask = kept => port1.postMessage({ type: 'reveal', kept })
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
    # The end of a page that has not arrived yet, and when it may.
    rest, released = b"", threading.Event()

    def do_GET(self):
        file = STATIC / self.path[1:]
        if self.path in self.moved:
            self.send_response(302)
            self.send_header("Location", self.moved[self.path])
            self.end_headers()
        elif self.path in self.pages:
            self.reply(self.pages[self.path].encode(), "text/html", self.rest)
        elif self.path != "/" and file.is_file():
            self.reply(file.read_bytes(), KINDS[file.suffix])
        else:
            super().do_GET()

    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.reply(self.relay(q), "application/octet-stream")

    def reply(self, body, kind, rest=b""):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body + rest)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
        if rest:
            self.released.wait(10)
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
            with patch.object(Site, "rest", second.encode()):
                self.page("window.wrappedJSObject.old = true; location.reload()")
                self.settle("!window.wrappedJSObject.old && !!document.querySelector('[name=street]')")
                self.assertEqual(self.page("return document.readyState"), "loading")
                self.assert_missing(kept)
                Site.released.set()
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

            def relay(q):
                caller = {"tab": self.tab, "generation": self.generation, "as": self.owner}
                return protocol.packet(*self.fetch(self.send("command", command=q, **caller)))[4:]

            self.enterContext(patch.object(Site, "relay", staticmethod(relay)))
            prefs = browser.preferences
            calm = lambda base, port: prefs(base, port) | {"ui.prefersReducedMotion": 1}
            with patch.object(browser, "preferences", calm):
                viewer = stack.enter_context(browser.firefox(os.getenv("FIREFOX", "firefox")))
            viewer.navigate("go", self.url + "parent")

            def wait(expr):
                until = time.monotonic() + 15
                while not (value := viewer.content("return " + expr)):
                    if time.monotonic() > until:
                        self.fail("Timed out: " + expr)
                    time.sleep(0.03)
                return value

            said = "JSON.stringify(window.wrappedJSObject.said)"

            def ask(field):
                viewer.driver("WebDriver:SwitchToFrame", id=None)
                before = len(json.loads(viewer.content("return " + said)))
                viewer.content("window.wrappedJSObject.ask(arguments[0])", field)
                wait(f"window.wrappedJSObject.said.length > {before}")
                answer = json.loads(viewer.content("return " + said))[-1]
                element = viewer.content("return document.querySelector('iframe')")
                viewer.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
                return answer

            # The application can ask before the page is there.
            wait(said + ".includes('revealReady')")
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


if __name__ == "__main__":
    unittest.main()
