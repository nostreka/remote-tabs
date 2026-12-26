# SPDX-License-Identifier: MPL-2.0
"""Cross-site Firefox subframes served entirely by a loopback test proxy."""

import os
import threading
import time
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from remote_tabs import browser, gecko, tab
from remote_tabs.home import Page
from remote_tabs.protocol import command


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "http://photos.test/":
            html = """<!doctype html><title>Photos</title><style>
              body { margin:0; height:2000px }
              input { position:absolute; top:130px }
              iframe { position:absolute; left:100px; top:240px; width:560px; height:340px;
                       border:6px solid black; padding:4px }
              </style><input aria-label=Outside>
              <iframe src="http://album.test/"></iframe>"""
        elif self.path == "http://album.test/":
            html = """<!doctype html><title>Album</title>
              <p>Shared photos</p>
              <button onclick="this.textContent=event.isTrusted?'Clicked':'Synthetic'">Open</button>
              <input aria-label="Caption" oninput="document.querySelector('p').textContent=this.value">
              <select aria-label="Size"><option>Small</option><option>Large</option></select>
              <input aria-label="Secret" type="password"><textarea>Draft</textarea>
              <div role="gridcell" aria-selected="true"><img alt="Lake" width=30 height=30></div>
              <div id="host"></div>
              <script>
                const sr = document.getElementById('host').attachShadow({mode: 'closed'})
                sr.innerHTML = '<p>Shadow note</p><button>Accept</button><input aria-label="Shadow box">'
                sr.querySelector('button').onclick = e => { if (e.isTrusted) e.target.textContent = 'Accepted' }
              </script>
              <div style="height:600px"></div><button>More</button>"""
        else:
            return self.send_error(403)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(html.encode())


