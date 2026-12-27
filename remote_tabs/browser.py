# SPDX-License-Identifier: MPL-2.0
"""A dedicated Firefox process with a private Marionette connection."""

import configparser
import contextlib
import ctypes
import json
import mmap
import os
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import weakref
from dataclasses import dataclass
from pathlib import Path

from .gateway import gateway
from .protocol import DPR, HEIGHT, MAX_HEIGHT, MAX_PIXELS, WIDTH, fitted

HERE = Path(__file__).parent
LOAD_SECONDS = 20
LOAD_POLL = 0.025
# Firefox writes new containers and site data while it quits, which takes long
# on a busy machine. It gives up on its own shutdown steps after a minute too.
# The Browser supervisor and its service manager have to wait longer than this.
QUIT_SECONDS = 60
# How far a page may be widened to fit all of it in a narrow view, and the
# overflow that is not worth it.
WIDE = 1280
SPILL = 8
GL_THREADS = 2
DRIVER_SECONDS = 2
UNTRIED = b"?"


def chrome_script(target, script):
    # A script gets the tab of the current command, which need not be the
    # selected one. Never let a missing tab turn into somebody else's. The
    # inner function lets the script use any names of its own.
    return f"""const w = Services.wm.getMostRecentWindow("navigator:browser"), target = {int(target)}
        const tab = target ? w.gBrowser.browsers.find(b => b.browserId === target)
          : w.gBrowser.selectedBrowser
        if (!tab) throw Error("no such tab")
        return (function () {{ {script}
        }}).apply(this, arguments)"""


def preferences(base, port):
    return {
        "marionette.port": 0,
        "browser.shell.checkDefaultBrowser": False,
        "browser.startup.homepage_override.mstone": "ignore",
        "browser.aboutwelcome.enabled": False,
        "browser.startup.page": 0,
        "browser.startup.homepage": "about:blank",
        "browser.newtabpage.enabled": False,
        "browser.tabs.warnOnClose": False,
        "browser.privatebrowsing.autostart": True,
        "browser.cache.disk.enable": False,
        # No spare tabs. Bound decoded assets and keep one previous document.
        "dom.ipc.processPrelaunch.enabled": False,
        "browser.sessionhistory.max_total_viewers": 1,
        "browser.cache.memory.capacity": 16384,
        "image.mem.surfacecache.max_size_kb": 96000,
        "app.update.disabledForTesting": True,
        "datareporting.policy.dataSubmissionEnabled": False,
        "network.proxy.type": 1,
        "network.proxy.http": "127.0.0.1",
        "network.proxy.http_port": port,
        "network.proxy.ssl": "127.0.0.1",
        "network.proxy.ssl_port": port,
        "network.proxy.no_proxies_on": "",
        "network.proxy.allow_hijacking_localhost": True,
        "network.proxy.failover_direct": False,
        "network.http.http3.enable": False,
        "network.http.speculative-parallel-limit": 0,
        "network.dns.disablePrefetch": True,
        "network.captive-portal-service.enabled": False,
        "network.connectivity-service.enabled": False,
        "network.trr.mode": 5,
        "network.prefetch-next": False,
        "network.protocol-handler.external-default": False,
        "media.peerconnection.enabled": False,
        "media.autoplay.default": 5,
        "permissions.default.geo": 2,
        "permissions.default.camera": 2,
        "permissions.default.microphone": 2,
        "permissions.default.desktop-notification": 2,
        "dom.push.enabled": False,
        "dom.webnotifications.enabled": False,
        "dom.events.asyncClipboard.enabled": False,
        "signon.rememberSignons": False,
        "browser.formfill.enable": False,
        "dom.disable_open_during_load": True,
        # Transform and opacity move without a paint, so a paint means that
        # something else changed. changes.js follows what no viewer plays.
        "layers.offmainthreadcomposition.async-animations": True,
        "dom.popup_allowed_events": "",
        "browser.link.open_newwindow": 1,
        "browser.link.open_newwindow.restriction": 0,
        "browser.download.always_ask_before_handling_new_types": True,
        "browser.download.folderList": 2,
        "browser.download.dir": str(base / "downloads"),
        "browser.download.useDownloadDir": False,
        # A long gesture can use all four strips ahead of the visible one.
        "dom.lazy-loading.margin.bottom": str(float(HEIGHT * 4)),
        "layout.css.devPixelsPerPx": str(float(DPR)),
        "general.smoothScroll": False,
        # The viewer draws its own scrollbar. Firefox would flash one in the
        # pictures after every scroll and resize.
        "ui.scrollbarFadeBeginDelay": 0,
        "ui.scrollbarFadeDuration": 0,
        # Firefox may run these in its GPU process, where nothing locks them.
        "dom.webgpu.enabled": False,
        "dom.webgpu.service-workers.enabled": False,
        "media.gpu-process-decoder": False,
    }


