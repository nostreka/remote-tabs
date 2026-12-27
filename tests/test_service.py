# SPDX-License-Identifier: MPL-2.0
"""Browser service lifecycle against a scripted Gecko: control, run fencing and recovery."""

import contextlib
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from remote_tabs import home, protocol, service
from remote_tabs.browser import BrowserError, Layout
from remote_tabs.service import Service, reads

POINT = dict(op="point", rev=1, x=20, v=15, y=0, frame=0, id=1)
KEY = dict(op="key", key="Enter", rev=1, id=1, frame=0)


class Browser:
    version, platform = "test", "test"
    webgl = False
    layouts = {}
    layout = Layout()

    def __init__(self, scratch):
        self.shared = SimpleNamespace(used=False)
        self.news = Path(scratch) / "news"
        self.changes, self.paint = os.pipe()
        self.paints = {}
        self.target = 0

    def running(self):
        return True

    def chrome(self, script, *args):
        pass

    def window(self, script, *args):
        return self.paints if "remoteTabPaints" in script else None

    def dialog(self):
        pass

    def picker(self):
        pass

    def passkey(self):
        return None

    def blocked(self):
        return 0

    def switch(self, name):
        pass

    def driver(self, cmd, **params):
        return ["start"]


class Encoder:
    jxl = False

    def __init__(self, *_):
        pass

    def release(self):
        pass


class Document:
    def __init__(self):
        self.acted = False
        self.rev = 1
        self.shape = 0

    def clear(self):
        pass

    def inspect(self):
        return {"rev": 1, "url": "https://example.org/page?q=1#x"}

    @property
    def gecko(self):
        return self

    def keep(self, q, kept, live):
        return {"field": {"details": {"label": "Street"}, "frames": []}}

    def reveal(self, kept, field, live, rev, still=False):
        return {"id": 7, "box": [1, 2, 3, 4], "y": 0}


class Scripted(Service):
    """Stands in for Gecko. An operation can be held open, or a page can keep loading."""

    def __init__(self, state, lazy=False):
        self.calls = []
        self.containers = []
        self.hold = {}
        self.slow = None
        self.address = "https://example.org/moved"
        self.fail = {}
        self.running = threading.Event()
        self.terminated = threading.Event()
        with patch.object(home, "Encoder", Encoder):
            super().__init__(state, lambda: contextlib.nullcontext(Browser(state)))
        if not lazy:
            self.wake()

    def create(self, page, key):
        self.containers.append(key)
        page.handle = f"window-{len(self.calls)}"
        page.tab = Document()

    def perform(self, page, key, q, *, private_input=False, wait=True, focus=True, resizes=False):
        if not page.handle:
            if q["op"] != "go":
                return {"refused": "expired"}, b""
            self.wake()
            self.create(page, key)
        self.calls.append(q["op"])
        page.tab.acted = False
        if gate := self.hold.pop(q["op"], None):
            self.running.set()
            gate.wait(5)
        if error := self.fail.pop(q["op"], None):
            page.tab.acted = q["op"] != "go"
            raise error
        page.tab.acted = not reads(q)
        if self.slow and q["op"] == "go":
            page.tab.loaded, self.slow = self.slow.is_set, None
            self.running.set()
            return None
        return self.arrive(page, q)

    def arrive(self, page, q={"metadataOnly": True}):
        if "wait" in q:
            return {"rev": 1, "unchanged": True}, b""
        meta = {"rev": 1, "y": 0, "url": "https://example.org/page?q=1#x", "title": "Fixture"}
        if q.get("op") == "key":
            meta["draft"] = True
        return meta, b"" if q.get("metadataOnly") else b"pixels"

    def destroy(self, page):
        self.calls.append("closed")

    def places(self):
        return {}

    def edits(self, page):
        self.calls.append("recheck")
        if error := self.fail.pop(page.handle, None):
            raise error
        return {"rev": 1, "draft": False}

    def leave(self, page):
        self.calls.append("leave")
        return self.address

    def cancel(self, job):
        self.calls.append("let go")
        with self.guard:
            self.active = None

    def terminate(self):
        self.terminated.set()


