# SPDX-License-Identifier: MPL-2.0
"""Before a hand-back the viewer must say truthfully whether everything the person did has arrived."""

import json
import os
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from multiprocessing import parent_process
from multiprocessing.util import Finalize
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
      let started
      settle = attempt => {
        started = performance.now()
        frame.inert = true
        port1.postMessage({ type: 'settle', attempt })
      }
      port1.onmessage = async ({ data }) => {
        if (data.type === 'settled') {
          globalThis.elapsed = performance.now() - started
          frame.inert = !!globalThis.keep
        }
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
    document.body.insertAdjacentHTML('beforeend', '<button style="position:fixed;right:0;bottom:0">Back</button>')
  })
</script>"""
PAGE = STYLE + """<title>Form</title><style>body > * { position: absolute; left: 40px }</style>
  <input name=plain style="top:20px"><input name=secret type=password style="top:70px">
  <div id=code style="top:120px">""" + "<input maxlength=1 autocomplete=one-time-code style='width:30px'>" * 4 + """</div>
  <select name=list style="top:170px;width:200px;height:30px"><option>One<option>Two<option>Three</select>
  <input type=range name=slider max=200 value=0 style="top:220px;width:200px">
  <div id=rich contenteditable style="top:270px;width:300px;height:60px;outline:1px solid"></div>
  <button style="top:350px;width:120px;height:30px">Press</button>
  <input name=one maxlength=6 autocomplete=one-time-code style="left:400px;top:20px">
  <input type=file name=files style="top:400px"><p style="top:3000px">End</p>
  <script>
    clicks = 0
    document.querySelector('button').onclick = () => clicks++
    const boxes = [...document.querySelectorAll('#code input')]
    boxes.forEach((box, i) => (box.oninput = () => box.value && boxes[i + 1]?.focus()))
    entered = 0
    boxes[3].onkeydown = e => (entered += e.key === 'Enter')
  </script>"""
# The first key comes right behind the click, before any reply can.
TYPE_AT_ONCE = """document.getElementById('view')
    .addEventListener('pointerup', () => document.execCommand('insertText', false, 'x'), { once: true })"""
# A tap, with the events of a finger in their order.
TAP = """const view = document.getElementById('view'), r = document.getElementById('stage').getBoundingClientRect()
    const at = { clientX: r.x + r.width * arguments[0] / 1280, clientY: r.y + r.width * arguments[1] / 1280, bubbles: true }
    for (const type of ['pointerdown', 'pointerup', 'pointerleave', 'click'])
      view.dispatchEvent(new window.PointerEvent(type, { ...at, isPrimary: true, pointerType: 'touch' }))"""
# A word composed by the system, in the order of this Firefox. With done it is finished.
COMPOSE = """const [text, done] = arguments
    const tip = (this.tip ??= Cc['@mozilla.org/text-input-processor;1'].createInstance(Ci.nsITextInputProcessor))
    if (!tip.beginInputTransactionForTests(window)) throw Error('no input')
    for (let n = 1; n <= text.length; n++) {
      tip.setPendingCompositionString(text.slice(0, n))
      tip.appendClauseToPendingComposition(n, tip.ATTR_RAW_CLAUSE)
      tip.setCaretInPendingComposition(n)
      tip.flushPendingComposition()
    }
    if (done) tip.commitComposition()"""
# The same in the order of Chrome, where nothing follows compositionend.
COMPOSE_LIKE_CHROME = """const [text] = arguments, el = document.getElementById('edit')
    el.dispatchEvent(new window.CompositionEvent('compositionstart', { data: '' }))
    const before = el.value.slice(0, el.selectionStart), after = el.value.slice(el.selectionEnd)
    for (let n = 1; n <= text.length; n++) {
      const data = text.slice(0, n), more = { data, inputType: 'insertCompositionText', isComposing: true }
      el.dispatchEvent(new window.InputEvent('beforeinput', more))
      el.dispatchEvent(new window.CompositionEvent('compositionupdate', { data }))
      el.value = before + data + after
      el.setSelectionRange(before.length + n, before.length + n)
      el.dispatchEvent(new window.InputEvent('input', more))
    }
    el.dispatchEvent(new window.CompositionEvent('compositionend', { data: text }))"""
# The keyboard has not finished the word yet.
UNFINISHED = COMPOSE_LIKE_CHROME[: COMPOSE_LIKE_CHROME.rindex("el.dispatchEvent")]
# What a keyboard does to the field, with the events of one engine around it.
KEYBOARD = """const [engine, from, to, text, kind] = arguments, el = document.getElementById('edit')
    const fire = (type, isComposing, data, inputType) =>
      el.dispatchEvent(new window.InputEvent(type, { isComposing, data, inputType, bubbles: true }))
    const put = (from, to, text) => {
      const old = [...el.value]
      el.value = old.slice(0, from).join('') + text + old.slice(to).join('')
      el.setSelectionRange(from + text.length, from + text.length)
    }
    const change = (composing, from, to, text, type) => {
      if (kind !== 'fill') fire('beforeinput', composing, text, type)
      put(from, to, text)
      fire('input', composing, text, type)
    }
    if (kind !== 'compose') return change(false, from, to, text, kind)
    const word = (type, data) => el.dispatchEvent(new window.CompositionEvent(type, { data }))
    word('compositionstart', '')
    let end = to
    for (let n = 1; n <= text.length; n++, end = from + n - 1) {
      word('compositionupdate', text.slice(0, n))
      change(true, from, end, text.slice(0, n), 'insertCompositionText')
    }
    if (engine === 'Safari') {
      change(true, from, end, '', 'deleteCompositionText')
      change(false, from, from, text, 'insertFromComposition')
    }
    word('compositionend', text)
    if (engine === 'Firefox') fire('input', false, text, 'insertCompositionText')"""
WORDS = [
    # what the keyboard does, what is there before, the change, and the result with one more key
    ("types", "", None, "abć", "abć!"),
    ("composes a word", "ab", (2, 2, "zażółć", "compose"), None, "abzażółć!"),
    ("composes a code", "", (0, 0, "3781", "compose"), None, "3781!"),
    ("corrects an earlier word", "helo wo", (0, 4, "hello", "insertReplacementText"), None, "hello! wo"),
    ("composes again further left", "abcdef", (1, 3, "XYZ", "compose"), None, "aXYZ!def"),
    ("fills in at once", "ab", (0, 2, "s3cret", "fill"), None, "s3cret!"),
    ("deletes", "abcd", (1, 2, "", "deleteContentBackward"), None, "a!cd"),
]
ONE_BOX = [
    ("types", "", None, "378", "3789"),
    ("composes a word", "12", (2, 2, "34", "compose"), None, "12349"),
    ("composes a code", "", (0, 0, "3781", "compose"), None, "37819"),
    ("corrects an earlier word", "1235", (0, 4, "1234", "insertReplacementText"), None, "12349"),
    ("composes again further left", "12345", (1, 3, "99", "compose"), None, "199945"),
    ("fills in at once", "12", (0, 2, "37812", "fill"), None, "378129"),
    ("deletes", "1234", (1, 2, "", "deleteContentBackward"), None, "1934"),
]
BOXES = [
    ("types", "", None, "3781", "3781"),
    ("composes a word", "37", (2, 2, "81", "compose"), None, "3781"),
    ("composes a code", "", (0, 0, "3781", "compose"), None, "3781"),
    ("corrects an earlier word", "378", (0, 3, "3781", "insertReplacementText"), None, "3781"),
    ("composes again further left", "3991", (1, 3, "78", "compose"), None, "3781"),
    ("fills in at once", "3", (0, 1, "3781", "fill"), None, "3781"),
    ("deletes", "37981", (2, 3, "", "deleteContentBackward"), None, "3781"),
]
# A paste as the browser reports it.
PASTE = """window.eval('text => {' +
    'const paste = new Event("paste", { cancelable: true });' +
    'paste.clipboardData = { getData: () => text };' +
    'document.getElementById("edit").dispatchEvent(paste) }')(arguments[0])"""
CODES = "return [...document.querySelectorAll('#code input')].map(i => i.value).join('')"
LEFT, PLAIN, SECRET, CODE, LIST, SLIDER, RICH, BUTTON = 60, 35, 85, 135, 185, 235, 290, 365


class Settle(unittest.TestCase):
    only_fixture, site, broker = (
        getattr(test_home.HomeTest, name) for name in ("only_fixture", "site", "broker")
    )
    start, control, page, settle = (
        getattr(test_kept.KeptFields, name) for name in ("start", "control", "page", "settle")
    )
    owner = {"role": "owner", "peer": "phone"}
    # The Firefox that shows the viewer, and what ends it.
    shared = None

    @classmethod
    def tearDownClass(cls):
        # The pool runs a separate unittest suite for each method. Direct runs
        # and isolated retries still close the viewer at the end of the suite.
        if parent_process() is None:
            cls.end_shared()

    @classmethod
    def end_shared(cls):
        if cls.shared:
            (_, close), cls.shared = cls.shared, None
            close()

    @contextmanager
    def viewer_firefox(self):
        """One viewer per worker. After a failure the next test gets a new one."""
        cls = type(self)
        if not cls.shared:
            prefs = browser.preferences
            more = {"network.http.max-persistent-connections-per-server": 40}
            with ExitStack() as stack:
                with patch.object(browser, "preferences", lambda base, port: prefs(base, port) | more):
                    firefox = stack.enter_context(browser.firefox(os.getenv("FIREFOX", "firefox")))
                # Pool workers can exit without running atexit callbacks.
                cls.shared = firefox, Finalize(None, stack.pop_all().close, exitpriority=0)
        firefox = cls.shared[0]
        try:
            yield firefox
            # Nothing stays pressed, and the viewer is gone before its site and broker.
            firefox.driver("WebDriver:SwitchToFrame", id=None)
            firefox.driver("WebDriver:ReleaseActions")
            firefox.navigate("go", "about:blank")
        except BaseException:
            cls.end_shared()
            raise

    def setUp(self):
        with patch.object(test_home, "Site", Site):
            test_home.HomeTest.setUp(self)
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        self.enterContext(patch.object(Site, "pages", {"/page": PAGE}))

    @contextmanager
    def viewer(self, settles=True, limit=None, private=True, patience=None):
        """The viewer in an application. rules can hold back, refuse or lose the reply to any command."""
        Site.pages["/parent"] = PARENT.replace("SETTLE", "settle: true" if settles else "other: true")
        if limit:
            source = (STATIC / "settle.js").read_text()
            assert "LIMIT = 19000" in source
            Site.pages["/settle.js"] = source.replace("LIMIT = 19000", f"LIMIT = {limit}")
        if patience:
            source = (STATIC / "main.js").read_text()
            assert "until = now() + 60000" in source
            Site.pages["/main.js"] = source.replace("until = now() + 60000", f"until = now() + {patience}")
        turn, state = threading.Condition(), SimpleNamespace(n=1)
        rules, sent = {}, []

        def relay(q):
            n = q.pop("n")
            with turn:
                turn.wait_for(lambda: state.n == n, 20)
                rule = rules.get(q["op"])
                sent.append(q)
                refused = isinstance(rule, (str, dict)) and rule
                caller = {"tab": self.tab, "generation": self.generation, "as": self.owner}
                rid = None if refused else self.send("command", command=q, **caller)
                state.n += 1
                turn.notify_all()
            if refused:
                answer = refused if isinstance(refused, dict) else {"refused": refused}
                return b"" if refused == "lost" else protocol.packet(answer)[4:]
            reply = self.fetch(rid)
            if rule:
                rule.wait(30)
            return protocol.packet(*reply)[4:]

        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "page")
            self.control(private=private)
            stack.enter_context(patch.object(Site, "relay", staticmethod(relay)))
            firefox = stack.enter_context(self.viewer_firefox())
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
                def reply():
                    return next((m for m in said() if m.get("attempt") == attempt and "ok" in m), None)

                return until(reply, seconds)["ok"]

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

    def table(self, engine):
        """Everything a keyboard does must arrive exactly once and at its place, in every kind of field."""
        with self.viewer() as v:
            fields = [
                ("plain", PLAIN, LEFT, WORDS, "!", lambda: self.value("plain")),
                ("password", SECRET, LEFT, WORDS, "!", lambda: self.value("secret")),
                ("one box", PLAIN, 420, ONE_BOX, "9", lambda: self.value("one")),
                ("several boxes", CODE, LEFT, BOXES, "", lambda: self.page(CODES)),
            ]
            attempt = 0
            for field, y, x, rows, more, read in fields:
                for does, before, change, typed, expected in rows:
                    # Only composition emits a different sequence of events per engine.
                    if engine != "Chrome" and (not change or change[3] != "compose"):
                        continue
                    with self.subTest(field=field, does=does):
                        attempt += 1
                        v.click(BUTTON)
                        v.until(lambda: self.page("return document.activeElement.localName") == "button")
                        self.page("for (const i of document.querySelectorAll('input:not([type=range],[type=file])')) i.value = ''")
                        v.click(y, x)
                        v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
                        self.assertNotEqual(v.content("return document.getElementById('edit').maxLength"), 1)
                        gate = threading.Event()
                        if field == "several boxes":
                            v.rules["insert"] = gate
                        v.press(*before, *(typed or ""))
                        if change:
                            start, end, text, kind = change
                            if engine == "Firefox" and kind == "compose":
                                v.content("document.getElementById('edit').setSelectionRange(...arguments)", start, end)
                                v.content(COMPOSE, text, True)
                            else:
                                v.content(KEYBOARD, engine, start, end, text, kind)
                        v.press(*more)
                        gate.set()
                        ok = v.settle(attempt)
                        v.rules.clear()
                        self.assertEqual((read(), ok), (expected, True))

    def test_keyboard_like_chrome(self):
        self.table("Chrome")

    def test_keyboard_like_safari(self):
        self.table("Safari")

    def test_keyboard_in_firefox(self):
        self.table("Firefox")

    def test_never_overwrites(self):
        """Going on must not open a field that the page has changed, and never write over what the page has put there."""
        with self.viewer() as v:
            attempts = iter(range(1, 100))
            state = "return document.activeElement.id"

            def edit(y, text):
                v.click(BUTTON)
                v.until(lambda: self.page("return document.activeElement.localName") == "button")
                self.page("for (const name of ['plain', 'secret']) document.querySelector(`[name=${name}]`).value = ''")
                v.click(y)
                v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
                v.press(*text)
                v.until(lambda: self.value("plain" if y == PLAIN else "secret") == text)

            def fails():
                self.assertFalse(v.settle(next(attempts)))
                v.outside("document.querySelector('iframe').focus()")

            # Firefox itself refuses it, because the page has emptied the field.
            edit(SECRET, "abc")
            self.page("document.querySelector('[name=secret]').value = ''")
            v.press("d")
            fails()
            time.sleep(0.5)
            self.assertNotEqual(v.content(state), "edit")
            # Nobody knows whether this one arrived.
            for rule in ("lost", {"refused": "render", "outcome": "unknown"}):
                edit(PLAIN, "abc")
                v.rules["edit"] = rule
                v.press("d")
                v.until(lambda: any(q["op"] == "edit" and q["value"] == "abcd" for q in v.sent))
                v.rules.clear()
                v.until(lambda: v.content("return document.body.dataset.ready"))
                fails()
                time.sleep(0.5)
                self.assertNotEqual(v.content(state), "edit")
                v.sent.clear()
            # Here the field opens again, but the page changes it before the next key.
            for y, name in ((PLAIN, "plain"), (SECRET, "secret")):
                edit(y, "abc")
                op = "edit" if name == "plain" else "insert"
                v.rules[op] = "busy"
                v.press("d")
                self.assertFalse(v.settle(next(attempts)))
                v.rules.clear()
                self.page(f"document.querySelector('[name={name}]').value = 'from the page'")
                v.outside("document.querySelector('iframe').focus()")
                v.until(lambda: v.content(state) == "edit")
                v.press("e", "f")
                fails()
                self.assertEqual(self.value(name), "from the page")
                time.sleep(0.5)
                self.assertNotEqual(v.content(state), "edit")
            # A key that the person presses first wins, too.
            edit(PLAIN, "abc")
            v.rules["edit"] = "busy"
            v.press("d")
            v.outside("document.querySelector('button').focus()")
            self.assertFalse(v.settle(next(attempts)))
            v.rules.clear()
            v.content("document.body.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Shift', bubbles: true }))")
            v.outside("document.querySelector('iframe').focus()")
            time.sleep(0.5)
            self.assertNotEqual(v.content(state), "edit")

    def test_waiting_for_the_focus_ends(self):
        """The viewer must not wait forever for a focus that the application never gives back."""
        with self.viewer(patience=300) as v:
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            v.rules["edit"] = "busy"
            v.press("d")
            v.outside("document.querySelector('button').focus()")
            self.assertFalse(v.settle(1))
            time.sleep(0.8)
            v.outside("document.querySelector('iframe').focus()")
            time.sleep(0.5)
            self.assertNotEqual(v.content("return document.activeElement.id"), "edit")

    def test_composed_secret(self):
        """Text that a phone composes must reach a password or a code once, finished or not, whatever the browser's order of events."""
        with self.viewer() as v:
            def clear():
                v.click(BUTTON)
                v.until(lambda: self.page("return document.activeElement.localName") == "button")
                self.page("for (const i of document.querySelectorAll('[name=secret], #code input')) i.value = ''")

            def edit(y):
                clear()
                v.click(y)
                v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))

            for attempt, (name, compose) in enumerate([
                ("finished", lambda text: v.content(COMPOSE, text, True)),
                ("unfinished", lambda text: v.content(COMPOSE, text, False)),
                ("like Chrome", lambda text: v.content(COMPOSE_LIKE_CHROME, text)),
            ], 1):
                with self.subTest(name):
                    edit(SECRET)
                    v.press("a", "b")
                    compose("zażółć")
                    self.assertTrue(v.settle(attempt * 10))
                    self.assertEqual(self.value("secret"), "abzażółć")
                    edit(SECRET)
                    v.press("a")
                    compose("ób")
                    if name != "unfinished":
                        v.press("c")
                    v.until(lambda: self.value("secret").startswith("a"))
                    self.assertTrue(v.settle(attempt * 10 + 1))
                    self.assertEqual(self.value("secret"), "aób" + ("" if name == "unfinished" else "c"))
                    clear()
                    # The whole code as one word, before the box is even there.
                    gate = v.rules["point"] = threading.Event()
                    v.click(CODE)
                    v.until(lambda: v.content("return !!document.getElementById('edit')"))
                    compose("3781")
                    v.ask(attempt * 10 + 2)
                    gate.set()
                    self.assertTrue(v.answer(attempt * 10 + 2))
                    self.assertEqual(self.page(CODES), "3781")
                    del v.rules["point"]
            # A phone names no keys. The next digits come while Firefox looks for the box.
            edit(CODE)
            gate = v.rules["insert"] = threading.Event()
            v.press("3")
            v.content("document.execCommand('insertText', false, '7')")
            v.content(COMPOSE_LIKE_CHROME, "81")
            gate.set()
            self.assertTrue(v.settle(90))
            self.assertEqual(self.page(CODES), "3781")
            # The click is confirmed in the middle of a word. Replacing it there would break it up.
            clear()
            gate = v.rules["point"] = threading.Event()
            v.click(SECRET)
            v.until(lambda: v.content("return !!document.getElementById('edit')"))
            v.content(COMPOSE, "Zo", False)
            gate.set()
            v.until(lambda: self.page("return document.activeElement.name") == "secret")
            time.sleep(0.4)
            self.assertEqual(v.content("return document.getElementById('edit').value"), "Zo")
            v.content(COMPOSE, "Zoë", True)
            v.press("!")
            self.assertTrue(v.settle(89))
            self.assertEqual(self.value("secret"), "Zoë!")
            del v.rules["point"]
            # A keyboard finishes the word only after it was sent.
            edit(SECRET)
            v.content(UNFINISHED, "Zoë")
            self.assertTrue(v.settle(93))
            v.content("""const el = document.getElementById('edit')
                el.value += 'Zoë'
                el.dispatchEvent(new window.CompositionEvent('compositionend', { data: 'Zoë' }))""")
            self.assertTrue(v.settle(94))
            self.assertEqual(self.value("secret"), "Zoë")
            # The cursor stays behind a word that ends only after it was sent.
            edit(SECRET)
            v.press(*"abcd")
            v.content("document.getElementById('edit').setSelectionRange(2, 2)")
            v.content(UNFINISHED, "Zo")
            self.assertTrue(v.settle(95))
            v.content("document.getElementById('edit').dispatchEvent(new window.CompositionEvent('compositionend', { data: 'Zo' }))")
            self.assertEqual(v.content("return document.getElementById('edit').selectionEnd"), 4)
            self.assertEqual(self.value("secret"), "abZocd")
            # A plain field sends such a word once as well.
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            v.sent.clear()
            v.content(COMPOSE, "zaż", False)
            v.click(BUTTON)
            self.assertTrue(v.settle(96))
            self.assertEqual([q["value"] for q in v.sent if q["op"] == "edit"], ["zaż"])
            # Leaving the field in the middle of a word keeps the word.
            edit(SECRET)
            v.content(UNFINISHED, "Zoë")
            v.click(PLAIN)
            self.assertTrue(v.settle(91))
            self.assertEqual(self.value("secret"), "Zoë")
            # There is no room for this one, and nobody looks any more.
            self.page("document.querySelector('[name=secret]').maxLength = 4")
            edit(SECRET)
            v.content(COMPOSE_LIKE_CHROME, "abcdef")
            self.assertFalse(v.settle(92))

    def test_split_code(self):
        """The rest of a code and its Enter must arrive although the frame lost the focus early, or be reported."""
        with self.viewer() as v:
            def type_code():
                v.click(BUTTON)
                v.until(lambda: self.page("return document.activeElement.localName") == "button")
                self.page("for (const i of document.querySelectorAll('#code input')) i.value = ''")
                v.click(CODE)
                v.until(lambda: v.content("return document.querySelector('#edit.confirmed')?.ariaLabel === 'One-time code'"))
                gate = v.rules["insert"] = threading.Event()
                v.press(*"3781", "\ue007")
                return gate

            entered = "return window.wrappedJSObject.entered"
            gate = type_code()
            v.outside("document.querySelector('iframe').inert = true")
            v.until(lambda: v.content("return document.activeElement === document.body"))
            gate.set()
            v.until(lambda: self.page(CODES) == "3781")
            self.assertTrue(v.settle(1))
            self.assertEqual(self.page(entered), 1)
            # The last box lets go by itself, so nothing is left that takes Enter.
            self.page("const boxes = [...document.querySelectorAll('#code input')]; boxes[3].oninput = null"
                      "; boxes[3].addEventListener('input', () => boxes[3].blur())")
            type_code().set()
            self.assertFalse(v.settle(2))
            self.assertEqual((self.page(CODES), self.page(entered)), ("3781", 1))
            self.assertTrue(v.settle(3))
            # The person leaves before Firefox has even confirmed the first box.
            for attempt, leave in enumerate((lambda: v.click(BUTTON), "\ue007", "\ue004", "\ue00c"), 10):
                with self.subTest(leave=leave):
                    v.click(BUTTON)
                    v.until(lambda: self.page("return document.activeElement.localName") == "button")
                    self.page("for (const i of document.querySelectorAll('#code input')) i.value = ''")
                    v.rules.clear()
                    gate = v.rules["point"] = threading.Event()
                    v.click(CODE)
                    v.until(lambda: v.content("return !!document.getElementById('edit')"))
                    v.press(*"3781")
                    v.press(leave) if isinstance(leave, str) else leave()
                    gate.set()
                    v.until(lambda: self.page(CODES) == "3")
                    self.assertFalse(v.settle(attempt * 2))
                    self.assertIn("Enter it again", v.content("return document.getElementById('status').textContent"))
                    self.assertTrue(v.settle(attempt * 2 + 1))
            v.rules.clear()
            # The person has moved on to the address bar here. The rest stays behind.
            gate = type_code()
            v.content("document.getElementById('url').focus()")
            v.until(lambda: v.content("return document.activeElement.id === 'url'"))
            gate.set()
            v.until(lambda: self.page(CODES) == "3")
            self.assertFalse(v.settle(4))
            self.assertTrue(v.settle(5))
            self.assertEqual((self.page(CODES), self.page(entered)), ("3", 1))
            # The same if the page does not even move on by itself.
            self.page("document.querySelector('#code input').oninput = null")
            gate = type_code()
            v.content("document.getElementById('url').focus()")
            v.until(lambda: v.content("return document.activeElement.id === 'url'"))
            gate.set()
            v.until(lambda: self.page(CODES) == "3")
            self.assertFalse(v.settle(6))
            self.assertTrue(v.settle(7))
            self.assertEqual((self.page(CODES), self.page(entered)), ("3", 1))

    def test_go_on_typing(self):
        """After a failed answer the person must go on in the same field at the same place, unless it is gone or they touch something else."""
        with self.viewer() as v:
            focused = "return document.activeElement.id"
            attempts = iter(range(1, 100))

            def fail(op):
                v.rules[op] = "busy"
                v.press("d")
                # What hands the page back takes the focus, as a button does.
                v.outside("document.querySelector('button').focus()")
                self.assertFalse(v.settle(next(attempts)))
                del v.rules[op]
                v.sent.clear()
                time.sleep(0.3)
                self.assertNotEqual(v.content(focused), "edit")

            def refocus():
                v.outside("document.querySelector('iframe').focus()")

            def ops():
                return {q["op"] for q in v.sent} - {"sync", "strip", "hover", "leave"}

            text = "return document.querySelector('#rich').textContent"
            for y, op, read in [
                (PLAIN, "edit", lambda: self.value("plain")),
                (SECRET, "insert", lambda: self.value("secret")),
                (RICH, "insert", lambda: self.page(text)),
            ]:
                with self.subTest(op, y=y):
                    v.click(y)
                    v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')")
                            or y == RICH and v.content("return !!document.getElementById('edit')"))
                    v.press("a", "b", "c", "\ue012", "X")
                    v.until(lambda: read() == "abXc")
                    fail(op)
                    refocus()
                    v.until(lambda: v.content(focused) == "edit")
                    self.assertEqual(ops(), set())
                    if y == SECRET:
                        self.assertEqual(v.content("return document.getElementById('edit').value"), "••••")
                    v.press("e")
                    self.assertTrue(v.settle(next(attempts)))
                    self.assertEqual(read(), "abXec")
                    # A good answer brings nothing back by itself.
                    refocus()
                    time.sleep(0.4)
                    self.assertEqual(v.content(focused), "")
                    self.assertEqual(ops(), {op})

            def typing():
                v.click(BUTTON)
                v.click(PLAIN)
                v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))

            # Only once per answer.
            typing()
            fail("edit")
            refocus()
            v.until(lambda: v.content(focused) == "edit")
            v.outside("const f = document.querySelector('iframe'); f.inert = true")
            v.until(lambda: v.content(focused) == "")
            v.outside("const f = document.querySelector('iframe'); f.inert = false")
            refocus()
            time.sleep(0.4)
            self.assertEqual(v.content(focused), "")
            # The frame stays inert for a while. Nothing may be used up meanwhile.
            typing()
            v.rules["edit"] = "busy"
            v.press("d")
            v.outside("window.wrappedJSObject.keep = true")
            self.assertFalse(v.settle(next(attempts)))
            del v.rules["edit"]
            time.sleep(0.4)
            self.assertNotEqual(v.content(focused), "edit")
            v.outside("window.wrappedJSObject.keep = false; document.querySelector('iframe').inert = false")
            refocus()
            v.until(lambda: v.content(focused) == "edit")
            # The person taps something else first.
            typing()
            fail("edit")
            v.click(BUTTON)
            time.sleep(0.4)
            self.assertNotEqual(v.content(focused), "edit")
            # The answer came at once. The application gives the focus back all the same.
            typing()
            v.rules["edit"] = "busy"
            v.press("d")
            self.assertFalse(v.settle(next(attempts)))
            del v.rules["edit"]
            refocus()
            v.until(lambda: v.content(focused) == "edit")
            # The page has moved the focus, or removed the field.
            for change in ("document.querySelector('[name=secret]').focus()", "document.querySelector('[name=plain]').remove()"):
                with self.subTest(change):
                    typing()
                    fail("edit")
                    self.page(change)
                    refocus()
                    time.sleep(0.5)
                    self.assertNotEqual(v.content(focused), "edit")
                    self.assertEqual(ops(), set())

    def test_changed_paste(self):
        """An edit that waited behind a paste must be reported if the page's own version of the text replaced it."""
        with self.viewer() as v:
            self.page("""document.querySelector('[name=plain]').addEventListener('paste', e => {
                e.preventDefault()
                e.target.value = 'TRANSFORMED'
            })""")
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            gate = v.rules["paste"] = threading.Event()
            v.content("""window.eval(`{
                const el = document.getElementById('edit'), paste = new Event('paste', { cancelable: true })
                paste.clipboardData = { getData: () => 'given' }
                el.dispatchEvent(paste)
                el.value = 'something else'
                el.dispatchEvent(new InputEvent('input'))
            }`)""")
            gate.set()
            self.assertFalse(v.settle(1))
            self.assertEqual(self.value("plain"), "TRANSFORMED")
            self.assertTrue(v.settle(2))
            # A password can hold the very character that hides it, also before the click is confirmed.
            for attempt, early in enumerate((False, True), 3):
                with self.subTest(early=early):
                    v.click(BUTTON)
                    v.until(lambda: self.page("return document.activeElement.localName") == "button")
                    self.page("document.querySelector('[name=secret]').value = ''")
                    gate = v.rules["point"] = threading.Event()
                    if not early:
                        gate.set()
                    v.click(SECRET)
                    v.until(lambda: v.content("return !!document.querySelector(arguments[0])", "#edit" if early else "#edit.confirmed"))
                    v.content(PASTE, "a•b")
                    v.press("c")
                    gate.set()
                    self.assertTrue(v.settle(attempt))
                    self.assertEqual(self.value("secret"), "a•bc")
            # What doesn't fit is not there, although the person has seen why.
            self.page("for (const name of ['plain', 'secret']) document.querySelector(`[name=${name}]`).maxLength = 5")
            for attempt, (y, text) in enumerate(((SECRET, "sixsix"), (PLAIN, "sixsix"), (RICH, "x" * 16001)), 5):
                with self.subTest(y=y):
                    v.click(BUTTON)
                    v.until(lambda: self.page("return document.activeElement.localName") == "button")
                    self.page("for (const name of ['plain', 'secret']) document.querySelector(`[name=${name}]`).value = ''")
                    v.click(y)
                    v.until(lambda: v.content("return document.activeElement.id") == "edit" and self.page(
                        "return document.activeElement.name || document.activeElement.id") in ("plain", "secret", "rich"))
                    time.sleep(0.2)
                    v.content(PASTE, text)
                    self.assertFalse(v.settle(attempt * 2))
                    self.assertTrue(v.settle(attempt * 2 + 1))

    def test_leaving_page(self):
        """Leaving through the page's question must not wait for the next page, like any navigation."""
        with self.viewer() as v:
            slow, requested = threading.Event(), threading.Event()

            def block(timeout):
                requested.set()
                slow.wait(timeout)

            self.addCleanup(slow.set)
            Site.pages["/next"] = STYLE + "<title>Next</title><p>Next</p>"
            self.enterContext(patch.object(Site, "slow", {"/next": SimpleNamespace(wait=block)}))
            v.click(PLAIN)
            v.until(lambda: v.content("return !!document.querySelector('#edit.confirmed')"))
            v.press("a")
            self.assertTrue(v.settle(1))
            self.page("""window.addEventListener('beforeunload', e => e.preventDefault())
                setTimeout(() => (location.href = '/next'), 0)""")
            v.until(lambda: v.content("return !document.getElementById('question').hidden"))
            v.content("document.getElementById('accept').click()")
            v.until(lambda: any(q["op"] == "dialog" for q in v.sent))
            self.assertTrue(requested.wait(5))
            self.assertTrue(v.settle(2))
            self.assertLess(v.outside("return window.wrappedJSObject.elapsed"), 1000)
            slow.set()
            v.until(lambda: self.page("return document.title") == "Next")

    def test_done_without_picture(self):
        """Input that Browser carried out is not lost if only the picture afterwards failed."""
        with self.viewer() as v:
            v.click(BUTTON)
            for attempt, outcome in enumerate(("done", "unknown", None), 1):
                v.rules["key"] = {"refused": "moved", **({"outcome": outcome} if outcome else {})}
                v.content("""document.getElementById('view')
                    .dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))""")
                self.assertEqual(v.settle(attempt), outcome == "done", outcome)
                self.assertEqual(len([q for q in v.sent if q["op"] == "key"]), attempt)

    def test_click_waits_for_nothing(self):
        """A click must leave at once, also while Firefox still answers what the pointer was over before and that it left."""
        with self.viewer() as v:
            gate = v.rules["hover"] = v.rules["leave"] = threading.Event()
            try:
                v.pointer((LEFT, PLAIN))
                v.until(lambda: any(q["op"] == "hover" for q in v.sent))
                v.content(TAP, LEFT, BUTTON)
                v.until(lambda: self.page("return window.wrappedJSObject.clicks") == 1, 5)
                pointing = lambda: [q["op"] for q in v.sent if q["op"] in ("hover", "leave", "point")]
                self.assertEqual(pointing(), ["hover", "leave", "point"])
                # On a slow connection a pointer that goes in and out must not pile up requests.
                leave = """for (let n = 0; n < 10; n++)
                    document.getElementById('view').dispatchEvent(new window.PointerEvent('pointerleave'))"""
                # The view sends none before it has the answer to the click.
                v.until(lambda: v.content(leave) or pointing().count("leave") > 1)
                v.content(leave)
                time.sleep(0.3)
                self.assertEqual(pointing().count("leave"), 2)
                # The question about a point that the view does not list is part of the click.
                v.content(TAP, 900, BUTTON)
                v.until(lambda: pointing()[3:] == ["leave", "hover"], 5)
            finally:
                gate.set()

    def test_click_after_a_waiting_scroll(self):
        """A click must not overtake a scroll that waits behind pictures, or a button in a frame refuses it."""
        inside = self.site("app.one.test") + "inside"
        Site.pages["/inside"] = """<!doctype html><body style="margin:0"><button style="width:200px;height:60px"
            onclick="parent.postMessage('clicked', '*')">Press</button>"""
        Site.pages["/page"] = STYLE + f"""<title>Long</title><body style="height:20000px">
            <iframe src="{inside}" style="position:absolute;left:40px;top:300px;border:0;width:300px;height:100px"></iframe>
            <script>clicks = 0; onmessage = e => (clicks += e.data === 'clicked')</script>"""
        with self.viewer() as v:
            time.sleep(1)  # Everything near the top has arrived.
            gate = v.rules["strip"] = threading.Event()
            began = len(v.sent)
            order = lambda: [q["op"] for q in v.sent[began:] if q["op"] in ("strip", "point") or q.get("scroll")]
            try:
                # Down until two pictures are on their way, then back. For the viewer 16 ms pass
                # from one scroll to the next, so that it sees no rest on a slow machine either.
                v.content("""const script = document.createElement('script')
                    script.textContent = `{
                      const view = document.getElementById('view'), real = performance.now.bind(performance)
                      let n = 0, time = real()
                      performance.now = () => time
                      const step = () => {
                        time += 16
                        view.scrollTop = ++n > 25 ? 100 : view.scrollTop + view.clientHeight / 14
                      }
                      view.addEventListener('scroll', function next() {
                        if (n <= 25) return setTimeout(step, 16)
                        view.removeEventListener('scroll', next)
                        const rest = time - real()
                        performance.now = () => real() + rest
                        setTimeout(() => {
                          (function () { ${arguments[0]} })(140, 230)
                          view.dataset.tapped = true
                        }, 400)
                      })
                      step()
                    }`
                    document.head.append(script)""", TAP)
                v.until(lambda: v.content("return document.getElementById('view').dataset.tapped"))
                time.sleep(0.2)
                self.assertEqual(order()[:2], ["strip", "strip"])
            finally:
                gate.set()
            v.until(lambda: {"sync", "point"} <= {*order()})
            self.assertGreaterEqual(next(q["id"] for q in v.sent if q["op"] == "point"), gecko.FRAME_BASE)
            self.assertLess(order().index("sync"), order().index("point"), order())
            v.until(lambda: self.page("return window.wrappedJSObject.clicks") == 1)

    def test_click_after_scrolling_on(self):
        """Somebody scrolls on before the last scroll is answered, and clicks a button in a frame at once."""
        inside = self.site("app.one.test") + "inside"
        Site.pages["/inside"] = """<!doctype html><body style="margin:0"><button style="width:200px;height:60px"
            onclick="parent.postMessage('clicked', '*')">Press</button>"""
        Site.pages["/page"] = STYLE + f"""<title>Long</title><body style="height:20000px">
            <iframe src="{inside}" style="position:absolute;left:40px;top:500px;border:0;width:300px;height:100px"></iframe>
            <script>clicks = 0; onmessage = e => (clicks += e.data === 'clicked')</script>"""
        with self.viewer() as v:
            time.sleep(1)  # Everything near the top has arrived.
            gate = v.rules["sync"] = threading.Event()
            began = len(v.sent)
            scrolls = lambda: [q["y"] for q in v.sent[began:] if q.get("scroll")]
            try:
                v.content("document.getElementById('view').scrollTop = 100")
                v.until(scrolls)
                v.content("document.getElementById('view').scrollTop = 300")
                time.sleep(0.3)
                v.content(TAP, 140, 230)
                v.until(lambda: any(q["op"] == "point" for q in v.sent[began:]))
                clicked = next(q for q in v.sent if q["op"] == "point")
                self.assertGreaterEqual(clicked["id"], gecko.FRAME_BASE)
                self.assertNotIn(clicked["y"], scrolls())
                v.until(lambda: self.page("return window.wrappedJSObject.clicks") == 1)
            finally:
                gate.set()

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
            # The field stays open meanwhile. The person goes on once Firefox answers again.
            v.click(PLAIN)
            v.until(lambda: v.content("return document.activeElement.id") == "edit")
            gate = v.rules["edit"] = threading.Event()
            v.press("c")
            self.assertFalse(v.settle(6))
            gate.set()
            v.outside("document.querySelector('iframe').focus()")
            v.until(lambda: v.content("return document.activeElement.id") == "edit")
            v.press("d")
            self.assertTrue(v.settle(7))
            self.assertEqual(self.value("plain"), "abcd")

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

    def test_tap_before_the_answer(self):
        """A tap counts from the question what lies there until the click, and is reported if the connection takes the question."""
        with self.viewer() as v:
            self.page("window.eval('taps = 0; onclick = () => taps++')")

            def tap():
                v.content("""const view = document.getElementById('view'), r = document.getElementById('stage').getBoundingClientRect()
                    for (const type of ['pointerdown', 'pointerup', 'click']) view.dispatchEvent(new window.PointerEvent(type,
                      { bubbles: true, isPrimary: true, pointerType: 'touch', clientX: r.x + r.width * .7, clientY: r.y + r.height * .7 }))""")

            gate = v.rules["hover"] = threading.Event()
            tap()
            v.ask(1)
            time.sleep(0.4)
            self.assertEqual(len(v.said()), 1)
            gate.set()
            self.assertTrue(v.answer(1))
            self.assertEqual(self.page("return window.wrappedJSObject.taps"), 1)
            for attempt, (reason, arrived) in enumerate([("moved", True), ("busy", False), ("lost", False)], 2):
                with self.subTest(reason):
                    v.rules["hover"] = reason
                    tap()
                    self.assertEqual(v.settle(attempt), arrived)
                    del v.rules["hover"]
                    v.until(lambda: v.content("return document.body.dataset.ready"))
            self.assertEqual(self.page("return window.wrappedJSObject.taps"), 1)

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
            # Tab takes the pointer away in the middle of a drag that only selects text.
            v.pointer((42, PLAIN), "pointerDown", (90, PLAIN))
            v.content("""document.getElementById('view')
                .dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))""")
            self.assertTrue(v.settle(5))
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
            # The page asks for another file meanwhile. The first one never arrives.
            self.page("document.body.insertAdjacentHTML('beforeend', '<input type=file id=other style=\"left:400px;top:400px\">')")
            gate = v.rules["upload"] = threading.Event()
            choose("three.txt")
            v.click(410, 440)
            v.until(lambda: v.content("return !document.getElementById('choose').hidden"))
            gate.set()
            self.assertFalse(v.settle(5))
            self.assertEqual(self.page(names), "two.txt")
            self.assertTrue(v.settle(6))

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
