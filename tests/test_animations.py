# SPDX-License-Identifier: MPL-2.0
"""Local playback of transform/opacity CSS animations: extraction, suppression, validation and clicks."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from unittest.mock import patch

from remote_tabs import browser
from remote_tabs.protocol import command
from remote_tabs.tab import Tab
from remote_tabs.viewer import LocalServer, child


def only_numbers(obj):
    if obj is None or type(obj) in (int, float):
        return True
    if isinstance(obj, list):
        return all(only_numbers(x) for x in obj)
    if isinstance(obj, dict):
        return all(only_numbers(v) for v in obj.values())
    return False


class AnimationHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = cls.enterClassContext(browser.firefox(os.environ.get("FIREFOX", "firefox")))
        cls.tab = Tab(cls.browser)

    def load(self, head, body):
        self.tab.clear()
        q = command(dict(op="sample", animations=True))
        self.tab.request(q)
        self.browser.content(
            """
            document.head.innerHTML = arguments[0]
            document.body.innerHTML = arguments[1]
            """,
            head,
            body,
        )
        # Force a fresh full viewport capture with animations enabled.
        reply, data = self.tab.viewport({"op": "sync", "rev": self.tab.rev, "frame": 0, "y": 0, "force": True})
        return reply, data

    def sync(self, **extra):
        q = command(dict(op="sync", rev=self.tab.rev, frame=self.tab.frame, y=0, **extra))
        return self.tab.request(q)

    def test_transform_opacity_offloaded_and_suppressed(self):
        """A transform/opacity animation sends one lossless layer + numeric keyframes and skips per-frame captures."""
        reply, data = self.load(
            """
            <style>
              body { margin: 0; background: #eef3f5; }
              @keyframes move {
                0% { transform: translateX(0px) rotate(0deg); opacity: 1; }
                50% { transform: translateX(120px) rotate(180deg); opacity: 0.4; }
                100% { transform: translateX(0px) rotate(360deg); opacity: 1; }
              }
              #spinner {
                position: absolute; left: 40px; top: 40px; width: 60px; height: 60px;
                background: #16806c; border-radius: 12px;
                animation: move 2s ease-in-out infinite;
              }
              #status { position: absolute; left: 40px; top: 180px; font: 18px sans-serif; }
            </style>
            """,
            """
            <div id="spinner"></div>
            <div id="status">Initial</div>
            """,
        )
        anims = reply.get("anims")
        self.assertEqual(len(anims), 1)
        anim = anims[0]
        # Only numbers (and null for Infinity) cross the wire, never site strings.
        self.assertTrue(only_numbers(anim), anim)
        self.assertGreater(anim["layer"], 100)
        self.assertIsNotNone(anim["cover"])
        self.assertGreater(anim["cover"][4], 50)
        self.assertEqual(len(anim["keyframes"]), 3)

        # While the animation runs, Firefox keeps painting, yet sync sends 0 bytes and skips capture.
        time.sleep(0.15)
        for _ in range(3):
            r, payload = self.sync(wait=500)
            self.assertTrue(r.get("unchanged"), r)
            self.assertEqual(payload, b"")
            time.sleep(0.05)

        # An unrelated DOM change is still noticed immediately.
        self.browser.content("document.getElementById('status').textContent = 'Updated'")
        r, payload = self.sync(wait=500)
        self.assertFalse(r.get("unchanged"), r)
        self.assertGreater(len(payload), 0)
        self.assertEqual(len(r.get("anims", [])), 1)

    def test_other_properties_stay_on_capture_path(self):
        """An animation that changes background-color is not offloaded."""
        reply, _ = self.load(
            """
            <style>
              @keyframes flash { from { background: #c00; } to { background: #00c; } }
              #box { width: 80px; height: 80px; animation: flash 1s linear infinite; }
            </style>
            """,
            """<div id="box"></div>""",
        )
        self.assertEqual(reply.get("anims"), [])

    def test_finite_animation_stops_and_matches_host(self):
        """When a finite animation stops, the host sends the resting frame with no local animations."""
        reply, _ = self.load(
            """
            <style>
              body { margin: 0; background: #fff; }
              @keyframes slide {
                from { transform: translateX(0px); }
                to { transform: translateX(160px); }
              }
              #box {
                position: absolute; left: 20px; top: 30px; width: 60px; height: 60px;
                background: #0a7d66;
                animation: slide 1000ms linear forwards;
              }
            </style>
            """,
            """<div id="box"></div>""",
        )
        self.assertEqual(len(reply.get("anims", [])), 1)
        self.assertIsNotNone(self.tab.anim_end)
        r_mid, payload_mid = self.sync(wait=500)
        self.assertTrue(r_mid.get("unchanged"), r_mid)
        self.assertEqual(payload_mid, b"")

        time.sleep(1.1)
        r_end, payload_end = self.sync(wait=500)
        self.assertFalse(r_end.get("unchanged"), r_end)
        self.assertEqual(r_end.get("anims"), [])
        self.assertIsNone(self.tab.anim_end)
        self.assertGreater(len(payload_end), 0)

    def test_click_on_moving_target_is_checked_by_host(self):
        """Clicks on a moving button still pass live host hit-testing."""
        reply, _ = self.load(
            """
            <style>
              body { margin: 0; }
              @keyframes shift {
                from { transform: translateX(0px); }
                to { transform: translateX(300px); }
              }
              #btn {
                position: absolute; left: 20px; top: 40px; width: 80px; height: 40px;
                animation: shift 600ms linear forwards;
              }
            </style>
            """,
            """<button id="btn">Go</button>""",
        )
        self.browser.content("""
            window.clicked = 0
            document.getElementById('btn').onclick = () => window.clicked++
        """)
        self.assertEqual(len(reply.get("anims", [])), 1)
        btn_id = reply["anims"][0]["id"]
        # Wait until the button has moved well past x=60 (its initial center).
        time.sleep(0.35)
        # Clicking the stale initial position must be refused by the host.
        stale_q = command(dict(op="point", rev=self.tab.rev, frame=self.tab.frame, y=0, x=60, v=60, id=btn_id))
        stale_reply, _ = self.tab.request(stale_q)
        self.assertEqual(stale_reply.get("refused"), "moved")
        self.assertEqual(self.browser.content("return window.clicked"), 0)

        # Clicking the live position (verified via host hover/rect) succeeds.
        x, v = self.browser.content("""
            const r = document.getElementById('btn').getBoundingClientRect()
            return [Math.floor(r.left + r.width / 2), Math.floor(r.top + r.height / 2)]
        """)
        hover_q = command(dict(op="hover", rev=self.tab.rev, y=0, x=x, v=v))
        hit = self.tab.request(hover_q)[0]["hit"]
        self.assertEqual(hit["id"], btn_id)
        live_q = command(dict(op="point", rev=self.tab.rev, frame=self.tab.frame, y=0, x=x, v=v, id=hit["id"]))
        live_reply, _ = self.tab.request(live_q)
        self.assertNotIn("refused", live_reply)
        self.assertEqual(self.browser.content("return window.clicked"), 1)


class AnimationValidation(unittest.TestCase):
    def test_viewer_validator_rejects_strings_and_bad_numbers(self):
        """The viewer's validateAnim accepts only bounded numeric lists and rejects any CSS strings."""
        script = """
        import { validateAnim } from './remote_tabs/static/anim.js'
        const good = {
          id: 1,
          box: [10, 20, 60, 40],
          origin: [30, 20],
          clip: [0, 0, 1280, 800],
          timing: [1000, 0, 0, null, 0, 0, 0, 1, 50],
          easing: [1, 0.25, 0.1, 0.25, 1],
          keyframes: [
            [0, [0], 1, [[5, 0]]],
            [1, [0], 0.5, [[5, 360]]],
          ],
        }
        const ok = validateAnim(good)
        if (!ok || ok.keyframes[1].transform !== 'rotate(360deg)') process.exit(1)
        const bads = [
          { ...good, easing: 'linear' },
          { ...good, easing: [1, 2, 0, 0, 1] },
          { ...good, timing: [0, 0, 0, null, 0, 0, 0, 1, 0] },
          { ...good, keyframes: [[0, [0], 1, [[99, 0]]], [1, [0], 1, []]] },
          { ...good, keyframes: [[0, [0], 1, 'rotate(10deg)'], [1, [0], 1, []]] },
          { ...good, keyframes: [[0.5, [0], 1, []], [0.2, [0], 1, []]] },
          { ...good, keyframes: [[0, [0], 1.5, []], [1, [0], 1, []]] },
          { ...good, box: [0, 0, 0, 10] },
        ]
        for (const b of bads) {
          if (validateAnim(b) !== null) process.exit(2)
        }
        console.log('OK')
        """
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res.stdout.strip(), "OK")


