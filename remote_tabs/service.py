# SPDX-License-Identifier: MPL-2.0
"""One trusted Browser broker multiplexes every tab over the private socket.

The worker owns the live tab catalog, controllers and run fencing. It keeps
them beside the Firefox handles, so a broker restart loses no page, control
choice or acknowledged outcome. Uncertain input is reported, never replayed.
"""

import collections
import contextlib
import hashlib
import json
import os
import re
import select
import signal
import socket
import socketserver
import stat
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from .browser import LOAD_POLL, BrowserError, Layout, Load
from .gecko import Gecko
from .home import IDLE_SECONDS, PERSONAL, SCOPES, Client, Home, Page, container, locale, open_tab
from .home import select as select_tab
from .protocol import MAX_TRAIL, NAVIGATION, address, command, packet
from .tab import Tab
from .uploads import Uploads

PROTOCOL = 1
MAX_QUEUE = 32
LEDGER = 16384
# A page nobody used for this long closes by itself, unless the owner controls
# it or it holds edits. A personal page leaves Firefox and loads on its next use.
UNUSED_SECONDS = 4 * 60 * 60
# An update may restart Firefox under tabs nobody used for this long. They come
# back at the same addresses.
QUIET_SECONDS = 10 * 60
# A caller of a forced drain waits longer than this. A later one would find nobody to release it.
FORCE_SECONDS = 25
# An update that tabs in use hold back goes ahead at this hour of the night.
NIGHT = "03:00"
# Firefox knows every time zone. The worker has no such data of its own.
NIGHTFALL = """const [timeZone, night] = arguments
const clock = new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
let at = Math.floor(Date.now() / 900000) + 1
while (clock.format(at * 900000) !== night) at++
return at * 900"""
# The owner can open the address of a lost page again for this long.
LOST_SECONDS = 30 * 24 * 60 * 60
LOST_TABS = 100
NO_WEBGL = "This Browser cannot draw WebGL. Pages that need it stay empty."
# What a restart took from a page that came back, for its agent.
LOST = {
    "text": "Browser was restarted and this page loaded again. Text typed before that is gone.",
    "private": "Browser was restarted and this page loaded again. The person's private sign-in on it was interrupted.",
    "page": "Browser was restarted and this page loaded again. A sent form, an open question or a download can be gone.",
}
# Shorter than the driver connection, the broker and its clients wait.
CLEAR_SECONDS = 20
# Control replies never wait for pixels. Large frames wait while this many
# bytes are still on their way to the broker.
SMALL = 64 * 1024
# Look at a watched page this often even if Firefox reports no paint. A title
# or a photo outside the screen can change without one.
LOOK_SECONDS = 1
# After a move of a drag look at the page after about one frame.
SOON = 0.016
# Image strips prepared ahead of a scroll give way to input for this long.
PATIENCE = 0.25
# Firefox can take a moment to open the link of a middle click.
BEHIND_SECONDS = 5
# One request shows the next change, another the one after it. A viewer keeps
# four during a drag, because two pictures per round trip are not smooth.
VIEW_REQUESTS = 4
# An endless animation may use two thirds of a core and this many bytes per
# second after a short burst. Input lifts both limits.
STREAM_BYTES = 4_000_000
STREAM_BURST = 3_000_000
# How many fields a tab keeps for a person who arrives later, and the private
# ones an agent can ask for without seeing them.
KEPT_FIELDS = 8
KINDS = ("code", "password", "card")
# What a login from the broker can hold, and how long a page may take with it.
LOGIN = {"username", "password", "otp"}
FILL_SECONDS = 15
# After these refusals of a fill nothing of the login has left Firefox.
NOT_SENT = ("address", "changed", "disabled")
# The longest name of a request that a page can be handed back for.
REQUEST_NAME = 128
# These replies bring a new frame, so a view waiting for one can stop.
FRAMES = {
    "go", "back", "forward", "reload", "attach", "resize", "point", "select", "key", "escape", "wheel", "dialog",
    "reveal",
}
BACKLOG = 8 * 1024 * 1024


def name(value, limit=512):
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise ValueError()
    return value


def thread_key(q):
    """The host, environment and thread of an agent. A personal page has none of them."""
    key = name(q["peer"]), name(q["environment"]), name(q["thread"])
    if key[0] == PERSONAL:
        raise ValueError()
    return key


def caller(q):
    who = q["as"]
    if type(who) is not dict:
        raise ValueError()
    if who["role"] == "owner":
        view = {"view": name(who["view"])} if "view" in who else {}
        return dict(role="owner", peer=name(who["peer"]), **view)
    if who["role"] != "executor":
        raise ValueError()
    generation = who["generation"]
    if type(generation) is not int:
        raise ValueError()
    peer, environment, thread = thread_key(who)
    return dict(
        role="executor", peer=peer, environment=environment, thread=thread, generation=generation
    )


def viewing(who):
    """One of several views that a device keeps open. The device itself holds control."""
    return who["peer"], who.get("view")


def binding(item):
    return item["peer"], item["environment"], item["thread"]


def reserved(record):
    """Whether the owner keeps this page. On a personal one only private control says so."""
    return record["controller"] == "owner" and (record["private"] or not record.get("personal"))


def fillable(record):
    """Whether the broker may sign in on this page for the agent."""
    private = record["private"] or record.get("personal")
    return record["controller"] == "executor" and record["partition"] == "shared" and not private


def reads(q):
    # Watchers and agents may read without control. Anything else can change the page.
    op = q["op"]
    return (
        op in ("inspect", "snapshot", "attach")
        or (op == "sync" and q.get("scroll") is not True)
        or (op == "strip" and "follow" not in q)
    )


def passive(job):
    """Whether a command only watches the page without asking it to do anything."""
    if job.kind != "command":
        return False
    op = job.q["op"]
    return (
        (op == "sync" and not job.q.get("scroll") and not job.q.get("force"))
        or (op == "strip" and "follow" not in job.q)
    )


def sight(q, rev=1):
    """The look at a revealed field. It builds on the frames its viewer has."""
    known = {k: q[k] for k in ("frame", "strips", "chain", "shape", "metadataOnly") if k in q}
    return {"frame": 0, **known, "op": "sync", "rev": rev, "y": 0, "force": True}


def keeps(item):
    """Check the kept fields of a saved tab. Older files have none."""
    for field in item.setdefault("fields", {}).values():
        field["origin"], field["field"]


def load_addresses(path):
    # Every tab listed here belonged to an earlier worker, so its page is gone.
    try:
        saved = json.loads(path.read_text())
        since = time.time() - LOST_SECONDS
        entries = saved.items()
    except (OSError, ValueError, AttributeError):
        return {}
    kept = {}
    for tab, item in entries:
        # One unusable entry must not cost the others.
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            keeps(item)
            if item["at"] > since and address(item["url"]):
                kept[tab] = item
    return kept


def holding(record):
    return {k: record[k] for k in ("controller", "owner", "private")}


