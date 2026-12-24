# SPDX-License-Identifier: MPL-2.0
"""What WebGL needs from Firefox. test_confine.py tests the lock around it.

These tests need libegl1 and libgles2, and Linux 7.0 for the lock. To try a new
Firefox on an older, throwaway machine, set WEBGL_WITHOUT_LOCK=1. Firefox then
loads Mesa directly. Only the tests can do that.
"""

import base64
import contextlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from remote_tabs import browser
from remote_tabs.browser import BrowserError, firefox
from remote_tabs.gecko import Gecko

FIREFOX = os.getenv("FIREFOX", "firefox")
UNLOCKED = os.getenv("WEBGL_WITHOUT_LOCK") == "1"

PAGE = "data:text/html," + quote("""<!doctype html><title>Drawing</title>
<style>body{margin:0;height:3000px}canvas{display:block;width:320px;height:200px}</style><canvas width=640 height=400></canvas>
<script>
const gl = document.querySelector('canvas').getContext('KIND', { preserveDrawingBuffer: true })
function program(loops) {
  const p = gl.createProgram()
  for (const [type, code] of [[gl.VERTEX_SHADER, 'attribute vec2 a; void main() { gl_Position = vec4(a, 0., 1.); }'],
    [gl.FRAGMENT_SHADER, `precision highp float; uniform float t; void main() { vec2 q = gl_FragCoord.xy; float n = t;
      for (int i = 0; i < ${loops}; i++) n = fract(sin(dot(q, vec2(12.9898, 78.233)) + n) * 43758.5453);
      gl_FragColor = vec4(q / vec2(640, 400), n, 1.); }`]]) {
    const s = gl.createShader(type); gl.shaderSource(s, code); gl.compileShader(s); gl.attachShader(p, s)
  }
  gl.linkProgram(p); gl.useProgram(p); return p
}
function draw(t, loops = 1) {
  const p = program(loops)
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer()); gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0)
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW)
  gl.uniform1f(gl.getUniformLocation(p, 't'), t); gl.drawArrays(gl.TRIANGLES, 0, 3); gl.flush()
}
function read() {
  const b = new Uint8Array(640 * 400 * 4); gl.readPixels(0, 0, 640, 400, gl.RGBA, gl.UNSIGNED_BYTE, b)
  let s = ''; for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode(...b.subarray(i, i + 8192)); return btoa(s)
}
if (gl) draw(0)
</script>""")


def own_processes(b):
    return [pid for pid in processes(b.process.pid) if browser.parent_of(pid) != os.getpid()]


def processes(parent):
    """The GPU processes of a Firefox."""
    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            words = path.read_bytes().replace(b"\0", b" ").split()
            if words[-1:] == [b"gpu"] and str(parent).encode() in words:
                found.append(int(path.parent.name))
    return found


def without_lock(base):
    environment = browser.gl_environment(base, browser.mesa())
    (base / "webgl").write_text("1")  # Nobody else says so without our driver.
    return environment


def lockable():
    with tempfile.TemporaryDirectory() as directory:
        return bool(browser.software_gl(Path(directory)))


class Missing(unittest.TestCase):
    def test_nothing_changes_without_packages(self):
        """A computer without Mesa must get the Firefox it had, even if an earlier start could draw WebGL."""
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with firefox(FIREFOX, state=state) as b:
                self.assertEqual(b.webgl, bool(processes(b.process.pid)))
            with (
                patch.object(browser, "libraries", dict),
                firefox(FIREFOX, state=state) as b,
            ):
                self.assertFalse(b.webgl)
                self.assertFalse(processes(b.process.pid))
                environment = Path(f"/proc/{b.process.pid}/environ").read_bytes()
                for name in (b"WAYLAND", b"EGL", b"LIBGL", b"LP_NUM", b"MESA"):
                    self.assertNotIn(name, environment)
                defaults = b.window(
                    """const branch = Services.prefs.getDefaultBranch('')
                    return Object.fromEntries(arguments[0].map(name => [name,
                        branch.getPrefType(name) === branch.PREF_INT ? branch.getIntPref(name) : branch.getBoolPref(name)]))""",
                    list(browser.drawing(False)),
                )
                self.assertEqual(browser.drawing(False), defaults)

    @unittest.skipUnless(Path("/sbin/ldconfig").exists(), "needs ldconfig")
    def test_libraries(self):
        """The library names must be those the system itself lists, without running a program."""
        listed = subprocess.run(["/sbin/ldconfig", "-p"], capture_output=True, text=True, check=True).stdout
        names = {line.split()[0] for line in listed.splitlines()[1:] if "x86-64" in line and "=>" in line}
        self.assertEqual(set(browser.libraries()), names)
        self.assertEqual(browser.libraries(Path("/nonexistent")), {})


