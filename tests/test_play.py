# SPDX-License-Identifier: MPL-2.0
"""CSS animations that the viewer plays by itself, in a real Firefox."""

import io
import json
import os
import subprocess
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

import test_home
import test_kept
from PIL import Image

from remote_tabs import browser
from remote_tabs.protocol import command
from remote_tabs.tab import Tab

SPIN = "@keyframes spin{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}"
SLIDE = "@keyframes slide{from{transform:translateX(0px)}to{transform:translateX(300px)}}"
SPINNER = "#a{position:absolute;left:40px;top:40px;width:60px;height:60px;background:#16806c;animation:spin 2s linear infinite}"


class Playback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = cls.enterClassContext(browser.firefox(os.environ.get("FIREFOX", "firefox")))
        cls.tab = Tab(cls.browser)

    def load(self, css, body, *, play=True, y=0):
        self.tab.request(command(dict(op="sample", play=play)))
        self.browser.content(
            """document.head.innerHTML = '<style>body{margin:0}' + arguments[0] + '</style>'
            document.body.innerHTML = arguments[1]
            window.scrollTo(0, arguments[2])""",
            css, body, y,
        )
        time.sleep(0.2)
        return self.sync(force=True)

    def sync(self, **extra):
        y = self.browser.content("return scrollY")
        return self.tab.request(command(dict(op="sync", rev=self.tab.rev, frame=self.tab.frame, y=y, **extra)))

    def run_page(self, script, *args):
        self.browser.content("window.wrappedJSObject.eval(arguments[0])", script)

    def painted(self):
        ident = self.browser.chrome("return tab.browserId")
        return self.browser.window("return w.remoteTabPaints()").get(str(ident), 0)

    def pixel(self, x, y):
        at = (y * 2 * 2560 + x * 2) * 4
        blue, green, red = self.tab.raw[at : at + 3]
        return red, green, blue

    def test_only_real_changes_wake_the_host(self):
        reply, _ = self.load(
            SPIN + SPINNER + "#box{position:absolute;left:400px;top:40px;width:200px;height:80px;overflow:auto}"
            "#rest{position:absolute;top:200px}#frame{position:absolute;left:500px;top:300px}"
            "#menu:hover{background:red}",
            "<div id=a></div><div id=rest><p id=text>a</p><div id=host></div><input id=field>"
            "<input type=checkbox id=check><canvas id=canvas width=50 height=50></canvas></div>"
            "<div id=box><p>1<p>2<p>3<p>4<p>5<p>6<p>7</div><iframe id=frame srcdoc='<p id=p>frame</p>'></iframe>",
        )
        self.assertEqual(len(reply["played"]), 1)
        self.run_page(
            "window.shadow=document.getElementById('host').attachShadow({mode:'closed'});shadow.innerHTML='<b>a</b>'"
        )
        time.sleep(0.2)
        self.sync(force=True)
        self.sync(force=True)
        time.sleep(0.3)
        quiet = self.painted()
        time.sleep(1)
        self.assertEqual(self.painted(), quiet)
        get = "document.getElementById('%s')"
        changes = {
            "text": get % "text" + ".textContent='b'",
            "closed shadow root": "shadow.firstChild.textContent='changed'",
            "value": get % "field" + ".value='abc'",
            "checked": get % "check" + ".checked=true",
            "rule": "document.styleSheets[0].insertRule('#text{color:red}')",
            "frame": get % "frame" + ".contentDocument.getElementById('p').textContent='changed'",
            "inner scroll": get % "box" + ".scrollTop=40",
            "canvas": get % "canvas" + ".getContext('2d').fillRect(0,0,20,20)",
            "above": "document.body.insertAdjacentHTML('beforeend','<i id=over style=\"position:absolute;left:60px;top:60px;width:9px;height:9px;background:blue\"></i>')",
            "below again": get % "over" + ".remove()",
        }
        for name, script in changes.items():
            with self.subTest(name):
                before = self.painted()
                self.run_page(script)
                until = time.monotonic() + 0.4
                while self.painted() == before and time.monotonic() < until:
                    time.sleep(0.01)
                self.assertGreater(self.painted(), before)
                reply, pixels = self.sync(wait=500)
                self.assertNotIn("unchanged", reply)
                self.assertTrue(pixels)
                self.assertEqual(len(reply["played"]), 0 if name == "above" else 1)
                if name not in ("above", "below again"):
                    self.assertEqual(reply["played"][0]["size"], 0)
                self.sync(wait=500)
                time.sleep(0.1)

    def test_the_picture_leaves_the_element_out_until_it_stops(self):
        css = SLIDE + "#a{position:absolute;left:40px;top:40px;width:60px;height:60px;background:rgb(10,125,102);animation:slide 1.5s linear forwards}"
        reply, data = self.load(css, "<div id=a></div>")
        before, began = self.painted(), time.monotonic()
        (item,) = reply["played"]
        self.assertEqual(item["box"], [40, 40, 60, 60])
        layer = Image.open(io.BytesIO(data[-item["size"]:]))
        self.assertEqual((layer.size, layer.getcolors()), ((120, 120), [(14400, (10, 125, 102, 255))]))
        self.assertEqual(set(self.tab.raw[::4]), {255})
        time.sleep(max(0, began + 1.8 - time.monotonic()))
        self.assertGreater(self.painted(), before)
        reply, _ = self.sync(wait=500)
        self.assertEqual(reply["played"], [])
        self.assertEqual((self.pixel(70, 70), self.pixel(370, 70)), ((255, 255, 255), (10, 125, 102)))
        self.assertEqual(self.browser.content("return getComputedStyle(document.getElementById('a')).maskImage"), "none")

    def test_the_layer_is_exact(self):
        """Alpha, text, own shadow, children that reach out, a scrolled page and a scale."""
        css = (
            "@keyframes grow{to{transform:scale(1.5);opacity:.5}}body{height:3000px;background:linear-gradient(red,blue)}"
            "#a{position:absolute;left:100px;top:900px;width:100px;height:60px;border-radius:20px;color:#fff;"
            "background:rgba(0,128,0,.5);box-shadow:0 2px 6px rgba(0,0,0,.6);animation:grow 2s infinite alternate}"
            "#a b{position:absolute;left:-15px;top:-15px;width:20px;height:20px;background:rgb(1,2,3)}"
        )
        reply, data = self.load(css, "<div id=a>Text<b></b></div>", y=700)
        (item,) = reply["played"]
        x, y, w, h = item["box"]
        self.assertTrue(x == 85 and y == 185 and w > 115 and h > 75, item["box"])
        layer = Image.open(io.BytesIO(data[-item["size"]:])).convert("RGBA")
        self.assertEqual(layer.width, w * 4)
        self.assertEqual(layer.getpixel((20, 20)), (1, 2, 3, 255))
        middle = layer.getpixel((int((150 - x) * 4), int((250 - y) * 4)))
        self.assertTrue(all(abs(a - b) <= 1 for a, b in zip(middle, (0, 128, 0, 128))), middle)
        self.assertEqual(self.browser.content("return document.getAnimations().length"), 1)

    def test_what_is_covered_or_unclear_stays_in_the_picture(self):
        box = "#a{position:absolute;left:40px;top:40px;width:60px;height:60px;background:#16806c;"
        slide = SLIDE + box + "animation:slide 2s linear infinite}"
        over = "<i style='position:absolute;left:250px;top:30px;width:30px;height:90px;%s'></i>"
        cases = {
            "under another element later": (slide, "<div id=a></div>" + over % "background:red"),
            "under a black one without pointer events": (slide, "<div id=a></div>" + over % "background:#000;pointer-events:none"),
            "fully covered": (SPIN + SPINNER, "<div id=a></div><i style='position:absolute;inset:0;height:300px;background:#fff;pointer-events:none'></i>"),
            "another property": ("@keyframes c{to{background:red}}" + box + "animation:c 1s infinite}", "<div id=a></div>"),
            "a child that moves": (SPIN + SPINNER + "b{display:block;animation:spin 1s infinite}", "<div id=a><b>x</b></div>"),
            "a pinned element": (SPIN + SPINNER + "#a{position:fixed}", "<div id=a></div>"),
            "above a pinned one": (SPIN + SPINNER + "#a{z-index:5}#p{position:fixed;left:0;top:0;width:300px;height:90px;background:blue}", "<div id=p></div><div id=a></div>"),
            "its own mask": (SPIN + SPINNER + "#a{mask-image:linear-gradient(red,transparent)}", "<div id=a></div>"),
            "zoomed": (SPIN + SPINNER + "#a{zoom:2}", "<div id=a></div>"),
            "another origin": (SPIN + SPINNER + "#a{transform-box:content-box;padding-left:40px}", "<div id=a></div>"),
            "an added transform": (SPIN + SPINNER + "#a{transform:translateX(300px);animation-composition:add}", "<div id=a></div>"),
            "above a cut pinned one": (SPIN + SPINNER + "#a{z-index:5}#p{position:fixed;left:0;top:0;width:400px;height:200px;clip:rect(130px,400px,200px,0px);background:blue}", "<div id=p></div><div id=a></div>"),
            "its own transition": (SPIN + SPINNER + "#a{transition:transform 9s,mask-image 9s allow-discrete}", "<div id=a></div>"),
            "a rule above the animation": ("@keyframes f{from{opacity:.5}to{opacity:1}}" + box + "animation:f 1s infinite;opacity:0!important}", "<div id=a></div>"),
            "a rounded clip": (slide + "#c{position:absolute;width:200px;height:150px;overflow:hidden;border-radius:60px}", "<div id=c><div id=a></div></div>"),
        }
        for name, (css, body) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.load(css, body)[0]["played"], [])
                # The host follows it frame by frame.
                before = self.painted()
                time.sleep(0.5)
                if name != "a rule above the animation":  # That one stands still.
                    self.assertGreater(self.painted() - before, 12)
        reply, _ = self.load(slide, over % "background:red" + "<div id=a></div>")
        self.assertEqual(len(reply["played"]), 1)

    def test_looking_leaves_the_page_alone(self):
        """Neither a scrolled area nor a paused transition may notice."""
        far = "@keyframes far{from{transform:translateY(850px)}to{transform:translateY(860px)}}#a{width:60px;height:60px;background:red;animation:far 9s linear infinite}"
        self.assertEqual(self.load(far, "<div id=a></div>", y=100)[0]["played"], [])
        self.assertEqual(self.browser.content("return scrollY"), 100)
        self.load(far + "#c{height:200px;overflow:auto}", "<div id=c><div id=a></div></div>")
        self.browser.content("document.getElementById('c').scrollTop = 500")
        self.assertEqual(self.sync(force=True)[0]["played"], [])
        self.assertEqual(self.browser.content("return document.getElementById('c').scrollTop"), 500)
        text = far + "#a{height:5px;font:30px/60px sans-serif}"
        self.assertEqual(self.load(text, "<div id=a>Text</div>", y=100)[0]["played"], [])
        self.assertEqual(self.browser.content("return scrollY"), 100)
        self.load(far + "html{overflow:hidden}body{overflow:auto;height:400px}", "<div id=a></div>")
        self.browser.content("document.body.scrollTop = 300")
        self.sync(force=True)
        self.assertEqual(self.browser.content("return document.body.scrollTop"), 300)
        self.load(far, "<div id=host><div id=a></div></div>")
        self.browser.content("""this.inner = document.getElementById('host').attachShadow({ mode: 'closed' })
            this.inner.innerHTML = '<section style="overflow:auto;height:400px"><slot></slot></section>'
            this.inner.firstChild.scrollTop = 300""")
        self.sync(force=True)
        self.assertEqual(self.browser.content("return this.inner.firstChild.scrollTop"), 300)
        self.assertEqual(len(self.load(SPIN + SPINNER, "<div id=a></div>")[0]["played"]), 1)
        self.browser.content("document.getElementById('a').style.transition = 'all 4s linear allow-discrete'")
        self.assertEqual(self.sync(force=True)[0]["played"], [])
        self.assertEqual(self.pixel(70, 70), (22, 128, 108))
        self.load(SPIN + SPINNER, "<div id=a></div>")
        self.browser.content("""const a = document.getElementById('a')
            a.style.transition = 'background-color 30s'
            a.getBoundingClientRect()
            a.style.backgroundColor = 'red'
            const change = a.getAnimations().find(x => x.transitionProperty)
            change.pause()
            change.currentTime = 1000
            this.change = change""")
        self.assertEqual(self.sync(force=True)[0]["played"], [])
        self.assertEqual(self.browser.content("return this.change.playState"), "paused")

    def test_the_page_changes_a_playing_animation(self):
        css = SLIDE + "#a{position:absolute;left:40px;top:40px;width:60px;height:60px;background:red;opacity:.25;animation:slide 10s linear infinite}"
        reply, _ = self.load(css, "<div id=a></div>")
        (item,) = reply["played"]
        self.assertEqual([frame[2] for frame in item["keyframes"]], [0.25, 0.25])
        self.sync(wait=500)
        self.assertTrue(self.sync(wait=500)[0].get("unchanged"))
        before = self.painted()
        self.browser.content("document.getAnimations()[0].currentTime = 6000")
        time.sleep(0.3)
        self.assertGreater(self.painted(), before)
        (moved,) = self.sync(wait=500)[0]["played"]
        self.assertGreater(moved["timing"][-1], 6000)
        self.assertNotEqual(moved["clock"], item["clock"])
        self.browser.content("document.getAnimations()[0].currentTime += 60")
        (nudged,) = self.sync(force=True)[0]["played"]
        self.assertNotEqual(nudged["clock"], moved["clock"])
        self.browser.content("document.getAnimations()[0].playbackRate = 0")
        self.assertEqual(self.sync(force=True)[0]["played"], [])
        self.browser.content("document.getAnimations()[0].playbackRate = 1")
        self.assertEqual(len(self.sync(force=True)[0]["played"]), 1)
        self.browser.content("document.getElementById('a').style.maskImage = 'linear-gradient(90deg,red 50%,transparent 50%)'")
        self.assertEqual(self.sync(wait=500)[0]["played"], [])

    def test_what_nobody_plays_still_moves(self):
        moving = {
            "shadow root": "const h=document.getElementById('h').attachShadow({mode:'closed'});h.innerHTML='<style>%s%s</style><div id=a></div>'" % (SPIN, SPINNER),
            "frame": "document.getElementById('f').contentDocument.body.innerHTML='<style>%s%s</style><div id=a></div>'" % (SPIN, SPINNER),
            "pseudo-element": "document.styleSheets[0].insertRule('#h::before{content:\"x\";display:block;width:50px;animation:spin 1s infinite}')",
            "svg": "document.getElementById('h').innerHTML='<svg width=90 height=90><rect width=40 height=40><animate attributeName=x from=0 to=50 dur=1s repeatCount=indefinite /></rect></svg>'",
            "transition": "const h=document.getElementById('h');h.textContent='x';h.style.transition='transform 5s';h.getBoundingClientRect();h.style.transform='translateX(400px)'",
            "script": "document.getElementById('h').textContent='x';const z=t=>{document.getElementById('h').style.marginLeft=t/9%90+'px';requestAnimationFrame(z)};z(0)",
        }
        for spinner in ("", SPINNER):
            for name, script in moving.items():
                with self.subTest(name, spinner=bool(spinner)):
                    self.load(SPIN + spinner + "#h{position:absolute;left:300px;top:300px}#f{position:absolute;left:600px;top:300px}",
                              "<div id=a></div><div id=h></div><iframe id=f></iframe>")
                    self.run_page("{%s}" % script)
                    time.sleep(0.2)
                    reply, _ = self.sync(force=True)
                    self.assertEqual(len(reply["played"]), bool(spinner))
                    before = self.painted()
                    time.sleep(0.5)
                    self.assertGreater(self.painted() - before, 12)
                    self.assertTrue(any(self.sync(wait=500)[1] for _ in range(4)))

    def test_others_see_the_whole_page(self):
        css, body = SPIN + SPINNER, "<div id=a></div>"
        self.load(css, body)
        self.assertEqual(self.pixel(70, 70), (255, 255, 255))
        # A viewer that cannot play gets the element, and for a while so does this one.
        old = Tab(self.browser)
        old.request(command(dict(op="sync", rev=1, frame=0, y=0)))
        at = (140 * 2560 + 140) * 4
        self.assertEqual(bytes(old.raw[at : at + 3]), bytes((0x6C, 0x80, 0x16)))
        self.assertEqual(self.sync(force=True)[0]["played"], [])
        self.assertNotIn("played", self.load(css, body, play=False)[0])

    def test_those_that_overlap_keep_their_order(self):
        css = SPIN + (
            "div{position:absolute;left:40px;top:40px;width:60px;height:60px;animation:spin 2s infinite}"
            "#a{background:red;z-index:3}#b{background:blue;z-index:2}#c{background:lime;z-index:1}"
        )
        reply, data = self.load(css, "<div id=a></div><div id=b></div><div id=c></div>")
        colours, end = [], len(data)
        for item in reversed(reply["played"]):
            picture = Image.open(io.BytesIO(data[end - item["size"] : end])).convert("RGB")
            colours.append(picture.getpixel((60, 60)))
            end -= item["size"]
        self.assertEqual(colours, [(255, 0, 0), (0, 0, 255), (0, 255, 0)])

    def test_a_click_on_a_moving_button_is_checked(self):
        css = SLIDE + "#a{position:absolute;left:20px;top:40px;width:80px;height:40px;border:0;background:#ddd;animation:slide 3s linear infinite alternate}"
        reply, _ = self.load(css, "<button id=a onclick='this.clicked=(this.clicked||0)+1'>Go</button>")
        (item,) = reply["played"]
        self.browser.content("const a=document.getAnimations()[0];a.pause();a.currentTime=2000")
        point = dict(rev=self.tab.rev, y=0)
        stale = self.tab.request(command(dict(op="point", frame=self.tab.frame, x=60, v=60, id=item["id"], **point)))[0]
        self.assertEqual(stale["refused"], "moved")
        hit = self.tab.request(command(dict(op="hover", x=260, v=60, **point)))[0]["hit"]
        self.assertEqual(hit["id"], item["id"])
        done = self.tab.request(command(dict(op="point", frame=self.tab.frame, x=260, v=60, id=hit["id"], **point)))[0]
        self.assertNotIn("refused", done)
        self.assertEqual(self.browser.content("return document.getElementById('a').wrappedJSObject.clicked"), 1)