def drawing(enabled):
    """Preferences for WebGL. The kept profile remembers them, so state the defaults as well."""
    return {
        # Firefox looks for graphics on an X or Wayland display and blocks WebGL
        # without one. software_gl() names the only driver it can load.
        "webgl.force-enabled": enabled,
        # Mesa runs in Firefox's GPU process, never in the parent. A page that
        # hangs or crashes it loses its drawing, and the other tabs stay. If it
        # keeps failing, Firefox goes on without it, and without WebGL.
        "layers.gpu-process.enabled": enabled,
        "layers.gpu-process.allow-headless": enabled,
        # Long drawing must not hold up the compositor of the other tabs.
        "webgl.threadsafe-gl.force-enabled": enabled,
        # Nothing else has to use that process.
        "gfx.canvas.accelerated": not enabled,
        "media.hardware-video-decoding.enabled": not enabled,
    }


def libraries(cache=Path("/etc/ld.so.cache")):
    """The x86-64 system libraries by name, without loading one."""
    try:
        data = cache.read_bytes()
        start = data.index(b"glibc-ld.so.cache1.1")
        count, _ = struct.unpack_from("<II", data, start + 20)
        entries = struct.iter_unpack("<iIIIQ", data[start + 48 : start + 48 + 24 * count])
        text = lambda at: data[start + at : data.index(b"\0", start + at)].decode()
        return {text(name): Path(text(path)) for flags, name, path, _, _ in entries if flags == 0x303}
    except (OSError, ValueError, struct.error):
        return {}


def mesa():
    """The EGL driver of Mesa, if the system has all that WebGL needs."""
    found = libraries()
    # Only the libEGL that comes with libGLdispatch asks a file for its driver.
    needed = ("libEGL.so.1", "libGLESv2.so.2", "libGLdispatch.so.0", "libEGL_mesa.so.0")
    if not all(name in found for name in needed):
        return None
    # Firefox prefers the name without a number.
    if found.get("libEGL.so", found["libEGL.so.1"]).resolve() != found["libEGL.so.1"].resolve():
        return None
    driver = found["libEGL_mesa.so.0"]
    # Before version 24.2 Mesa keeps its renderers in a directory of their own.
    if not any(name.startswith("libgallium-") for name in found):
        return driver if (driver.parent / "dri/swrast_dri.so").exists() else None
    return driver


def software_gl(base):
    """The environment in which Firefox draws WebGL with Mesa's software renderer.

    Empty if the system lacks Mesa or cannot lock the process that runs it.
    The first page that asks for WebGL loads Mesa.
    """
    # Our own driver locks the GPU process before it loads Mesa.
    driver = HERE / "libconfine.so"
    try:
        if not mesa() or not ctypes.CDLL(str(driver)).can_confine(os.fsencode(base)):
            return {}
    except (OSError, AttributeError):
        return {}
    return gl_environment(base, driver)


def gl_environment(base, driver):
    (base / "webgl").write_bytes(UNTRIED)
    vendor = base / "egl.json"
    vendor.write_text(json.dumps({"file_format_version": "1.0.0", "ICD": {"library_path": str(driver)}}))
    return {
        "MOZ_WEBGL_FORCE_EGL": "1",
        "__EGL_VENDOR_LIBRARY_FILENAMES": str(vendor),
        # Never a graphics card, even where a device is visible.
        "LIBGL_ALWAYS_SOFTWARE": "1",
        # Mesa would start one thread per processor of the machine, whatever
        # the container may use. Leave room for Firefox and the other tabs.
        "LP_NUM_THREADS": str(GL_THREADS),
        # Shaders of pages would pile up in the temporary directory.
        "MESA_SHADER_CACHE_DISABLE": "true",
        # The GPU process opens an X display and exits without one, even in a
        # headless Firefox (Mozilla bug 1999136). For Wayland it opens none.
        "WAYLAND_DISPLAY": "none",
    }


def executable(binary):
    exe = shutil.which(binary)
    if not exe:
        raise FileNotFoundError("Firefox executable not found")
    return Path(exe).absolute()


