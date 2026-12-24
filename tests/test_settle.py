# SPDX-License-Identifier: MPL-2.0
"""Before a hand-back the viewer must say truthfully whether everything the person did has arrived."""

import json
import os
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import test_home
import test_kept
from remote_tabs import browser, gecko, protocol
from test_kept import STATIC, STYLE, Site

# The application around the viewer. Its commands leave in order.
PARENT = """<!doctype html><style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style>
<script>
  said = []
  let n = 0
  document.addEventListener('DOMContentLoaded', () => {
    const frame = document.createElement('iframe')
    frame.sandbox = 'allow-scripts'
    frame.src = '/embedded.html'
    frame.onload = () => {
      const { port1, port2 } = new MessageChannel()
      // Nobody can add anything while the application waits.
      settle = attempt => {
        frame.inert = true
        port1.postMessage({ type: 'settle', attempt })
      }
      port1.onmessage = async ({ data }) => {
        if (data.type === 'settled') frame.inert = false
        if (data.type) return said.push(data)
        const command = { ...data.command, n: ++n }
        if (data.bytes) command.data = btoa(String.fromCharCode(...new Uint8Array(data.bytes)))
        const reply = await fetch('/call', { method: 'POST', body: JSON.stringify(command) })
        const raw = await reply.arrayBuffer()
        port1.postMessage(raw.byteLength ? { id: data.id, raw } : { id: data.id, error: 'connection' })
      }
      frame.contentWindow.postMessage(
        { type: 'remote-tabs', interactive: true, uploads: true, SETTLE }, '*', [port2])
    }
    document.body.append(frame)
  })
</script>"""
PAGE = STYLE + """<title>Form</title><style>body > * { position: absolute; left: 40px }</style>
  <input name=plain style="top:20px"><input name=secret type=password style="top:70px">
  <div id=code style="top:120px">""" + "<input maxlength=1 autocomplete=one-time-code style='width:30px'>" * 4 + """</div>
  <select name=list style="top:170px;width:200px;height:30px"><option>One<option>Two<option>Three</select>
  <input type=range name=slider max=200 value=0 style="top:220px;width:200px">
  <div id=rich contenteditable style="top:270px;width:300px;height:60px;outline:1px solid"></div>
  <button style="top:350px;width:120px;height:30px">Press</button>
  <input type=file name=files style="top:400px"><p style="top:3000px">End</p>
  <script>
    clicks = 0
    document.querySelector('button').onclick = () => clicks++
    const boxes = [...document.querySelectorAll('#code input')]
    boxes.forEach((box, i) => (box.oninput = () => box.value && boxes[i + 1]?.focus()))
  </script>"""
# The first key comes right behind the click, before any reply can.
TYPE_AT_ONCE = """document.getElementById('view')
    .addEventListener('pointerup', () => document.execCommand('insertText', false, 'x'), { once: true })"""
LEFT, PLAIN, SECRET, CODE, LIST, SLIDER, RICH, BUTTON = 60, 35, 85, 135, 185, 235, 290, 365