class Peer:
    """A broker connection. Replies arrive out of order and are matched by id."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(path)
        self.source = self.sock.makefile("rb")
        self.replies = {}
        self.order = []
        self.eof = False
        self.ready = threading.Condition()
        self.last = 0

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.source.close()
        self.sock.close()

    def write(self, value):
        self.sock.sendall(protocol.json_bytes(value) + b"\n")

    def read(self):
        packet = protocol.read_reply(self.source)
        end = 4 + int.from_bytes(packet[:4], "big")
        return json.loads(packet[4:end]), packet[end:]

    def listen(self):
        try:
            while True:
                meta, data = self.read()
                with self.ready:
                    self.replies[meta["id"]] = dict(meta, data=data)
                    self.order.append(meta["id"])
                    self.ready.notify_all()
        except (ConnectionError, OSError):
            with self.ready:
                self.eof = True
                self.ready.notify_all()

    def hello(self, wait=True):
        self.write(dict(id=0, op="hello", protocol=1, role="broker"))
        threading.Thread(target=self.listen, daemon=True).start()
        return self.welcome() if wait else None

    def welcome(self):
        reply = self.wait(0)
        self.last = reply["lastId"]
        return reply

    def send(self, op, **params):
        self.last += 1
        self.write(dict(params, id=self.last, op=op))
        return self.last

    def call(self, op, **params):
        return self.wait(self.send(op, **params))

    def wait(self, rid):
        with self.ready:
            if not self.ready.wait_for(lambda: rid in self.replies or self.eof, 5):
                raise TimeoutError(rid)
            return self.replies[rid]

    def pending(self, rid):
        with self.ready:
            return rid not in self.replies

    def closed(self):
        with self.ready:
            return self.ready.wait_for(lambda: self.eof, 5)


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.start()

    def start(self):
        self.service = Scripted(self.state)
        threading.Thread(target=self.service.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.service.shutdown)
        self.addCleanup(self.stop, self.service)

    def stop(self, service):
        with service.lock:
            service.stop()

    def peer(self):
        peer = Peer(self.service.server_address)
        self.addCleanup(peer.close)
        return peer

    def maintain(self, action, **params):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(self.service.server_address)
            sock.sendall(protocol.json_bytes(dict(params, op="maintenance", action=action)) + b"\n")
            with sock.makefile("rb") as source:
                packet = protocol.read_reply(source)
                self.assertEqual(source.read(), b"")
        return json.loads(packet[4:])

    def agent(self, peer, thread="t1", host="host"):
        generation = peer.call("run", peer=host, environment="env", thread=thread, run="r")[
            "generation"
        ]
        return {
            "role": "executor",
            "peer": host,
            "environment": "env",
            "thread": thread,
            "generation": generation,
        }

    def open(self, peer, agent, **params):
        reply = peer.call("open", url="https://example.org/", **{"as": agent}, **params)
        self.assertEqual(reply["outcome"], "done", reply)
        return reply["tab"]

    def act(self, peer, who, tab, generation, cmd=POINT, **params):
        return peer.send(
            "command", tab=tab, generation=generation, command=cmd, **{"as": who}, **params
        )

    def test_fill_is_for_the_broker(self):
        """Nobody but the broker may ask for a login to be typed, only for an agent's shared tab, and the ledger must not learn a value."""
        peer = self.peer()
        self.assertTrue(peer.hello()["fill"])
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "phone"}
        tab = self.open(peer, agent)
        place = dict(origin="https://example.org", target="https://example.org")
        login = dict(values={"username": "ala", "password": "made up"}, **place)
        for who in (agent, owner):
            inner = dict(login, op="fill", rev=1)
            self.assertEqual(peer.wait(self.act(peer, who, tab, 1, inner))["refused"], "request")
        fill = lambda who=agent, **q: peer.call("fill", tab=tab, generation=1, **{"as": who}, **login | q)
        self.assertEqual(fill(owner)["refused"], "request")
        for values in ({}, None, {"card": "1"}, {"password": 1}, {"password": ""}, {"password": "a\nb"}, {"otp": "1" * 4097}):
            self.assertEqual(fill(values=values)["refused"], "request", values)
        refused = fill(ref="once")
        self.assertEqual((refused["refused"], refused["outcome"]), ("protected", "refused"))
        again = fill(ref="once")
        self.assertEqual((again["refused"], again["outcome"]["op"]), ("duplicate", "fill"))
        self.assertEqual(fill(dict(agent, generation=99))["refused"], "revoked")
        self.assertNotIn("made up", repr(self.service.ledger) + json.dumps(again, default=str))
        self.assertNotIn("fill", self.service.calls)

    def test_takeover(self):
        """A takeover must stop queued agent input at once and be acknowledged only after Gecko finishes the input it is running."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "phone"}
        opened = peer.call("open", url="https://example.org/", **{"as": agent})
        tab = opened["tab"]
        self.assertEqual(
            {k: opened["record"][k] for k in ("controller", "generation", "state", "origin")},
            dict(controller="executor", generation=1, state="live", origin="https://example.org"),
        )
        self.assertNotIn("/page", json.dumps(opened["record"]))
        gate = self.service.hold["point"] = threading.Event()
        running = self.act(peer, agent, tab, 1)
        self.assertTrue(self.service.running.wait(5))
        queued = self.act(peer, agent, tab, 1, KEY)
        select = dict(POINT, op="select", option=2)
        pending_select = self.act(peer, agent, tab, 1, select)
        take = peer.send("control", tab=tab, controller="owner", **{"as": owner})
        self.assertEqual(peer.wait(pending_select)["refused"], "controller")
        refused = peer.wait(queued)
        self.assertEqual((refused["refused"], refused["outcome"]), ("controller", "refused"))
        self.assertTrue(peer.pending(take))
        gate.set()
        # Report that the click ran, but discard its late image and field details.
        completed = peer.wait(running)
        self.assertEqual(completed["outcome"], "done")
        self.assertEqual((completed["refused"], completed["data"]), ("controller", b""))
        self.assertNotIn("url", completed)
        record = peer.wait(take)["record"]
        self.assertEqual(
            (record["controller"], record["owner"], record["generation"]), ("owner", "phone", 2)
        )
        self.assertLess(peer.order.index(running), peer.order.index(take))
        self.assertEqual(self.service.calls, ["go", "point"])

        self.assertEqual(peer.wait(self.act(peer, agent, tab, 2))["refused"], "controller")
        self.assertNotIn("refused", peer.wait(self.act(peer, agent, tab, None, {"op": "inspect"})))
        watcher = {"role": "owner", "peer": "laptop"}
        self.assertEqual(peer.wait(self.act(peer, watcher, tab, 2))["refused"], "controller")
        self.assertEqual(peer.wait(self.act(peer, owner, tab, 2))["outcome"], "done")
        self.assertNotIn(
            "refused", peer.wait(self.act(peer, watcher, tab, None, {"op": "inspect"}))
        )

        # Private: only the holding device sees the page and can hand it back.
        peer.call("control", tab=tab, controller="owner", private=True, **{"as": owner})
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 3, select))["refused"], "private")
        inspect = {"op": "inspect"}
        for who in (agent, watcher):
            self.assertEqual(
                peer.wait(self.act(peer, who, tab, None, inspect))["refused"], "private"
            )
        handback = dict(tab=tab, controller="executor")
        self.assertEqual(
            peer.call("control", **handback, **{"as": watcher})["refused"], "controller"
        )
        taken = peer.call("control", tab=tab, controller="owner", **{"as": watcher})
        self.assertTrue(taken["record"]["private"])
        self.assertEqual((taken["record"]["owner"], taken["record"]["generation"]), ("laptop", 4))
        self.assertEqual(peer.wait(self.act(peer, owner, tab, None, inspect))["refused"], "private")
        self.assertEqual(peer.call("control", **handback, **{"as": owner})["refused"], "controller")
        stale = peer.call("control", **handback, generation=3, **{"as": watcher})
        self.assertEqual((stale["refused"], stale["record"]["generation"]), ("controller", 4))
        back = peer.call("control", **handback, generation=4, **{"as": watcher})
        self.assertEqual((back["record"]["private"], back["record"]["generation"]), (False, 5))
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 5))["outcome"], "done")

        # Any owner device can still close a private page from a current view.
        peer.call("control", tab=tab, controller="owner", private=True, **{"as": owner})
        self.assertEqual(
            peer.call("close", tab=tab, generation=5, **{"as": watcher})["refused"], "controller"
        )
        self.assertTrue(peer.call("close", tab=tab, generation=6, **{"as": watcher})["closed"])

    def test_run_fencing(self):
        """A replaced or ended run must lose queued work and stale handles, while the thread keeps its tab."""
        peer = self.peer()
        peer.hello()
        old = self.agent(peer)
        tab = self.open(peer, old)
        gate = self.service.hold["point"] = threading.Event()
        running = self.act(peer, old, tab, 1)
        self.assertTrue(self.service.running.wait(5))
        queued = self.act(peer, old, tab, 1, KEY)
        rebind = peer.send("run", peer="host", environment="env", thread="t1", run="r2")
        self.assertEqual(peer.wait(queued)["refused"], "revoked")
        self.assertTrue(peer.pending(rebind))
        gate.set()
        generation = peer.wait(rebind)["generation"]
        self.assertEqual(peer.wait(running)["outcome"], "done")
        self.assertLess(peer.order.index(running), peer.order.index(rebind))
        self.assertLess(peer.order.index(queued), peer.order.index(rebind))
        self.assertGreater(generation, old["generation"])
        self.assertEqual(peer.wait(self.act(peer, old, tab, 1))["refused"], "revoked")
        current = dict(old, generation=generation)
        self.assertEqual(peer.wait(self.act(peer, current, tab, 1))["outcome"], "done")

        # Overlapping thread IDs on another host or thread grant nothing.
        for other in (self.agent(peer, "t2"), self.agent(peer, "t1", "other-host")):
            self.assertEqual(peer.wait(self.act(peer, other, tab, 1))["refused"], "expired")
            self.assertNotIn(
                "record", peer.wait(self.act(peer, other, tab, None, {"op": "inspect"}))
            )
        peer.call("disconnect", peer="host")
        self.assertEqual(peer.wait(self.act(peer, current, tab, 1))["refused"], "revoked")
        ended = self.agent(peer)
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        self.assertEqual(
            peer.call("open", url="https://example.org/", **{"as": ended})["refused"], "revoked"
        )
        self.assertEqual(self.service.calls, ["go", "point", "point"])

    def test_slow_page(self):
        """A page that keeps loading must delay only its own tab, and a takeover, an ended run or a close meanwhile must leave the right outcome."""
        peer = self.peer()
        peer.hello()
        agent, other = self.agent(peer), self.agent(peer, "t2")
        owner = {"role": "owner", "peer": "phone"}
        tab = self.open(peer, other)

        def slow():
            self.service.running.clear()
            arrived = self.service.slow = threading.Event()
            opening = peer.send("open", url="https://example.org/", **{"as": agent})
            self.assertTrue(self.service.running.wait(5))
            (row,) = [t for t in peer.call("catalog")["catalog"]["tabs"] if t["state"] == "opening"]
            return arrived, opening, row["tab"]

        arrived, opening, loading = slow()
        queued = self.act(peer, agent, loading, 1)
        self.assertEqual(peer.wait(self.act(peer, other, tab, 1))["outcome"], "done")
        taken = peer.call("control", tab=loading, controller="owner", **{"as": owner})
        self.assertEqual(taken["record"]["generation"], 2)
        self.assertEqual(peer.wait(queued)["refused"], "controller")
        first = self.act(peer, owner, loading, 2)
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        self.assertEqual(peer.wait(self.act(peer, other, tab, 1))["outcome"], "done")
        self.assertTrue(peer.pending(opening) and peer.pending(first))
        self.assertEqual(peer.call("outcome", of=opening)["outcome"]["disposition"], "dispatched")
        arrived.set()
        opened = peer.wait(opening)
        self.assertEqual((opened["outcome"], opened["record"]["state"]), ("done", "live"))
        self.assertEqual(opened["record"]["controller"], "owner")
        self.assertEqual(peer.wait(first)["outcome"], "done")
        self.assertLess(peer.order.index(opening), peer.order.index(first))

        agent = self.agent(peer)
        _, opening, loading = slow()
        self.assertTrue(peer.call("close", tab=loading, generation=1, **{"as": owner})["closed"])
        closed = peer.wait(opening)
        self.assertEqual((closed["refused"], closed["outcome"]), ("expired", "unknown"))

        arrived, opening, loading = slow()
        peer.call("control", tab=loading, controller="owner", private=True, **{"as": owner})
        arrived.set()
        hidden = peer.wait(opening)
        self.assertEqual((hidden["refused"], hidden["outcome"]), ("private", "done"))
        self.assertFalse({"url", "title"} & hidden.keys())

    def test_quiet_view(self):
        """Two open requests of a quiet view must cost one look a second and end with their device's connection."""
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        owner = {"role": "owner", "peer": "desktop"}
        self.service.calls.clear()
        sync = dict(op="sync", rev=1, y=0, frame=1, chain=True, wait=9000)
        waiting = [self.act(peer, owner, tab, None, sync) for _ in range(2)]
        time.sleep(2.5)
        self.assertIn(self.service.calls.count("sync"), range(2, 7))
        peer.call("disconnect", peer="desktop")
        self.assertEqual([peer.wait(rid)["refused"] for rid in waiting], ["revoked"] * 2)

    def test_wake_for_a_later_look(self):
        """A request whose first look is due soon must get it on time, although nothing waited when the loop fell asleep, and an idle service must stay asleep."""
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        owner = {"role": "owner", "peer": "desktop"}
        self.assertEqual(peer.wait(self.act(peer, owner, tab, None, dict(op="attach")))["rev"], 1)
        wakes = []
        wait_for = self.service.guard.wait_for

        def counted(*args):
            wakes.append(time.monotonic())
            return wait_for(*args)

        with patch.object(self.service.guard, "wait_for", counted):
            time.sleep(0.2)
            wakes.clear()
            time.sleep(1.5)
            self.assertLess(len(wakes), 3)
            (view,) = self.service.pages[tab].viewers.values()
            view.next = time.monotonic() + 0.3
            self.service.calls.clear()
            self.act(peer, owner, tab, None, dict(op="sync", rev=1, y=0, frame=1, chain=True, wait=9000))
            time.sleep(0.2)
            self.assertNotIn("sync", self.service.calls)
            time.sleep(0.4)
            self.assertIn("sync", self.service.calls)
            wakes.clear()
            time.sleep(2)
            self.assertLess(len(wakes), 9)

    def test_views_of_one_device(self):
        """Two windows of one device on the same tab must not take each other's frames or end each other's requests."""
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        first, second = ({"role": "owner", "peer": "web", "view": view} for view in ("a", "b"))
        generation = peer.call("control", tab=tab, controller="owner", private=True, **{"as": first})[
            "record"
        ]["generation"]
        sync = dict(op="sync", rev=1, y=0, frame=1, chain=True, wait=9000)
        waiting = [self.act(peer, who, tab, None, sync) for who in (first, first, second, second)]
        time.sleep(0.5)
        self.assertTrue(all(peer.pending(rid) for rid in waiting))
        # The device holds the private tab, so its other window may type too.
        self.assertEqual(peer.wait(self.act(peer, second, tab, generation))["outcome"], "done")
        self.assertTrue(all(peer.pending(rid) for rid in waiting[:2]))
        self.assertEqual(len(self.service.pages[tab].viewers), 2)
        waiting[2:] = [self.act(peer, second, tab, None, sync)]
        peer.call("disconnect", peer="web", view="a")
        self.assertEqual([peer.wait(rid)["refused"] for rid in waiting[:2]], ["revoked"] * 2)
        self.assertTrue(peer.pending(waiting[2]))
        self.assertEqual(list(self.service.pages[tab].viewers), [("web", "b")])
        self.assertEqual(peer.wait(self.act(peer, second, tab, generation, KEY))["outcome"], "done")
        peer.call("disconnect", peer="web")

    def test_drag(self):
        """Moves of a drag must never queue up or lose their points, and nobody else's input may meet a held button."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        tab = self.open(peer, agent)
        first, second = ({"role": "owner", "peer": "web", "view": view} for view in ("a", "b"))
        generation = peer.call("control", tab=tab, controller="owner", **{"as": first})["record"]["generation"]

        def grab(step, hold=1, who=first, **q):
            return self.act(peer, who, tab, generation, dict(op="grab", step=step, hold=hold, rev=1, **q))

        press = dict(x=5, v=5, y=0, endX=9, endY=9)
        gate = self.service.hold["grab"] = threading.Event()
        start = grab("start", **press)
        self.assertTrue(self.service.running.wait(5))
        done = []
        perform = self.service.perform
        self.service.perform = lambda page, key, q, **more: done.append(q) or perform(page, key, q, **more)
        moves = [grab("move", x=x, v=1) for x in (10, 20)] + [grab("move", x=30, v=1, path=[[25, 1]])]
        end = grab("end", x=40, v=1)
        self.assertTrue(all(peer.wait(rid)["merged"] for rid in moves[:2]))
        gate.set()
        self.assertEqual(peer.wait(start)["outcome"], "done")
        self.assertNotIn("merged", peer.wait(moves[2]))
        self.assertEqual(peer.wait(end)["outcome"], "done")
        self.assertEqual([q["step"] for q in done], ["move", "end"])
        self.assertEqual((done[0]["path"], done[0]["x"]), ([[10, 1], [20, 1], [25, 1]], 30))
        self.assertEqual(peer.call("outcome", of=moves[2])["outcome"]["disposition"], "unknown")

        refused = self.act(peer, agent, tab, generation, dict(op="grab", step="start", hold=1, rev=1, **press))
        self.assertIn(peer.wait(refused)["refused"], ("protected", "controller"))
        self.service.calls.clear()
        peer.wait(grab("start", 2, **press))
        # Keys of the same window belong to the drag. Another window ends it first.
        peer.wait(self.act(peer, first, tab, generation, KEY))
        peer.wait(self.act(peer, second, tab, generation, KEY))
        self.assertEqual(self.service.calls, ["grab", "key", "let go", "key"])
        self.service.calls.clear()
        peer.wait(grab("start", 3, **press))
        peer.close()
        self.peer().hello()
        self.assertEqual(self.service.calls, ["grab", "let go"])

    def wait_for_calls(self, count):
        late = time.monotonic() + 3
        while len(self.service.calls) < count and time.monotonic() < late:
            time.sleep(0.01)

    def test_drag_in_flight(self):
        """Whatever ends a drag while Firefox still works on its press must count once Firefox is done."""
        press = dict(op="grab", step="start", rev=1, x=5, v=5, y=0, endX=9, endY=9)
        first, second = ({"role": "owner", "peer": "web", "view": view} for view in ("a", "b"))
        for reason in ("view", "input", "broker"):
            with self.subTest(reason):
                peer = self.peer()
                peer.hello()
                tab = self.open(peer, self.agent(peer))
                held = peer.call("control", tab=tab, controller="owner", **{"as": first})["record"]
                self.service.calls.clear()
                self.service.running.clear()
                gate = self.service.hold["grab"] = threading.Event()
                self.act(peer, first, tab, held["generation"], dict(press, hold=1))
                self.assertTrue(self.service.running.wait(5))
                expected = ["grab", "let go"]
                if reason == "view":
                    peer.send("disconnect", peer="web", view="a")
                elif reason == "input":
                    self.act(peer, second, tab, held["generation"], KEY)
                    expected.append("key")
                else:
                    peer.close()
                    peer = self.peer()
                    peer.hello(wait=False)
                time.sleep(0.2)
                gate.set()
                self.wait_for_calls(len(expected))
                self.assertEqual(self.service.calls, expected)
                self.assertIsNone(self.service.pages[tab].held)

    def test_drag_takes_turns(self):
        """A picture goes ahead of the next move of its drag, but never ahead of input in another tab."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "web"}
        dragged, other = self.open(peer, agent), self.open(peer, agent)
        for tab in (dragged, other):
            peer.call("control", tab=tab, controller="owner", **{"as": owner})
        grab = dict(op="grab", hold=1, rev=1)
        peer.wait(self.act(peer, owner, dragged, 2, dict(grab, step="start", x=5, v=5, y=0, endX=9, endY=9)))
        self.act(peer, owner, dragged, None, dict(op="sync", rev=1, y=0, frame=1, chain=True, wait=9000))
        for then, order in [(None, ["grab", "sync", "grab"]), (KEY, ["grab", "key", "sync"])]:
            time.sleep(0.2)
            self.service.calls.clear()
            self.service.running.clear()
            gate = self.service.hold["grab"] = threading.Event()
            self.act(peer, owner, dragged, 2, dict(grab, step="move", x=20, v=9))
            self.assertTrue(self.service.running.wait(5))
            if then:
                self.act(peer, owner, other, 2, then)
            else:
                self.act(peer, owner, dragged, 2, dict(grab, step="move", x=30, v=9))
            with self.service.guard:
                self.assertTrue(self.service.guard.wait_for(lambda: self.service.last_id == peer.last, 5))
                for waiting in self.service.waiting:
                    waiting.look_at = time.monotonic()
            gate.set()
            self.wait_for_calls(len(order))
            self.assertEqual(self.service.calls[:3], order)

    def test_input_first(self):
        """Input must overtake images prepared for another tab, and nothing may overtake input in its own tab."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "desktop"}
        quiet, busy = self.open(peer, agent), self.open(peer, agent)
        for tab in (quiet, busy):
            peer.call("control", tab=tab, controller="owner", **{"as": owner})
        gate = self.service.hold["snapshot"] = threading.Event()
        self.act(peer, owner, busy, 2, {"op": "snapshot"})
        self.assertTrue(self.service.running.wait(5))
        self.service.calls.clear()
        last = self.act(peer, owner, busy, 2, dict(op="strip", rev=1, y=800))
        self.act(peer, owner, quiet, 2)
        key = self.act(peer, owner, quiet, 2, KEY)
        with self.service.guard:
            self.assertTrue(self.service.guard.wait_for(lambda: self.service.last_id == key, 5))
        gate.set()
        peer.wait(last)
        self.assertEqual(self.service.calls, ["point", "key", "strip"])

    def test_broker_restart(self):
        """A new broker must fence the old one yet keep pages, controllers and acknowledged outcomes, without replaying input."""
        old = self.peer()
        old.hello()
        agent = self.agent(old)
        owner = {"role": "owner", "peer": "phone"}
        tab = self.open(old, agent)
        old.call("control", tab=tab, controller="owner", **{"as": owner})
        done = self.act(old, owner, tab, 2, ref="phone:1")
        self.assertEqual(old.wait(done)["outcome"], "done")
        gate = self.service.hold["key"] = threading.Event()
        running = self.act(old, owner, tab, 2, KEY, ref="phone:2")
        self.assertTrue(self.service.running.wait(5))
        queued = self.act(old, owner, tab, 2, ref="phone:3")
        # The new broker must not overtake a command still in the old socket.
        with self.service.guard:
            self.assertTrue(self.service.guard.wait_for(lambda: self.service.last_id == queued, 5))

        new = self.peer()
        new.hello(wait=False)
        self.assertTrue(old.closed())
        self.assertTrue(new.pending(0))
        gate.set()
        hello = new.welcome()
        self.assertEqual(hello["lastId"], queued)
        self.assertEqual(hello["admission"], "open")
        (record,) = hello["catalog"]["tabs"]
        self.assertEqual(
            {k: record[k] for k in ("tab", "controller", "owner", "generation", "title", "origin")},
            dict(
                tab=tab,
                controller="owner",
                owner="phone",
                generation=2,
                title="Fixture",
                origin="https://example.org",
            ),
        )
        outcomes = [new.call("outcome", of=rid)["outcome"] for rid in (done, running, queued)]
        self.assertEqual([o["disposition"] for o in outcomes], ["done", "done", "refused"])
        self.assertEqual(outcomes[2]["reason"], "revoked")
        self.assertEqual(new.call("outcome", ref="phone:2")["outcome"]["id"], running)
        self.assertEqual(new.call("outcome", of=10**6)["outcome"]["disposition"], "absent")

        # A replayed request is rejected by id and by reference, and never reaches Gecko.
        new.write(
            dict(id=done, op="command", tab=tab, generation=2, command=POINT, **{"as": owner})
        )
        self.assertEqual(new.wait(done)["refused"], "sequence")
        duplicate = new.wait(self.act(new, owner, tab, 2, ref="phone:1"))
        self.assertEqual(
            (duplicate["refused"], duplicate["outcome"]["disposition"]), ("duplicate", "done")
        )
        self.assertEqual(
            new.wait(self.act(new, agent, tab, None, {"op": "inspect"}))["refused"], "revoked"
        )
        self.assertEqual(new.wait(self.act(new, owner, tab, 2))["outcome"], "done")
        self.assertEqual(self.service.calls, ["go", "point", "key", "point"])

        # A stale owner view cannot close the page; a closed tab stays closed.
        self.assertEqual(
            new.call("close", tab=tab, generation=1, **{"as": owner})["refused"], "controller"
        )
        self.assertEqual(
            new.call("close", tab=tab, generation=2, **{"as": owner})["outcome"], "done"
        )
        self.assertEqual(new.call("catalog")["catalog"]["tabs"], [])
        self.assertEqual(new.wait(self.act(new, owner, tab, 2))["refused"], "expired")

    def test_blank_open(self):
        """A tab opened without an address must stay blank until an explicit navigation creates it in its host's container."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        blank = peer.call("open", **{"as": agent})
        tab = blank["tab"]
        self.assertTrue(blank["empty"])
        self.assertEqual(str(uuid.UUID(tab)), tab)
        self.assertEqual((blank["record"]["state"], blank["outcome"]), ("live", "done"))
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 1))["refused"], "empty")
        go = dict(op="go", url="https://example.org/", metadataOnly=True)
        self.assertEqual(
            peer.wait(self.act(peer, agent, tab, 1, go))["record"]["origin"], "https://example.org"
        )
        self.assertEqual(self.service.containers, [("host", "env", "t1")])
        self.assertEqual(self.service.calls, ["go"])

    def test_uncertain_input(self):
        """An input interrupted inside Gecko must be reported as unknown, never retried, and a lost window must expire its tab."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        tab = self.open(peer, agent)
        self.service.fail["point"] = BrowserError("changed")
        reply = peer.wait(self.act(peer, agent, tab, 1, ref="seszat:1"))
        self.assertEqual((reply["refused"], reply["outcome"]), ("changed", "unknown"))
        self.assertEqual(peer.call("outcome", ref="seszat:1")["outcome"]["disposition"], "unknown")
        self.assertEqual(self.service.calls.count("point"), 1)
        self.service.fail["key"] = BrowserError("no such window")
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 1, KEY))["refused"], "expired")
        self.assertEqual(peer.call("catalog")["catalog"]["tabs"], [])

    def test_maintenance(self):
        """An update hold must be atomic with opens, bound to the displayed tabs, and leave the broker connected."""
        idle = self.maintain("status")
        self.assertEqual(
            {k: idle[k] for k in ("liveTabs", "pendingOpens", "draining")},
            dict(liveTabs=0, pendingOpens=0, draining=False),
        )
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        tab = self.open(peer, agent)
        status = self.maintain("status", id=7)
        self.assertEqual((status["id"], status["liveTabs"]), (7, 1))
        self.assertNotEqual(status["tabSet"], idle["tabSet"])
        self.assertFalse(self.maintain("drain")["draining"])
        self.assertFalse(self.maintain("drain", tabSet=idle["tabSet"])["draining"])
        self.assertTrue(self.maintain("drain", tabSet=status["tabSet"])["draining"])
        self.assertEqual(
            peer.call("open", url="https://example.org/", **{"as": agent})["refused"], "updating"
        )
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 1))["outcome"], "done")
        self.assertFalse(self.maintain("release")["draining"])

        gate = self.service.hold["go"] = threading.Event()
        opening = peer.send("open", url="https://example.org/", **{"as": agent})
        self.assertTrue(self.service.running.wait(5))
        busy = self.maintain("drain", tabSet=status["tabSet"])
        self.assertEqual((busy["pendingOpens"], busy["draining"]), (1, False))
        gate.set()
        self.assertEqual(peer.wait(opening)["record"]["state"], "live")
        self.assertEqual(self.maintain("nonsense")["refused"], "request")
        self.assertFalse(self.service.terminated.is_set())
        self.assertEqual(self.maintain("shutdown")["liveTabs"], 2)
        self.assertTrue(self.service.terminated.wait(5))

    def test_update_keeps_unused_tabs(self):
        """An update must wait for a tab in use, and must return unused tabs under the same IDs even if its first start fails."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0.3))
        peer = self.peer()
        hello = peer.hello()
        owner = {"role": "owner", "peer": "phone"}
        agent = self.agent(peer)
        tab = self.open(peer, agent)
        blank = peer.call("open", **{"as": agent})["tab"]
        finish = dict(peer="host", environment="env", thread="t1", run=None)
        hold = lambda: self.maintain("drain", unused=True)["draining"]
        self.assertFalse(hold())
        time.sleep(0.4)
        self.assertFalse(hold())  # The run is still active.
        peer.call("run", **finish)
        peer.call("control", tab=tab, controller="owner", **{"as": owner})
        self.assertFalse(hold())
        peer.call("control", tab=tab, controller="executor", **{"as": owner})
        peer.wait(self.act(peer, self.agent(peer), tab, 3, KEY))
        peer.call("run", **finish)
        time.sleep(0.4)
        self.assertFalse(hold())  # It holds edits.
        with self.service.guard:
            self.service.pages[tab].draft = self.service.records[tab]["edited"] = False
        self.assertNotIn("leave", self.service.calls)
        self.service.address, address = None, self.service.address
        self.assertFalse(hold())  # Firefox objects.
        self.service.address = address
        self.assertTrue(self.maintain("status")["unused"])
        self.assertFalse(self.maintain("drain")["draining"])
        self.assertTrue(hold())
        agent = self.agent(peer)
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 3))["refused"], "updating")
        self.assertFalse(self.maintain("status")["unused"])  # The host sees it and gives up.
        self.assertFalse(self.maintain("release")["draining"])
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 3))["outcome"], "done")
        peer.call("run", **finish)
        time.sleep(0.4)
        gone = dict(tab="gone", peer="host", environment="env", thread="t1")
        with self.service.guard:
            self.service.records[blank]["opener"] = tab
            self.service.closed.append(gone)
        self.assertTrue(hold())

        for _ in range(2):  # The first new runtime fails its trial.
            self.stop(self.service)
            self.service.shutdown()
            self.service.server_close()
            self.start()
            status = self.maintain("drain", unused=True)
            self.assertEqual((status["liveTabs"], status["draining"]), (2, True))
            peer = self.peer()
            again = peer.hello()
            self.assertEqual(again["worker"], hello["worker"])
            tabs = {t["tab"]: t for t in again["catalog"]["tabs"]}
            self.assertEqual((tabs[tab]["title"], tabs[tab]["thread"]), ("Fixture", "t1"))
            self.assertEqual((tabs[blank]["opener"], again["catalog"]["closed"]), (tab, [gone]))
            self.assertEqual(self.service.calls, [])
        agent = self.agent(peer)
        self.maintain("release")
        self.assertFalse((self.state / "kept").exists())
        generation = tabs[tab]["generation"]
        self.assertGreater(generation, 3)
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 3))["refused"], "controller")
        self.assertEqual(peer.wait(self.act(peer, agent, tab, generation))["outcome"], "done")
        self.assertEqual(self.service.calls, ["go", "point"])
        self.assertEqual(self.service.containers, [("host", "env", "t1")])
        self.assertEqual(peer.wait(self.act(peer, agent, blank, tabs[blank]["generation"]))["refused"], "empty")

    def test_watched_tab_allows_update(self):
        """A tab that is only passively watched must allow an update after QUIET_SECONDS and wake its viewer with updating."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0.3))
        peer = self.peer()
        peer.hello()
        owner = {"role": "owner", "peer": "desktop"}
        tab = self.open(peer, self.agent(peer))
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        hold = lambda: self.maintain("drain", unused=True)["draining"]
        # Opening a viewer counts as use for QUIET_SECONDS.
        self.assertEqual(peer.wait(self.act(peer, owner, tab, None, dict(op="attach")))["rev"], 1)
        self.assertFalse(hold())
        # Passive watch polls and background strip prefetches keep touched fresh
        # without holding updates.
        sync = dict(op="sync", rev=1, y=0, frame=1, chain=True, wait=9000)
        watching = self.act(peer, owner, tab, None, sync)
        time.sleep(0.4)
        self.assertNotIn("refused", peer.wait(self.act(peer, owner, tab, None, dict(op="strip", rev=1, y=0))))
        with self.service.guard:
            page = self.service.pages[tab]
            self.assertGreater(page.touched, page.acted)
        self.assertTrue(self.maintain("status")["unused"])
        # Active read/sync resets the timer and holds the update again.
        forced = dict(op="sync", rev=1, y=0, frame=0, force=True)
        self.assertNotIn("refused", peer.wait(self.act(peer, owner, tab, None, forced)))
        self.assertFalse(hold())
        # Once quiet again, even with a parked watcher, drain succeeds and notifies the watcher.
        watching = self.act(peer, owner, tab, None, sync)
        time.sleep(0.4)
        self.assertTrue(hold())
        self.assertEqual(peer.wait(watching)["refused"], "updating")
        self.assertFalse(self.maintain("release")["draining"])

    def test_forced_update_keeps_each_tab(self):
        """A forced drain must keep every tab under its ID and holder, never show a private one to its agent, and name what each page lost until somebody uses it."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        peer = self.peer()
        peer.hello()
        owner = {"role": "owner", "peer": "phone"}
        agent = self.agent(peer)
        plain, typed, held, private = [self.open(peer, agent) for _ in range(4)]
        self.assertEqual(peer.wait(self.act(peer, agent, typed, 1, KEY))["outcome"], "done")
        peer.call("control", tab=held, controller="owner", **{"as": owner})
        peer.call("control", tab=private, controller="owner", private=True, **{"as": owner})
        status = self.maintain("status")
        self.assertEqual((status["unused"], status["holds"]), (False, ["agent", "private", "text"]))
        self.assertFalse(self.maintain("drain", unused=True)["draining"])
        leave = self.service.leave
        texts = self.service.pages[typed]
        self.service.leave = lambda page: None if page is texts else leave(page)
        self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
        self.assertEqual(peer.wait(self.act(peer, agent, plain, 1))["refused"], "updating")
        before = {tab: dict(r) for tab, r in self.service.records.items()}

        saved = json.loads((self.state / "tabs").read_text())
        self.assertEqual(saved.keys(), before.keys())
        peer, after = self.restart()
        self.assertEqual(after.keys(), before.keys())
        for tab, record in after.items():
            same = ("peer", "environment", "thread", "controller", "owner", "private")
            self.assertEqual([record[k] for k in same], [before[tab][k] for k in same])
        agent = self.agent(peer)
        inspect = lambda tab: peer.wait(self.act(peer, agent, tab, None, dict(op="inspect")))
        self.assertEqual(inspect(private)["refused"], "private")
        note = lambda tab: [e["text"] for e in inspect(tab)["errors"] if e["text"] in service.LOST.values()]
        self.assertEqual((note(plain), note(held)), ([], []))
        self.assertEqual(note(typed), [service.LOST["text"]])
        look = dict(op="sync", rev=1, y=0, frame=0)
        for tab, lost in ((typed, "text"), (private, "private"), (held, None)):
            seen = peer.wait(self.act(peer, owner, tab, None, look)).get("lost")
            self.assertEqual(seen and seen["what"], lost)
        click = self.act(peer, agent, typed, after[typed]["generation"])
        self.assertEqual(peer.wait(click)["outcome"], "done")
        self.assertEqual(note(typed), [])

    def test_restart_while_tabs_come_back(self):
        """A restart that follows another one at once must not lose the tabs that still load, and text in a frame counts as lost."""
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        first, second = self.open(peer, agent), self.open(peer, agent)
        self.service.pages[first].draft = "frame"
        self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
        self.assertEqual(self.service.pages[first].losing, "text")
        self.stop(self.service)
        self.service.shutdown()
        self.service.server_close()
        perform = Scripted.perform
        with patch.object(Scripted, "perform", lambda *a, **k: time.sleep(1) or perform(*a, **k)):
            self.start()
            self.peer().hello()
            self.assertEqual(self.maintain("status")["pendingOpens"], 2)
            self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
            peer, after = self.restart()
        self.assertEqual(after.keys(), {first, second})

    def test_late_forced_drain_holds_nothing(self):
        """A drain whose caller has given up must not close the worker to everybody."""
        peer = self.peer()
        peer.hello()
        self.open(peer, self.agent(peer))
        with patch.object(service, "FORCE_SECONDS", 0):
            self.assertFalse(self.maintain("drain", unused=True, force=True)["draining"])

    def test_held_tabs_are_apart_from_what_an_earlier_worker_reads(self):
        """A worker before this one gives every listed tab to its agent, so a held one must not be on that list. A released drain takes nothing."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        plain, held = self.open(peer, agent), self.open(peer, agent)
        peer.call("control", tab=held, controller="owner", private=True, **{"as": {"role": "owner", "peer": "phone"}})
        self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
        self.assertFalse(self.maintain("release")["draining"])
        self.assertIsNone(self.service.pages[held].losing)
        self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
        self.stop(self.service)
        kept = json.loads((self.state / "kept").read_text())
        self.assertEqual([t["tab"] for t in kept["tabs"]], [plain])
        self.assertEqual([t["tab"] for t in kept["held"]], [held])

    def test_forgotten_control_does_not_hold_an_update(self):
        """A tab the owner took and left alone must not hold an update, and must come back in their hands."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0.3))
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        time.sleep(0.4)
        peer.call("control", tab=tab, controller="owner", **{"as": {"role": "owner", "peer": "phone"}})
        self.assertEqual(self.maintain("status")["holds"], ["used"])
        time.sleep(0.4)
        self.assertTrue(self.maintain("drain", unused=True)["draining"])
        _, after = self.restart()
        self.assertEqual((after[tab]["controller"], after[tab]["owner"]), ("owner", "phone"))

    def test_kept_fields(self):
        """An agent must learn only an opaque ID, only the owner in control may use it, and it must end with its tab but survive an update."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        peer = self.peer()
        self.assertTrue(peer.hello()["keptFields"])
        agent, owner = self.agent(peer), {"role": "owner", "peer": "phone"}
        tab = self.open(peer, agent)
        by_id = dict(op="keep", id=1, rev=1, y=0)
        act = lambda *args: peer.wait(self.act(peer, *args))
        replies = [act(agent, tab, 1, cmd) for cmd in (by_id, dict(op="keep", kind="password"))]
        for reply in replies:
            self.assertEqual(reply["origin"], "https://example.org")
            self.assertEqual(str(uuid.UUID(reply["kept"])), reply["kept"])
            self.assertNotIn("Street", str(reply))
        self.assertEqual(replies[0].keys(), replies[1].keys())
        for bad in (dict(by_id, kind="code"), dict(op="keep"), dict(op="keep", kind="email"), dict(op="keep", id=1)):
            self.assertEqual(act(agent, tab, 1, bad)["refused"], "request", bad)

        kept = [r["kept"] for r in replies]
        look = dict(op="reveal", kept=kept[0])
        self.assertEqual(act(agent, tab, 1, look)["refused"], "protected")
        self.assertEqual(act(owner, tab, 1, look)["refused"], "controller")
        peer.call("control", tab=tab, controller="owner", private=True, **{"as": owner})
        self.assertEqual(act(agent, tab, 2, look)["refused"], "private")
        self.assertEqual(act(owner, tab, 2, by_id)["refused"], "request")
        found = act(owner, tab, 2, look)
        self.assertEqual((found["found"], found["target"], found["box"]), (True, 7, [1, 2, 3, 4]))
        self.assertEqual(act(owner, tab, 2, dict(look, frame="x"))["refused"], "request")
        with self.service.guard:
            self.service.pages[tab].fields[kept[1]]["origin"] = "https://elsewhere.org"
        for missing in (kept[1], "unknown"):
            gone = act(owner, tab, 2, dict(op="reveal", kept=missing))
            self.assertEqual((gone["found"], gone["reason"]), (False, "changed"))
            self.assertNotIn("target", gone)

        # The ninth takes the place of the first.
        peer.call("control", tab=tab, controller="executor", **{"as": owner})
        newer = [act(agent, tab, 3, by_id)["kept"] for _ in range(7)]
        self.assertEqual(list(self.service.pages[tab].fields), [kept[1], *newer])

        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        self.assertTrue(self.maintain("drain", unused=True)["draining"])
        peer, tabs = self.restart()
        generation = tabs[tab]["generation"]
        self.assertNotIn("Street", str(peer.call("catalog")))
        peer.call("control", tab=tab, controller="owner", **{"as": owner})
        self.assertTrue(act(owner, tab, generation + 1, dict(op="reveal", kept=newer[0]))["found"])
        peer.call("close", tab=tab, **{"as": owner})
        other = self.open(peer, self.agent(peer))
        peer.call("control", tab=other, controller="owner", **{"as": owner})
        self.assertFalse(act(owner, other, 2, dict(op="reveal", kept=newer[0]))["found"])

    def test_open_again_keeps_fields(self):
        """Kept fields must follow an expired or lost tab to the one that opens its address again, and go with a tab that somebody closes."""
        owner = {"role": "owner", "peer": "phone"}
        path = self.state / "tabs"

        def again(peer, tab):
            opened = peer.call("reopen", tab=tab, **{"as": owner})["record"]
            peer.call("control", tab=opened["tab"], controller="owner", **{"as": owner})
            look = lambda kept: self.act(peer, owner, opened["tab"], opened["generation"] + 1, dict(op="reveal", kept=kept))
            return opened["tab"], lambda kept: peer.wait(look(kept))["found"]

        self.stop(self.service)
        with patch.object(service, "UNUSED_SECONDS", 0.6):
            self.start()
            peer = self.peer()
            peer.hello()
            agent = self.agent(peer)
            expired, closed = self.open(peer, agent), self.open(peer, agent)
            keep = lambda tab: peer.wait(self.act(peer, agent, tab, 1, dict(op="keep", id=1, rev=1, y=0)))["kept"]
            kept, gone = keep(expired), keep(closed)
            self.assertIn(gone, path.read_text())
            peer.call("close", tab=closed, **{"as": owner})
            self.assertNotIn(gone, path.read_text())
            time.sleep(1.5)
            self.assertEqual(peer.call("catalog")["catalog"]["tabs"], [])
            tab, found = again(peer, expired)
            self.assertEqual((found(kept), found(gone)), (True, False))
            self.assertNotIn("Street", str(peer.call("catalog")))
        peer, _ = self.restart()
        tab, found = again(peer, tab)
        self.assertTrue(found(kept))

        # An earlier worker saved no fields, and a damaged entry costs only itself.
        self.stop(self.service)
        saved = json.loads(path.read_text())
        old = {k: v for k, v in saved[tab].items() if k != "fields"}
        path.write_text(json.dumps({tab: old, "bad": dict(old, fields=[1])}))
        peer, _ = self.restart()
        self.assertEqual(peer.call("reopen", tab="bad", **{"as": owner})["refused"], "expired")
        _, found = again(peer, tab)
        self.assertFalse(found(kept))

    def test_reveal_measures_again(self):
        """A place measured in another document or shape than the picture shows must never reach the person, and a refusal is not a success."""
        peer = self.peer()
        peer.hello()
        agent, owner = self.agent(peer), {"role": "owner", "peer": "phone"}
        tab = self.open(peer, agent)
        kept = peer.wait(self.act(peer, agent, tab, 1, dict(op="keep", kind="code")))["kept"]
        peer.call("control", tab=tab, controller="owner", **{"as": owner})
        layout = self.service.browser.layout
        self.addCleanup(setattr, layout, "shape", layout.shape)
        pictures = []

        def perform(page, key, q, **_):
            meta = {"rev": 1, "y": 0, "url": "https://example.org/", "title": ""}
            if not q.get("metadataOnly"):
                change = pictures.pop(0)
                layout.shape += change.pop("shape", 0)
                meta |= change
            return meta, b"pixels"

        def reveal(*expected):
            pictures[:] = expected
            reply = peer.wait(self.act(peer, owner, tab, 2, dict(op="reveal", kept=kept)))
            self.assertEqual(pictures, [])
            return reply

        gecko = lambda page: SimpleNamespace(reveal=lambda *_: {"id": 7, "box": [1, 2, 3, 4], "y": 0})
        with patch.object(self.service, "perform", perform), patch.object(Document, "gecko", property(gecko)):
            self.assertEqual(reveal({})["target"], 7)
            for change in (dict(rev=2), dict(shape=1), dict(y=300), dict(refused="moved")):
                again = reveal(dict(change), {})
                self.assertEqual((again["found"], again["target"], again["data"]), (True, 7, b"pixels"), change)
            for change in (dict(rev=2), dict(shape=1), dict(y=300)):
                gone = reveal(dict(change), dict(change))
                self.assertEqual((gone["found"], gone["reason"], gone["data"]), (False, "changed", b""), change)
            refused = reveal(dict(refused="render"), dict(refused="render"))
            self.assertEqual((refused["refused"], refused["outcome"]), ("render", "refused"))
            self.assertNotIn("found", refused)
            # The page asks something once it scrolls.
            questions = [None, {"id": 1}, {"id": 1}]
            with patch.object(self.service.browser, "dialog", lambda: questions.pop(0)):
                asked = reveal(dict(rev=2))
            self.assertEqual((asked["refused"], asked["outcome"]), ("dialog", "refused"))

    def test_returned(self):
        """The record must say for which request a page was handed back, from the hand-back itself until another one, also after an update."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        peer = self.peer()
        self.assertTrue(peer.hello()["returns"])
        agent = self.agent(peer)
        owner, other = ({"role": "owner", "peer": name} for name in ("phone", "laptop"))
        tab, plain = self.open(peer, agent), self.open(peer, agent)

        def control(controller, who=owner, **params):
            return peer.call("control", tab=tab, controller=controller, **{"as": who}, **params)

        def record(tab=tab):
            return next(t for t in peer.call("catalog")["catalog"]["tabs"] if t["tab"] == tab)

        control("owner")
        self.assertNotIn("returned", control("executor")["record"])
        # Only a hand-back answers a request, and only with a proper name.
        generation = control("owner")["record"]["generation"]
        for bad in ("", "x" * 129, 7, None):
            self.assertEqual(control("executor", request=bad)["refused"], "request", bad)
        self.assertEqual(control("owner", request="r1")["refused"], "request")
        self.assertEqual(control("executor", who=agent, request="r1")["refused"], "request")
        # Another device, or a view that is out of date.
        self.assertEqual(control("executor", who=other, request="r1")["refused"], "controller")
        self.assertEqual(control("executor", request="r1", generation=generation - 1)["refused"], "controller")
        self.assertNotIn("returned", record())
        self.assertEqual(record()["generation"], generation)

        longest = "r" * 128
        back = control("executor", request=longest, ref="phone:1")
        self.assertEqual((back["outcome"], back["record"]["returned"]), ("done", longest))
        self.assertEqual(back["record"]["controller"], "executor")
        before = record()
        self.assertEqual(before["returned"], longest)
        self.assertEqual(control("executor", request=longest, ref="phone:1")["refused"], "duplicate")
        self.assertEqual(control("executor", request=longest)["refused"], "controller")
        self.assertEqual({**record(), "idle": 0}, {**before, "idle": 0})
        seen = peer.wait(self.act(peer, agent, tab, None, {"op": "inspect"}))
        self.assertEqual(seen["record"]["returned"], longest)

        self.assertEqual(control("owner")["record"]["returned"], longest)
        self.assertEqual(control("executor")["record"]["returned"], longest)
        control("owner", private=True)
        self.assertEqual(control("executor", request="r2")["record"]["returned"], "r2")
        self.assertNotIn("returned", record(plain))

        def update(change=lambda saved: None):
            nonlocal peer
            peer.call("run", peer="host", environment="env", thread="t1", run=None)
            self.assertTrue(self.maintain("drain", unused=True)["draining"])
            self.stop(self.service)
            self.service.shutdown()
            self.service.server_close()
            path = self.state / "kept"
            saved = json.loads(path.read_text())
            change(saved["tabs"])
            path.write_text(json.dumps(saved))
            self.start()
            peer = self.peer()
            peer.hello()

        update()
        self.assertEqual(record()["returned"], "r2")
        self.assertNotIn("returned", record(plain))
        # An earlier worker wrote no such key.
        update(lambda tabs: [item.pop("returned", None) for item in tabs])
        self.assertNotIn("returned", record())
        self.assertNotIn("returned", record(plain))

    def test_replaces(self):
        """A tab opened again must name the lost one for as long as it lives, so a question can follow the person through a chain and an update."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        owner = {"role": "owner", "peer": "phone"}

        def again(peer, lost):
            replies = [peer.call("reopen", tab=lost, **{"as": owner}) for _ in range(2)]
            records = [reply["record"] for reply in replies]
            self.assertEqual([r["replaces"] for r in records], [lost, lost])
            self.assertEqual(records[0]["tab"], records[1]["tab"])
            return records[0]["tab"]

        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        first = peer.call("open", url="https://example.org/", **{"as": agent})
        self.assertNotIn("replaces", first["record"])
        peer, tabs = self.restart()
        self.assertEqual(tabs, {})
        second = again(peer, first["tab"])
        peer, _ = self.restart()
        third = again(peer, second)
        agent = self.agent(peer)
        other = self.open(peer, agent)
        self.assertEqual(peer.wait(self.act(peer, agent, third, 1))["record"]["replaces"], second)

        finish = dict(peer="host", environment="env", thread="t1", run=None)
        peer.call("run", **finish)
        self.assertTrue(self.maintain("drain", unused=True)["draining"])
        peer, tabs = self.restart()
        self.assertEqual(tabs[third]["replaces"], second)
        self.assertNotIn("replaces", tabs[other])
        # The person's app may ask again after the update.
        self.assertEqual(again(peer, second), third)
        tabs = {t["tab"]: t for t in peer.call("catalog")["catalog"]["tabs"]}
        self.assertEqual((set(tabs), tabs[third]["replaces"]), ({third, other}, second))

        # An earlier worker wrote no such key.
        self.assertTrue(self.maintain("drain", unused=True)["draining"])
        path = self.state / "kept"

        def older():
            saved = json.loads(path.read_text())
            self.assertEqual([tab.pop("replaces", None) for tab in saved["tabs"]], [second, None])
            path.write_text(json.dumps(saved))

        _, tabs = self.restart(older)
        self.assertEqual(set(tabs), {third, other})
        self.assertNotIn("replaces", tabs[third])

    def test_restore_preserves_idle_until_real_use(self):
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        with self.service.guard:
            page = self.service.pages[tab]
            page.touched = page.acted = time.monotonic() - 14100
        # Two consecutive updates must not buy the tab another four hours.
        for _ in range(2):
            self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])
            peer, _ = self.restart()
            self.maintain("release")
            for _ in range(100):
                row, = peer.call("catalog", closeUnused=True)["catalog"]["tabs"]
                if row["state"] == "live":
                    break
                time.sleep(0.01)
            self.assertEqual((row["tab"], row["state"]), (tab, "live"))
            self.assertGreaterEqual(row["idle"], 14100)
            self.assertTrue(row["canCloseUnused"])
        peer.wait(self.act(peer, self.agent(peer), tab, None, {"op": "inspect"}))
        row, = peer.call("catalog")["catalog"]["tabs"]
        self.assertLess(row["idle"], 10)

    def test_restore_from_worker_without_last_use(self):
        peer = self.peer()
        peer.hello()
        tab = self.open(peer, self.agent(peer))
        peer.call("run", peer="host", environment="env", thread="t1", run=None)
        self.assertTrue(self.maintain("drain", unused=True, force=True)["draining"])

        def older_format():
            path = self.state / "kept"
            saved = json.loads(path.read_text())
            del saved["tabs"][0]["lastUsed"]
            path.write_text(json.dumps(saved))

        peer, tabs = self.restart(older_format)
        self.assertIn(tab, tabs)
        self.assertLess(tabs[tab]["idle"], 10)
        self.maintain("release")
        self.assertEqual(peer.wait(self.act(peer, self.agent(peer), tab, None, {"op": "inspect"}))["tab"], tab)

    def test_close_unused_rechecks_the_current_page(self):
        peer = self.peer()
        self.assertTrue(peer.hello()["closeUnused"])
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "phone"}
        old, edit, held, recent, settled = [self.open(peer, agent) for _ in range(5)]
        personal = self.personal(peer, owner)["tab"]
        close = lambda tab, who=owner, generation=1: peer.call(
            "closeUnused", tab=tab, generation=generation, **{"as": who}
        )

        def eligible():
            rows = peer.call("catalog", closeUnused=True)["catalog"]["tabs"]
            return {r["tab"] for r in rows if r.get("canCloseUnused")}

        with self.service.guard:
            for t in (old, edit, held, personal):
                self.service.pages[t].touched -= 601
        self.assertFalse(eligible())  # Still working.
        self.assertEqual(close(old)["refused"], "protected")
        end = dict(peer="host", environment="env", thread="t1", run=None)
        peer.call("run", **end)
        self.assertEqual(eligible(), {old, edit, held})
        self.assertFalse(any("canCloseUnused" in row for row in peer.call("catalog")["catalog"]["tabs"]))
        self.assertEqual(close(recent)["refused"], "protected")
        self.assertEqual(close(personal)["refused"], "protected")
        peer.call("control", tab=held, controller="owner", **{"as": owner})
        self.assertEqual(close(held)["refused"], "controller")
        self.assertEqual(close(held, generation=2)["refused"], "protected")
        agent = self.agent(peer)
        peer.wait(self.act(peer, agent, edit, 1, KEY))
        self.assertEqual(close(edit, agent)["refused"], "protected")
        self.assertTrue(close(settled, agent)["closed"])  # No wait on settlement.
        peer.call("run", **end)
        with self.service.guard:
            self.service.pages[edit].touched -= 601
        self.assertEqual(eligible(), {old})
        self.assertEqual(close(edit)["refused"], "protected")
        self.assertTrue(close(old)["closed"])
        self.assertFalse(eligible())

    def test_unused_tabs_close(self):
        """A forgotten page must not hold back updates forever, and a page still in use must survive."""
        self.stop(self.service)
        with patch.object(service, "UNUSED_SECONDS", 0.6):
            self.start()
            peer = self.peer()
            peer.hello()
            agent = self.agent(peer)
            forgotten, used = self.open(peer, agent), self.open(peer, agent)
            inspect = {"op": "inspect"}
            for _ in range(12):
                peer.wait(self.act(peer, agent, used, None, inspect))
                time.sleep(0.1)
            self.assertEqual([t["tab"] for t in peer.call("catalog")["catalog"]["tabs"]], [used])
            self.assertEqual(self.service.calls.count("closed"), 1)
            self.assertEqual(peer.wait(self.act(peer, agent, forgotten, 1))["refused"], "expired")

    def test_held_tabs_stay(self):
        """A page the owner holds or somebody edits must outlive the idle rule, and the owner must get a lost address back once, never the agent."""
        self.stop(self.service)
        with patch.object(service, "UNUSED_SECONDS", 0.6):
            self.start()
            peer = self.peer()
            peer.hello()
            agent = self.agent(peer)
            owner = {"role": "owner", "peer": "phone"}
            read, held, private, hung, sent = (self.open(peer, agent) for _ in range(5))
            peer.call("control", tab=held, controller="owner", **{"as": owner})
            peer.call("control", tab=private, controller="owner", private=True, **{"as": owner})
            # Firefox gives no answer about the first edited page. The second sent its edits.
            self.service.fail[self.service.pages[hung].handle] = BrowserError("script timeout")
            for tab in (hung, sent):
                edited = peer.wait(self.act(peer, agent, tab, 1, KEY))
                self.assertTrue(edited["record"]["edited"])
            time.sleep(1.5)
            tabs = {t["tab"]: t for t in peer.call("catalog")["catalog"]["tabs"]}
            self.assertEqual(set(tabs), {held, private, hung})
            self.assertEqual(self.service.calls.count("recheck"), 3)
            self.assertGreaterEqual(tabs[held]["idle"], 1)
            self.assertNotIn("/page", json.dumps(tabs))

            again = dict(tab=read, **{"as": owner})
            self.assertEqual(peer.call("reopen", tab=read, **{"as": agent})["refused"], "request")
            opened = peer.call("reopen", **again)["record"]
            self.assertEqual((opened["thread"], opened["controller"]), ("t1", "executor"))
            self.assertEqual(peer.call("reopen", **again)["record"]["tab"], opened["tab"])

        # A restart loses every page. A private one comes back private.
        path = self.state / "tabs"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.stop(self.service)
        self.service.shutdown()
        self.service.server_close()
        self.start()
        peer = self.peer()
        peer.hello()
        agent = self.agent(peer)
        back = peer.call("reopen", tab=private, **{"as": owner})["record"]
        self.assertEqual((back["private"], back["owner"]), (True, "phone"))
        self.assertNotEqual(back["tab"], private)
        inspect = {"op": "inspect"}
        self.assertEqual(peer.wait(self.act(peer, agent, back["tab"], None, inspect))["refused"], "private")
        peer.call("close", tab=back["tab"], **{"as": owner})
        for tab in (private, back["tab"]):
            self.assertEqual(peer.call("reopen", tab=tab, **{"as": owner})["refused"], "expired")

    def restart(self, meanwhile=lambda: None):
        self.stop(self.service)
        self.service.shutdown()
        self.service.server_close()
        meanwhile()
        self.start()
        peer = self.peer()
        return peer, {t["tab"]: t for t in peer.hello()["catalog"]["tabs"]}

    def personal(self, peer, who, ref="phone:open", **params):
        return peer.call("personal", url="https://example.org/", ref=ref, **{"as": who}, **params)

    def test_personal(self):
        """A personal page must open once, stay out of every thread and the shared session, and need no agent."""
        peer = self.peer()
        self.assertTrue(peer.hello()["personalTabs"])
        phone, laptop = ({"role": "owner", "peer": p} for p in ("phone", "laptop"))
        peer.call("settings", scope="shared", revision=0, **{"as": phone})
        gate = self.service.hold["go"] = threading.Event()
        first = self.personal(peer, phone)
        tab, record = first["tab"], first["record"]
        self.assertEqual((first["outcome"], record["state"], record["personal"]), ("done", "opening", True))
        shape = dict(peer="@personal", environment="personal", controller="owner", owner="phone", private=False)
        self.assertEqual({k: record[k] for k in shape}, shape)
        self.assertEqual((record["partition"], record["generation"]), ("thread", 1))

        # The broker goes away while the page loads. The same request finds the same page.
        self.assertTrue(self.service.running.wait(5))
        peer = self.peer()
        peer.hello(wait=False)
        gate.set()
        (listed,) = peer.welcome()["catalog"]["tabs"]
        self.assertEqual((listed["tab"], listed["state"]), (tab, "live"))
        again = self.personal(peer, phone)
        self.assertEqual((again["tab"], again["outcome"]), (tab, "done"))
        self.assertNotIn("refused", again)
        other = self.personal(peer, phone, "phone:second")["record"]
        self.assertNotEqual(other["thread"], record["thread"])

        # No agent can name it, and there is nobody to hand it back to.
        agent = self.agent(peer)
        pretend = dict(agent, peer="@personal", environment="personal", thread=record["thread"])
        inspect = {"op": "inspect"}
        self.assertEqual(peer.wait(self.act(peer, agent, tab, None, inspect))["refused"], "expired")
        self.assertEqual(peer.wait(self.act(peer, pretend, tab, None, inspect))["refused"], "request")
        run = dict(peer="@personal", environment="personal", thread=record["thread"], run="r")
        self.assertEqual(peer.call("run", **run)["refused"], "request")
        self.assertEqual(self.personal(peer, agent, "x")["refused"], "request")
        back = peer.call("control", tab=tab, controller="executor", generation=1, **{"as": phone})
        self.assertEqual((back["refused"], back["record"]["generation"]), ("unbound", 1))
        # Its login never moves to the session that agents share.
        self.assertEqual(peer.call("stay", tab=tab, generation=1, **{"as": phone})["refused"], "protected")

        # A private sign-in ends without a handback, but only for its holder.
        control = lambda who, **q: peer.call("control", tab=tab, controller="owner", **q, **{"as": who})["record"]
        self.assertTrue(control(phone, private=True)["private"])
        self.assertTrue(control(phone)["private"])
        self.assertTrue(control(laptop, private=False)["private"])
        self.assertFalse(control(laptop, private=False)["private"])

        peer.call("close", tab=tab, **{"as": phone})
        closed = self.personal(peer, phone)
        self.assertEqual((closed["refused"], closed["outcome"]["disposition"]), ("duplicate", "done"))
        self.assertEqual(self.service.calls.count("go"), 2)

    def test_invite(self):
        """An invitation must show one page to one thread without giving control, and ending it must stop that agent at once in the same document."""
        peer = self.peer()
        peer.hello()
        phone, laptop = ({"role": "owner", "peer": p} for p in ("phone", "laptop"))
        agent, other = self.agent(peer), self.agent(peer, "t2")
        opened = self.personal(peer, phone)
        tab, home_thread = opened["tab"], opened["record"]["thread"]
        inspect = {"op": "inspect"}
        thread = lambda t: dict(peer="host", environment="env", thread=t)

        def invite(who, generation, target, **q):
            return peer.call("invite", tab=tab, generation=generation, target=target, **q, **{"as": who})

        self.assertEqual(peer.wait(self.act(peer, phone, tab, 1))["outcome"], "done")
        self.assertEqual(invite(agent, 1, thread("t1"))["refused"], "request")
        self.assertEqual(invite(phone, 1, dict(thread("t1"), peer="@personal"))["refused"], "request")
        self.assertEqual(invite(laptop, 1, thread("t1"))["refused"], "controller")
        peer.call("control", tab=tab, controller="owner", private=True, **{"as": phone})
        self.assertEqual(invite(phone, 2, thread("t1"))["refused"], "private")
        peer.call("control", tab=tab, controller="owner", private=False, **{"as": phone})
        self.assertEqual(invite(phone, 2, thread("t1"))["refused"], "controller")

        record = invite(phone, 3, thread("t1"), ref="phone:invite")["record"]
        invited = dict(thread("t1"), personal=True, controller="owner", owner="phone", generation=4)
        self.assertEqual({k: record[k] for k in invited}, invited)
        self.assertEqual(invite(phone, 3, thread("t1"), ref="phone:invite")["refused"], "duplicate")
        self.assertNotIn("refused", peer.wait(self.act(peer, agent, tab, None, inspect)))
        self.assertEqual(peer.wait(self.act(peer, agent, tab, 4))["refused"], "controller")
        self.assertEqual(peer.wait(self.act(peer, other, tab, None, inspect))["refused"], "expired")

        back = peer.call("control", tab=tab, controller="executor", generation=4, request="q1", **{"as": phone})
        self.assertEqual((back["record"]["controller"], back["record"]["returned"]), ("executor", "q1"))
        self.assertEqual(peer.call("close", tab=tab, generation=5, **{"as": agent})["refused"], "protected")
        self.assertEqual(invite(phone, 5, thread("t2"))["refused"], "controller")  # The agent holds it now.

        # Another device ends it while one click runs and one waits.
        self.service.running.clear()
        gate = self.service.hold["point"] = threading.Event()
        running = self.act(peer, agent, tab, 5)
        self.assertTrue(self.service.running.wait(5))
        queued = self.act(peer, agent, tab, 5, KEY)
        reading = self.act(peer, agent, tab, None, inspect)
        self.assertEqual(invite(laptop, 4, None)["refused"], "controller")
        ending = peer.send("invite", tab=tab, generation=5, target=None, **{"as": laptop})
        for rid in (queued, reading):
            late = peer.wait(rid)
            self.assertEqual((late["refused"], "record" in late), ("expired", False))
        gate.set()
        late = peer.wait(running)
        self.assertEqual((late["outcome"], late["refused"]), ("done", "controller"))
        self.assertFalse({"record", "url", "title"} & late.keys())
        record = peer.wait(ending)["record"]
        home = dict(peer="@personal", environment="personal", thread=home_thread, controller="owner", owner="laptop")
        self.assertEqual({k: record[k] for k in home}, home)
        self.assertNotIn("returned", record)
        self.assertEqual(peer.wait(self.act(peer, agent, tab, None, inspect))["refused"], "expired")
        self.assertEqual(peer.wait(self.act(peer, laptop, tab, 6))["outcome"], "done")

        # An invitation can also move to another thread or end without changing the holder.
        invite(laptop, 6, thread("t1"))
        self.assertEqual(invite(laptop, 7, thread("t2"))["record"]["thread"], "t2")
        self.assertEqual(peer.wait(self.act(peer, agent, tab, None, inspect))["refused"], "expired")
        self.assertNotIn("refused", peer.wait(self.act(peer, other, tab, None, inspect)))
        self.assertEqual(invite(phone, 8, None)["record"]["owner"], "laptop")
        # The whole time it was one document in one container.
        self.assertEqual(self.service.containers, [("@personal", "personal", home_thread)])
        mine = self.open(peer, agent)
        no = peer.call("invite", tab=mine, generation=1, target=None, **{"as": phone})
        self.assertEqual(no["refused"], "protected")

    def test_personal_after_update(self):
        """An unused personal page must not hold back an update, a private or edited one must, and a lost one must come back to the person alone."""
        self.enterContext(patch.object(service, "QUIET_SECONDS", 0))
        peer = self.peer()
        peer.hello()
        phone = {"role": "owner", "peer": "phone"}
        plain, lent = (self.personal(peer, phone, f"phone:{n}")["tab"] for n in range(2))
        inspect, target = {"op": "inspect"}, dict(peer="host", environment="env", thread="t1")
        peer.call("invite", tab=lent, generation=1, target=target, **{"as": phone})
        peer.call("control", tab=lent, controller="executor", generation=2, **{"as": phone})
        hold = lambda: self.maintain("drain", unused=True)["draining"]
        peer.call("control", tab=plain, controller="owner", private=True, **{"as": phone})
        self.assertFalse(hold())
        peer.call("control", tab=plain, controller="owner", private=False, **{"as": phone})
        self.assertTrue(peer.wait(self.act(peer, phone, plain, 3, KEY))["record"]["edited"])
        self.assertFalse(hold())
        with self.service.guard:
            self.service.pages[plain].draft = self.service.records[plain]["edited"] = False
        self.agent(peer)
        self.assertFalse(hold())  # The run of the invited thread may use its page.
        peer.call("run", **target, run=None)
        self.assertTrue(hold())

        # An earlier worker reads the same files and must find no thread in them.
        def earlier():
            saved = json.loads((self.state / "kept").read_text())["tabs"]
            saved += json.loads((self.state / "tabs").read_text()).values()
            self.assertEqual([t["peer"] for t in saved], ["@personal"] * 4)

        peer, tabs = self.restart(earlier)
        own = dict(peer="@personal", controller="owner", owner="phone", personal=True, private=False)
        self.assertEqual({k: tabs[plain][k] for k in own}, own)
        held = dict(target, controller="executor", owner=None, personal=True)
        self.assertEqual({k: tabs[lent][k] for k in held}, held)
        self.maintain("release")
        self.assertEqual(self.service.calls, [])  # It loads once somebody looks.
        agent = self.agent(peer)
        self.assertEqual(peer.wait(self.act(peer, agent, plain, None, inspect))["refused"], "expired")
        self.assertEqual(peer.wait(self.act(peer, agent, lent, tabs[lent]["generation"]))["outcome"], "done")
        self.assertEqual(self.service.calls, ["go", "point"])
        self.assertEqual(self.service.containers[0][0], "@personal")

        # An earlier worker in between drops what it does not know, but no page.
        peer.call("run", **target, run=None)
        self.assertTrue(hold())

        def older():
            path = self.state / "kept"
            saved = json.loads(path.read_text())
            for item in saved["tabs"]:
                del item["personal"]
            path.write_text(json.dumps(saved))

        peer, tabs = self.restart(older)
        self.assertEqual({(t["peer"], t["controller"], t["owner"]) for t in tabs.values()}, {("@personal", "owner", None)})
        self.assertEqual(set(tabs), {plain, lent})

        # A crash ends the invitation. The new page belongs to whoever opens it.
        peer, tabs = self.restart()
        self.assertEqual(tabs, {})
        back = peer.call("reopen", tab=lent, **{"as": phone})["record"]
        self.assertEqual({k: back[k] for k in own}, own)
        agent = self.agent(peer)
        self.assertEqual(peer.wait(self.act(peer, agent, back["tab"], None, inspect))["refused"], "expired")

    def test_firefox_does_not_start(self):
        """A failed start must cost neither the worker nor the address of a page, and the next use must try again."""
        self.stop(self.service)
        self.service = Scripted(self.state, lazy=True)
        threading.Thread(target=self.service.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.service.shutdown)
        self.addCleanup(self.stop, self.service)
        peer = self.peer()
        self.assertEqual(peer.hello()["catalog"]["tabs"], [])
        agent, phone = self.agent(peer), {"role": "owner", "peer": "phone"}
        blank = peer.call("open", **{"as": agent})["tab"]
        self.assertEqual(self.maintain("status")["liveTabs"], 1)
        peer.call("close", tab=blank, generation=1, **{"as": agent})
        self.assertIsNone(self.service.browser)

        launch = self.service.launch
        self.service.launch = Mock(side_effect=BrowserError("Firefox did not start"))
        failed = peer.call("open", url="https://example.org/", **{"as": agent})
        self.assertEqual((failed["refused"], failed["outcome"]), ("render", "refused"))
        self.assertFalse(self.service.failed)

        self.service.launch = launch
        tab = self.personal(peer, phone)["tab"]
        peer.wait(self.act(peer, phone, tab, 1, {"op": "inspect"}))
        with self.service.lock:
            page = self.service.pages[tab]
            page.handle = page.tab = None
            page.asleep = "https://example.org/kept"
            self.service.quit()
        self.service.launch = Mock(side_effect=OSError())
        peer.wait(self.act(peer, phone, tab, 1, {"op": "inspect"}))
        self.assertEqual(page.asleep, "https://example.org/kept")
        self.service.launch = launch
        self.assertNotIn("refused", peer.wait(self.act(peer, phone, tab, 1, {"op": "inspect"})))
        self.assertTrue(page.handle)

    def test_personal_sleeps(self):
        """A forgotten personal page must free Firefox but stay in the list and load on its next use. A private one stays."""
        self.stop(self.service)
        with patch.object(service, "UNUSED_SECONDS", 0.6):
            self.start()
            peer = self.peer()
            peer.hello()
            phone = {"role": "owner", "peer": "phone"}
            tab, private = (self.personal(peer, phone, f"phone:{n}")["tab"] for n in range(2))
            peer.call("control", tab=private, controller="owner", private=True, **{"as": phone})
            time.sleep(1.2)
            tabs = {t["tab"]: t for t in peer.call("catalog")["catalog"]["tabs"]}
            self.assertEqual(set(tabs), {tab, private})
            self.assertEqual((tabs[tab]["state"], tabs[tab]["title"]), ("live", "Fixture"))
            self.assertEqual(self.service.calls, ["go", "go", "leave", "closed"])
            self.assertIsNone(self.service.pages[tab].handle)
            shown = peer.wait(self.act(peer, phone, tab, None, dict(op="attach")))
            self.assertEqual((shown["title"], shown["data"]), ("Fixture", b"pixels"))
            self.assertEqual(self.service.calls[4:], ["go", "attach"])

    def test_settings(self):
        """A stale profile edit must not overwrite a newer choice, and open tabs keep their storage partition."""
        self.stop(self.service)
        self.service.shutdown()
        self.service.server_close()
        (self.state / "new-tabs").write_text("shared")
        self.start()
        peer = self.peer()
        self.assertEqual(
            peer.hello()["settings"],
            {"scope": "shared", "revision": 0, "languages": [], "timeZone": None},
        )
        agent = self.agent(peer)
        owner = {"role": "owner", "peer": "phone"}
        first = self.open(peer, agent)
        changed = peer.call("settings", scope="thread", revision=0, **{"as": owner})
        self.assertEqual(
            changed["settings"],
            {"scope": "thread", "revision": 1, "languages": [], "timeZone": None},
        )
        stale = peer.call("settings", scope="shared", revision=0, **{"as": owner})
        self.assertEqual((stale["refused"], stale["settings"]["scope"]), ("stale", "thread"))
        self.assertEqual(
            peer.call("settings", scope="shared", revision=1, **{"as": agent})["refused"], "request"
        )
        second = self.open(peer, agent)
        partitions = {r["tab"]: r["partition"] for r in peer.call("catalog")["catalog"]["tabs"]}
        self.assertEqual(partitions, {first: "shared", second: "thread"})
        self.assertEqual(home.load_settings(self.state / "new-tabs"), ("thread", 1, home.locale({})))


if __name__ == "__main__":
    unittest.main()
