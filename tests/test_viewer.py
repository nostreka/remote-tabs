# SPDX-License-Identifier: MPL-2.0
"""Exercise the actual clipboard shortcuts in two disposable Linux browsers."""

import base64
import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

from remote_tabs import browser
from remote_tabs.protocol import packet
from remote_tabs.viewer import LocalServer, child


class Viewer(unittest.TestCase):
    def setUp(self):
        binary = os.environ.get("FIREFOX", "firefox")
        cmd = [sys.executable, "-m", "remote_tabs.host", "--firefox", binary]
        server = self.enterContext(LocalServer(0, lambda: child(cmd), 60))
        self.server = server
        self.bridge = server.bridge
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)

        # Only the test viewer can fetch the loopback page. The second Firefox
        # runs in the unmodified host subprocess, including its network policy.
        defaults = browser.preferences

        def local(base, port):
            return defaults(base, port) | {
                "network.proxy.no_proxies_on": "127.0.0.1",
                "dom.events.asyncClipboard.enabled": True,
            }

        with patch.object(browser, "preferences", local):
            viewer = self.enterContext(browser.firefox(binary))
        self.viewer = viewer
        self.assertTrue(
            viewer.chrome("""
            return Services.appinfo.OS === 'Linux' &&
              Cc['@mozilla.org/gfx/info;1'].getService(Ci.nsIGfxInfo).isHeadless
        """)
        )
        self.visit()

    def visit(self):
        viewer = self.viewer
        viewer.navigate("go", f"http://127.0.0.1:{self.server.server_port}/#sample")
        viewer.content("""
            this.el = id => document.getElementById(id)
            this.mouse = (type,x,y,buttons,clickCount=1) => window.synthesizeMouseEvent(type,x,y,{
                button:0,buttons,clickCount,identifier:window.windowUtils.DEFAULT_MOUSE_POINTER_ID,
                inputSource:window.MouseEvent.MOZ_SOURCE_MOUSE
            },{toWindow:true})
            this.clickAt = (fraction, row = .045) => {
                const r=this.el('stage').getBoundingClientRect()
                const x=r.left+r.width*fraction, y=r.top+r.height*row
                this.mouse('mousemove',x,y,0)
                this.mouse('mousedown',x,y,1)
                this.mouse('mouseup',x,y,0)
            }
        """)
        # Visiting the sample starts the second Firefox and loads its page.
        self.wait("document.body.dataset.ready", seconds=browser.LOAD_SECONDS)
        viewer.content("this.el('delay').click()")

    def wait(self, expr, seconds=10):
        start = time.monotonic()
        while not self.viewer.content("return " + expr):
            if time.monotonic() - start > seconds:
                self.fail(f"Timed out waiting for {expr}")
            time.sleep(0.03)

    def shortcut(self, letter):
        keys = [
            ("keyDown", "\ue009"),
            ("keyDown", letter),
            ("keyUp", letter),
            ("keyUp", "\ue009"),
        ]
        self.viewer.driver(
            "WebDriver:PerformActions",
            actions=[dict(type="key", id="kb", actions=[dict(type=k, value=v) for k, v in keys])],
        )

    def test_copy_while_selecting(self):
        """A paste before the word selection arrives must never send the old clipboard to the site."""
        viewer = self.viewer
        viewer.content("""
            this.el('lookup').click()
            document.execCommand('insertText',false,'Previous')
            this.el('query').select()
        """)
        self.shortcut("c")
        viewer.content("document.execCommand('insertText',false,'Ready')")
        self.wait("this.el('count').textContent === '1/1'")
        viewer.content("""
            const r = this.el('found').getBoundingClientRect()
            this.el('dismiss').click()
            const x = r.left + r.width/2, y = r.top + r.height/2
            this.mouse('mousemove',x,y,0)
            for (const n of [1,2]) {
                this.mouse('mousedown',x,y,1,n)
                this.mouse('mouseup',x,y,0,n)
            }
        """)
        self.shortcut("c")
        viewer.content("this.clickAt(.21)")
        self.shortcut("v")
        self.wait(
            "this.el('edit')?.classList.contains('confirmed') && this.el('edit').value !== ''"
        )
        viewer.content("this.clickAt(.43); this.clickAt(.21)")
        self.wait("this.el('edit')?.classList.contains('confirmed')")
        self.assertEqual(viewer.content("return this.el('edit').value"), "Ready")

    def test_copy_from_find_and_paste(self):
        """A copied search result must survive two immediate pastes before the first field gets focus."""
        viewer = self.viewer
        viewer.content("""
            this.el('lookup').click()
            document.execCommand('insertText',false,'Błatnia')
        """)
        self.wait("this.el('count').textContent === '1/20'")
        viewer.content("""
            const r=this.el('found').getBoundingClientRect()
            this.el('dismiss').click()
            const y=r.top+r.height/2
            this.mouse('mousemove',r.left+1,y,0)
            this.mouse('mousedown',r.left+1,y,1)
            this.mouse('mousemove',r.right,y,1)
            this.mouse('mouseup',r.right,y,0)
        """)
        self.wait("this.el('status').textContent.includes('Text selected')")
        self.shortcut("c")
        viewer.content("this.clickAt(.21)")
        self.shortcut("v")
        # Transfer focus while the first paste is still waiting for acknowledgement.
        viewer.content("this.clickAt(.067,.914)")
        self.shortcut("v")
        self.wait(
            "this.el('edit')?.tagName === 'TEXTAREA' && this.el('edit').value === 'Błatnia' && this.el('edit').classList.contains('confirmed')"
        )
        # Discard the local field and read both values back from the host.
        viewer.content("this.clickAt(.43)")
        self.wait("!this.el('edit')")
        viewer.content("this.clickAt(.21)")
        self.wait("this.el('edit')?.classList.contains('confirmed')")
        self.assertEqual(viewer.content("return this.el('edit').value"), "Błatnia")
        viewer.content("this.clickAt(.067,.914)")
        self.wait(
            "this.el('edit')?.tagName === 'TEXTAREA' && this.el('edit').classList.contains('confirmed')"
        )
        self.assertEqual(viewer.content("return this.el('edit').value"), "Błatnia")

    def test_fast_scroll(self):
        """A jump beyond the cache must keep a full screen visible without activating the held image."""
        exchange = self.bridge.exchange
        waiting, release, clicked = threading.Event(), threading.Event(), threading.Event()
        points = []

        def delayed(owner, q):
            if q["op"] == "point":
                points.append(q)
                clicked.set()
            if q["op"] in ("sync", "strip") and q["y"] > 4000:
                waiting.set()
                release.wait(5)
            return exchange(owner, q)

        with patch.object(self.bridge, "exchange", delayed):
            self.viewer.content("this.el('view').scrollTop = 8 * this.el('view').clientHeight")
            try:
                self.assertTrue(waiting.wait(3))
                gap = self.viewer.content("""
                    const view = this.el('view').getBoundingClientRect()
                    const images = [this.el('live'), ...this.el('strips').children]
                    const boxes = images.map(el => el.getBoundingClientRect()).sort((a,b) => a.top-b.top)
                    let bottom = view.top
                    for (const box of boxes) {
                        if (box.top > bottom + 1) break
                        bottom = Math.max(bottom, box.bottom)
                    }
                    this.clickAt(.43)
                    return view.bottom - bottom
                """)
                self.assertLessEqual(gap, 1)
            finally:
                release.set()
            self.wait("Math.abs(parseFloat(this.el('live').style.top) - 6400) < 10")
            self.assertFalse(points)
            self.viewer.content("this.clickAt(.43, .03)")
            self.assertTrue(clicked.wait(3))
            self.assertEqual(len(points), 1)
            self.assertAlmostEqual(points[0]["y"], 6400, delta=10)

    def show(self, page):
        """Restart the host with another bundled document. Its network policy stays the same."""
        url = "data:text/html;base64," + base64.b64encode(page.encode()).decode()
        run = (
            "import sys, remote_tabs.host as host, remote_tabs.tab as tab\n"
            "url = sys.argv.pop()\ntab.sample = lambda: url\nhost.main()"
        )
        binary = os.environ.get("FIREFOX", "firefox")
        self.bridge.release(self.bridge.owner)
        self.bridge.pair = lambda: child([sys.executable, "-c", run, "--firefox", binary, url])
        self.viewer.navigate("go", "about:blank")
        self.visit()

    def press(self, *keys):
        actions = [dict(type=t, value=k) for k in keys for t in ("keyDown", "keyUp")]
        self.viewer.driver(
            "WebDriver:PerformActions", actions=[dict(type="key", id="kb", actions=actions)]
        )

    def test_choose_option(self):
        """A person must be able to choose from a native list, but never from one that has changed."""
        exchange = self.bridge.exchange
        selects = []

        def record(owner, q):
            body = exchange(owner, q)
            if q["op"] == "select":
                selects.append(json.loads(body[4 : 4 + int.from_bytes(body[:4], "big")]))
            return body

        # The first choice arms the page to rebuild its list right after it opens.
        self.show("""<!doctype html><title>-</title><body style="margin:0;height:800px">
            <select style="position:absolute;left:100px;top:100px;width:200px;height:40px">
            <option>One<optgroup label=More><option disabled>Two<option>Three</optgroup></select>
            <script>
            const list = document.querySelector('select')
            list.onchange = () => {
              document.title = 'Chose ' + list.value
              list.onmousedown = () => setTimeout(() => { list.innerHTML = list.innerHTML })
            }</script>""")
        options = "document.querySelectorAll('#choices [role=option]')"
        with patch.object(self.bridge, "exchange", record):
            self.viewer.content("this.clickAt(.15, .15)")
            self.wait(options + ".length === 3")
            self.press("\ue015", "\ue007")  # Arrow down skips the disabled option, Enter chooses.
            self.wait("!this.el('choices') && document.activeElement === this.el('view')")
            self.viewer.content("this.clickAt(.15, .15)")
            self.wait(options + ".length === 3")
            self.viewer.content(options + "[0].click()")
            self.wait("this.el('status').textContent.includes('The list changed')")
        self.assertEqual(selects[0]["selected"], ["Three"])
        self.assertEqual(selects[0]["title"], "Chose Three")
        self.assertEqual(selects[1]["refused"], "option")

    def test_tap(self):
        """A tap must press what is under the finger, also on iOS, where its click claims to come from a mouse."""
        exchange = self.bridge.exchange
        titles = []

        def record(owner, q):
            body = exchange(owner, q)
            if q["op"] == "point":
                titles.append(json.loads(body[4 : 4 + int.from_bytes(body[:4], "big")]).get("title"))
            return body

        self.show("""<!doctype html><title>-</title><body style="margin:0;height:800px">
            <button style="position:absolute;left:100px;top:100px;width:200px;height:40px"
              onclick="document.title = 'Tapped ' + (window.n = (window.n || 0) + 1)">Tap</button>""")
        with patch.object(self.bridge, "exchange", record):
            for n, click in enumerate(("touch", "mouse"), 1):
                self.viewer.content(
                    """
                    const r = this.el('stage').getBoundingClientRect()
                    const at = { clientX: r.left + r.width * .15, clientY: r.top + r.height * .15, bubbles: true, isPrimary: true }
                    for (const [name, pointerType] of [['pointerdown', 'touch'], ['pointerup', 'touch'], ['click', '%s']])
                      this.el('view').dispatchEvent(new PointerEvent(name, { ...at, pointerType }))
                """
                    % click
                )
                start = time.monotonic()
                while len(titles) < n and time.monotonic() - start < 5:
                    time.sleep(0.03)
        self.assertEqual(titles, ["Tapped 1", "Tapped 2"])

    def test_tap_same_field(self):
        """A finger must get back into a field after it has pressed something else, as when correcting a rejected code."""
        self.show("""<!doctype html><title>-</title><body style="margin:0;height:800px">
            <style>body > * { position: absolute; left: 100px; width: 200px; height: 40px }</style>
            <button style="top:100px" onclick="document.title = 'Sent ' + document.querySelector('input').value">Send</button>
            <input style="top:300px">""")
        exchange = self.bridge.exchange
        titles = []

        def record(owner, q):
            body = exchange(owner, q)
            if q["op"] == "point":
                titles.append(json.loads(body[4 : 4 + int.from_bytes(body[:4], "big")]).get("title"))
            return body

        def tap(y):
            self.viewer.content(
                """
                const r = this.el('stage').getBoundingClientRect(), [y] = arguments
                const at = { clientX: r.left + r.width * .15, clientY: r.top + r.height * y / 800, bubbles: true, isPrimary: true }
                const target = document.elementFromPoint(at.clientX, at.clientY)
                for (const name of ['pointerdown', 'pointerup', 'click'])
                  target.dispatchEvent(new PointerEvent(name, { ...at, pointerType: 'touch' }))""",
                y,
            )

        with patch.object(self.bridge, "exchange", record):
            for text in ("ab", "cd"):
                tap(320)
                self.wait("this.el('edit')?.matches('.confirmed')")
                self.press(*text)
                tap(120)
                self.wait("!this.el('edit')")
            deadline = time.monotonic() + 5
            while "Sent abcd" not in titles and time.monotonic() < deadline:
                time.sleep(0.03)
        self.assertEqual([title for title in titles if title], ["Sent ab", "Sent abcd"])

    def test_rich_text(self):
        """Keys pressed before Firefox answers must reach a rich text editor once and in order."""
        self.show("""<!doctype html><meta charset=utf-8><body style="margin:0;height:800px">
            <div contenteditable style="position:absolute;inset:80px;outline:1px solid"></div>""")
        exchange = self.bridge.exchange
        replies = []

        def slow(owner, q):
            body = exchange(owner, q)
            meta = json.loads(body[4 : 4 + int.from_bytes(body[:4], "big")])
            replies.append((q["op"], meta.get("rich", {}).get("selection")))
            time.sleep(0.15 if q["op"] in ("point", "insert", "key") else 0)
            return body

        with patch.object(self.bridge, "exchange", slow):
            self.viewer.content("this.clickAt(.5, .5)")
            # Home, Delete, End and Backspace remove the first and last letter.
            self.press(*"xZażółć gęśląx", "\ue011", "\ue017", "\ue010", "\ue003", *" jaźń")
            self.shortcut("a")
            deadline = time.monotonic() + 10
            while not any(text for _, text in replies) and time.monotonic() < deadline:
                time.sleep(0.03)
        self.assertEqual(next((text for _, text in replies if text), None), "Zażółć gęślą jaźń")
        # Text that waits for a reply must travel together, or fast typing falls behind.
        self.assertLess([op for op, _ in replies].count("insert"), 6)

    def test_release(self):
        """Leaving the viewer must release the host before the idle timeout."""
        released = threading.Event()
        self.bridge.session.callback(released.set)
        self.viewer.navigate("go", "about:blank")
        self.assertTrue(released.wait(3), "Viewer did not release its session")

    def test_thread(self):
        """Snapshot actions must reach the pictured tab and never click a hover replacement."""
        self.assertFalse(
            self.viewer.content("return !!document.querySelector('#projection button')")
        )
        # Substitute the bundled document only on the trusted side of the test
        # bridge. The viewer still has to request a thread with an HTTPS address.
        exchange = self.bridge.exchange
        settled = threading.Event()

        def offline(owner, q):
            if q["op"] == "go":
                q = dict(op="sample", thread=q.get("thread"))
            if q["op"] == "sync" and q["scroll"] and q["y"] == 0:
                settled.set()
                return packet(dict(rev=q["rev"], unchanged=True))[4:]
            return exchange(owner, q)

        self.server.thread = True
        self.server.initial = "https://example.test/"
        with patch.object(self.bridge, "exchange", offline):
            self.viewer.navigate("go", f"http://127.0.0.1:{self.server.server_port}/index.html")
            self.wait("document.querySelector('#projection p')?.textContent.includes('Ready')")
            # Returning to the original position must restore the controls even with no new pixels.
            self.viewer.content("""
                const view = document.getElementById("view")
                view.addEventListener("scroll", () => { view.scrollTop = 0 }, {once: true})
                view.scrollTop = 100
            """)
            self.assertTrue(settled.wait(3))
            self.wait("document.querySelector('#projection button')")
            self.viewer.content("""
                this.click = name => document.querySelector('#projection [aria-label="'+name+'"]').click()
                this.click('Button A')
            """)
            self.wait("document.querySelector('#status').textContent.includes('The target changed')")
            self.wait("document.querySelector('#projection [aria-label=\"Button B\"]')")
            self.viewer.content("this.click('Skrzyczne · 1')")
            self.wait(
                "document.querySelector('#projection p')?.textContent.includes('Skrzyczne') && "
                "!document.querySelector('#projection p').textContent.includes('Ready')"
            )
            self.viewer.content("this.click('Edit: Search the guide')")
            self.wait("document.querySelector('#edit.confirmed')")
            self.viewer.content("document.execCommand('insertText', false, 'Zażółć')")
            self.wait("document.querySelector('#projection p').textContent.includes('Zażółć')")
            # A fresh viewer must not reload the initial URL and lose the draft.
            owner = self.bridge.owner
            self.viewer.navigate("go", "about:blank")
            self.viewer.navigate("go", f"http://127.0.0.1:{self.server.server_port}/")
            self.wait("document.querySelector('#projection p')?.textContent.includes('Zażółć')")
            self.assertNotEqual(owner, self.bridge.owner)
            self.bridge.release(owner)
            self.assertIsNotNone(self.bridge.owner)

    def test_language(self):
        """The viewer follows #lang=en / #lang=pl and defaults to English on a non-Polish browser."""
        base = f"http://127.0.0.1:{self.server.server_port}/"
        for suffix, lang, placeholder, sample in (
            ("#sample", "en", "Test page", "Sample"),
            ("#sample&lang=pl", "pl", "Strona testowa", "Próba"),
            ("#sample&lang=en", "en", "Test page", "Sample"),
        ):
            self.viewer.navigate("go", "about:blank")
            self.viewer.navigate("go", base + suffix)
            self.wait("document.body.dataset.ready")
            got = self.viewer.content("""
                return [
                    document.documentElement.lang,
                    document.getElementById('url').placeholder,
                    document.getElementById('sample').textContent,
                ]
            """)
            self.assertEqual(got, [lang, placeholder, sample], suffix)
