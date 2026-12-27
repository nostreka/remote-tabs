# SPDX-License-Identifier: MPL-2.0
"""A dedicated Firefox shared by trusted Seszat backends over a private Unix socket."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import socketserver
import sys
import threading
import time
from pathlib import Path

from .browser import WIDE, BrowserError, build, executable, firefox, has_opened
from .host import send
from .pixels import Encoder
from .protocol import DPR, HEIGHT, MAX_COMMAND, WIDTH, command, json_bytes
from .tab import Tab

SCOPES = ("thread", "shared")
IDLE_SECONDS = 8
# Firefox quits once no tab has needed it for this long.
RELEASE_SECONDS = 5 * 60
# Stands in for the host of a page that belongs to a person and not to a thread.
# No Connect peer has such an ID.
PERSONAL = "@personal"


def locale(value):
    # Bounded values from the owner's own browser. Firefox ignores an unknown one.
    languages, zone = value.get("languages", []), value.get("timeZone")
    if (
        type(languages) is not list
        or len(languages) > 16
        or not all(type(x) is str and re.fullmatch(r"[A-Za-z0-9-]{1,35}", x) for x in languages)
        or not (zone is None or type(zone) is str and re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", zone))
    ):
        raise ValueError()
    return {"languages": languages, "timeZone": zone}


def load_settings(path):
    # The default storage scope for new tabs, its revision and the owner's
    # locale, stored together. Earlier builds wrote only the scope as plain text.
    unset = locale({})
    try:
        text = path.read_text()
    except FileNotFoundError:
        return "thread", 0, unset
    if text in SCOPES:
        return text, 0, unset
    try:
        value = json.loads(text)
        scope, revision = value["scope"], value["revision"]
    except (ValueError, TypeError, KeyError):
        return "thread", 0, unset
    if scope not in SCOPES or type(revision) is not int or revision < 0:
        return "thread", 0, unset
    with contextlib.suppress(ValueError):
        return scope, revision, locale(value)
    return scope, revision, unset


def select(browser, handle, tab=0, *, focus=True):
    # Without focus, scripts and captures reach the tab while Firefox keeps
    # showing another. A visible switch would repaint both.
    browser.switch("content")
    browser.driver("WebDriver:SwitchToWindow", handle=handle, focus=focus)
    browser.target = tab


def container(owner):
    # A person's own pages carry their mark, so storage that no page needs can go.
    kind = "personal-" if owner[0] == PERSONAL else ""
    return f"remote-tabs-{kind}" + hashlib.sha256(json_bytes(list(owner))).hexdigest()


def open_tab(browser, owner, scope, languages, zone):
    # The reserved initial window keeps Firefox alive after the last close.
    browser.switch("content")
    before = browser.driver("WebDriver:GetWindowHandles")
    context = browser.window(
        """
        const [name, shared, languages, zone] = arguments
        // One Firefox serves one owner, so the language list can be global. The
        // time zone belongs to the tab: travelling must not change open pages.
        if (languages) Services.prefs.setStringPref("intl.accept_languages", languages)
        const ids = w.ContextualIdentityService
        const id = shared ? 0 : (ids.getPublicIdentities().find(x => x.name === name)
          || ids.create(name, "fingerprint", "blue")).userContextId
        const tab = w.gBrowser.addTab("about:blank", {
          userContextId: id, triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()
        })
        try { if (zone) tab.linkedBrowser.browsingContext.timezoneOverride = zone } catch {}
        return id
    """,
        container(owner),
        scope == "shared",
        ", ".join(languages),
        zone,
    )
    browser.switch("content")
    after = browser.driver("WebDriver:GetWindowHandles")
    (handle,) = set(after).difference(before)
    select(browser, handle)
    if browser.chrome("return w.gBrowser.selectedTab.userContextId") != context:
        raise BrowserError("container")
    browser.target = browser.chrome("return w.gBrowser.selectedBrowser.browserId")
    browser.fit()
    return handle, browser.target


class Page:
    dev_origin = None

    def __init__(self, scope):
        self.scope = scope
        self.handle = None
        self.id = 0
        self.tab = None
        self.client = None
        self.jxl = False
        self.used = 0
        # Whether its viewer can draw a page of any size.
        self.elastic = True

    def trim(self, now):
        if self.used and now - self.used > IDLE_SECONDS:
            self.forget_pixels()

    def forget_pixels(self):
        if self.tab:
            # Discard image references without expiring a focused input or
            # the agent's current document after a long pause.
            rev = self.tab.rev
            self.tab.clear()
            self.tab.rev = rev
        self.used = 0

    def inspect(self, snapshot, wanted=None):
        tab = self.tab
        search = {"wanted": wanted[:1000]} if isinstance(wanted, str) and wanted else {}
        state = tab.inspect("map", previous=tab.rev, thread=True, **search)
        if state["rev"] != tab.rev:
            tab.clear()
            tab.rev = state["rev"]
        info = {
            k: state[k]
            for k in ("rev", "url", "title", "height", "y", "loading", "controls", "text", "clickModifiers", "canvasInput", "colorScheme")
        }
        if search:
            info["found"] = state["found"]
        if not snapshot:
            return info, b""
        tab.inspect(play=False)  # The picture shows moving elements where they are.
        raw = tab.gecko.image(tab.rev)
        return info, tab.encode.patches(raw, single_png=True)[1]


class Home(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, state, launch, handler=None, *, version=None):
        # Firefox runs only while a tab needs it. launch() starts one, and
        # browser is None while there is none. Both change under the lock.
        self.launch = launch
        self.browser = self.start = None
        self.firefox = contextlib.ExitStack()
        self.about = {"version": version, "platform": "linux"}
        self.webgl = None
        self.needed_at = 0
        # Sign-ins that Firefox would forget when it quits. Never stored.
        self.cookies = []
        self.pages = {}
        self.stopping = False
        self.failed = False
        self.lock = threading.Lock()
        self.encoder = Encoder(WIDTH * DPR, HEIGHT * DPR)
        self.preference = state / "new-tabs"
        self.scope, self.scope_revision, self.locale = load_settings(self.preference)
        self.scratch_at = None
        path = state / "gecko.sock"
        if path.is_socket():
            path.unlink()  # Exclusive state lock held through shutdown.
        super().__init__(str(path), handler or Client)
        path.chmod(0o600)

    def settings(self):
        return {"scope": self.scope, "revision": self.scope_revision, **self.locale}

    def store_settings(self, scope, locale):
        revision = self.scope_revision + 1
        tmp = self.preference.with_suffix(".tmp")
        tmp.write_text(json.dumps({"scope": scope, "revision": revision, **locale}))
        tmp.replace(self.preference)
        self.scope, self.scope_revision, self.locale = scope, revision, locale

    def wake(self):
        """Start Firefox unless it runs. The caller holds the lock."""
        if self.browser:
            return
        try:
            with contextlib.ExitStack() as stack:
                browser = stack.enter_context(self.launch())
                browser.switch("content")
                start = browser.driver("WebDriver:GetWindowHandles")[0]
                if self.cookies:
                    browser.resume(self.cookies)
                self.firefox = stack.pop_all()
        except (OSError, ValueError, BrowserError) as exc:
            # Nothing reached a page. The next one tries again.
            raise BrowserError("start") from exc
        self.about = {"version": browser.version, "platform": browser.platform}
        self.needed_at = time.monotonic()
        self.browser, self.start = browser, start

    def in_use(self):
        """Whether a tab needs Firefox. The caller holds the lock."""
        return any(page.handle for page in self.pages.values())

    def quit(self):
        """Quit Firefox if it runs. The caller holds the lock."""
        self.browser = self.scratch_at = None
        self.firefox.close()

    def retire(self):
        # Firefox can take a minute to save its data. Tabs that open meanwhile wait.
        with self.lock:
            if self.stopping or self.failed or not self.browser or self.in_use():
                return
            try:
                cookies = self.browser.session()
            except BrowserError:
                return
            except (ConnectionError, TimeoutError):
                return self.firefox_stopped()
            if cookies is not None:
                self.cookies = cookies
                self.quit()

    def can_draw(self):
        """Whether pages can use WebGL. None until a Firefox has run."""
        if browser := self.browser:
            self.webgl = browser.webgl
        return self.webgl

    def stop(self):
        # Called with the browser lock held, so no Gecko operation is running.
        self.stopping = True
        Path(self.server_address).unlink(missing_ok=True)

    def create(self, page, key):
        page.handle, page.id = open_tab(self.browser, key[:2], page.scope, *self.locale.values())
        page.tab = Tab(self.browser, self.encoder)

    def destroy(self, page):
        if page.handle:
            select(self.browser, page.handle, page.id)
            self.browser.chrome("w.remoteTabDialogs?.close()")
            self.browser.driver("WebDriver:CloseWindow")
            select(self.browser, self.start)
            self.browser.layouts.pop(page.id, None)

    def bind(self, key, client):
        with self.lock:
            if self.stopping:
                raise ConnectionError("stopping")
            page = self.pages.setdefault(key, Page(self.scope))
            page.client = client
            return page

    def disconnect(self, page, client):
        with self.lock:
            if page.client is client:
                page.client = None
                page.forget_pixels()

    def firefox_stopped(self):
        if not self.failed:
            self.failed = True
            # shutdown() waits for the server loop, which may be our caller.
            threading.Thread(target=self.shutdown, daemon=True).start()

    def service_actions(self):
        # One shared encoder and scratch file. Do not select or wake hidden
        # tabs to trim them, and do not hold up accepts during a navigation.
        if not self.lock.acquire(False):
            return
        try:
            # A quiet worker may see only health checks for hours. Detect
            # shutdown without waiting for a driver command to encounter EOF.
            if self.browser and not self.browser.running():
                self.firefox_stopped()
                return
            now = time.monotonic()
            if self.scratch_at and now - self.scratch_at > 1:
                self.browser.shared.release()
                self.encoder.release()
                self.scratch_at = None
            for page in list(self.pages.values()):
                page.trim(now)
            if not self.browser or self.in_use():
                self.needed_at = now
            elif now - self.needed_at > RELEASE_SECONDS:
                self.needed_at = now
                threading.Thread(target=self.retire, daemon=True).start()
        finally:
            self.lock.release()

    def exchange(self, page, key, client, q):
        # Marionette selects a window for both content and chrome commands.
        # Hold the selection for the entire operation, never for a socket write.
        with self.lock:
            if self.stopping or page.client is not client or self.pages.get(key) is not page:
                raise ConnectionError("superseded")
            start = time.monotonic()
            try:
                meta, data = self.dispatch(page, key, q)
            except (TypeError, ValueError, KeyError, AttributeError):
                meta, data = {"refused": "request"}, b""
            except BrowserError as exc:
                reason = (
                    "changed"
                    if exc.args[0] in ("changed", "no such window", "no such frame")
                    else "render"
                )
                meta, data = {"refused": reason}, b""
            meta.update(
                loginScope=page.scope,
                newTabScope=self.scope,
                ms=round((time.monotonic() - start) * 1000, 1),
            )
            return meta, data

    def dispatch(self, page, key, q):
        op = q["op"]
        if op == "profile":
            if q["scope"] not in SCOPES:
                raise ValueError()
            self.store_settings(q["scope"], self.locale)
            return {}, b""
        if op == "close":
            self.destroy(page)
            del self.pages[key]
            return {"closed": True}, b""
        return self.perform(page, key, q)

    def outdated(self, page, q):
        """Whether a command was made for another shape of the page."""
        if q.get("op") == "grab" and q["step"] != "start":
            return False  # A held button must go up whatever the page looks like now.
        layout = self.browser and self.browser.layouts.get(page.id)
        return bool(layout) and q.get("shape", layout.shape) != layout.shape

    def adapt(self, page, q):
        """Give the page the size a command asks for. False while it waits for an answer."""
        layout = self.browser.layout
        size = q.get("room", q)
        size = (size["width"], size["height"], size["density"]) if "width" in size else None
        if q["op"] == "resize" and size:
            view, pinned = size, True
        elif q["op"] == "attach":
            layout.view = size
            view, pinned = layout.view, layout.pinned and not q["fit"] and bool(layout.view)
            if pinned:
                return True
        else:
            view, pinned = layout.view, False
        if (view, pinned) != layout.made_for:
            # The page stands still until somebody answers it.
            if self.browser.dialog() or self.browser.picker():
                return False
            self.resize(layout, view or (WIDTH, HEIGHT, DPR), whole=not pinned)
            layout.made_for = view, pinned
        layout.pinned = pinned
        return True

    def resize(self, layout, size, *, whole):
        before = layout.size
        try:
            layout.size = self.browser.resize(*size, whole=whole)
        except BrowserError:
            # Nobody could see which size it has now. Give up the new one.
            self.browser.lay_out(*before)
            raise
        layout.measured = self.browser.document() if whole else 0
        if layout.size != before:
            layout.shape += 1
        self.encoder.fit(layout.size[0] * layout.size[2], layout.size[1] * layout.size[2])

    def settled(self, page, reply, private=False):
        """Add the size to a reply. A new page in a narrow view first gets the width it needs."""
        if reply is None:
            return None
        meta, data = reply
        layout = self.browser.layout
        if (
            layout.view
            and layout.view[0] < WIDE
            and not layout.pinned
            and meta.get("loading") is False
            and meta.get("rev") != layout.measured
            and not (self.browser.dialog() or self.browser.picker())
        ):
            shape = layout.shape
            self.resize(layout, layout.view, whole=True)
            if layout.shape != shape:
                q = dict(op="attach", jxl=page.jxl, play=page.tab.plays)
                q.update({"privateInput": True} if private else {})
                q.update({} if data else {"metadataOnly": True})
                result = {k: v for k, v in meta.items() if k in ("focus", "rich", "draft", "tabstop")}
                meta, data = page.tab.viewport(q, reset=True)
                meta = result | meta
        if "refused" not in meta:
            meta.update(size=layout.size, shape=layout.shape, pinned=layout.pinned)
        return meta, data

    def perform(
        self, page, key, q, *, private_input=False, wait=True, focus=True, resizes=False
    ):
        # One Gecko command for one page. The caller holds the browser lock.
        # Without wait, a navigation returns None and the caller ends it with arrive().
        op = q["op"]
        if op not in ("inspect", "snapshot"):
            metadata_only = q.get("metadataOnly") is True
            if self.outdated(page, q):
                # A position is refused, never mapped. Text and keys go to a
                # field by its ID and only lose their image references.
                if "x" in q or op == "strip" or op == "sync" and q.get("scroll"):
                    return {"refused": "moved"}, b""
                q = {k: v for k, v in q.items() if k not in ("strips", "chain")}
                q.update({"frame": 0} if "frame" in q else {})
            layout = self.browser and self.browser.layouts.get(page.id)
            q = command(q, layout.size if layout else (WIDTH, HEIGHT), dev_origin=page.dev_origin)
            if private_input:
                q["privateInput"] = True
            elif op == "insert" and "length" in q:
                return {"refused": "protected"}, b""
            if metadata_only and op not in ("attach", "strip"):
                q["metadataOnly"] = True
        if op == "sample":
            raise ValueError()
        if not page.handle:
            if op == "inspect":
                return dict(
                    rev=0, url="", title="", y=0, height=HEIGHT, text="", controls=[], loading=False
                ), b""
            if op == "attach":
                return {"empty": True}, b""
            if op != "go":
                return {"refused": "expired"}, b""
            self.wake()
        self.browser.show_cards(private_input)
        if page.handle:
            select(self.browser, page.handle, page.id, focus=focus)
        else:
            self.create(page, key)
        layout = self.browser.layout
        self.encoder.fit(layout.size[0] * layout.size[2], layout.size[1] * layout.size[2])
        if op == "attach":
            page.elastic = "room" in q
        waits = False
        if resizes and op in ("attach", "resize"):
            waits = not self.adapt(page, q)
            if op == "resize":
                if waits:
                    return {"refused": "dialog"}, b""
                q = dict(q, op="attach", jxl=page.jxl, play=page.tab.plays)
                op = "attach"
        if not page.elastic and self.browser.layout.size != (WIDTH, HEIGHT, DPR):
            # A viewer from before tabs had sizes would draw this page wrong.
            return {"refused": "render"}, b""
        if op == "go":
            q["thread"] = True
        if op in ("go", "attach"):
            page.jxl = q["jxl"]
        self.encoder.jxl = page.jxl
        try:
            if op in ("inspect", "snapshot"):
                reply = page.inspect(op == "snapshot", q.get("wanted"))
            else:
                reply = page.tab.request(q) if wait else page.tab.begin(q)
            reply = self.settled(page, reply, private_input)
            if waits:
                # The viewer asks again once the question is gone.
                reply[0]["unsized"] = True
            return reply
        finally:
            page.used = time.monotonic()
            if self.browser.shared.used:
                self.scratch_at = page.used

    def arrive(self, page):
        self.browser.show_cards(page.tab.navigation.get("privateInput", False))
        select(self.browser, page.handle, page.id)
        layout = self.browser.layout
        self.encoder.fit(layout.size[0] * layout.size[2], layout.size[1] * layout.size[2])
        self.encoder.jxl = page.jxl
        private = page.tab.navigation.get("privateInput", False)
        return self.settled(page, page.tab.arrive(), private)


class Client(socketserver.StreamRequestHandler):
    def receive(self):
        line = self.rfile.readline(MAX_COMMAND + 1)
        if len(line) > MAX_COMMAND or not line.endswith(b"\n"):
            raise ConnectionError("invalid command")
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError()
        return value

    def handle(self):
        try:
            binding = self.receive()
            key = tuple(binding[k] for k in ("environment", "thread", "tab"))
            if binding["op"] != "bind" or not all(
                isinstance(k, str) and 0 < len(k) <= 512 for k in key
            ):
                return
            page = self.server.bind(key, self)
            try:
                while True:
                    meta, data = self.server.exchange(page, key, self, self.receive())
                    send(self.wfile, meta, data)
                    del data
                    if meta.get("closed"):
                        return
            finally:
                self.server.disconnect(page, self)
        except (OSError, KeyError, ValueError, RecursionError):
            return


@contextlib.contextmanager
def serve(state, binary, *, service=False):
    state = state.absolute()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise PermissionError("use a dedicated owner-only state directory")
    server = Home
    if service:
        from .service import Service as server
    with (state / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        executable(binary)  # Fail now and not at the first tab.
        known = build(binary)
        launch = lambda: firefox(binary, state=state, downloads=service)
        with server(state, launch, version=known and known[0]) as home:
            try:
                if not known or not has_opened(state, *known):
                    # A supervisor that tries an update has to see whether this
                    # Firefox works with the profile.
                    with home.lock:
                        home.wake()
                yield home
            finally:
                with home.lock:
                    try:
                        home.stop()
                        home.server_close()
                    finally:
                        home.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firefox", default="firefox")
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument(
        "--service", action="store_true", help="serve one Browser broker for every tab"
    )
    args = parser.parse_args()

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with serve(args.state, args.firefox, service=args.service) as server:
        print("Gecko ready", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    if server.failed:
        sys.exit("Firefox stopped")


if __name__ == "__main__":
    main()