class Settle(unittest.TestCase):
    only_fixture, site, broker = (
        getattr(test_home.HomeTest, name) for name in ("only_fixture", "site", "broker")
    )
    start, control, page, settle = (
        getattr(test_kept.KeptFields, name) for name in ("start", "control", "page", "settle")
    )
    owner = {"role": "owner", "peer": "phone"}

    def setUp(self):
        with patch.object(test_home, "Site", Site):
            test_home.HomeTest.setUp(self)
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        self.enterContext(patch.object(Site, "pages", {"/page": PAGE}))

    @contextmanager
    def viewer(self, settles=True, limit=None, private=True):
        """The viewer in an application. rules can hold back, refuse or lose the reply to any command."""
        Site.pages["/parent"] = PARENT.replace("SETTLE", "settle: true" if settles else "other: true")
        if limit:
            source = (STATIC / "settle.js").read_text()
            assert "LIMIT = 19000" in source
            Site.pages["/settle.js"] = source.replace("LIMIT = 19000", f"LIMIT = {limit}")
        turn, state = threading.Condition(), SimpleNamespace(n=1)
        rules, sent = {}, []

        def relay(q):
            n = q.pop("n")
            with turn:
                turn.wait_for(lambda: state.n == n, 20)
                rule = rules.get(q["op"])
                sent.append(q)
                refused = isinstance(rule, str) and rule
                caller = {"tab": self.tab, "generation": self.generation, "as": self.owner}
                rid = None if refused else self.send("command", command=q, **caller)
                state.n += 1
                turn.notify_all()
            if refused:
                return b"" if refused == "lost" else protocol.packet({"refused": refused})[4:]
            reply = self.fetch(rid)
            if rule:
                rule.wait(30)
            return protocol.packet(*reply)[4:]

        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "page")
            self.control(private=private)
            stack.enter_context(patch.object(Site, "relay", staticmethod(relay)))
            prefs = browser.preferences
            more = {"network.http.max-persistent-connections-per-server": 40}
            with patch.object(browser, "preferences", lambda base, port: prefs(base, port) | more):
                firefox = stack.enter_context(browser.firefox(os.getenv("FIREFOX", "firefox")))
            firefox.navigate("go", self.url + "parent")

            def until(done, seconds=10):
                end = time.monotonic() + seconds
                while not (value := done()):
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.02)
                return value

            def outside(script, *args):
                firefox.driver("WebDriver:SwitchToFrame", id=None)
                try:
                    return firefox.content(script, *args)
                finally:
                    element = firefox.content("return document.querySelector('iframe')")
                    firefox.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))

            def said():
                every = json.loads(outside("return JSON.stringify(window.wrappedJSObject.said)"))
                return [m for m in every if m["type"].startswith("settle")]

            def answer(attempt, seconds=10):
                return until(lambda: next((m["ok"] for m in said() if m.get("attempt") == attempt), None) is not None
                             and [m for m in said() if m.get("attempt") == attempt], seconds)[0]["ok"]

            def settle(attempt, seconds=10):
                outside("window.wrappedJSObject.settle(arguments[0])", attempt)
                return answer(attempt, seconds)

            def pointer(*steps):
                scale = firefox.content("return document.getElementById('stage').getBoundingClientRect().width / 1280")
                left, top = firefox.content("const r = document.getElementById('stage').getBoundingClientRect(); return [r.x, r.y]")
                actions = [
                    dict(type=step, button=0) if isinstance(step, str)
                    else dict(type="pointerMove", duration=60, x=round(left + step[0] * scale), y=round(top + step[1] * scale))
                    for step in steps
                ]
                mouse = dict(type="pointer", id="mouse", parameters=dict(pointerType="mouse"), actions=actions)
                firefox.driver("WebDriver:PerformActions", actions=[mouse])

            def click(y, x=LEFT):
                pointer((x, y), "pointerDown", "pointerUp")

            def press(*keys):
                actions = [dict(type=t, value=k) for k in keys for t in ("keyDown", "keyUp")]
                firefox.driver("WebDriver:PerformActions", actions=[dict(type="key", id="kb", actions=actions)])

            until(lambda: firefox.content("return !!document.querySelector('iframe')"))
            outside("return true")
            until(lambda: firefox.content("return document.body.dataset.ready"))
            time.sleep(0.3)
            yield SimpleNamespace(
                content=firefox.content, outside=outside, said=said, answer=answer, settle=settle, until=until,
                pointer=pointer, click=click, press=press, rules=rules, sent=sent,
                ask=lambda attempt: outside("window.wrappedJSObject.settle(arguments[0])", attempt),
            )

    def value(self, name):
        return self.page(f"return document.querySelector('[name={name}]').value")

    def test_typed_at_the_last_moment(self):
        """Text typed before Firefox even confirmed the click must be on the page when the answer comes, in every kind of field."""
        with self.viewer() as v:
            self.assertEqual(v.said(), [{"type": "settleReady"}])
            code = "return [...document.querySelectorAll('#code input')].map(i => i.value).join('')"
            text = "return document.querySelector('#rich').textContent"
            for attempt, (y, typed, read) in enumerate([
                (PLAIN, "Zażółć gęślą", lambda: self.value("plain")),
                (SECRET, "hunter2 ąę", lambda: self.value("secret")),
                (CODE, "3781", lambda: self.page(code)),
                (RICH, "Dear Anna", lambda: self.page(text)),
            ], 1):
                with self.subTest(typed):
                    gate = v.rules["point"] = threading.Event()
                    v.click(y)
                    v.until(lambda: v.content("return !!document.getElementById('edit')"))
                    v.press(*typed)
                    v.ask(attempt)
                    time.sleep(0.4)
                    self.assertEqual(len(v.said()), attempt)
                    gate.set()
                    self.assertTrue(v.answer(attempt))
                    self.assertEqual(read(), typed)
            # A word that the system still composes.
            del v.rules["point"]
            v.click(PLAIN, 230)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            v.content("""const el = document.getElementById('edit')
                el.dispatchEvent(new window.CompositionEvent('compositionstart'))
                el.value = 'かな'""")
            self.assertTrue(v.settle(9))
            self.assertEqual(self.value("plain"), "かな")

    def test_nothing_to_wait_for(self):
        """An empty queue is settled at once, also while the view waits for the page to change or a question stays open."""
        with self.viewer() as v:
            began = time.monotonic()
            self.assertTrue(v.settle(1))
            self.assertLess(time.monotonic() - began, 1)
            # A click on nothing, and one whose target is gone, lose nothing.
            v.click(600, 900)
            v.rules["point"] = "moved"
            v.click(BUTTON)
            self.assertTrue(v.settle(2))
            self.assertEqual(self.page("return window.wrappedJSObject.clicks"), 0)
            del v.rules["point"]
            self.page("setTimeout(() => confirm('Sure?'), 0)")
            v.until(lambda: v.content("return !document.getElementById('question').hidden"))
            self.assertTrue(v.settle(3))
            # The answer to it counts.
            gate = v.rules["dialog"] = threading.Event()
            v.content("document.getElementById('accept').click()")
            v.ask(4)
            time.sleep(0.4)
            self.assertEqual(len(v.said()), 4)
            gate.set()
            self.assertTrue(v.answer(4))
            v.rules["dialog"] = "changed"
            self.page("setTimeout(() => confirm('Again?'), 0)")
            v.until(lambda: v.content("return !document.getElementById('question').hidden"))
            v.content("document.getElementById('accept').click()")
            self.assertFalse(v.settle(5))

    def test_refused(self):
        """Input that was refused for good must be reported once, whatever happened to the page since."""
        with self.viewer() as v:
            for attempt, reason in enumerate(("stale", "busy", "dialog"), 1):
                with self.subTest(reason):
                    v.click(SECRET)
                    v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
                    v.rules["insert"] = reason
                    v.press("a")
                    self.assertFalse(v.settle(attempt * 2))
                    del v.rules["insert"]
                    self.assertTrue(v.settle(attempt * 2 + 1))
                    self.assertEqual(self.value("secret"), "")
            # The text goes down with the click that should have opened its field.
            gate = v.rules["insert"] = threading.Event()
            gate.set()
            v.rules["point"] = "moved"
            v.content(TYPE_AT_ONCE)
            v.click(PLAIN)
            self.assertFalse(v.settle(20))
            v.rules["point"] = "busy"
            v.click(BUTTON)
            self.assertFalse(v.settle(21))
            del v.rules["point"]
            v.rules["select"] = "option"
            v.click(LIST)
            v.until(lambda: v.content("return !!document.getElementById('choices')"))
            v.press("\ue015", "\ue007")
            self.assertFalse(v.settle(22))
            del v.rules["select"]
            v.click(LIST)
            v.until(lambda: v.content("return !!document.getElementById('choices')"))
            v.press("\ue015", "\ue007")
            self.assertTrue(v.settle(23))
            self.assertEqual(self.value("list"), "Two")
            # The page loads again while Enter still waits behind the text.
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            gate = v.rules["edit"] = threading.Event()
            v.press("a", "\ue007")
            v.until(lambda: self.value("plain") == "a")
            before = len(v.sent)
            self.page("window.wrappedJSObject.old = true; location.reload()")
            v.until(lambda: self.page("return !window.wrappedJSObject.old && document.readyState === 'complete'"))
            v.until(lambda: v.content("return !document.getElementById('edit')"))
            time.sleep(0.5)
            gate.set()
            self.assertFalse(v.settle(24))
            self.assertNotIn("key", [q["op"] for q in v.sent[before:]])
            self.assertTrue(v.settle(25))

    def test_slow_reply(self):
        """The answer waits for a slow reply, gives up in time, and a newer request replaces an older one."""
        with self.viewer(limit=2500) as v:
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            gate = v.rules["edit"] = threading.Event()
            v.press("a")
            v.ask(1)
            time.sleep(0.5)
            v.ask(2)
            time.sleep(0.5)
            self.assertEqual(len(v.said()), 1)
            gate.set()
            self.assertTrue(v.answer(2))
            self.assertEqual([m.get("attempt") for m in v.said()], [None, 2])
            # The application took the focus away meanwhile.
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            gate = v.rules["edit"] = threading.Event()
            v.press("b")
            began = time.monotonic()
            self.assertFalse(v.settle(3))
            self.assertAlmostEqual(time.monotonic() - began, 2.6, delta=0.6)
            # The person knows about this one, so the next attempt goes through.
            self.assertTrue(v.settle(4))
            gate.set()
            self.assertTrue(v.settle(5))

    def test_lost_connection(self):
        """Input lost with the connection must be reported, also what was still queued behind it, and nothing else."""
        with self.viewer() as v:
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            v.rules["edit"] = "lost"
            v.press("a")
            v.until(lambda: any(q["op"] == "attach" for q in v.sent[1:]))
            del v.rules["edit"]
            v.until(lambda: v.content("return document.body.dataset.ready"))
            self.assertFalse(v.settle(1))
            self.assertTrue(v.settle(2))
            # The click takes the connection with it. The text behind it never leaves.
            v.rules["point"] = "lost"
            v.content(TYPE_AT_ONCE)
            v.click(PLAIN)
            v.until(lambda: v.sent[-1]["op"] == "attach")
            del v.rules["point"]
            v.until(lambda: v.content("return document.body.dataset.ready"))
            self.assertFalse(v.settle(3))
            self.assertEqual(self.value("plain"), "")
            v.rules["sync"] = "lost"
            v.click(BUTTON)
            v.until(lambda: any(q["op"] == "sync" for q in v.sent[-3:]))
            del v.rules["sync"]
            v.until(lambda: v.content("return document.body.dataset.ready"))
            self.assertTrue(v.settle(4))

    def test_held_drag(self):
        """A drag that is still held must end where the pointer is, before the answer."""
        with self.viewer() as v:
            v.pointer((46, SLIDER), "pointerDown", (100, SLIDER), (140, SLIDER))
            v.until(lambda: int(self.value("slider")) > 60)
            v.content("window.requestAnimationFrame(() => {})")
            v.pointer((190, SLIDER))
            self.assertTrue(v.settle(1))
            self.assertGreater(int(self.value("slider")), 130)
            self.assertEqual([q["step"] for q in v.sent if q["op"] == "grab" and q["step"] != "move"], ["start", "end"])
            before = self.value("slider")
            v.pointer((80, SLIDER), "pointerUp")
            time.sleep(0.3)
            self.assertEqual(self.value("slider"), before)
            # The frame can lose the focus long before the question arrives.
            v.pointer((190, SLIDER), "pointerDown", (150, SLIDER), (140, SLIDER))
            v.until(lambda: int(self.value("slider")) < 130)
            v.content("window.dispatchEvent(new window.Event('blur'))")
            self.assertTrue(v.settle(4))
            self.assertAlmostEqual(int(self.value("slider")), 100, delta=6)
            self.assertEqual([q["step"] for q in v.sent if q["op"] == "grab" and q["step"] != "move"], ["start", "end"] * 2)
            v.pointer("pointerUp")
            # Its end is lost.
            v.pointer((190, SLIDER), "pointerDown", (150, SLIDER), (120, SLIDER))
            v.until(lambda: int(self.value("slider")) < 100)
            v.rules["grab"] = "hold"
            self.assertFalse(v.settle(2))
            self.assertTrue(v.settle(3))

    def test_unfinished_scroll(self):
        """The page must be where the person scrolled to when the answer comes."""
        with self.viewer() as v:
            v.content("""const view = document.getElementById('view')
                view.scrollTop = 900 * document.getElementById('stage').getBoundingClientRect().width / 1280""")
            self.assertTrue(v.settle(1))
            self.assertAlmostEqual(self.page("return scrollY"), 900, delta=2)

    def test_upload(self):
        """Files must be with the page before the answer, and a failed transfer is reported once."""
        with self.viewer() as v:
            def choose(name):
                v.click(410)
                v.until(lambda: v.content("return !document.getElementById('upload').hidden"))
                v.content("""const files = document.getElementById('files')
                    files.mozSetFileArray([new window.File(['content'], arguments[0])])
                    files.dispatchEvent(new window.Event('change'))""", name)

            gate = v.rules["upload"] = threading.Event()
            choose("one.txt")
            v.ask(1)
            time.sleep(0.5)
            self.assertEqual(len(v.said()), 1)
            gate.set()
            self.assertTrue(v.answer(1))
            names = "return [...document.querySelector('[type=file]').files].map(f => f.name).join()"
            self.assertEqual(self.page(names), "one.txt")
            v.rules["upload"] = "space"
            choose("two.txt")
            self.assertFalse(v.settle(2))
            self.assertTrue(v.settle(3))
            # The same card offers another try, which counts again.
            del v.rules["upload"]
            v.content("document.getElementById('choose').click()")
            self.assertTrue(v.settle(4))
            self.assertEqual(self.page(names), "two.txt")

    def test_not_asked_for(self):
        """Without the option the viewer neither announces nor answers anything."""
        with self.viewer(settles=False) as v:
            v.ask(1)
            v.outside("document.querySelector('iframe').inert = false")
            v.click(BUTTON)
            v.until(lambda: self.page("return window.wrappedJSObject.clicks") == 1)
            self.assertEqual(v.said(), [])


if __name__ == "__main__":
    unittest.main()