def load_kept(path):
    # The tabs a restart left behind, and the worker they belong to.
    try:
        kept = json.loads(path.read_text())
        # Held tabs are listed apart, because an earlier worker would hand them to the agent.
        kept["tabs"] += kept.get("held", [])
        for item in kept["tabs"]:
            uuid.UUID(item["tab"])
            if item["url"]:
                address(item["url"])
            binding(item), item["partition"], item["origin"], item["title"], item["generation"]
            item["opener"]
            if "replaces" in item:
                uuid.UUID(item["replaces"])
            if "returned" in item:
                name(item["returned"], REQUEST_NAME)
            keeps(item)
            if item.setdefault("lost", None) not in (None, *LOST):
                item["lost"] = "page"
            if "controller" in item:
                item["owner"], item["private"]
            if item["peer"] == PERSONAL:
                # An earlier worker keeps the page without this part. Then any owner device can take it.
                nobody = dict(zip(("peer", "environment", "thread"), binding(item)), controller="owner", owner=None)
                own = item.setdefault("personal", dict(nobody, person=None))
                binding(own), own["controller"], own["owner"], own["person"]
            if item["size"]:
                item["size"] = Layout(tuple(item["size"]), pinned=item["pinned"])
        return str(uuid.UUID(kept["worker"])), int(kept["revision"]), kept["tabs"], kept["closed"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return str(uuid.uuid4()), 0, [], []


def store(path, value):
    tmp = path.with_suffix(".tmp")
    # A full disk must not stop the page itself.
    with contextlib.suppress(OSError):
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(value, f)
        tmp.replace(path)


def origin(url):
    parts = urlsplit(url or "")
    if not parts.scheme or not parts.hostname:
        return None
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def development(dev):
    # Only the local, authenticated broker can create this listener and its proof.
    host = dev["origin"]
    if not re.fullmatch(r"http://nostreka-[0-9a-f-]{36}\.localhost:[1-9][0-9]{0,4}", host):
        raise ValueError()
    if not urlsplit(host).port or not re.fullmatch(r"[\w-]{43}", dev["proof"], re.ASCII):
        raise ValueError()
    return address(host + "/" + dev["path"].lstrip("/"), host)


class View(Page):
    """What one viewer has seen of a page, and how soon it may see the next change."""

    def __init__(self, scope):
        super().__init__(scope)
        self.elastic = False
        # What this viewer knows the page asks for: an answer, or files.
        self.asked = {}
        self.eager()

    def eager(self):
        self.next = 0
        self.misses = 0
        self.credit = STREAM_BURST
        self.spent_at = time.monotonic()

    def paced(self, started, size):
        now = time.monotonic()
        self.credit = min(STREAM_BURST, self.credit + (now - self.spent_at) * STREAM_BYTES) - size
        self.spent_at = now
        self.misses = 0
        self.next = now + max((now - started) / 2, -self.credit / STREAM_BYTES)

    def missed(self):
        # A page can paint forever without a visible change.
        self.next = time.monotonic() + min(LOOK_SECONDS, 0.02 * 2**self.misses)
        self.misses = min(self.misses + 1, 10)


class Held(NamedTuple):
    """A person's drag, from the moment its press goes to Firefox until the button is up."""

    view: tuple
    who: dict
    generation: int
    hold: int


class SharedPage(Page):
    """One Firefox window, with independent frame acknowledgements per viewer."""

    def __init__(self, scope):
        super().__init__(scope)
        self.viewers = {}
        self.dev_origin = self.dev_proof = None
        self.download_since = 0
        self.downloads = {}
        self.touched = time.monotonic()
        # Last command or input, not counting passive view polls.
        self.acted = self.touched
        # Firefox keeps painting this tab while another one is selected.
        self.awake = False
        self.visited = 0
        self.document = None
        self.draft = None
        # At the limit Firefox gets one question about edits: None, "asked", "answered".
        self.recheck = None
        # The size to keep while the page has no Firefox tab.
        self.layout = None
        # The page opened a tab, or one it opened is gone. The next reply says so.
        self.news = False
        # A tab that opens before this moment came from a middle click.
        self.behind = 0
        # What an earlier restart took from this page, until somebody uses it again,
        # and what the restart that is being prepared will take.
        self.lost = self.losing = None
        self.held = None
        # Who held the page before, and until when in milliseconds.
        self.holders = collections.deque(maxlen=16)
        # Fields kept for the person by opaque ID, oldest first. An agent never
        # sees more than the ID.
        self.fields = {}
        # The owner device that held the page last, also while an agent controls it.
        self.person = None
        # The address of a personal page that left Firefox until its next use.
        self.asleep = None
        # A login that the broker gave may still stand in its fields.
        self.filled = False

    def note_edits(self, meta):
        # The main document says whether it holds edits after every input. Edits
        # inside a frame count until the main document is replaced.
        if "refused" not in meta and meta.get("rev", self.document) != self.document:
            self.document, self.draft = meta["rev"], None
        draft = meta.pop("draft", None)
        if self.draft != "frame" and draft is not None:
            self.draft = draft

    def list_downloads(self, browser, generation):
        items = browser.chrome(
            "return w.remoteTabDownloads(tab, arguments[0])", self.download_since
        )
        self.downloads = {}
        result = []
        for item in items:
            path = Path(item.pop("path"))
            if path.parent != browser.download_dir:
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size == item["sizeBytes"]:
                self.downloads[item["id"]] = (generation, path, info)
                result.append(dict(item, fileName=path.name))
        return result

    def download(self, q, generation):
        # A caller supplies only an opaque ID from this tab and control period.
        source = self.downloads.get(q["download"])
        offset = q["offset"]
        if source and source[0] == generation and offset <= source[2].st_size:
            _, path, expected = source
            try:
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                    info = os.fstat(f.fileno())
                    if os.path.samestat(info, expected) and info.st_size == expected.st_size:
                        f.seek(offset)
                        return {}, f.read(2 * 1024 * 1024)
            except OSError:
                pass
        return {"refused": "expired"}, b""

    def viewer(self, key, browser, encoder):
        if key not in self.viewers:
            view = View(self.scope)
            view.key = self.key
            view.tab = Tab(browser, encoder)
            view.tab.thread = True
            view.tab.rev = self.tab.rev
            self.viewers[key] = view
        view = self.viewers[key]
        view.dev_origin = view.tab.gecko.dev_origin = self.dev_origin
        # A page that opened again has another Firefox tab.
        view.handle, view.id, view.scope = self.handle, self.id, self.scope
        return view

    def trim(self, now):
        super().trim(now)
        for view in self.viewers.values():
            view.trim(now)


class Job:
    """Queued Gecko work, or a reply that must wait until the work before it is done."""

    def __init__(self, conn, rid, kind, tab=None, **fields):
        self.conn, self.rid, self.kind, self.tab = conn, rid, kind, tab
        self.who = fields.get("who")
        self.q = fields.get("q")
        self.entry = fields.get("entry")
        self.control = fields.get("control", False)
        self.generation = fields.get("generation")
        self.reply = fields.get("reply")
        self.page = fields.get("page")
        self.cancelled = None
        self.private_input = False
        self.resizes = False
        self.dispatched_generation = None
        self.created = time.monotonic()
        self.started = None
        self.restoring = False
        # How long this job may wait for its page to change, in milliseconds.
        self.wait = fields.get("wait")
        # Paints counted before the last look at the page.
        self.seen = None
        self.look_at = 0
        self.until = self.created + (self.wait or 0) / 1000
        # The view whose navigation is under way, until arrive() ends this job.
        self.view = None


class Nobody:
    """Receives the result of an open or a close that no device asked for."""

    @staticmethod
    def send(meta, data=b""):
        pass


class Service(Home):
    def __init__(self, state, launch, *, version=None):
        # Guards the catalog, ledger and queues. Never held during Gecko work
        # or a socket write. Lock order: browser lock, then this guard.
        self.guard = threading.Condition()
        # An update keeps unused tabs under the same worker and tab IDs, so
        # hosts and viewers find them again.
        self.kept_file = state / "kept"
        self.worker, self.revision, kept, closed = load_kept(self.kept_file)
        self.records = {}
        self.runs = {}
        self.generations = 0
        self.ledger = collections.OrderedDict()
        self.refs = {}
        self.last_id = 0
        self.jobs = collections.deque()
        self.urgent = collections.deque()
        self.broker = None
        self.draining = False
        # This drain keeps the tabs. Nobody may use them until it ends.
        self.keeping = False
        self.since = time.time_ns() // 1_000_000
        # When the next night begins for the owner, in seconds since the epoch.
        self.night = None
        # Firefox said last time that a tab nobody uses would lose something.
        self.stuck = False
        # Kept tabs whose addresses load once a broker is here and opens are admitted.
        self.returning = collections.deque()
        self.active = None
        # Navigations waiting for their page, by tab. Only the Gecko thread
        # changes this, under the guard. Other tabs keep using Firefox.
        self.loading = {}
        # Views waiting for their page to change, oldest first. They hold no
        # place in the queue. Firefox reports every paint through a pipe.
        self.waiting = []
        self.painted = False
        # Pages opened or closed tabs that the catalog does not show yet.
        self.news = False
        self.closed = collections.deque(closed, maxlen=LOST_TABS)
        self.selected = None
        # Addresses of live and lost tabs. Firefox keeps the same ones in its
        # history beside this file. They never enter the catalog.
        self.address_file = state / "tabs"
        self.addresses = load_addresses(self.address_file)
        self.uploads = Uploads(state)
        super().__init__(state, launch, Broker, version=version)
        for item in kept:
            same = ("tab", "origin", "title", "opener", "replaces", "returned", "controller", "owner", "private")
            same = {k: item[k] for k in same if k in item}
            own = dict(item["personal"]) if item["peer"] == PERSONAL else {}
            person = own.pop("person", None)
            job = self.reserve(
                Nobody, None, {"role": "owner", "peer": None}, {}, binding(item), item["partition"],
                None if own else item["url"], generation=item["generation"] + 1, **same, **own,
            )
            page = self.pages[item["tab"]]
            if own:
                page.person, page.asleep = person, item["url"]
            page.layout = item["size"]
            page.fields = item["fields"]
            page.lost = item["lost"]
            # Monotonic time is local to this boot. Older workers saved no timestamp.
            last = item.get("lastUsed")
            if type(last) in (float, int) and 0 < last <= time.time():
                page.touched -= time.time() - last
                job.restoring = True
            page.acted -= QUIET_SECONDS
            self.remember(item["tab"], item["url"])
        self.returning, self.jobs = self.jobs, self.returning
        threading.Thread(target=self.gecko_loop, daemon=True).start()
        threading.Thread(target=self.close_unused, daemon=True).start()

    # Gecko adapters, replaced by tests that run without Firefox.

    def create(self, page, key):
        # Containers are keyed by the verified host, environment and thread.
        page.handle, page.id = open_tab(
            self.browser, list(key), page.scope, *self.locale.values()
        )
        self.shown(page)
        page.tab = Tab(self.browser, self.encoder)
        if page.dev_proof:
            page.tab.gecko.dev_origin = page.dev_origin
            self.browser.chrome(
                "w.remoteTabDevServers.set(tab, ...arguments)", page.dev_origin, page.dev_proof
            )
        if page.layout:
            # The page opens again in a new Firefox tab, as big as before.
            self.browser.layouts[page.id] = page.layout
            self.browser.lay_out(*page.layout.size)
            page.layout = None

    def terminate(self):
        os.kill(os.getpid(), signal.SIGTERM)

    def wake(self):
        if not self.browser:
            super().wake()
            threading.Thread(target=self.listen, args=(self.browser,), daemon=True).start()

    def in_use(self):
        # Even a tab without a page counts. Its viewers remember documents by
        # numbers that another Firefox would give out again.
        with self.guard:
            work = self.records, self.jobs, self.urgent, self.loading, self.waiting, self.uploads.open
            return any(work) or self.active is not None or self.news

    # Catalog and ledger, always under the guard.

    def touch(self, record):
        self.revision += 1
        record["version"] = self.revision
        return record

    def release_dev(self, tab, notify=True):
        page = self.pages[tab]
        if page.dev_proof:
            page.dev_proof = None
            if notify and self.broker:
                self.broker.send({"devClosed": page.dev_origin})
            self.urgent.append(Job(Nobody, None, "release dev", tab, page=page))
            self.guard.notify_all()

    def revoke_listener(self, job):
        # A later listener could reuse this loopback port. Drop Firefox's
        # exception even if the owner keeps the disconnected document open.
        with self.lock:
            if self.browser and not self.stopping:
                try:
                    self.browser.window("w.remoteTabDevServers.remove(arguments[0])", job.page.dev_origin)
                except (BrowserError, ConnectionError, TimeoutError):
                    self.firefox_stopped()
        with self.guard:
            self.active = None

    def forget(self, tab):
        if self.records.pop(tab, None):
            self.release_dev(tab)
            self.pages.pop(tab, None)
            self.uploads.forget(tab)
            self.revision += 1

    def can_close_unused(self, tab, record, now, *, settling=False):
        # Recheck under the same guard as dismiss(). The owner may be looking
        # at a stale list. A settling thread already holds its own run binding.
        return (
            record["state"] == "live"
            and record["controller"] == "executor"
            and not record.get("personal")
            and not record["private"]
            and not record["edited"]
            and not self.draining
            and tab != self.active
            and tab not in self.loading
            and tab not in self.uploads.open
            and not any(j.tab == tab for j in self.jobs)
            and not any(j.tab == tab for j in self.waiting)
            and (settling or binding(record) not in self.runs
                 and now - self.pages[tab].touched >= QUIET_SECONDS)
        )

    def catalog(self, *, cleanup=False):
        now = time.monotonic()
        tabs = []
        for tab, record in self.records.items():
            row = dict(record, idle=round(now - self.pages[tab].touched))
            if cleanup and self.can_close_unused(tab, record, now):
                row["canCloseUnused"] = True
            tabs.append(row)
        return {
            "revision": self.revision,
            "tabs": tabs,
            # Closed on purpose. Any other tab that is missing got lost.
            "closed": list(self.closed),
        }

    def remember(self, tab, url=None):
        # Keep what it takes to open this tab again after it expires.
        if self.pages[tab].dev_origin:
            return  # The private listener exists only for this live tab.
        record = self.records[tab]
        url = url or self.addresses.get(tab, {}).get("url")
        # A window without an address has nothing to open again.
        if not url or url == "about:blank":
            return
        # An invited thread is left out. It was invited to the page that is open now.
        peer, environment, thread = self.pages[tab].key
        item = dict(peer=peer, environment=environment, thread=thread)
        item.update(partition=record["partition"], private=record["private"])
        item.update(url=url, held=record["controller"] == "owner", fields=dict(self.pages[tab].fields))
        if item.items() <= self.addresses.get(tab, {}).items():
            return
        self.addresses[tab] = dict(item, at=time.time())
        self.store_addresses()

    def store_addresses(self):
        lost = self.addresses.keys() - self.records.keys()
        for tab in sorted(lost, key=lambda t: self.addresses[t]["at"])[:-LOST_TABS]:
            del self.addresses[tab]
        store(self.address_file, self.addresses)

    def holds_back(self):
        """Why a restart would disturb somebody, as far as the catalog knows."""
        late = time.monotonic() - QUIET_SECONDS
        busy = {job.tab for job in self.jobs}
        busy |= {self.active} | self.loading.keys() | self.uploads.open.keys()
        reasons = set()
        if any(job.kind == "signins" for job in self.jobs):
            reasons.add("busy")
        returning = {job.tab for job in self.returning}
        for tab, record in self.records.items():
            if tab in returning:
                continue
            if record["state"] != "live" or tab in busy:
                reasons.add("busy")
            if self.pages[tab].acted >= late:
                reasons.add("used")
            if record["private"]:
                reasons.add("private")
            if record["edited"]:
                reasons.add("text")
            if binding(record) in self.runs:
                reasons.add("agent")
        return reasons

    def quiet(self):
        """Whether nobody uses any tab, as far as the catalog knows."""
        return not self.holds_back()

    def can_leave(self, until):
        """Ask Firefox whether every quiet tab can leave. Under the browser lock."""
        with self.guard:
            if self.stopping or self.failed or not self.quiet():
                return False
            pages = [(tab, page) for tab, page in self.pages.items() if page.handle]
        try:
            if self.browser and self.browser.news.exists():
                return False  # A page opened a tab that is not listed yet.
            for tab, page in pages:
                url = self.leave(page)
                if not url or time.monotonic() > until:
                    self.stuck = not url
                    return False
                with self.guard:
                    if tab in self.records:
                        self.remember(tab, url)
        except BrowserError:
            return False
        except (ConnectionError, TimeoutError):
            self.firefox_stopped()
            return False
        self.stuck = False
        return True

    def weigh(self, until):
        """Note what a restart now would take from each page. Under the browser lock."""
        with self.guard:
            pages = [(tab, page) for tab, page in self.pages.items() if page.handle]
        for tab, page in pages:
            url, losing = None, "page"
            # A page that hangs answers late. The others then count as lost in part.
            if not (self.stopping or self.failed) and time.monotonic() < until:
                try:
                    url = self.leave(page)
                    if url:
                        losing = None
                    elif self.edits(page).get("draft"):
                        losing = "text"
                except BrowserError:
                    pass
                except (ConnectionError, TimeoutError):
                    self.firefox_stopped()
            with self.guard:
                record = self.records.get(tab)
                if not record:
                    continue
                if url:
                    self.remember(tab, url)
                # Firefox was asked about the main document only.
                if page.draft == "frame" or not url and record["edited"]:
                    losing = "text"
                page.losing = losing

    def keep(self):
        # Written while nothing can use these tabs any more, and deleted before
        # the first of them loads. A crash never brings back an older list.
        same = ("tab", "partition", "origin", "title", "generation", "opener", "replaces", "returned")
        tabs, held = [], []
        epoch = time.time() - time.monotonic()
        returning = {job.tab for job in self.returning}
        for tab, record in self.records.items():
            if self.pages[tab].dev_origin:
                continue
            if record["state"] != "live" and tab not in returning and tab not in self.addresses:
                continue  # Its page never arrived.
            page = self.pages[tab]
            layout = self.browser.layouts.get(page.id) if page.handle else page.layout
            peer, environment, thread = page.key
            own = {}
            if record.get("personal"):
                # Kept apart, so that an earlier worker gives the page to no thread.
                keys = ("peer", "environment", "thread", "controller", "owner", "private")
                own["personal"] = {k: record[k] for k in keys} | {"person": page.person}
            elif record["controller"] == "owner":
                own = holding(record)
            (held if "controller" in own or record["private"] else tabs).append(dict(
                {k: record[k] for k in same if k in record},
                peer=peer,
                environment=environment,
                thread=thread,
                **own,
                url=self.addresses.get(tab, {}).get("url"),
                lastUsed=epoch + page.touched,
                size=layout and layout.size,
                pinned=bool(layout and layout.pinned),
                fields=page.fields,
                # The owner can go private after the page was asked.
                lost="private" if record["private"] and page.handle else page.losing or page.lost,
            ))
        kept = dict(worker=self.worker, revision=self.revision, tabs=tabs, held=held, closed=list(self.closed))
        store(self.kept_file, kept)

    def bring_back(self):
        if self.broker and not self.draining:
            self.kept_file.unlink(missing_ok=True)
            self.jobs.extend(self.returning)
            self.returning.clear()
            self.guard.notify_all()

    def enter(self, rid, q, op, tab=None):
        # Record the operation before it can act. A repeated reference returns
        # the recorded disposition and never runs again.
        ref = q.get("ref")
        if ref is not None:
            name(ref, 256)
            if ref in self.refs:
                return None, {"refused": "duplicate", "outcome": dict(self.ledger[self.refs[ref]])}
        entry = dict(id=rid, ref=ref, op=op, tab=tab, disposition="queued", reason=None)
        self.ledger[rid] = entry
        if ref is not None:
            self.refs[ref] = rid
        while len(self.ledger) > LEDGER:
            old = self.ledger.popitem(last=False)[1]
            if old["ref"] is not None:
                del self.refs[old["ref"]]
        return entry, None

    @staticmethod
    def settle(entry, disposition, reason=None):
        if entry is not None:
            entry.update(disposition=disposition, reason=reason)

    def deny(self, who, tab, control, generation=None):
        # A tab ID alone grants nothing: an executor sees only its own thread's tabs.
        # A private tab is visible only to the owner device that holds it.
        record = self.records.get(tab)
        if who["role"] == "executor":
            bound = self.runs.get(binding(who))
            if not bound or bound["generation"] != who["generation"]:
                return "revoked"
            if not record or binding(record) != binding(who):
                return "expired"
            if record["private"]:
                return "private"
            if control and record["controller"] != "executor":
                return "controller"
        elif not record:
            return "expired"
        elif not self.holds(who, record):
            if record["private"]:
                return "private"
            if control:
                return "controller"
        if control and generation != record["generation"]:
            return "controller"
        return None

    @staticmethod
    def holds(who, record):
        return record["controller"] == "owner" and record["owner"] == who["peer"]

    def check(self, job):
        # Rechecked when the authority changes and again just before dispatch.
        if self.failed:
            return "expired"
        if job.kind == "renew":
            return None if job.tab in self.records else "expired"
        if job.conn not in (self.broker, Nobody):
            return "revoked"
        if job.cancelled:
            return job.cancelled
        if job.kind == "signins":
            return None
        if job.kind == "open":
            bound = job.who["role"] == "executor" and self.runs.get(binding(job.who))
            if job.tab not in self.records:
                return "expired"
            if job.who["role"] == "owner":
                return None
            return None if bound and bound["generation"] == job.who["generation"] else "revoked"
        return self.deny(job.who, job.tab, job.control, job.generation)

    def refuse(self, job, reason):
        # Sent under the guard: a control reply never blocks, and it reaches the
        # broker before any acknowledgement that the guard has not released yet.
        if job.kind == "open":
            self.forget(job.tab)
        job.q = None
        self.settle(job.entry, "refused", reason)
        job.conn.send(self.finish(job, {"refused": reason}))

    def purge(self):
        kept = collections.deque()
        for job in self.jobs:
            reason = self.check(job)
            if reason:
                self.refuse(job, reason)
            else:
                kept.append(job)
        self.jobs = kept
        for job in list(self.waiting):
            if reason := self.check(job):
                self.waiting.remove(job)
                self.refuse(job, reason)
        self.let_go(lambda tab, held: self.deny(held.who, tab, True, held.generation))
        # A takeover, a finished run or a lost peer also ends its transfer.
        for tab, transfer in list(self.uploads.open.items()):
            if self.deny(transfer.who, tab, True, transfer.generation):
                self.uploads.drop(tab)
        self.guard.notify_all()

    def let_go(self, lost):
        """End every drag that is lost(tab, held). It happens before the next command of any tab."""
        ended = False
        for tab, page in self.pages.items():
            if page.held and lost(tab, page.held):
                self.urgent.append(Job(Nobody, None, "let go", tab, page=page, q=page.held))
                page.held, ended = None, True
                self.guard.notify_all()
        return ended

    def release(self, tab, who):
        # The next reply to this view brings its own frame.
        for job in self.watching(tab, who):
            self.waiting.remove(job)
            view = job.page.viewers.get(viewing(who))
            reply = dict(
                unchanged=True,
                rev=view.tab.rev if view else job.q["rev"],
                loginScope=job.page.scope,
                newTabScope=self.scope,
                ms=round((time.monotonic() - job.created) * 1000, 1),
            )
            if view:
                reply.update(view.asked)
            job.conn.send(self.finish(job, reply))

    def watching(self, tab, who):
        """Requests of one view, oldest first."""
        return [job for job in self.waiting if job.tab == tab and viewing(job.who) == viewing(who)]

    def finish(self, job, meta):
        meta = dict(meta, id=job.rid)
        if job.tab:
            meta["tab"] = job.tab
            record = self.records.get(job.tab)
            if (
                record
                and job.who
                and (job.who["role"] == "owner" or binding(record) == binding(job.who))
            ):
                meta["record"] = dict(record)
        if job.entry is not None:
            meta["outcome"] = job.entry["disposition"]
        return meta

    # Broker connection.

    def attach(self, conn, rid):
        # A replacement broker fences the previous one. Its channels are gone,
        # so are their run bindings. The snapshot follows any operation still
        # running in Gecko, so the projection includes its result.
        with self.guard:
            if self.stopping:
                raise ConnectionError("stopping")
            previous, self.broker = self.broker, conn
            for tab in self.pages:
                self.release_dev(tab, notify=False)
            self.runs.clear()
            self.uploads.clear()
            self.let_go(lambda *_: True)
            self.purge()
            self.urgent.append(Job(conn, rid, "reply", reply=self.hello))
            self.bring_back()
        if previous:
            previous.close()

    def hello(self):
        return dict(
            protocol=PROTOCOL,
            describe=True,
            worker=self.worker,
            lastId=self.last_id,
            uploads=True,
            devServers=True,
            clickModifiers=True,
            canvasInput=True,
            signIn=True,
            views=True,
            browser=self.about,
            settings=self.settings(),
            keptSignIns=True,
            keptFields=True,
            returns=True,
            personalTabs=True,
            closeUnused=True,
            fill=True,
            admission="held" if self.draining else "open",
            catalog=self.catalog(),
        )

    def detach(self, conn):
        with self.guard:
            if self.broker is conn:
                self.broker = None
                for tab in self.pages:
                    self.release_dev(tab, notify=False)
                self.runs.clear()
                self.uploads.clear()
                self.let_go(lambda *_: True)
                self.purge()
        conn.close()

    def request(self, conn, q):
        rid = q.get("id")
        with self.guard:
            if conn is not self.broker:
                return
            if type(rid) is not int or not self.last_id < rid < 2**53:
                reply, later = {"id": rid, "refused": "sequence"}, None
            else:
                self.last_id = rid
                try:
                    reply, later = self.handlers[q.get("op")](self, conn, rid, q)
                except (KeyError, TypeError, ValueError):
                    reply, later = {"refused": "request"}, None
                self.purge()
                if later:
                    self.urgent.append(later)
                    self.guard.notify_all()
            if reply is not None:
                reply = dict(reply, id=rid)
        if reply is not None:
            conn.send(reply)

    def maintenance(self, q):
        force = q.get("force") is True
        if q.get("action") != "drain" or not (force or q.get("unused") is True):
            return self.admit(q)
        # The caller gives up later than this, so it never misses a drain.
        started = time.monotonic()
        until = started + 5
        in_time = lambda: time.monotonic() < started + FORCE_SECONDS
        if not self.lock.acquire(timeout=2):
            if force:
                self.weigh(0)  # Firefox is busy with a page and can't be asked.
            return self.admit(q, force=force)
        try:
            if force:
                self.weigh(until)
                return self.admit(q, force=in_time())
            # Firefox does nothing else between its answers and the drain.
            return self.admit(q, self.can_leave(until) and time.monotonic() < until)
        finally:
            self.lock.release()

    def admit(self, q, unused=False, force=False):
        with self.guard:
            returning = {job.tab for job in self.returning}
            live = sorted(t for t, r in self.records.items() if r["state"] == "live" or t in returning)
            pending = len(self.records) - len(live)
            digest = hashlib.sha256("\n".join(live).encode()).hexdigest()
            action = q.get("action")
            reply = {}
            if action == "drain" and (force or "unused" in q):
                if force or unused and not pending and self.quiet():
                    self.draining = self.keeping = True
                    asked = [job for job in self.jobs if job.kind in ("command", "signins")]
                    for job in [*self.waiting, *asked]:
                        self.refuse(job, "updating")
                    self.waiting.clear()
                    self.jobs = collections.deque(job for job in self.jobs if job not in asked)
            elif action == "drain":
                # Bind a restart to the displayed set, or to an idle worker.
                expected = q.get("tabSet")
                if not pending and (digest == expected if "tabSet" in q else not live):
                    self.draining = True
            elif action == "release":
                self.draining = self.keeping = False
                for page in self.pages.values():
                    page.losing = None
                self.bring_back()
            elif action not in ("status", "shutdown"):
                reply["refused"] = "request"
            reasons = self.holds_back()
            reply.update(
                liveTabs=len(live),
                pendingOpens=pending,
                tabSet=digest,
                draining=self.draining,
                unused=not reasons,
                holds=sorted(reasons) or ["page"] * (self.stuck and bool(live)),
                night=self.night,
                webgl=self.can_draw(),
            )
        if "id" in q:
            reply["id"] = q["id"]
        return reply

    # Broker operations. Each returns an immediate reply, or a reply that
    # follows the work already handed to Gecko.

    def op_run(self, conn, rid, q):
        key = thread_key(q)
        run = q["run"]
        if run is not None:
            name(run)
        entry, duplicate = self.enter(rid, q, "run")
        if duplicate:
            return duplicate, None
        self.runs.pop(key, None)
        generation = None
        if run is not None:
            self.generations += 1
            generation = self.generations
            self.runs[key] = {"run": run, "generation": generation}
        self.settle(entry, "done")
        return None, Job(conn, rid, "reply", entry=entry, reply={"generation": generation})

    def op_disconnect(self, conn, rid, q):
        # The whole device, or one of its views.
        peer = name(q["peer"])
        view = name(q["view"]) if "view" in q else None
        entry, duplicate = self.enter(rid, q, "disconnect")
        if duplicate:
            return duplicate, None

        def gone(who):
            return who["peer"] == peer and view in (None, who.get("view"))

        def forget():
            # The Gecko thread alone changes the viewers of a page.
            for page in self.pages.values():
                page.viewers.pop((peer, view), None)
            return {}

        if view is None:
            for key in [k for k in self.runs if k[0] == peer]:
                del self.runs[key]
        for job in [*self.jobs, *self.waiting]:
            if job.who and gone(job.who):
                job.cancelled = "revoked"
        self.uploads.clear(gone)
        self.let_go(lambda _, held: gone(held.who))
        self.settle(entry, "done")
        return None, Job(conn, rid, "reply", entry=entry, reply=forget if view else {})

    def op_open(self, conn, rid, q):
        who = caller(q)
        if who["role"] != "executor":
            raise ValueError()
        url = q.get("url")
        dev = q.get("dev")
        if dev is not None:
            if url is not None or not isinstance(dev, dict) or not isinstance(dev.get("path"), str):
                raise ValueError()
            url = development(dev)
        elif url is not None:
            address(url)
        entry, duplicate = self.enter(rid, q, "open")
        if duplicate:
            return duplicate, None
        bound = self.runs.get(binding(who))
        if not bound or bound["generation"] != who["generation"]:
            reason = "revoked"
        else:
            reason = self.full()
        if reason:
            self.settle(entry, "refused", reason)
            return {"refused": reason, "outcome": "refused"}, None
        job = self.reserve(conn, rid, who, entry, binding(who), "thread" if dev else self.scope, url)
        if dev:
            page = self.pages[job.tab]
            page.dev_origin, page.dev_proof = dev["origin"], dev["proof"]
        if not url:
            self.settle(entry, "done")
            return self.finish(job, {"empty": True}), None
        return None, None

    def op_personal(self, conn, rid, q):
        # Open a page of the person's own. It belongs to no thread, has storage of
        # its own whatever the default is, and starts in the hands of this device.
        who = caller(q)
        if who["role"] != "owner":
            raise ValueError()
        url = q["url"]
        address(url)
        entry, duplicate = self.enter(rid, q, "personal")
        if duplicate:
            # The first reply may have been lost. Never open a second page.
            tab = duplicate["outcome"]["tab"]
            if duplicate["outcome"]["op"] != "personal" or tab not in self.records:
                return duplicate, None
        elif reason := self.full():
            self.settle(entry, "refused", reason)
            return {"refused": reason, "outcome": "refused"}, None
        else:
            # Nobody waits for the load, so a broker that reconnects does not end it.
            key = PERSONAL, "personal", str(uuid.uuid4())
            held = dict(controller="owner", owner=who["peer"])
            tab = entry["tab"] = self.reserve(Nobody, None, who, {}, key, "thread", url, **held).tab
            self.remember(tab, url)
            self.settle(entry, "done")
        return dict(self.finish(Job(conn, rid, "reply", tab, who=who), {}), outcome="done"), None

    def full(self):
        if self.draining:
            return "updating"
        return "busy" if len(self.jobs) >= MAX_QUEUE else None

    def reserve(self, conn, rid, who, entry, key, scope, url, **control):
        # Reserve the tab and freeze its storage partition before navigation.
        # Without an address it stays blank until an explicit go creates it.
        tab = control.get("tab") or str(uuid.uuid4())
        entry["tab"] = tab
        page = self.pages[tab] = SharedPage(scope)
        page.key = key
        page.person = control.get("owner")
        peer, environment, thread = key
        record = dict(
            tab=tab,
            peer=peer,
            environment=environment,
            thread=thread,
            partition=scope,
            controller="executor",
            owner=None,
            private=False,
            generation=1,
            state="opening" if url else "live",
            origin=None,
            title="",
            edited=False,
            opener=None,
            front=False,
            **({"personal": True} if peer == PERSONAL else {}),
        )
        self.records[tab] = self.touch(record | control)
        job = Job(conn, rid, "open", tab, who=who, entry=entry, control=True)
        if url:
            job.q = {"op": "go", "url": url, "metadataOnly": True}
            self.jobs.append(job)
        return job

    def op_reopen(self, conn, rid, q):
        # Load the address of a lost page in a new tab. It keeps the thread and
        # storage of the old one, and what the owner held stays with the owner.
        # A personal page always does, and no thread is invited to the new one.
        who = caller(q)
        if who["role"] != "owner":
            raise ValueError()
        lost = name(q["tab"], 64)
        entry, duplicate = self.enter(rid, q, "reopen", lost)
        if duplicate:
            return duplicate, None
        # The first reply may have been lost. Never open a second copy.
        opened = next((t for t, r in self.records.items() if r.get("replaces") == lost), None)
        if opened:
            entry["tab"] = opened
            self.settle(entry, "done")
            return self.finish(Job(conn, rid, "reply", opened, who=who, entry=entry), {}), None
        saved = self.addresses.get(lost)
        reason = "expired" if not saved or lost in self.records else self.full()
        if reason:
            self.settle(entry, "refused", reason)
            return {"refused": reason, "outcome": "refused"}, None
        held = dict(controller="owner", owner=who["peer"], private=saved["private"])
        job = self.reserve(
            conn, rid, who, entry, binding(saved), saved["partition"], saved["url"],
            replaces=lost, **(held if saved["held"] or saved["peer"] == PERSONAL else {}),
        )
        self.pages[job.tab].fields = dict(saved["fields"])
        return None, None

    def op_command(self, conn, rid, q):
        who = caller(q)
        tab = name(q["tab"], 64)
        inner = q["command"]
        op = inner["op"]
        wait = None
        if op == "sample":
            raise ValueError()
        files = op == "download" or (op == "inspect" and inner.get("includeDownloads") is True)
        if files and who["role"] != "executor":
            raise ValueError()
        if op == "download":
            name(inner["download"], 64)
            if type(inner["offset"]) is not int or inner["offset"] < 0:
                raise ValueError()
        elif op == "upload":
            if inner["step"] not in ("start", "data", "attach", "cancel"):
                raise ValueError()
            if "drop" in inner:
                command(dict(inner["drop"], op="hover"), None)
        elif op == "keep":
            if who["role"] != "executor" or ("id" in inner) == ("kind" in inner):
                raise ValueError()
            if "id" in inner:
                command(dict(inner, op="hover", x=0, v=0), None)
            elif inner["kind"] not in KINDS:
                raise ValueError()
        elif op == "reveal":
            name(inner["kept"], 64)
            command(sight(inner), None)
        elif op not in ("inspect", "snapshot"):
            # The size can still change before this runs.
            page = self.pages.get(tab)
            dev = page.dev_origin if page and page.dev_proof else None
            wait = command(inner, None, dev_origin=dev).get("wait")
        # File contents arrive in many pieces. They never wait for Firefox or
        # hold up a tab, and only their start and end are operations.
        content = op == "upload" and inner["step"] == "data"
        control = files or not reads(inner)
        generation = q.get("generation")
        entry = None
        # A move leaves nothing that anyone could ask about later.
        moving = op == "grab" and inner["step"] == "move"
        if control and not (files or content or moving):
            entry, duplicate = self.enter(rid, q, op, tab)
            if duplicate:
                return duplicate, None
        reason = self.deny(who, tab, control, generation)
        if not reason and self.keeping:
            reason = "updating"
        if (
            not reason
            and op == "insert"
            and "length" in inner
            and not self.records[tab]["private"]
        ):
            reason = "protected"
        if not reason and content:
            job = Job(conn, rid, "reply", tab, who=who)
            return self.finish(job, self.uploads.write(tab, who, inner)), None
        if not reason and op == "range" and inner.get("describe") is True:
            if who["role"] != "owner" or self.records[tab]["private"]:
                reason = "protected"
        if not reason and op in ("login", "passkey", "menu", "image", "grab", "reveal") and who["role"] != "owner":
            reason = "protected"
        if not reason and op == "login" and not self.records[tab]["private"]:
            reason = "protected"
        if not reason and len(self.jobs) >= MAX_QUEUE:
            reason = "busy"
        if reason:
            self.settle(entry, "refused", reason)
            job = Job(conn, rid, "reply", tab, who=who, entry=entry)
            return self.finish(job, {"refused": reason}), None
        if moving and self.merge(conn, rid, who, tab, inner):
            return None, None
        page = self.pages[tab]
        if page.asleep:
            # Everything for this tab follows the page that loads again.
            if op != "go":
                again = dict(op="go", url=page.asleep, metadataOnly=True)
                self.jobs.append(self.renewal(tab, again))
            page.asleep = wait = None
        if who["role"] == "owner" and wait is None and (op in FRAMES or op == "sync"):
            self.release(tab, who)
        job = Job(conn, rid, "command", tab, who=who, q=inner, entry=entry, control=control, wait=wait)
        job.generation = generation
        if wait is None or who["role"] != "owner":
            job.wait = None
            self.jobs.append(job)
            return None, None
        # It never enters the queue. Real work of any tab goes first.
        job.page = page
        view = page.viewers.get(viewing(who))
        job.look_at = view.next if view else 0
        if len(self.watching(tab, who)) >= VIEW_REQUESTS:
            self.release(tab, who)
        self.waiting.append(job)
        self.guard.notify_all()
        return None, None

    def op_fill(self, conn, rid, q):
        # Type a login that the broker has for the page of an agent. It is not a
        # command, so that nobody else can ask for it.
        who = caller(q)
        tab = name(q["tab"], 64)
        values = q["values"]
        if who["role"] != "executor" or type(values) is not dict or not values or values.keys() - LOGIN:
            raise ValueError()
        if any(ord(c) < 32 for text in values.values() for c in name(text, 4096)):
            raise ValueError()
        inner = dict(op="fill", origin=name(q["origin"]), target=name(q["target"]), values=dict(values))
        entry, duplicate = self.enter(rid, q, "fill", tab)
        if duplicate:
            return duplicate, None
        job = Job(conn, rid, "command", tab, who=who, q=inner, entry=entry, control=True)
        job.generation = q.get("generation")
        reason = self.deny(who, tab, True, job.generation)
        if not reason and not fillable(self.records[tab]):
            reason = "protected"
        if not reason and self.keeping:
            reason = "updating"
        if not reason and len(self.jobs) >= MAX_QUEUE:
            reason = "busy"
        if reason:
            self.settle(entry, "refused", reason)
            return self.finish(job, {"refused": reason}), None
        self.jobs.append(job)
        return None, None

    def merge(self, conn, rid, who, tab, move):
        """Put a move in the place of one that still waits, so that they never queue up."""
        last = next((job for job in reversed(self.jobs) if job.tab == tab), None)
        if not last or last.kind != "command" or viewing(last.who) != viewing(who):
            return False
        if any(last.q.get(k) != move[k] for k in ("op", "step", "hold", "rev")):
            return False
        path = [*last.q.get("path", []), [last.q["x"], last.q["v"]], *move.get("path", [])]
        conn.send(self.finish(last, {"merged": True}))
        last.rid, last.q = rid, dict(move, path=path[-MAX_TRAIL:])
        return True

    def op_control(self, conn, rid, q):
        # Take over, hand back or go private. Any owner device may take over
        # explicitly. Only the device holding the tab can hand it back. Commit
        # now so earlier input stops, acknowledge after the running operation.
        who = caller(q)
        if who["role"] != "owner":
            raise ValueError()
        tab = name(q["tab"], 64)
        controller = q["controller"]
        if controller not in ("owner", "executor") or "request" in q and controller == "owner":
            raise ValueError()
        # The request that this answers. The person's app can be gone right afterwards.
        returned = {"returned": name(q["request"], REQUEST_NAME)} if "request" in q else {}
        entry, duplicate = self.enter(rid, q, "control", tab)
        if duplicate:
            return duplicate, None
        record = self.records.get(tab)
        job = Job(conn, rid, "reply", tab, who=who, entry=entry, reply={})
        if not record:
            reason = "expired"
        elif "generation" in q and q["generation"] != record["generation"]:
            reason = "controller"
        elif controller == "executor" and not self.holds(who, record):
            reason = "controller"
        elif controller == "executor" and record["peer"] == PERSONAL:
            reason = "unbound"  # No thread is invited, so nobody could take it.
        else:
            reason = "updating" if self.keeping else None
        if reason:
            self.settle(entry, "refused", reason)
            return self.finish(job, {"refused": reason}), None
        owner = controller == "owner"
        # A second device can take over, but only an explicit handback from the
        # current holder can end a private sign-in. A personal page may have
        # nobody to go back to, so there its holder can also just end it.
        ends = record.get("personal") and self.holds(who, record) and q.get("private") is False
        self.pass_on(
            tab,
            controller=controller,
            owner=who["peer"] if owner else None,
            private=owner and (record["private"] and not ends or q.get("private") is True),
            **returned,
        )
        self.settle(entry, "done")
        return None, job

    def pass_on(self, tab, **changes):
        """Change who may use a page. Everything sent under its earlier generation is refused."""
        record, page = self.records[tab], self.pages[tab]
        # Also exclude downloads that started under private control but finish later.
        now = time.time_ns() // 1_000_000
        page.download_since = now
        # A tab that the page opened earlier may not be listed yet.
        page.holders.append((now, holding(record)))
        page.person = changes.get("owner") or page.person
        page.touched = page.acted = time.monotonic()
        record.update(changes, generation=record["generation"] + 1)
        if record["private"]:
            self.release_dev(tab)
        self.touch(record)
        self.remember(tab)

    def op_invite(self, conn, rid, q):
        # Let one thread see a personal page, or end that. The page keeps its
        # document, storage and holder. Only a handback gives an agent control.
        who = caller(q)
        if who["role"] != "owner":
            raise ValueError()
        tab = name(q["tab"], 64)
        target = None if q["target"] is None else thread_key(q["target"])
        generation = q["generation"]
        entry, duplicate = self.enter(rid, q, "invite", tab)
        if duplicate:
            return duplicate, None
        record = self.records.get(tab)
        job = Job(conn, rid, "reply", tab, who=who, entry=entry, reply={})
        if record and not record.get("personal"):
            reason = "protected"
        elif target:
            reason = self.deny(who, tab, True, generation) or ("private" if record["private"] else None)
        elif not record:
            reason = "expired"
        else:
            # Any owner device can end an invitation, like it can take over.
            reason = None if generation == record["generation"] else "controller"
        if not reason and self.keeping:
            reason = "updating"
        if reason:
            self.settle(entry, "refused", reason)
            return self.finish(job, {"refused": reason}), None
        key = target or self.pages[tab].key
        if key != binding(record):
            record.pop("returned", None)  # It names a request of the thread before.
        held = {} if record["controller"] == "owner" else dict(controller="owner", owner=who["peer"])
        self.pass_on(tab, **dict(zip(("peer", "environment", "thread"), key)), **held)
        self.settle(entry, "done")
        return None, job

    def op_close(self, conn, rid, q):
        who = caller(q)
        tab = name(q["tab"], 64)
        entry, duplicate = self.enter(rid, q, q["op"], tab)
        if duplicate:
            return duplicate, None
        # Any owner device may close a page, even a private one, from a current view.
        record = self.records.get(tab)
        if who["role"] == "executor":
            reason = self.deny(who, tab, True, q.get("generation"))
            if not reason and record.get("personal"):
                reason = "protected"  # The page is the person's own.
        elif not record:
            reason = "expired"
        elif "generation" in q and q["generation"] != record["generation"]:
            reason = "controller"
        else:
            reason = None
        if not reason and q["op"] == "closeUnused":
            if q.get("generation") != record["generation"] or not self.can_close_unused(
                tab, record, time.monotonic(), settling=who["role"] == "executor"
            ):
                reason = "protected"
        job = Job(conn, rid, "close", tab, who=who, entry=entry)
        if reason:
            self.settle(entry, "refused", reason)
            return self.finish(job, {"refused": reason}), None
        job.page = self.pages[tab]
        self.dismiss(tab)
        return None, job

    def dismiss(self, tab):
        # Somebody closed it, or its own page did. Do not offer it again.
        record = self.records[tab]
        self.closed.append({k: record[k] for k in ("tab", "peer", "environment", "thread")})
        self.forget(tab)
        if self.addresses.pop(tab, None):
            self.store_addresses()

    def op_settings(self, conn, rid, q):
        changes = {k: q[k] for k in ("scope", "languages", "timeZone") if k in q}
        value = self.settings() | changes
        if caller(q)["role"] != "owner" or value["scope"] not in SCOPES or not changes:
            raise ValueError()
        place = locale(value)
        revision = q["revision"]
        if type(revision) is not int:
            raise ValueError()
        entry, duplicate = self.enter(rid, q, "settings")
        if duplicate:
            return duplicate, None
        # A stale edit refreshes the setting and never overwrites a newer choice.
        if revision != self.scope_revision:
            self.settle(entry, "refused", "stale")
            return {"refused": "stale", "outcome": "refused", "settings": self.settings()}, None
        if place["timeZone"] != self.locale["timeZone"]:
            self.night = None  # close_unused() looks again.
        self.store_settings(value["scope"], place)
        self.settle(entry, "done")
        return {"outcome": "done", "settings": self.settings()}, None

    def op_stay(self, conn, rid, q):
        # The person is about to sign in, and a page keeps its container. Open
        # it again in the shared session, still in their hands and as private.
        who = caller(q)
        if who["role"] != "owner":
            raise ValueError()
        tab = name(q["tab"], 64)
        entry, duplicate = self.enter(rid, q, "stay", tab)
        if duplicate:
            return duplicate, None
        job = Job(conn, rid, "reply", tab, who=who, entry=entry)
        reason = self.deny(who, tab, True, q.get("generation"))
        if not reason and (self.records[tab].get("personal") or self.pages[tab].dev_origin):
            reason = "protected"  # Agents use the shared session, too.
        if reason:
            self.settle(entry, "refused", reason)
            return self.finish(job, {"refused": reason}), None
        if self.scope != "shared":
            self.store_settings("shared", self.locale)
        record = self.records[tab]
        if record["partition"] != "shared":
            self.pages[tab].scope = "shared"
            record.update(partition="shared", generation=record["generation"] + 1)
            self.touch(record)
            self.remember(tab)
            self.jobs.appendleft(self.renewal(tab))
        self.settle(entry, "done")
        job.reply = {"settings": self.settings()}
        return None, job

    def op_signins(self, conn, rid, q):
        # List the kept sites, sign out of one, or clear them all.
        op = q["op"]
        if caller(q)["role"] != "owner":
            raise ValueError()
        site = name(q["site"], 253) if op == "signout" else None
        entry = None
        if op != "signins":
            entry, duplicate = self.enter(rid, q, op)
            if duplicate:
                return duplicate, None
            if self.keeping:
                self.settle(entry, "refused", "updating")
                return {"refused": "updating", "outcome": "refused"}, None
        self.jobs.append(
            Job(conn, rid, "signins", who=caller(q), q={"op": op, "site": site}, entry=entry)
        )
        return None, None

    @staticmethod
    def renewal(tab, q=None):
        # No device waits for this. The person's own page must not wait for others.
        return Job(Nobody, None, "renew", tab, who=dict(role="owner", peer=None), q=q)

    def op_dev_closed(self, conn, rid, q):
        for tab, page in self.pages.items():
            if page.dev_origin and page.dev_origin == q["origin"]:
                self.release_dev(tab, notify=False)
        return {}, None

    def op_catalog(self, conn, rid, q):
        return {"catalog": self.catalog(cleanup=q.get("closeUnused") is True)}, None

    def op_outcome(self, conn, rid, q):
        if "ref" in q:
            ref = name(q["ref"], 256)
            entry = self.ledger.get(self.refs.get(ref))
            return {
                "outcome": dict(entry) if entry else {"ref": ref, "disposition": "unknown"}
            }, None
        of = q["of"]
        if type(of) is not int:
            raise ValueError()
        entry = self.ledger.get(of)
        if entry:
            return {"outcome": dict(entry)}, None
        # An evicted or unrecorded request may have run. A higher one never arrived.
        disposition = "unknown" if of <= self.last_id else "absent"
        return {"outcome": {"id": of, "disposition": disposition}}, None

    handlers = {
        "run": op_run,
        "disconnect": op_disconnect,
        "open": op_open,
        "devClosed": op_dev_closed,
        "personal": op_personal,
        "invite": op_invite,
        "reopen": op_reopen,
        "command": op_command,
        "fill": op_fill,
        "control": op_control,
        "close": op_close,
        "closeUnused": op_close,
        "settings": op_settings,
        "stay": op_stay,
        "signins": op_signins,
        "signout": op_signins,
        "signoutall": op_signins,
        "catalog": op_catalog,
        "outcome": op_outcome,
    }

    # The single Gecko thread. Firefox runs one operation at a time.

    def set_active(self, visible):
        # Leave the selected tab and its focused field in place. The other
        # tabs are already in the background. Never hold the catalog guard
        # while calling the driver, including during wake-up.
        with self.lock:
            if self.stopping or self.failed or not self.browser:
                return
            try:
                Gecko(self.browser).active(visible)
            except BrowserError:
                pass  # The selected window may have closed.
            except (ConnectionError, TimeoutError):
                self.firefox_stopped()

    def look_ahead(self):
        """Learn when the next night begins, once the last one has."""
        with self.lock:
            if self.stopping or self.failed or self.night and time.time() < self.night:
                return
            if not self.browser:
                self.night = None
                return
            chosen = self.locale["timeZone"]
            for zone in dict.fromkeys((chosen, None)):
                # Firefox may not know the zone. Then UTC counts.
                with contextlib.suppress(BrowserError):
                    night = self.browser.window(NIGHTFALL, zone or "UTC", NIGHT)
                    with self.guard:
                        if chosen == self.locale["timeZone"]:
                            self.night = night
                    return

    def close_unused(self):
        # A forgotten page would keep its memory.
        # A watched page counts as used, because its viewer keeps asking for it.
        while True:
            with contextlib.suppress(ConnectionError, TimeoutError):
                self.look_ahead()
            with self.guard:
                if self.guard.wait_for(lambda: self.stopping, UNUSED_SECONDS / 60):
                    return
                now = time.monotonic()
                busy = {job.tab for job in self.jobs} | self.loading.keys()
                for tab, record in list(self.records.items()):
                    page = self.pages[tab]
                    if (
                        record["state"] == "live"
                        and tab not in busy
                        and tab != self.active
                        and now - page.touched > UNUSED_SECONDS
                        and not reserved(record)
                    ):
                        if record.get("personal"):
                            if page.handle and page.recheck != "asked":
                                page.recheck = "asked"
                                self.urgent.append(Job(Nobody, None, "sleep", tab, page=page))
                                self.guard.notify_all()
                            continue
                        if not page.recheck:
                            page.recheck = "asked"
                            self.urgent.append(Job(Nobody, None, "recheck", tab, page=page))
                            self.guard.notify_all()
                        if page.recheck == "asked" or record["edited"]:
                            continue
                        self.forget(tab)
                        if tab in self.addresses:
                            self.addresses[tab]["at"] = time.time()
                            self.store_addresses()
                        self.urgent.append(Job(Nobody, None, "close", tab, page=page))
                        self.guard.notify_all()

    def recheck(self, job):
        # The page may have sent its edits by itself, or an input may have ended
        # without a clear result. Without an answer the last known state counts.
        page = job.page
        answer = {}
        with self.lock:
            if self.stopping or self.failed:
                return
            try:
                if page.handle:
                    answer = self.edits(page)
            except BrowserError:
                pass
            except (ConnectionError, TimeoutError):
                return self.firefox_stopped()
        with self.guard:
            self.active = None
            record = self.records.get(job.tab)
            # Somebody may have used the page in the meantime.
            if record and page.recheck:
                page.recheck = "answered"
                page.note_edits(answer)
                if record["edited"] != bool(page.draft):
                    self.touch(record)["edited"] = bool(page.draft)

    def sleep(self, job):
        """Close the Firefox tab of a forgotten personal page if its address brings everything back."""
        tab, page = job.tab, job.page
        with self.lock:
            if self.stopping or self.failed:
                return
            try:
                url = self.leave(page) if page.handle else None
                with self.guard:
                    record = self.records.get(tab)
                    # Somebody may have used the page or sent a command in the meantime.
                    busy = {j.tab for j in (*self.jobs, *self.waiting)} | self.loading.keys()
                    used = page.recheck != "asked" or tab in busy
                    page.recheck = None
                    if url and record and not used and not reserved(record):
                        self.remember(tab, url)
                        page.asleep, page.draft = url, None
                        self.touch(record)["edited"] = False
                if page.asleep:
                    self.vacate(tab, page)
            except BrowserError:
                page.recheck = None
            except (ConnectionError, TimeoutError):
                return self.firefox_stopped()
        with self.guard:
            self.active = None

    def clear_storage(self):
        """Remove the storage of personal pages that nobody can open any more."""
        with self.guard:
            keys = [page.key for page in self.pages.values()] + [binding(a) for a in self.addresses.values()]
        used = [container(key) for key in keys if key[0] == PERSONAL]
        self.browser.window(
            """const ids = w.ContextualIdentityService
            // Firefox's own containers have no name.
            for (const { name, userContextId } of ids.getPublicIdentities())
                if (name?.startsWith("remote-tabs-personal-") && !arguments[0].includes(name)) ids.remove(userContextId)""",
            used,
        )

    @staticmethod
    def moving(job):
        """The drag that this job moves on."""
        if job.kind == "command" and job.q["op"] == "grab" and job.q["step"] == "move":
            return job.tab, viewing(job.who), job.q["hold"]
        return None

    def takes_pointer(self, job):
        """End a drag first if this input comes from another window, or starts the next drag."""
        if job.kind != "command" or not job.control:
            return False
        return self.let_go(lambda tab, held: tab == job.tab and (
            held.view != viewing(job.who) or job.q["op"] == "grab" and job.q["step"] == "start"
        ))

    def cancel(self, job):
        """Let the button go for a view that cannot do it any more."""
        page, held = job.page, job.q
        with self.lock:
            if not (self.stopping or self.failed) and page.handle:
                try:
                    select_tab(self.browser, page.handle, page.id, focus=False)
                    view = page.viewers.get(held.view)
                    if view:
                        view.tab.gecko.run("grab", step="cancel", hold=held.hold, rev=view.tab.rev)
                except BrowserError:
                    # The page lets go by itself after an answer to its question, or a
                    # few seconds after the last move.
                    pass
                except (ConnectionError, TimeoutError):
                    self.firefox_stopped()
        with self.guard:
            self.active = None

    def edits(self, page):
        select_tab(self.browser, page.handle, page.id, focus=False)
        if self.browser.dialog():
            return {}
        return Gecko(self.browser).content({"op": "edits"})

    def leave(self, page):
        """The address that brings a page back, or None if a restart would lose something."""
        if self.edits(page).get("draft") is not False:
            return None  # A page with a dialog gives no answer.
        passkey = self.browser.passkey()
        if self.browser.picker() or passkey and not passkey["conditional"]:
            return None
        url, busy, files = self.browser.chrome(
            """const history = tab.browsingContext.sessionHistory
            const posted = history?.count && history.getEntryAtIndex(history.index).postData
            return [tab.currentURI.spec, tab.webProgress.isLoadingDocument || !!posted,
              w.remoteTabTransfers(tab, arguments[0])]""",
            page.download_since,
        )
        # A finished download waits for its agent to list it.
        if busy or set(files) - page.downloads.keys():
            return None
        try:
            return address(url)
        except ValueError:
            return None

    def upcoming(self):
        """The next job: a person's input first, then agents, then images nobody sees yet."""
        if self.urgent:
            return self.urgent[0]
        best, rank = None, 3
        late = time.monotonic() - PATIENCE
        tabs = set(self.loading)
        for job in self.jobs:
            if job.tab in tabs:
                continue  # Other work for one tab stays in order, also behind its page.
            if job.kind == "command" and job.q["op"] == "strip" and not job.control:
                order = 2 if job.created > late else 0
            else:
                order = 0 if job.who["role"] == "owner" else 1
                tabs.add(job.tab)
            if order < rank:
                best, rank = job, order
        return best

    def listen(self, browser):
        # Firefox writes a byte per paint. Wake the Gecko thread for watched pages.
        while not self.stopping and self.browser is browser:
            if select.select([browser.changes], [], [], 1)[0]:
                with contextlib.suppress(BlockingIOError):
                    os.read(browser.changes, 65536)
                with self.guard:
                    self.painted = True
                    self.news = browser.news.exists()
                    if self.waiting or self.news:
                        self.guard.notify_all()

    def paints(self, page):
        return self.browser.window("return w.remoteTabPaints()").get(str(page.id))

    def due(self, late=0):
        """A waiting view whose next look is due, or overdue by this many seconds."""
        now = time.monotonic() - late
        return next((j for j in self.waiting if j.tab not in self.loading and now >= j.look_at), None)

    def stirred(self):
        """The first waiting view whose page may have changed."""
        with self.guard:
            painted, self.painted = self.painted, False
        with self.lock:
            if self.stopping or self.failed:
                return None
            try:
                counts = self.browser.window("return w.remoteTabPaints()") if painted and self.browser else {}
            except (BrowserError, ConnectionError, TimeoutError):
                counts = {}
        now = time.monotonic()
        with self.guard:
            for job in self.waiting:
                view = job.page.viewers.get(viewing(job.who))
                if painted and view and counts.get(str(job.page.id)) != job.seen:
                    job.look_at = min(job.look_at, view.next)
            if not (job := self.due()):
                return None
            if now < job.until:
                # The oldest request of a view gets its next frame.
                job = self.watching(job.tab, job.who)[0]
            self.waiting.remove(job)
            if reason := self.check(job):
                self.refuse(job, reason)
                return None
            self.dispatch(job)
            return job

    def park(self, job, view, seen):
        """Keep an unchanged view waiting. False once its time is up or its access ended."""
        now = time.monotonic()
        with self.guard:
            if now >= job.until or self.check(job):
                return False
            if job.seen not in (None, seen):
                view.missed()
            # A narrow capture says nothing about the rest of the page.
            soon = view.next if view.tab.partial else now + LOOK_SECONDS
            self.waiting.append(job)
            self.waiting.sort(key=lambda job: job.rid)
            # One look answers for every request of the view.
            for other in self.watching(job.tab, job.who):
                other.seen, other.look_at = seen, min(soon, other.until)
            self.active = None
            return True

    def shown(self, page):
        # Firefox stops painting the tab it leaves. Its viewers wake it again.
        if self.selected is page:
            return
        self.selected = page
        with self.guard:
            for other in self.pages.values():
                other.awake = False
            for job in self.waiting:
                if job.page is not page:
                    job.look_at = 0

    def visit(self, page):
        """Keep a page alive while somebody reads it without selecting its tab."""
        page.visited = time.monotonic()
        if self.selected is not page and not page.awake:
            page.awake = True
            self.browser.window(
                """for (const b of w.gBrowser.browsers) if (b.browserId === arguments[0]) {
                    b.preserveLayers(true)
                    b.docShellIsActive = true
                    b.renderLayers = true
                }""",
                page.id,
            )

    def rest(self):
        """Stop painting tabs that are neither selected nor in use any more."""
        late = time.monotonic() - IDLE_SECONDS
        with self.lock:
            with self.guard:
                pages = [p for p in self.pages.values() if p.awake and p.visited < late]
            if not pages or self.stopping or self.failed:
                return
            for page in pages:
                page.awake = False
            with contextlib.suppress(BrowserError, ConnectionError, TimeoutError):
                self.browser.window(
                    """for (const b of w.gBrowser.browsers) {
                        if (b !== w.gBrowser.selectedBrowser && arguments[0].includes(b.browserId))
                            b.docShellIsActive = false
                    }""",
                    [page.id for page in pages if page is not self.selected],
                )

    def dispatch(self, job):
        # Under the guard, right after check(). A waiting view comes here again
        # before every look, because control can have changed meanwhile.
        if job.kind == "signins":
            return
        job.page = job.page or self.pages[job.tab]
        if job.kind == "command":
            # check() verified the holder under this lock. Also require a
            # viewer that knows how to mask local drafts.
            record = self.records[job.tab]
            job.private_input = record["private"] and job.q.get("loginEditor") == "codepoints"
            job.dispatched_generation = record["generation"]
            # Only whoever controls the tab decides its size. Watching never does.
            job.resizes = job.control or job.who["role"] == "owner" and self.holds(job.who, record)
            if job.q["op"] == "grab" and job.q["step"] == "start":
                job.page.held = Held(viewing(job.who), job.who, record["generation"], job.q["hold"])
        self.settle(job.entry, "dispatched")
        self.active = job.tab

    def adopt(self):
        """List the tabs that pages opened and drop those they closed. The caller holds the lock."""
        self.news = False
        if not self.browser:
            return
        news = self.browser.window("return w.remoteTabWindows.take()")
        with self.guard:
            known = {page.id: tab for tab, page in self.pages.items() if page.handle}
        for item in news["opened"]:
            try:
                self.take_in(item, known)
            except BrowserError:
                # It can close itself at any moment. The others still count.
                with self.guard:
                    tab = known.pop(item["id"], None)
                    self.loading.pop(tab, None)
                    self.forget(tab)
                self.browser.layouts.pop(item["id"], None)
                self.discard(item)
        for gone in news["closed"]:
            if tab := known.get(gone):
                self.closed_itself(tab)

    def discard(self, item):
        with contextlib.suppress(BrowserError):
            select_tab(self.browser, item["handle"], item["id"])
            self.browser.driver("WebDriver:CloseWindow")
        select_tab(self.browser, self.start)
        self.shown(None)

    def take_in(self, item, known):
        with self.guard:
            base = self.records.get(known.get(item["opener"]))
            if base:
                # It belongs to the same thread and uses the same storage. Whoever
                # held the page when it opened the tab holds this one, too. An
                # invited thread is not part of the key and gets nothing.
                opener = self.pages[base["tab"]]
                at = item["at"]
                held = [h for until, h in opener.holders if at <= until] + [holding(base)]
                # After a change in the same millisecond it could be either one.
                either = 1 + sum(at == until for until, _ in opener.holders)
                held = max(held[:either], key=lambda h: h["private"])
                if opener.key[0] == PERSONAL and held["controller"] != "owner":
                    # An agent was invited to that page only. Its windows stay with the person.
                    held = dict(controller="owner", owner=opener.person, private=False)
                front = time.monotonic() > opener.behind
                who = {k: base[k] for k in ("peer", "environment", "thread")}
                who.update(role="executor", generation=0)
                job = self.reserve(
                    Nobody, None, who, {}, opener.key, opener.scope, None,
                    state="opening", opener=base["tab"], front=front, **held,
                )
                page = job.page = job.view = self.pages[job.tab]
                page.handle, page.id = item["handle"], item["id"]
                known[page.id] = job.tab
        if not base:
            return self.discard(item)
        select_tab(self.browser, page.handle, page.id)
        self.shown(page)
        page.tab = Tab(self.browser, self.encoder)
        page.tab.thread = True
        page.tab.navigation = job.q = {"op": "go", "url": "", "metadataOnly": True}
        layout = replace(self.browser.layouts.get(opener.id, Layout()), shape=0, measured=0)
        self.browser.layouts[page.id] = layout
        page.tab.load = self.browser.follow()
        self.browser.resize(*layout.size)
        with self.guard:
            self.loading[job.tab] = job
        self.tell(opener, base["tab"])
        if not front:
            try:
                select_tab(self.browser, opener.handle, opener.id)
                self.shown(opener)
            except BrowserError:
                # That page closed itself meanwhile. The new tab stays.
                select_tab(self.browser, self.start)
                self.shown(None)

    def closed_itself(self, tab):
        with self.guard:
            record, page = self.records.get(tab), self.pages.get(tab)
            if not record:
                return
            if job := self.loading.pop(tab, None):
                # A navigation was under way. Nobody can tell how far it came.
                self.settle(job.entry, "unknown")
                job.conn.send(self.finish(job, {"refused": "expired"}))
            self.dismiss(tab)
            self.purge()
        self.browser.layouts.pop(page.id, None)
        select_tab(self.browser, self.start)
        self.shown(None)
        if opener := self.pages.get(record["opener"]):
            self.tell(opener, record["opener"])

    def tell(self, page, tab):
        """Let the next reply about this page say that its windows changed."""
        with self.guard:
            page.news = True
            for job in self.waiting:
                if job.tab == tab:
                    job.look_at = 0

    def arrived(self):
        """The first navigation whose page can be read now."""
        with self.lock:
            for job in self.loading.values():
                if self.stopping or self.failed or job.tab not in self.records:
                    return job
                try:
                    if job.q["op"] == "fill":
                        with self.guard:
                            lost = self.check(job)
                        if lost:
                            return job
                        self.visit(job.page)  # A hidden page would take longer.
                    if job.view.tab.loaded():
                        return job
                except BrowserError:
                    return job
                except (ConnectionError, TimeoutError):
                    self.firefox_stopped()
                    return job
        return None

    def gecko_loop(self):
        idle_at = None
        look_at = 0
        rest_at = 0
        sleeping = False
        # The drag whose move ran last.
        moved = None
        chores = {"recheck": self.recheck, "sleep": self.sleep, "let go": self.cancel}
        chores["release dev"] = self.revoke_listener
        while True:
            if self.loading and time.monotonic() >= look_at:
                if job := self.arrived():
                    with self.guard:
                        del self.loading[job.tab]
                        self.active = job.tab
                    if reply := self.execute(job):
                        job.conn.send(*reply)
                    idle_at = time.monotonic() + IDLE_SECONDS
                    del job, reply
                look_at = time.monotonic() + LOAD_POLL
            if self.news:
                with self.lock, contextlib.suppress(BrowserError):
                    self.adopt()
            if time.monotonic() >= rest_at:
                self.rest()
                rest_at = time.monotonic() + LOOK_SECONDS
            with self.guard:
                # During a drag, moves and pictures take turns. A page that is slow to
                # follow would otherwise get one move after another and show none.
                job = self.upcoming()
                turn = not job or moved and moved == self.moving(job)
                look = self.waiting and (turn or self.due(PATIENCE))
                moved = None
            if look and sleeping:
                sleeping = False
                self.set_active(True)
            if look and (job := self.stirred()):
                reply = self.execute(job)
                idle_at = time.monotonic() + IDLE_SECONDS
                if reply:
                    job.conn.send(*reply)
                del job, reply
            with self.guard:
                times = [look_at] if self.loading else []
                times += [job.look_at for job in self.waiting if job.tab not in self.loading]
                wake = min(times) if times else idle_at
                timeout = None if wake is None else wake - time.monotonic()
                self.guard.wait_for(
                    lambda: (
                        self.upcoming()
                        or self.stopping
                        or self.news
                        or self.painted and self.waiting
                        or self.due()
                        # A new request can be due before the ones this wait began with.
                        or any(wake is None or j.look_at < wake for j in self.waiting if j.tab not in self.loading)
                    ),
                    timeout,
                )
                if self.stopping:
                    return
                job = self.upcoming()
                if not job and (times or self.waiting or self.news):
                    continue
                if job and job.kind == "reply":
                    self.urgent.popleft()
                    meta = self.finish(job, job.reply() if callable(job.reply) else job.reply)
                elif not job or sleeping:
                    # Timeout or first job after a pause. Leave the job in
                    # the queue so a takeover during wake-up still fences it.
                    job = None
                else:
                    ours = job.kind in ("close", *chores)
                    if not ours and self.takes_pointer(job):
                        continue
                    (self.urgent if ours else self.jobs).remove(job)
                    if not ours and (reason := self.check(job)):
                        self.refuse(job, reason)
                        continue
                    meta = None
                    self.dispatch(job)
            if job is None:
                sleeping = not sleeping
                self.set_active(not sleeping)
                idle_at = None if sleeping else time.monotonic() + IDLE_SECONDS
                continue
            if meta is not None:
                job.conn.send(meta)
                del job, meta
                continue
            if job.kind in chores:
                chores[job.kind](job)
                idle_at = time.monotonic() + IDLE_SECONDS
                continue
            moved = self.moving(job)
            reply = self.execute(job)
            idle_at = time.monotonic() + IDLE_SECONDS
            if reply:
                job.conn.send(*reply)
            # The next request can be minutes away. Do not retain the last
            # keystroke or image in the idle Gecko thread.
            del job, meta, reply

    def upload(self, job, page):
        """Prepare, attach or cancel a transfer. Its contents came past the queue."""
        q, tab, who = job.q, job.tab, job.who
        gecko = page.tab.gecko
        if q["step"] == "start":
            files = q["files"]
            if "drop" in q:
                spot = command(dict(q["drop"], op="hover"), None)
                if self.outdated(page, q):
                    return {"refused": "moved"}
                spot["shape"] = self.browser.layout.shape
                target = dict(spot, drop=str(uuid.uuid4()), count=len(files))
                asked = gecko.run(**dict(target, op="drop"))
                if "refused" in asked:
                    return asked
            else:
                target = {"picker": q["picker"]}
                picker = self.browser.picker()
                if not picker or picker["id"] != q["picker"]:
                    return {"refused": "picker"}
                if len(files) > 1 and not picker["multiple"]:
                    return {"refused": "multiple"}
            with self.guard:
                if reason := self.check(job):
                    return {"refused": reason}
                return self.uploads.start(tab, who, job.generation, target, files)
        if q["step"] == "cancel":
            with self.guard:
                if "upload" in q and self.uploads.get(tab, who, q["upload"]):
                    self.uploads.drop(tab)
            if "picker" in q:
                self.browser.pick(q["picker"], [])
            return {"cancelled": True}
        with self.guard:
            transfer = self.uploads.get(tab, who, q["upload"])
        if not transfer:
            return {"refused": "upload"}
        try:
            paths = transfer.finish()
        except OSError:
            return {"refused": "upload"}
        if paths is None:
            return {"refused": "offset"}
        # From here on the page may hold the files. A takeover must not delete them.
        with self.guard:
            if not self.uploads.take(tab, transfer):
                return {"refused": "upload"}
        if "picker" in transfer.target:
            done = self.browser.pick(transfer.target["picker"], paths)
            result = {} if done else {"refused": "picker"}
        elif self.outdated(page, transfer.target):
            result = {"refused": "moved"}
        else:
            result = gecko.run(**dict(transfer.target, op="drop", paths=paths))
        if "refused" in result:
            with self.guard:
                self.uploads.give_back(tab, transfer, keep=not self.check(job))
            return result
        return {"attached": len(paths)}

    def keep_field(self, page, q):
        """Keep a field for the person. The agent learns an opaque ID and the site."""
        select_tab(self.browser, page.handle, page.id)
        page.tab.acted = False
        if self.browser.dialog():
            return {"refused": "dialog"}
        place = origin(page.tab.inspect()["url"])
        if not place:
            return {"refused": "empty"}
        kept = str(uuid.uuid4())
        # Nobody looks for a private field yet, so its kind says nothing about the page.
        field = {"kind": q.get("kind")}
        if "id" in q:
            # A refusal must not cost the oldest field.
            result = page.tab.gecko.keep(q, kept, [*page.fields, kept])
            if "refused" in result:
                return result
            field = result["field"]
        page.fields[kept] = {"origin": place, "field": field}
        while len(page.fields) > KEPT_FIELDS:
            del page.fields[next(iter(page.fields))]
        return {"kept": kept, "origin": place}

    def sign_in(self, page, form):
        """Add what Firefox itself knows about a sign-in form in the document of this page."""
        return form and self.browser.chrome("return w.remoteTabSignIns.form(tab, arguments[0])", form)

    def offer(self, job):
        """The sign-in form on an agent's page that the broker may fill in."""
        with self.guard:
            record = self.records.get(job.tab)
            if not record or not fillable(record):
                return None
        # The agent gets its page in any case.
        with contextlib.suppress(BrowserError):
            return self.sign_in(job.page, self.filling(job.page, "look")["form"])

    @staticmethod
    def filling(page, step, **params):
        return page.tab.gecko.content(dict(params, op="fill", step=step, privateInput=True))

    def empty(self, page, stopped=True, late=False, sent=False):
        """Empty the fields that a login went into. A name can stay for the next form unless the fill stopped."""
        state = {"form": None, "refused": "unfinished" if late else None}
        # A document that leaves does this by itself. If the page answers with a
        # question, its fields are empty by then, and the second call says so.
        for _ in range(2):
            try:
                state = self.filling(page, "end", stopped=stopped, late=late, sent=sent)
                break
            except BrowserError as exc:
                if exc.args[0] != "changed":
                    raise
                if not self.browser.dialog():
                    break
        page.filled = state.get("kept", bool(self.browser.dialog()))
        return state

    def fill(self, job, page):
        """Type a login and wait for what the page shows next. None while the page is at work.

        The values leave the job right before the typing, so it happens at most once.
        """
        q, tab = job.q, page.tab
        if not page.handle:
            return {"refused": "expired"}, b""
        select_tab(self.browser, page.handle, page.id)
        if not job.view:
            tab.acted = False
            tab.load = None
            job.until = time.monotonic() + FILL_SECONDS
            q["opened"] = job.page.news
        typed = "values" not in q
        so_far = self.browser.chrome("return w.remoteTabFills.state(tab)")
        with self.guard:
            reason = self.check(job)
            if not reason and self.keeping and not typed:
                reason = "updating"  # The page is about to leave.
        reason = reason or so_far["refused"]
        late = time.monotonic() >= job.until
        if not reason and self.browser.dialog():
            reason = "dialog"
        elif not reason and tab.load and tab.load.failed:
            reason = "unfinished"
        elif not reason and late and typed:
            # The answer is on its way, or in a tab that the page opened for it.
            loading = self.browser.chrome("return tab.webProgress.isLoadingDocument")
            reason = "unfinished" if so_far["went"] and (loading or job.page.news > q["opened"]) else None
        elif not reason and late:
            reason = "changed"
        try:
            if not reason and not late:
                tab.load = self.browser.follow(job.until)
                step = self.advance(job, page, so_far)
                if "refused" not in step and "end" not in step:
                    return None
                reason = step.get("refused")
            state = self.empty(page, bool(reason), late, so_far["sent"])
        except BrowserError as exc:
            if exc.args[0] == "changed":
                # Another document or a question came in between. Look again soon.
                tab.load = Load(0, job.until)
                return None
            with contextlib.suppress(BrowserError):
                self.browser.chrome("w.remoteTabFills.end(tab)")
                self.empty(page)
            raise
        self.browser.chrome("w.remoteTabFills.end(tab)")
        reason = reason or state.get("refused")
        tab.acted = so_far["out"] or so_far["went"] and reason not in NOT_SENT
        if reason == "unsent":
            # Firefox saw no form, but a script can send the values by itself.
            return {"refused": reason, "outcome": "unknown"}, b""
        if reason:
            return {"refused": reason}, b""
        form = self.sign_in(page, state["form"])
        return {"filled": True, "draft": state.get("draft", False), **({"signIn": form} if form else {})}, b""

    def advance(self, job, page, so_far):
        """The next step of a fill in the document that is there now."""
        q = job.q
        step = self.filling(page, "next", typed="values" not in q, kinds=q.get("kinds", []), went=so_far["went"])
        if "type" not in step:
            return step
        form = self.sign_in(page, look := self.filling(page, "look")["form"])
        if not form or (form["origin"], form["target"]) != (q["origin"], q["target"]):
            return {"refused": "changed"}
        page.filled = True
        self.browser.chrome("w.remoteTabFills.begin(tab, ...arguments)", look["rev"], q["target"])
        values = q.pop("values")
        q["kinds"] = [kind for kind in form["fields"] if kind in values]
        return self.filling(page, "type", rev=look["rev"], origin=q["origin"], target=q["target"], values=values)

    def reveal(self, job, page):
        """Find a kept field again, scroll to it and show the page there."""
        base, kept = job.page, job.q["kept"]

        def look(target, q):
            q = sight(q, max(target.tab.rev, 1))
            return self.perform(target, target.key, q, private_input=job.private_input, wait=False)

        def measure(meta, still=False):
            item = base.fields.get(kept)
            if not item or item["origin"] != origin(meta["url"]):
                return None
            return base.tab.gecko.reveal(kept, item["field"], list(base.fields), meta["rev"], still)

        meta, known = {}, (page.tab.rev, page.tab.shape)
        # Scrolling can make a page load another one or change its size. Measure
        # again in the same document, shape and place that the picture shows.
        for _ in range(2):
            page.tab.acted = False
            try:
                # A new page in a narrow view may still get another size first.
                meta, _ = look(base, {"metadataOnly": True})
                if self.browser.dialog():
                    return {"refused": "dialog"}, b""
                if "refused" in meta or not (spot := measure(meta)):
                    break
                seen = meta["rev"], self.browser.layout.shape
                meta, data = look(page, job.q)
                page.tab.acted = "refused" not in meta
                if page.tab.acted and seen == (meta["rev"], self.browser.layout.shape):
                    now = measure(meta, still=True)
                    if now and now["id"] == spot["id"] and abs(now["y"] - meta["y"]) < 1:
                        # The top level id of a reply belongs to its request.
                        return dict(meta, found=True, target=now["id"], box=now["box"]), data
            except BrowserError as exc:
                if exc.args[0] not in ("changed", "no such frame"):
                    raise
                meta = {}
            # The viewer never gets this picture. It still has the document and shape from before.
            page.forget_pixels()
            page.tab.rev, page.tab.shape = known
        return (meta if "refused" in meta else {"found": False, "reason": "changed"}), b""

    def places(self):
        """The address and site of every open Firefox tab."""
        return self.browser.window("return w.remoteTabSignIns.pages()")

    def vacate(self, tab, page):
        """Close a page's Firefox tab and return the command that loads the same address again.

        Its viewers keep what they have seen, so they get the new document like
        after any navigation.
        """
        q = {"op": "inspect"}  # A blank tab stays blank.
        if page.handle:
            url, _ = self.places().get(str(page.id), (None, None))
            with contextlib.suppress(ValueError):
                q = dict(op="go", url=address(url), metadataOnly=True)
            page.layout = self.browser.layouts.get(page.id)
            self.destroy(page)
            self.shown(None)
            with self.guard:
                self.uploads.forget(tab)
        page.handle = page.tab = page.held = None
        page.id = 0
        page.awake = False
        page.downloads = {}
        return q

    def sign_ins(self, job):
        """List the sites the shared session keeps, after signing out if asked."""
        op, site = job.q["op"], job.q["site"]
        outcome = "done"
        closed = []
        with self.lock:
            try:
                if self.stopping or self.failed:
                    raise BrowserError("stopping")
                self.wake()
                if op != "signins" and not self.sign_out(site, closed):
                    raise BrowserError("signout")
                sites = self.browser.window("w.remoteTabSignIns.list(arguments[0])", async_=True)
                if sites is None:
                    raise BrowserError("signins")
                meta = {"sites": sites}
            except BrowserError:
                meta, outcome = {"refused": "render"}, "unknown"
            except (ConnectionError, TimeoutError):
                meta, outcome = {"refused": "expired"}, "unknown"
                self.firefox_stopped()
        with self.guard:
            self.settle(job.entry, outcome)
            reply = self.finish(job, meta)
            if self.failed:
                self.purge()
        job.conn.send(reply)
        # Open the pages again before anything else can find them closed.
        for opening in closed:
            with self.guard:
                if opening.tab not in self.records:
                    self.refuse(opening, "expired")
                    continue
                self.dispatch(opening)
            if reply := self.execute(opening):
                opening.conn.send(*reply)

    def sign_out(self, site, closed):
        # Close the pages first. An open one could store its session again on
        # the way out, or come back signed in from the history.
        places = self.places()
        with self.guard:
            pages = [(t, p) for t, p in self.pages.items() if p.scope == "shared" and p.handle]
        for tab, page in pages:
            loading = self.loading.get(tab)
            target = loading.q.get("url") if loading else None
            found = {places.get(str(page.id), (None, None))[1]}
            if target:
                found.add(self.browser.window("return w.remoteTabSignIns.site(arguments[0])", target))
            # Nobody knows yet where a step through the history leads.
            unknown = loading and not target and loading.q["op"] != "reload"
            if site is not None and site not in found and not unknown:
                continue
            with contextlib.suppress(BrowserError):  # The window may have closed.
                q = self.vacate(tab, page)
                if target:
                    q = dict(op="go", url=target, metadataOnly=True)
                if loading:
                    closed.append(self.interrupted(loading, q))
                else:
                    closed.append(self.renewal(tab, q))
        # A full profile on a busy host can take longer than other scripts may.
        self.browser.patience(CLEAR_SECONDS)
        try:
            return self.browser.window("w.remoteTabSignIns.clear(...arguments)", site, async_=True)
        finally:
            self.browser.patience()

    def interrupted(self, job, q):
        """Start a navigation over whose tab was closed. Its caller still gets one reply."""
        with self.guard:
            del self.loading[job.tab]
            view, job.view = job.view, None
            if job.kind != "command":
                return job  # An open, which creates its tab anyway.
            if job.q["op"] == "fill":
                self.settle(job.entry, "unknown")
                job.conn.send(self.finish(job, {"refused": "changed"}))
                return self.renewal(job.tab, q)
            # The page opens again whoever controls it by then. The caller
            # reads it afterwards like any other viewer or agent.
            if job.who["role"] == "owner":
                editor = job.q.get("loginEditor")
                job.q = dict(op="sync", rev=max(view.tab.rev, 1), y=0, frame=0, loginEditor=editor)
            else:
                job.q = {"op": "inspect"}
            self.jobs.appendleft(job)
        return self.renewal(job.tab, q)

    def execute(self, job):
        """Run one job, or end a navigation whose page arrived. None means its page is loading."""
        if job.kind == "signins":
            return self.sign_ins(job)
        job.started = job.started or time.monotonic()
        page = job.view or job.page
        outcome = "done"
        gone = False
        seen = None
        began = time.monotonic()
        with self.lock:
            try:
                if self.stopping or self.failed or job.view and job.tab not in self.records:
                    raise BrowserError("stopping")
                if job.kind == "renew" and not job.q:
                    job.q = self.vacate(job.tab, page)
                if job.view and job.q["op"] != "fill":
                    self.shown(job.page)
                    meta, data = self.arrive(page)
                elif job.kind == "close":
                    self.destroy(page)
                    self.shown(None)
                    if page.key[0] == PERSONAL:
                        with contextlib.suppress(BrowserError):  # The next close tries again.
                            self.wake()
                            self.clear_storage()
                    meta, data = {"closed": True}, b""
                elif job.q["op"] == "download":
                    meta, data = page.download(job.q, job.dispatched_generation)
                    if "refused" in meta:
                        outcome = "refused"
                else:
                    if job.who["role"] == "owner" and page.handle:
                        page = page.viewer(viewing(job.who), self.browser, self.encoder)
                    focus = not reads(job.q) or job.resizes and job.q["op"] == "attach"
                    if page.handle:
                        self.shown(job.page) if focus else self.visit(job.page)
                    if job.control:
                        middle = job.q.get("button") == "middle"
                        job.page.behind = time.monotonic() + BEHIND_SECONDS if middle else 0
                    if job.wait is not None and page.handle:
                        seen = self.paints(page)
                    if job.page.filled and job.q["op"] not in ("fill", *NAVIGATION):
                        select_tab(self.browser, page.handle, page.id, focus=False)
                        self.empty(job.page)
                    if job.q["op"] == "fill":
                        reply = self.fill(job, page)
                    elif job.q["op"] == "upload" and page.handle:
                        page.tab.acted = False
                        select_tab(self.browser, page.handle, page.id)
                        if self.browser.dialog():
                            reply = {"refused": "dialog"}, b""
                        else:
                            reply = self.upload(job, page), b""
                    elif job.q["op"] in ("keep", "reveal"):
                        if not page.handle:
                            reply = {"refused": "expired"}, b""
                        elif job.q["op"] == "keep":
                            reply = self.keep_field(page, job.q), b""
                        else:
                            reply = self.reveal(job, page)
                    elif job.q["op"] == "popups" and page.handle:
                        select_tab(self.browser, page.handle, page.id)
                        self.browser.chrome("w.remoteTabWindows.allow(tab)")
                        reply = {}, b""
                    elif job.q["op"] == "passkey" and page.handle:
                        q = command(job.q)
                        select_tab(self.browser, page.handle, page.id, focus=False)
                        answer = {k: q[k] for k in ("credential", "error") if k in q}
                        done = self.browser.sign(q["id"], answer)
                        reply = ({} if done else {"refused": "passkey"}), b""
                    else:
                        reply = self.perform(
                            page,
                            page.key,
                            job.q,
                            private_input=job.private_input,
                            wait=False,
                            focus=focus,
                            resizes=job.resizes,
                        )
                    if reply is None:
                        job.view = page
                        with self.guard:
                            self.active = None
                            self.loading[job.tab] = job
                        return None
                    meta, data = reply
                    read = job.q["op"] in ("inspect", "snapshot") and "refused" not in meta
                    if job.who["role"] == "executor" and read:
                        if self.can_draw() is False:
                            # An agent reads these like messages of the page's console.
                            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                            meta.setdefault("errors", []).append({"level": "warn", "text": NO_WEBGL, "timestamp": now})
                        if job.page.lost:
                            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                            meta.setdefault("errors", []).append({"level": "warn", "text": LOST[job.page.lost], "timestamp": now})
                        if meta["url"].startswith("https:") and (form := self.offer(job)):
                            meta["signIn"] = form
                    if job.q["op"] == "inspect" and job.q.get("includeDownloads") is True and page.handle:
                        meta["downloads"] = page.list_downloads(self.browser, job.dispatched_generation)
                    if not page.handle and meta.get("refused") == "expired":
                        meta["refused"] = "empty"  # A blank tab: only go can act.
                    if meta.get("outcome") == "unknown":
                        outcome = "unknown"
                    elif "refused" in meta and not (page.tab and page.tab.acted):
                        outcome = "refused"
                # download() leaves another tab selected, and a blank tab has no page.
                if job.kind != "close" and job.q["op"] != "download" and page.handle:
                    if question := self.browser.dialog():
                        meta["dialog"] = question
                    if picker := self.browser.picker():
                        meta["picker"] = picker
                    if blocked := self.browser.blocked():
                        meta["blocked"] = blocked
                    if passkey := self.browser.passkey():
                        with self.guard:
                            record = self.records.get(job.tab)
                            holder = job.who["role"] == "owner" and record and self.holds(job.who, record)
                        if holder:
                            meta["passkey"] = passkey
                        elif not passkey["conditional"]:
                            # Others only learn that the page waits for the owner.
                            meta["passkey"] = {k: passkey[k] for k in ("type", "url")}
            except BrowserError as exc:
                # The input may have reached the document. Report, never retry.
                reason = exc.args[0]
                meta, data = {"refused": "render"}, b""
                if reason in ("changed", "no such frame"):
                    meta["refused"] = "changed"
                elif reason in ("no such window", "stopping"):
                    meta["refused"] = "expired"
                    gone = True
                outcome = "unknown"
                if reason == "start":
                    outcome = "refused"
                    if job.kind == "renew":
                        page.asleep = job.q["url"]  # Its next use tries again.
            except (TypeError, ValueError, KeyError, AttributeError):
                meta, data = {"refused": "request"}, b""
                outcome = "unknown" if page.tab and page.tab.acted else "refused"
            except (ConnectionError, TimeoutError):
                # Marionette is gone with every tab. Let the supervisor restart us.
                meta, data = {"refused": "expired"}, b""
                outcome = "unknown"
                gone = True
                self.firefox_stopped()
            finally:
                if self.browser and not self.failed and self.browser.news.exists():
                    # In time for this reply.
                    with contextlib.suppress(BrowserError):
                        self.adopt()
                page.used = time.monotonic()
                if self.browser and self.browser.shared.used:
                    self.scratch_at = page.used
        if isinstance(page, View):
            known, page.asked = page.asked, {k: meta[k] for k in ("dialog", "picker", "passkey", "blocked") if k in meta}
            if job.wait is None:
                for view in job.page.viewers.values():
                    view.eager()
            elif not meta.get("unchanged"):
                page.paced(began, len(data))
            elif known == page.asked and not job.page.news and self.park(job, page, seen):
                job.page.touched = time.monotonic()
                job.page.recheck = None
                return None
        if job.page.news:
            meta["opened"], job.page.news = True, False
        with self.guard:
            self.active = None
            now = time.monotonic()
            if not job.restoring:
                job.page.touched = now
            if not passive(job):
                job.page.acted = now
            job.page.recheck = None
            if job.kind != "close":
                job.page.note_edits(meta)
            record = self.records.get(job.tab)
            if job.kind == "command":
                looks = job.q["op"] in ("attach", "hover", "leave", "inspect", "download")
                if job.control and not looks and outcome == "done":
                    job.page.lost = None  # Whoever has the page goes on with it.
                elif job.who["role"] == "owner" and job.page.lost:
                    # A viewer that stays open tells one restart from the next.
                    meta["lost"] = {"what": job.page.lost, "since": self.since}
            if job.kind == "command" and job.q["op"] == "grab":
                # A page that only draws on a canvas is noticed late otherwise.
                for waiting in self.waiting:
                    if waiting.tab == job.tab:
                        waiting.look_at = min(waiting.look_at, time.monotonic() + SOON)
                held = job.page.held
                if held and (held.view, held.hold) == (viewing(job.who), job.q["hold"]):
                    if "refused" in meta:
                        # Nobody can tell from here whether the button is still down.
                        self.let_go(lambda tab, _: tab == job.tab)
                    elif job.q["step"] in ("end", "cancel"):
                        job.page.held = None
            if record and (gone or job.kind == "open" and not page.handle):
                self.forget(job.tab)
            elif record:
                changes = {}
                if job.kind == "open":
                    changes["state"] = "live"
                if "url" in meta:
                    changes["origin"] = origin(meta["url"])
                    if page.dev_origin and changes["origin"] and changes["origin"] != page.dev_origin:
                        self.release_dev(job.tab)
                if isinstance(meta.get("title"), str):
                    changes["title"] = meta["title"]
                changes["edited"] = bool(job.page.draft)
                if any(record[k] != v for k, v in changes.items()):
                    self.touch(record).update(changes)
                if lost := job.kind == "open" and record.get("replaces"):
                    # Only a tab that exists takes over the saved address.
                    if saved := self.addresses.pop(lost, None):
                        self.addresses[job.tab] = saved
                        self.store_addresses()
                self.remember(job.tab, meta.get("url"))
            if job.control or job.kind == "close":
                self.settle(
                    job.entry, outcome, meta.get("refused") if outcome == "refused" else None
                )
            # An in-flight render may have finished after a takeover. Its
            # disposition is still valid, its pixels and field details are not.
            if job.kind == "command" and (
                not record or record["generation"] != job.dispatched_generation
            ):
                meta, data = {"refused": "controller" if record else "expired"}, b""
            elif job.kind == "open" and job.tab in self.records:
                # The owner can take a tab in private while its page still loads.
                if reason := self.deny(job.who, job.tab, False):
                    meta, data = {"refused": reason}, b""
            if job.kind != "close":
                meta.update(loginScope=page.scope, newTabScope=self.scope)
            if meta.get("reset") and job.who["role"] == "owner":
                # This host answers a waiting sync when the page changes.
                meta["push"] = True
                # An older worker would take a middle click for a plain one.
                meta["windows"] = True
                meta["menus"] = True
                # A drag can press the button in the page and move it live.
                meta["grabs"] = True
                # A finger can tap anything, not only what the view lists.
                meta["taps"] = True
            meta["ms"] = round((time.monotonic() - job.started) * 1000, 1)
            meta = self.finish(job, meta)
            if self.failed:
                for queued in [*self.jobs, *self.waiting]:
                    self.refuse(queued, "expired")
                self.jobs.clear()
                self.waiting.clear()
        return meta, data

    def stop(self):
        with self.guard:
            if self.keeping:
                self.keep()
        super().stop()
        with self.guard:
            self.guard.notify_all()
            broker = self.broker
            self.uploads.close()
        if broker:
            broker.close()


class Broker(socketserver.StreamRequestHandler):
    receive = Client.receive

    def setup(self):
        super().setup()
        self.closed = False
        self.frames = collections.deque()
        self.backlog = 0
        self.space = threading.Condition()

    def handle(self):
        try:
            first = self.receive()
        except (OSError, ValueError, RecursionError):
            return
        if first.get("op") == "maintenance":
            # Installer and update control: no broker fencing, one reply.
            reply = self.server.maintenance(first)
            self.wfile.write(packet(reply))
            self.wfile.flush()
            if first.get("action") == "shutdown":
                self.server.terminate()
            return
        if first.get("op") != "hello" or first.get("role") != "broker":
            return
        if first.get("protocol") != PROTOCOL:
            self.wfile.write(
                packet({"id": first.get("id"), "refused": "incompatible", "protocol": PROTOCOL})
            )
            return
        try:
            self.server.attach(self, first.get("id"))
        except ConnectionError:
            return
        threading.Thread(target=self.write, daemon=True).start()
        try:
            while not self.closed:
                self.server.request(self, self.receive())
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            self.server.detach(self)

    def send(self, meta, data=b""):
        try:
            frame = packet(meta, data)
        except ValueError:
            kept = {k: meta[k] for k in ("id", "tab", "record", "outcome") if k in meta}
            frame = packet(dict(kept, refused="render"))
        with self.space:
            while len(frame) > SMALL and self.backlog > BACKLOG and not self.closed:
                self.space.wait()
            if not self.closed:
                self.frames.append(frame)
                self.backlog += len(frame)
                self.space.notify_all()

    def write(self):
        # Network writes never hold the browser lock or the catalog guard.
        try:
            while True:
                with self.space:
                    while not (self.frames or self.closed):
                        self.space.wait()
                    if self.closed:
                        return
                    frame = self.frames.popleft()
                self.connection.sendall(frame)
                with self.space:
                    self.backlog -= len(frame)
                    self.space.notify_all()
                del frame
        except OSError:
            self.close()

    def close(self):
        with self.space:
            self.closed = True
            self.space.notify_all()
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)