class AnimationViewer(unittest.TestCase):
    def test_viewer_plays_locally_and_clears_when_stopped(self):
        """End-to-end in two Firefoxes: viewer runs a local Web Animation and clears it once stopped."""
        import contextlib
        from remote_tabs import host

        binary = os.environ.get("FIREFOX", "firefox")
        host_browser = self.enterContext(browser.firefox(binary))
        host_tab = Tab(host_browser)
        lock = threading.Lock()

        @contextlib.contextmanager
        def inproc():
            c2h_r, c2h_w = os.pipe()
            h2c_r, h2c_w = os.pipe()
            src = os.fdopen(c2h_r, "rb")
            sink = os.fdopen(h2c_w, "wb")
            req_w = os.fdopen(c2h_w, "wb")
            rep_r = os.fdopen(h2c_r, "rb")

            def run():
                try:
                    while True:
                        line = src.readline(128 * 1024 + 1)
                        if not line or not line.endswith(b"\n"):
                            break
                        with lock:
                            reply = host.render(host_tab, line)
                        host.send(sink, *reply)
                finally:
                    src.close()
                    sink.close()

            t = threading.Thread(target=run, daemon=True)
            t.start()
            try:
                yield rep_r, req_w
            finally:
                req_w.close()
                rep_r.close()
                t.join(timeout=5)

        server = self.enterContext(LocalServer(0, inproc, 60))
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)

        defaults = browser.preferences

        def local(base, port):
            return defaults(base, port) | {"network.proxy.no_proxies_on": "127.0.0.1"}

        with patch.object(browser, "preferences", local):
            viewer = self.enterContext(browser.firefox(binary))
        viewer.navigate("go", f"http://127.0.0.1:{server.server_port}/#sample")
        start = time.monotonic()
        while not viewer.content("return document.body.dataset.ready"):
            if time.monotonic() - start > 10:
                self.fail("Timed out waiting for viewer ready")
            time.sleep(0.03)
        self.assertTrue(viewer.content("return document.getElementById('anims').hidden"))

        # Start a finite 800ms transform animation on the remote page.
        with lock:
            host_browser.content("""
                document.head.innerHTML = `<style>
                  body { margin: 0; background: #fff; }
                  @keyframes slide { from { transform: translateX(0px); } to { transform: translateX(200px); } }
                  #mover {
                    position: absolute; left: 40px; top: 40px; width: 60px; height: 60px;
                    background: rgb(10, 125, 102);
                    animation: slide 800ms linear forwards;
                  }
                </style>`
                document.body.innerHTML = '<div id="mover"></div>'
            """)

        # Wait for viewer to receive and play the local animation.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = viewer.content("""
                const el = document.querySelector('#anims .anim-layer')
                const a = el?.getAnimations()[0]
                return a ? { hidden: document.getElementById('anims').hidden, playState: a.playState, t: a.currentTime } : null
            """)
            if state and not state["hidden"] and state["playState"] == "running":
                break
            time.sleep(0.03)
        else:
            self.fail("Viewer did not start local Web Animation")

        # Confirm local playback advances smoothly at full refresh rate.
        t0 = state["t"]
        time.sleep(0.1)
        t1 = viewer.content("return document.querySelector('#anims .anim-layer')?.getAnimations()[0]?.currentTime")
        self.assertIsNotNone(t1)
        self.assertGreater(t1, t0 + 50)

        # Wait for the finite animation to finish and the viewer to clear #anims and match host capture.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if viewer.content("return document.getElementById('anims').hidden"):
                break
            time.sleep(0.05)
        else:
            self.fail("Viewer did not clear #anims after animation stopped")

        # Verify the resting live canvas pixels match the host's final state:
        # start position (70, 70) is white background; end position (270, 70) is rgb(10, 125, 102).
        px_start, px_end = viewer.content("""
            const ctx = document.getElementById('live').getContext('2d')
            return [
              Array.from(ctx.getImageData(70 * 2, 70 * 2, 1, 1).data.slice(0, 3)),
              Array.from(ctx.getImageData(270 * 2, 70 * 2, 1, 1).data.slice(0, 3)),
            ]
        """)
        self.assertEqual(px_start, [255, 255, 255])
        self.assertEqual(px_end, [10, 125, 102])


if __name__ == "__main__":
    unittest.main()
