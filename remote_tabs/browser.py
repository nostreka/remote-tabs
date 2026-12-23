# SPDX-License-Identifier: MPL-2.0
"""A dedicated Firefox process with a private Marionette connection."""

import contextlib
import json
import mmap
import os
import shutil
import socket
import subprocess
import tempfile
import time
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
        # Paint every animation frame in the page, where it can be noticed.
        "layers.offmainthreadcomposition.async-animations": False,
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
    }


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
    def __init__(self, sock, scratch, process):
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
        if not self.chrome((HERE / "changes.js").read_text(), str(pipe)):
            raise BrowserError("changes")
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

    def follow(self):
        return Load(self.chrome("return w.remoteTabLoads.start()"), time.monotonic() + LOAD_SECONDS)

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
    exe = shutil.which(binary)
    if not exe:
        raise FileNotFoundError("Firefox executable not found")
    with gateway() as proxy, tempfile.TemporaryDirectory(prefix="remote-tabs-") as directory:
        base = Path(directory)
        profile = (state or base) / "profile"
        profile.mkdir(mode=0o700, exist_ok=state is not None)
        prefs = preferences(base, proxy.server_port)
        if downloads:
            (base / "downloads").mkdir(mode=0o700)
            prefs.update({
                "browser.download.always_ask_before_handling_new_types": False,
                "browser.download.useDownloadDir": True,
                "browser.download.alwaysOpenPanel": False,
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
        }
        process = subprocess.Popen(
            [
                str(Path(exe).absolute()),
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
                browser = Browser(sock, Path(scratch), process)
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