def build(binary):
    """The version and build of a Firefox that is not running, or None if it does not say."""
    ini = configparser.ConfigParser(interpolation=None)
    with contextlib.suppress(OSError, ValueError, KeyError, configparser.Error):
        ini.read_string((executable(binary).resolve().parent / "application.ini").read_text())
        return ini["App"]["Version"], ini["App"]["BuildID"]
    return None


def has_opened(state, version, number):
    """Whether exactly this Firefox was the last one to open the kept profile."""
    with contextlib.suppress(OSError):
        lines = (state / "profile" / "compatibility.ini").read_text().splitlines()
        return any(line.startswith(f"LastVersion={version}_{number}/") for line in lines)
    return False


def parent_of(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])


class BrowserError(RuntimeError):
    """Only propagate the error category. WebDriver messages can contain page data."""


class Shared:
    """Pixels of the latest capture. Firefox writes them, this process reads them in place."""

    def __init__(self, path):
        self.path = path
        # One screen at the largest size. Both processes map this once. Untouched
        # capacity costs no RAM.
        self.size = MAX_PIXELS * 4
        self.used = False
        with path.open("w+b") as f:
            f.truncate(self.size)
            self.map = mmap.mmap(f.fileno(), self.size)

    def view(self, size):
        return memoryview(self.map)[:size]

    def release(self):
        # Return the pages while both processes keep their mapping.
        self.used = False
        with contextlib.suppress(OSError):
            self.map.madvise(mmap.MADV_REMOVE)


@dataclass
class Layout:
    """How big a tab is, and who decided."""

    size: tuple = (WIDTH, HEIGHT, DPR)
    # Raised by every resize. Positions and pixels of another shape are void.
    shape: int = 0
    # An agent chose this size. Otherwise the page follows the last view of a
    # person who controlled it.
    pinned: bool = False
    view: tuple | None = None
    # The view and pin this size was made for. A narrow view can get a wider page.
    made_for: tuple = (None, False)
    # The document whose needed width was already measured.
    measured: int = 0


@dataclass
class Load:
    id: int
    deadline: float
    failed: bool = False