class Numbers(unittest.TestCase):
    def test_the_viewer_takes_nothing_but_numbers(self):
        good = dict(
            id=1, box=[0, 0, 9, 9], origin=[4, 4], clip=[0, 0, 99, 99],
            timing=[1000, 0, 0, None, 0, 0, 1, 50], clock=-99,
            keyframes=[[0, [1, 0.25, 0.1, 0.25, 1], 1, []], [1, [0], 0.5, [[3, 360]]]],
        )
        frames = good["keyframes"]
        bad = [
            dict(good, id="1"),
            dict(good, clock="0"),
            dict(good, box=[0, 0, "9px", 9]),
            dict(good, timing=[0, *good["timing"][1:]]),
            dict(good, timing=[1000, 0, 0, None, 0, "normal", 1, 50]),
            dict(good, keyframes=frames[:1]),
            dict(good, keyframes=[frames[1], frames[0]]),
            *(dict(good, keyframes=[frames[0], step]) for step in (
                [1, "linear", 1, []], [1, [1, 2, 0, 0, 1], 1, []], [1, [2, 1, 2], 1, []], [1, [0], 2, []],
                [1, [0], 1, "rotate(9deg)"], [1, [0], 1, [["constructor", 9]]], [1, [0], 1, [[3, "9deg) url(x"]]],
                [1, [0], 1, [[3, 1, 2]]], [1, [0], 1, [[9, 1]]],
            )),
        ]
        script = """import { read } from './remote_tabs/static/play.js'
        const [good, bad] = JSON.parse(process.argv[1])
        const passes = item => { try { return !!read(item) } catch { return false } }
        console.log(JSON.stringify([read(good), bad.map(passes)]))"""
        out = subprocess.run(
            ["node", "--input-type=module", "-e", script, json.dumps([good, bad])],
            cwd=Path(__file__).parent.parent, capture_output=True, text=True, check=True,
        ).stdout
        read, passed = json.loads(out)
        self.assertEqual(read["frames"][1], {"offset": 1, "easing": "linear", "opacity": 0.5, "transform": "rotate(360deg)"})
        self.assertFalse(any(passed), passed)