@unittest.skipUnless(UNLOCKED or lockable(), "needs libegl1, libgles2 and Landlock ABI 8")
class WebGL(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if UNLOCKED:
            cls.enterClassContext(patch.object(browser, "software_gl", without_lock))
        cls.browser = cls.enterClassContext(firefox(FIREFOX))

    def open(self, kind):
        self.browser.navigate("go", PAGE.replace("KIND", kind))
        self.assertTrue(self.browser.content("return !!window.wrappedJSObject.eval('gl')"), kind)

    def pixels(self):
        """The canvas in a capture and in WebGL's own memory, both as rows of BGR."""
        raw = bytes(Gecko(self.browser).image(self.browser.document()))
        own = base64.b64decode(self.browser.content("return window.wrappedJSObject.read()"))
        row = self.browser.layout.size[0] * 2 * 4
        shot = [raw[y * row : y * row + 2560] for y in range(400)]
        drawn = [own[y * 2560 : y * 2560 + 2560] for y in reversed(range(400))]
        return [(r[0::4], r[1::4], r[2::4]) for r in shot], [(r[2::4], r[1::4], r[0::4]) for r in drawn]

    def draw(self, t, loops=1):
        """Draw and wait until the page state shows it, as a viewer does."""
        state = Gecko(self.browser).run
        while (before := state("state")["drawn"]) != (time.sleep(0.2) or state("state")["drawn"]):
            pass  # The page itself is still arriving.
        self.browser.content("window.wrappedJSObject.draw(...arguments)", t, loops)
        for _ in range(200):
            if state("state")["drawn"] > before:
                return
            time.sleep(0.01)
        self.fail("The new frame was not noticed.")

    def test_pictures_are_exact_and_new(self):
        """A capture must hold exactly what WebGL drew last."""
        for kind in ("webgl", "webgl2"):
            with self.subTest(kind):
                self.open(kind)
                for t in range(3):
                    self.draw(t * 0.3)
                    shot, own = self.pixels()
                    self.assertTrue(shot == own)

    def test_mesa_stays_out_of_the_parent(self):
        """Only a page that asks for WebGL may bring Mesa in, and only into the GPU process."""
        self.open("webgl")
        self.assertTrue(self.browser.webgl)
        self.assertEqual(len(processes(self.browser.process.pid)), 1)
        maps = Path(f"/proc/{self.browser.process.pid}/maps").read_text()
        self.assertNotIn("libEGL_mesa", maps)

    def test_endless_shader_loses_only_its_drawing(self):
        """A shader that never ends must not take the browser along."""
        self.open("webgl2")
        self.browser.patience(2)
        self.addCleanup(self.browser.patience)
        self.browser.content("window.wrappedJSObject.draw(1, 100000000)")
        time.sleep(0.5)
        with self.assertRaisesRegex(BrowserError, "script timeout"):
            self.pixels()
        time.sleep(1)
        self.open("webgl")
        self.draw(0.5)
        shot, own = self.pixels()
        self.assertTrue(shot == own)

    def test_only_its_own_process_ends(self):
        """Ending a hung GPU process must not hit a stranger that merely looks like one."""
        self.open("webgl")
        parent = str(self.browser.process.pid)
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        strangers = [subprocess.Popen([*command, *words]) for words in (
            ("-parentPid", parent, "gpu"), (f"-parentPid {parent} 9 gpu",), ("-parentPid", "1" + parent, "gpu"),
        )]  # fmt: skip
        try:
            for _ in range(2):  # The second one comes from Firefox's fork server.
                (before,) = own_processes(self.browser)
                self.browser.free_graphics()
                time.sleep(1.5)
                (after,) = own_processes(self.browser)
                self.assertNotEqual(before, after)
                self.assertEqual([p.poll() for p in strangers], [None] * 3)
        finally:
            for process in strangers:
                process.kill()
                process.wait()
        self.open("webgl")


if __name__ == "__main__":
    unittest.main()