class Frames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        site = cls.enterClassContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        threading.Thread(target=site.serve_forever, args=(0.05,), daemon=True).start()
        cls.addClassCleanup(site.shutdown)
        cls.enterClassContext(patch.object(browser, "gateway", lambda: nullcontext(site)))
        cls.browser = cls.enterClassContext(browser.firefox(os.getenv("FIREFOX", "firefox")))

    def setUp(self):
        def fixture(url):
            if url not in ("http://photos.test/", "http://album.test/"):
                raise ValueError()
            return url

        self.enterContext(patch.object(tab, "address", fixture))
        self.enterContext(patch.object(gecko, "address", fixture))
        self.page = Page("thread")
        self.page.tab = tab.Tab(self.browser)
        self.page.tab.thread = True
        self.browser.navigate("go", "http://photos.test/")
        for _ in range(100):
            if self.browser.content("return document.readyState") == "complete":
                break
            time.sleep(0.02)
        self.browser.content("""
            window.scrollTo(0, 100)
            document.querySelector('input').focus({preventScroll:true})
        """)
        self.scene = self.page.inspect(False)[0]

    def act(self, op, **params):
        q = command(dict(op=op, rev=self.scene["rev"], frame=0, y=self.scene["y"], **params))
        return self.page.tab.request(dict(q, metadataOnly=True))[0]

    def point(self, name):
        item = next(c for c in self.scene["controls"] if c["name"] == name)
        return {key: item[key] for key in ("id", "x", "v")}

    def test_project_and_act(self):
        """A separate content process must expose verified controls without shifting the viewer."""
        self.assertTrue(
            self.browser.chrome("""
            const top = w.gBrowser.selectedBrowser.browsingContext
            return top.currentWindowGlobal.osPid !== top.children[0].currentWindowGlobal.osPid
        """)
        )
        self.assertEqual(self.scene["title"], "Photos")
        self.assertEqual(self.scene["y"], 100)
        self.assertEqual(self.scene["height"], 2000)
        self.assertIn("Shared photos", self.scene["text"])
        self.assertIn("Shadow note", self.scene["text"])
        self.assertTrue(next(c for c in self.scene["controls"] if c["name"] == "Lake")["selected"])
        self.assertNotIn("Draft", self.scene["text"])
        self.assertNotIn("Secret", str(self.scene))
        self.assertNotIn("More", str(self.scene))
        self.assertTrue(self.browser.content("return document.activeElement.matches('input')"))
        top = self.page.tab.inspect("map")
        self.assertNotIn("controls", top)
        mapped = self.page.tab.inspect("map", thread=True)
        for key in ("boxes", "panels", "scrolls"):
            self.assertEqual(mapped[key], top[key])
        self.assertNotIn("refused", self.act("point", **self.point("Open")))
        self.scene = self.page.inspect(False)[0]
        size = next(c for c in self.scene["controls"] if "options" in c)
        selected = self.act("select", **self.point("Size"), option=size["options"][1]["id"])
        self.assertEqual(selected["selected"], ["Large"])
        point = self.point("Caption")
        focus = self.act("point", **point)["focus"]
        self.assertEqual(focus["id"], point["id"])
        self.assertAlmostEqual(focus["box"][0] + focus["box"][2] / 2, point["x"], delta=1)
        self.assertAlmostEqual(focus["box"][1] + focus["box"][3] / 2, point["v"], delta=1)
        self.assertTrue(self.act("edit", id=focus["id"], value="Test", start=4, end=4)["edited"])
        current = self.page.inspect(False)[0]
        self.assertIn("Test", current["text"])
        self.assertIn("Clicked", [c["name"] for c in current["controls"]])
        self.scene = current
        self.assertNotIn("refused", self.act("point", **self.point("Accept")))
        shadow_focus = self.act("point", **self.point("Shadow box"))["focus"]
        self.assertTrue(self.act("edit", id=shadow_focus["id"], value="Hi", start=2, end=2)["edited"])
        after_shadow = self.page.inspect(False)[0]
        self.assertIn("Accepted", [c["name"] for c in after_shadow["controls"]])
        self.browser.content("document.querySelector('input').focus({preventScroll:true})")
        self.assertIn("refused", self.act("edit", id=focus["id"], value="No", start=2, end=2))
        self.assertEqual(self.act("hover", **point)["hit"]["id"], point["id"])
        self.assertGreater(self.act("wheel", **point, deltaY=600)["inner"], 0)
        scrolled = self.page.inspect(False)[0]
        self.assertEqual(scrolled["y"], 100)
        self.assertIn("More", [c["name"] for c in scrolled["controls"]])

    def test_changed_frame(self):
        """Covered, replaced or navigated frames must not inherit a visible control reference."""
        point = self.point("Open")
        self.browser.content("window.scrollTo(0, 120)")
        self.assertIn("refused", self.act("point", **point))
        self.assertEqual(self.browser.content("return scrollY"), 120)
        self.browser.content("""
            window.scrollTo(0, 100)
            const cover = document.createElement('div')
            cover.style.cssText = 'position:fixed;inset:0;background:white;z-index:5'
            document.body.append(cover)
        """)
        self.assertIn("refused", self.act("point", **point))
        self.assertNotIn("Shared photos", self.page.inspect(False)[0]["text"])
        self.browser.content("document.querySelector('div').remove()")
        for replace in (False, True):
            self.scene = self.page.inspect(False)[0]
            point = self.point("Open")
            self.browser.content(
                """
                const [replace, done] = arguments
                const frame = document.querySelector('iframe')
                const next = replace ? frame.cloneNode() : frame
                next.addEventListener('load', () => done(true), { once: true })
                if (replace) frame.replaceWith(next)
                else next.src = frame.src
            """,
                replace,
                async_=True,
            )
            self.assertIn("refused", self.act("point", **point))
            self.scene = self.page.inspect(False)[0]
            self.assertNotEqual(point["id"], self.point("Open")["id"])

    def person(self, op, private=False, **params):
        q = command(dict(op=op, rev=self.scene["rev"], frame=0, y=self.scene["y"], **params))
        return self.page.tab.request(dict(q, privateInput=True) if private else q)[0]

    def test_click_overtakes_scroll(self):
        """A person's click in a frame must reach what they saw, even if Firefox is still at another position."""
        scroll = """
            return arguments[0] === undefined ? scrollY : void window.scrollTo(0, arguments[0])
        """
        point = self.point("Open")
        for start in (140, 900):  # The frame is elsewhere on the screen, then out of sight.
            with self.subTest(start=start):
                self.browser.content(scroll, start)
                self.assertNotIn("refused", self.person("point", **point))
                self.assertEqual(self.browser.content(scroll), 100)
        self.scene = self.page.inspect(False)[0]
        self.assertIn("Clicked", [c["name"] for c in self.scene["controls"]])

        with self.subTest("a question about the same point"):
            for start in (140, 900):
                self.browser.content(scroll, start)
                self.page.tab.inspect("map")
                self.assertEqual(self.person("hover", x=point["x"], v=point["v"])["hit"]["id"], point["id"])

        with self.subTest("a protected field"):
            self.browser.content(scroll, 100)
            boxes = self.page.tab.inspect("map", thread=True, privateInput=True)["boxes"]
            known = {b[0] for b in self.page.tab.inspect("map", thread=True)["boxes"]}
            (secret,) = (b for b in boxes if b[0] not in known)
            field = dict(id=secret[0], x=round(secret[1] + secret[3] / 2), v=round(secret[2] + secret[4] / 2))
            self.browser.content(scroll, 140)
            self.assertIn("refused", self.person("point", **field))
            self.browser.content(scroll, 140)
            self.assertEqual(self.person("point", private=True, **field)["focus"]["id"], field["id"])

        with self.subTest("the page changes with the scroll"):
            self.browser.content("""
                window.scrollTo(0, 140)
                window.addEventListener('scroll', () => {
                  document.querySelector('iframe').style.top = '215px'
                }, { once: true })
            """)
            self.assertIn("refused", self.person("point", **point))
            self.browser.content("""
                document.querySelector('iframe').style.top = ''
                window.scrollTo(0, 140)
                window.addEventListener('scroll', () => {
                  const cover = document.createElement('div')
                  cover.style.cssText = 'position:fixed;inset:0;background:white;z-index:5'
                  document.body.append(cover)
                }, { once: true })
            """)
            self.assertIn("refused", self.person("point", **point))

    def test_stale_top(self):
        """Measuring the frames for a click must not hide that the cached picture of the top is out of date."""
        self.browser.content("""
            document.body.insertAdjacentHTML('afterbegin', '<h1 style="margin:0">Photos</h1>')
            window.scrollTo(0, 0)
        """)
        self.scene = self.page.inspect(False)[0]
        point = self.point("Open")
        self.browser.content("""
            window.scrollTo(0, 140)
            document.querySelector('h1').style.marginTop = '20px'
        """)
        self.assertEqual(self.person("hover", x=point["x"], v=point["v"])["hit"]["id"], point["id"])
        self.assertEqual(self.page.tab.inspect("map")["stale"], [0])

    def test_blank_and_srcdoc_frames(self):
        """Script-filled about:blank (including late-filled and unclosed) and srcdoc frames must work for agents and people."""
        self.browser.content("""
            window.scrollTo(0, 0)
            document.body.innerHTML = '<p>Behind</p>' +
              '<iframe id="dom" style="position:fixed;left:0;top:0;width:300px;height:140px;border:0"></iframe>' +
              '<iframe id="wr" style="position:fixed;left:320px;top:0;width:300px;height:140px;border:0"></iframe>' +
              '<iframe id="open" style="position:fixed;left:0;top:160px;width:300px;height:140px;border:0"></iframe>' +
              '<iframe id="sd" srcdoc="<p>Srcdoc note</p><button>Srcdoc ok</button>" style="position:fixed;left:320px;top:160px;width:300px;height:140px;border:0"></iframe>'
            const wr = document.getElementById('wr').contentDocument.wrappedJSObject
            wr.open(); wr.write('<p>Written</p><button>Accept</button>'); wr.close()
            const unclosed = document.getElementById('open').contentDocument.wrappedJSObject
            unclosed.open(); unclosed.write('<p>Still open</p><button>Keep</button>')
        """)
        # Inspect before the DOM-filled about:blank frame has content (late-fill case).
        early = self.page.inspect(False)[0]
        self.assertIn("Written", early["text"])
        self.assertIn("Still open", early["text"])
        self.assertIn("Srcdoc note", early["text"])
        self.assertIn("Srcdoc ok", [c["name"] for c in early["controls"]])

        self.browser.content("""
            const d = document.getElementById('dom').contentDocument
            d.body.innerHTML = '<p>Consent banner</p><button>Decline</button><input aria-label="Note">'
            d.querySelector('button').onclick = e => {
              if (e.isTrusted) {
                d.querySelector('p').textContent = 'Declined'
                window.top.document.getElementById('dom').remove()
              }
            }
        """)
        self.scene = self.page.inspect(False)[0]
        self.assertIn("Consent banner", self.scene["text"])
        names = [c["name"] for c in self.scene["controls"]]
        for expected in ("Decline", "Note", "Accept", "Keep", "Srcdoc ok"):
            self.assertIn(expected, names)

        # Typing into a field inside an about:blank frame works.
        note = self.point("Note")
        focus = self.act("point", **note)["focus"]
        self.assertTrue(self.act("edit", id=focus["id"], value="ok", start=2, end=2)["edited"])
        self.assertEqual(
            self.browser.content("return document.getElementById('dom').contentDocument.querySelector('input').value"),
            "ok",
        )

        # Person's view (thread=False) also gets hit boxes inside the about:blank frame.
        person_map = self.page.tab.inspect("map")
        decline = self.point("Decline")
        self.assertTrue(any(b[0] == decline["id"] for b in person_map["boxes"]))

        # Clicking Decline inside the about:blank frame dismisses it and reveals underlying page text.
        self.assertNotIn("refused", self.act("point", **decline))
        after = self.page.inspect(False)[0]
        self.assertIn("Behind", after["text"])
        self.assertNotIn("Consent banner", after["text"])