# How the played element moved on the screen for a second, once per frame.
WATCH = """const el = document.querySelector('#played canvas'), seen = [], done = arguments[0]
    const start = performance.now()
    const look = now => {
        seen.push(getComputedStyle(el).transform)
        if (now - start < 1000) window.requestAnimationFrame(look)
        else done([seen.length, new Set(seen).size])
    }
    window.requestAnimationFrame(look)"""


class Service(unittest.TestCase):
    """The service, a page that waits for changes and the person's viewer in another Firefox."""

    owner = {"role": "owner", "peer": "phone"}
    only_fixture, site, broker = (getattr(test_home.HomeTest, n) for n in ("only_fixture", "site", "broker"))
    setUp, start, control, page, settle, viewer = (
        getattr(test_kept.KeptFields, n) for n in ("setUp", "start", "control", "page", "settle", "viewer")
    )

    def test_the_viewer_plays_and_follows_the_page(self):
        spot = "[...document.getElementById('live').getContext('2d').getImageData(%d, %d, 1, 1).data].slice(0, 3).join()"
        with self.broker() as parts, ExitStack() as stack:
            self.start(*parts, "form")
            self.control()
            self.page(
                """document.head.innerHTML = '<style>body{margin:0}' + arguments[0] + '</style>'
                document.body.innerHTML = '<div id=a></div><div id=host></div>'
                this.shadow = document.getElementById('host').attachShadow({ mode: 'closed' })
                this.shadow.innerHTML = '<p style="position:absolute;left:300px;top:0;width:99px;height:99px"></p>'""",
                SPIN + SPINNER,
            )
            with self.viewer(stack) as viewer:
                viewer.wait("document.querySelector('#played canvas')?.getAnimations()[0]?.playState === 'running'")
                frames, positions = viewer.content(WATCH, async_=True)
                self.assertGreater(positions, 0.9 * frames)
                self.assertEqual(viewer.content("return " + spot % (140, 140)), "255,255,255")
                for colour in ("255,0,0", "0,0,255", "0,128,0"):
                    self.page("this.shadow.firstChild.style.background = 'rgb(' + arguments[0] + ')'", colour)
                    viewer.wait(spot % (700, 100) + f" === '{colour}'")
                    time.sleep(0.15)
                # Halfway round nothing but the picture of the host is left.
                self.page("document.getElementById('a').style.animation = 'none'")
                viewer.wait("!document.querySelector('#played canvas')")
                self.assertEqual(viewer.content("return " + spot % (140, 140)), "22,128,108")


if __name__ == "__main__":
    unittest.main()