class Browser:
    def __init__(self, sock, scratch, process, *, driver_state=None):
        self.process = process
        self.socket = sock
        self.reader = sock.makefile("rb")
        self.sequence = 0
        self.context = "content"
        # Firefox keeps this file while any page waits for an answer.
        self.asking = scratch / "asking"
        self.shared = Shared(scratch / "frame.bgra")
        self.target = 0
        self.layouts = {}
        self.picking = scratch / "picking"
        self.signing = scratch / "signing"
        self.news = scratch / "news"
        self.refusing = scratch / "refusing"
        self.uploads = False
        if self.receive().get("applicationType") != "gecko":
            raise BrowserError("unexpected driver")
        res = self.driver(
            "WebDriver:NewSession",
            pageLoadStrategy="none",
            unhandledPromptBehavior="dismiss",
        )
        if res["capabilities"]["pageLoadStrategy"] != "none":
            raise BrowserError("unexpected page load strategy")
        self.version = res["capabilities"]["browserVersion"]
        self.platform = res["capabilities"]["platformName"]
        self.driver("Marionette:AcceptConnections", value=False)
        self.patience()
        self.chrome((HERE / "loads.js").read_text())
        # The viewer draws native lists. Never leave an invisible popup open here.
        # The same goes for its context menu.
        self.chrome("for (const name of ['Select', 'ContextMenu']) ChromeUtils.unregisterWindowActor(name)")
        self.cards_visible = None
        self.show_cards(False)
        pipe = scratch / "changes"
        os.mkfifo(pipe, 0o600)
        # Holding both ends keeps the pipe open whatever Firefox does.
        self.changes = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        # A thread can still wait for it when Firefox has quit.
        weakref.finalize(self, os.close, self.changes)
        if not self.chrome((HERE / "changes.js").read_text(), str(pipe)):
            raise BrowserError("changes")
        # Where the EGL driver says whether it works. None without a GPU process.
        self.driver_state = driver_state
        self.graphics = None
        if driver_state and not self.window(
            "return Cc['@mozilla.org/gfx/info;1'].getService(Ci.nsIGfxInfo).usingGPUProcess"
        ):
            self.driver_state = None
        self.fit()

    def show_cards(self, visible):
        # A browser-wide user sheet reaches new documents and cross-process
        # frames before their first paint. Gecko serves one request at a time.
        if visible == self.cards_visible:
            return
        self.window(
            """
            const sheets = Cc['@mozilla.org/content/style-sheet-service;1']
                .getService(Ci.nsIStyleSheetService)
            const css = `
                :is(input,textarea,select)[autocomplete*="cc-" i] {
                    -webkit-text-security: disc !important;
                }
            `
            const uri = Services.io.newURI('data:text/css,' + encodeURIComponent(css))
            if (arguments[0]) sheets.unregisterSheet(uri, sheets.USER_SHEET)
            else sheets.loadAndRegisterSheet(uri, sheets.USER_SHEET)
            """,
            visible,
        )
        self.cards_visible = visible

    @property
    def layout(self):
        """The size of the tab that scripts and captures address now."""
        return self.layouts.setdefault(self.target, Layout())

    def fit(self):
        self.chrome("w.resizeTo(...arguments)", WIDTH + 32, HEIGHT + 210)
        self.resize(WIDTH, HEIGHT, DPR)

    def resize(self, width, height, density, *, whole=False):
        """Give the selected tab its own size and density, and return them.

        With whole, a page that is wider than the view gets the width it needs,
        because the viewer cannot scroll sideways. It is measured only once, so
        a layout that depends on the width cannot flip back and forth.
        """
        self.lay_out(width, height, density)
        if whole and width < WIDE:
            needed = min(self.content("return document.scrollingElement?.scrollWidth ?? 0"), WIDE)
            if needed > width + SPILL:
                scale = needed / width
                height = min(round(height * scale), MAX_HEIGHT)
                width, height, density = fitted(needed, height, density / scale)
                self.lay_out(width, height, density)
        return width, height, density

    def document(self):
        return self.content("return window.windowGlobalChild.innerWindowId")

    def lay_out(self, *size):
        # A capture of the old size that nobody collected must not write any more.
        self.chrome(
            """this.turn = (this.turn ?? 0) + 1
            w.remoteTabSizes.set(tab, ...arguments)""",
            *size,
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            # A document that is just being replaced has no size yet.
            with contextlib.suppress(BrowserError):
                if self.content("return [innerWidth,innerHeight,devicePixelRatio]") == list(size):
                    return
            time.sleep(0.005)
        raise BrowserError("viewport unavailable")

    def receive(self):
        digits = bytearray()
        while (c := self.reader.read(1)) != b":":
            if not c.isdigit() or len(digits) >= 8:
                raise ConnectionError("driver disconnected")
            digits.extend(c)
        if not digits or int(digits) > 16_000_000:
            raise ConnectionError("invalid driver message")
        return json.loads(self.reader.read(int(digits)))

    def running(self):
        return self.process.poll() is None

    @property
    def webgl(self):
        """Whether pages can draw with WebGL, as far as anybody can know yet."""
        if not self.driver_state:
            return False
        try:
            result = self.driver_state.read_bytes()
            age = time.time() - self.driver_state.stat().st_mtime
        except OSError:
            return False
        # Locking the process and loading Mesa takes a moment. A driver that
        # crashes meanwhile never says anything.
        if result not in (UNTRIED, b"1") and (result or age > DRIVER_SECONDS):
            return False
        return bool(self.graphics_process())

    def graphics_process(self):
        """The ID of Firefox's own GPU process, or None."""
        if self.graphics and self.is_graphics(self.graphics):
            return self.graphics
        numbers = (int(path.name) for path in Path("/proc").glob("[0-9]*"))
        self.graphics = next(filter(self.is_graphics, numbers), None)
        return self.graphics

    def is_graphics(self, pid):
        with contextlib.suppress(OSError, ValueError, IndexError):
            # A later one comes from Firefox's fork server, as one string.
            words = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").split()
            named = words[words.index(b"-parentPid") + 1] == str(self.process.pid).encode()
            parent = parent_of(pid)
            return words[-1] == b"gpu" and named and self.process.pid in (parent, parent_of(parent))
        return False

    def free_graphics(self):
        """End the GPU process, which Firefox replaces at once.

        A shader can run for hours. A capture or the end of its tab then waits
        for it, and Firefox answers nobody else.
        """
        with contextlib.suppress(OSError):
            # Before a page has used WebGL, something else is slow.
            if self.driver_state and self.driver_state.read_bytes() != UNTRIED and (pid := self.graphics_process()):
                os.kill(pid, signal.SIGKILL)

    def driver(self, cmd, **params):
        self.sequence += 1
        data = json.dumps([0, self.sequence, cmd, params], separators=(",", ":")).encode()
        self.socket.sendall(str(len(data)).encode() + b":" + data)
        tag, seq, err, answer = self.receive()
        if tag != 1 or seq != self.sequence:
            raise ConnectionError("out of order driver message")
        if err:
            raise BrowserError(err["error"])
        return answer

    def patience(self, seconds=10):
        """How long one asynchronous script may take."""
        self.driver("WebDriver:SetTimeouts", script=seconds * 1000)

    def switch(self, name):
        if self.context != name:
            self.driver("Marionette:SetContext", value=name)
            self.context = name

    def _execute(self, script, args, async_):
        result = self.driver(
            "WebDriver:ExecuteAsyncScript" if async_ else "WebDriver:ExecuteScript",
            script=script,
            args=args,
            sandbox="system",
            newSandbox=False,
            filename="remote-tabs.js",
            line=1,
        )
        if result is None:
            raise BrowserError("changed")
        return result["value"]

    def content(self, script, *args, async_=False):
        self.switch("content")
        return self._execute(script, args, async_)

    def chrome(self, script, *args, async_=False):
        self.switch("chrome")
        return self._execute(chrome_script(self.target, script), args, async_)

    def window(self, script, *args, async_=False):
        """Run a script about all tabs, whether or not the current one still exists."""
        self.switch("chrome")
        return self._execute(chrome_script(0, script), args, async_)

    def session(self):
        """The cookies that end with this Firefox. None if they are too many for one message."""
        return self.window(
            """const cookies = Services.cookies.sessionCookies.map(c => [c.host, c.path, c.name, c.value,
                c.isSecure, c.isHttpOnly, c.originAttributes, c.sameSite, c.schemeMap, c.isPartitioned])
            return JSON.stringify(cookies).length < 4000000 ? cookies : null"""
        )

    def resume(self, cookies):
        self.window(
            """for (const [host, path, name, value, secure, httpOnly, origin, ...rest] of arguments[0])
                try {
                    Services.cookies.add(host, path, name, value, secure, httpOnly, true, Number.MAX_SAFE_INTEGER,
                        origin, ...rest)
                } catch {}""",
            cookies,
        )

    def dialog(self):
        """What the page asks, if it waits for an answer."""
        return self.chrome("return w.remoteTabDialogs.current(tab)") if self.asking.exists() else None

    def picker(self):
        """The files the page asks for, if it waits for them."""
        return self.chrome("return w.remoteTabPicker.current(tab)") if self.picking.exists() else None

    def pick(self, picker, paths):
        return self.chrome("return w.remoteTabPicker.answer(tab, ...arguments)", picker, paths)

    def passkey(self):
        """The passkey the page asks for, if it waits for one."""
        return self.chrome("return w.remoteTabPasskeys.current(tab)") if self.signing.exists() else None

    def sign(self, request, answer):
        return self.chrome("return w.remoteTabPasskeys.answer(tab, ...arguments)", request, answer)

    def blocked(self):
        """How many windows of the page Firefox has not opened, because nobody clicked."""
        return self.chrome("return w.remoteTabWindows.blocked(tab)") if self.refusing.exists() else 0

    def answer(self, question, accept, text=None):
        self.chrome("w.remoteTabDialogs.answer(...arguments)", question["id"], accept, text)

    def follow(self, filling_until=None):
        """Follow a navigation, or a page in which a login is typed until this time."""
        load = self.chrome("return w.remoteTabLoads.start(arguments[0])", filling_until is not None)
        return Load(load, filling_until or time.monotonic() + LOAD_SECONDS)

    def start(self, action, url=None):
        """Start a navigation in the selected tab. loaded() tells when its page can be read."""
        command = {"go": "Navigate", "back": "Back", "forward": "Forward", "reload": "Refresh"}[
            action
        ]
        load = self.follow()
        self.switch("content")
        self.driver("WebDriver:" + command, **({"url": url} if url else {}))
        return load

    def loaded(self, load):
        # Works for any tab, whichever one is selected. A page that never
        # finishes counts as loaded in the end, so its current state is shown.
        state = self.window("return w.remoteTabLoads.state(arguments[0])", load.id)
        load.failed = state == "failed"
        return state != "loading" or time.monotonic() >= load.deadline

    def navigate(self, action, url=None):
        load = self.start(action, url)
        while not self.loaded(load):
            time.sleep(LOAD_POLL)


@contextlib.contextmanager
def firefox(binary="firefox", *, state=None, downloads=False):
    exe = executable(binary)
    with gateway() as proxy, tempfile.TemporaryDirectory(prefix="remote-tabs-") as directory:
        base = Path(directory)
        profile = (state or base) / "profile"
        profile.mkdir(mode=0o700, exist_ok=state is not None)
        graphics = software_gl(base)
        prefs = preferences(base, proxy.server_port) | drawing(bool(graphics))
        if downloads:
            (base / "downloads").mkdir(mode=0o700)
            prefs.update({
                "browser.download.always_ask_before_handling_new_types": False,
                "browser.download.useDownloadDir": True,
                "browser.download.alwaysOpenPanel": False,
                # passkeys.js asks Gecko whether an embedded login may use
                # WebAuthn. Expose that policy without changing its rules.
                "dom.security.permissionsPolicy.webidl.enabled": True,
                "dom.security.featurePolicy.webidl.enabled": True,  # Firefox 153 ESR
                # Open links and windows as tabs. The service decides which one
                # to show. Without it nobody would see them.
                "browser.link.open_newwindow": 3,
                "browser.tabs.loadDivertedInBackground": True,
            })
        if state is not None:
            # One dedicated, locked home. Never use a user's desktop profile.
            prefs.update(
                {
                    "browser.privatebrowsing.autostart": False,
                    "privacy.userContext.enabled": True,
                    # A return to a site reads its scripts and photos from
                    # disk. Each container keeps its own copies.
                    "browser.cache.disk.enable": True,
                    "browser.cache.disk.smart_size.enabled": False,
                    "browser.cache.disk.capacity": 256 * 1024,
                    "browser.sessionstore.resume_from_crash": False,
                    # Preserve site sign-ins, never session-restore form drafts.
                    "browser.sessionstore.privacy_level": 2,
                    "browser.sessionstore.max_tabs_undo": 0,
                }
            )
            (profile / "MarionetteActivePort").unlink(missing_ok=True)
        (base / "runtime").mkdir(mode=0o700)
        (profile / "user.js").write_text(
            "".join(f'user_pref("{k}", {json.dumps(v)});\n' for k, v in prefs.items())
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(base),
            "TMPDIR": str(base) + "/",
            "XDG_DATA_HOME": str(base / "data"),
            "XDG_RUNTIME_DIR": str(base / "runtime"),
            "MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1",
            "MOZ_CRASHREPORTER_DISABLE": "1",
            "MOZ_HEADLESS_WIDTH": "3100",
            "MOZ_HEADLESS_HEIGHT": "2600",
            **graphics,
        }
        process = subprocess.Popen(
            [
                str(exe),
                "-headless",
                "-no-remote",
                "-profile",
                str(profile),
                "-marionette",
                "about:blank",
            ],
            cwd=base,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            active = profile / "MarionetteActivePort"
            for _ in range(300):
                if process.poll() is not None:
                    raise BrowserError("Firefox exited during startup")
                if active.exists() and active.read_text().strip().isdigit():
                    break
                time.sleep(0.05)
            else:
                raise BrowserError("Firefox did not start")
            shm = "/dev/shm" if os.access("/dev/shm", os.W_OK) else base
            with (
                socket.create_connection(
                    ("127.0.0.1", int(active.read_text())), timeout=30
                ) as sock,
                tempfile.TemporaryDirectory(prefix="rt-", dir=shm) as scratch,
            ):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                browser = Browser(sock, Path(scratch), process, driver_state=base / "webgl" if graphics else None)
                with browser.reader:
                    try:
                        if downloads:
                            browser.download_dir = base / "downloads"
                            if not browser.chrome(
                                (HERE / "downloads.js").read_text(),
                                str(browser.download_dir),
                                async_=True,
                            ):
                                raise BrowserError("downloads")
                            browser.chrome((HERE / "dialogs.js").read_text(), str(browser.asking))
                            browser.chrome((HERE / "picker.js").read_text(), str(browser.picking))
                            browser.chrome((HERE / "passkeys.js").read_text(), str(browser.signing))
                            browser.chrome(
                                (HERE / "windows.js").read_text(), str(browser.news), str(browser.refusing)
                            )
                            browser.uploads = True
                            browser.window((HERE / "signins.js").read_text())
                        yield browser
                    finally:
                        if state is not None and process.poll() is None:
                            # Let Gecko flush container definitions and persistent site data.
                            # A late answer only means that it is still busy.
                            deadline = time.monotonic() + QUIT_SECONDS
                            with contextlib.suppress(BrowserError, OSError):
                                sock.settimeout(QUIT_SECONDS)
                                browser.driver("Marionette:Quit", flags=["eForceQuit"])
                            with contextlib.suppress(subprocess.TimeoutExpired):
                                process.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
