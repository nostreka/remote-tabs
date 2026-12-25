# SPDX-License-Identifier: MPL-2.0
"""The Gecko integration. Scripts are fixed, caller input travels only as arguments."""

import itertools
import json
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .browser import BrowserError
from .pixels import Photo
from .protocol import address

HERE = Path(__file__).parent
CONTROLS = "\n".join((HERE / f).read_text() for f in ("map.js", "text.js", "login.js", "menu.js", "grab.js", "kept.js", "controls.js"))
# Only an explicit cache miss can install the script and run the operation.
# An interrupted navigation can yield null after dispatching a click.
CALL = """if (!this.remoteTabs || this.state?.doc !== document) return false;
    return Promise.resolve(this.remoteTabs(arguments[0])).then(result => JSON.stringify(result));"""
SNAPSHOT = (HERE / "capture.js").read_text()
FRAME = "return this.state?.doc === document ? this.remoteFrame(...arguments) : null"
# How long a finished picture waits for the photos that belong to it.
PHOTO_SECONDS = 0.15
EXPECT = """const photos = this.photos
    if (photos) photos.answer = new Promise(resolve => { photos.take = resolve })
    return photos ? ++photos.turn : 0"""
COLLECT = """const [start, end, patience, done] = arguments
    const late = new Promise(resolve => w.setTimeout(resolve, patience))
    Promise.race([this.photos.answer, late]).then(photos => {
      this.photos.turn++
      let at = start
      const found = []
      for (const { place, file, pixels } of photos ?? []) {
        const size = at + file.byteLength + pixels.byteLength
        if (size > end) break
        for (const part of [file, pixels]) {
          this.shared(new w.Uint8Array(part), at)
          at += part.byteLength
        }
        found.push([...place, file.byteLength])
      }
      done(found)
    }).catch(() => done([]))"""
DOCUMENT = "return [document.documentURI, window.windowGlobalChild.innerWindowId]"
# Each child sandbox gets its own range of safe integer node and option IDs.
# A replacement at the same position must never inherit its predecessor's refs.
FRAME_IDS = itertools.count(1)
FRAME_BASE = 2**32
# A page with more frames than this could hide a second field that fits.
SOUGHT_FRAMES = 64
# Firefox works for one tab at a time. No page may hold up the others for longer.
SOUGHT_SECONDS = 1


def translate(frame, box):
    x, v, w, h = box
    return [
        frame["x"] + x * frame["sx"],
        frame["v"] + v * frame["sy"],
        w * frame["sx"],
        h * frame["sy"],
    ]


def outward(frame, result):
    """Give an answer from inside a frame the coordinates around it."""
    for key in ("focus", "hit", "rich"):
        if (item := result.get(key)) and item.get("box"):
            item["box"] = translate(frame, item["box"])
    if "rects" in result:
        result["rects"] = [translate(frame, box) for box in result["rects"]]


def geometry(state, child, frame):
    left, top, right, bottom = frame["clip"]
    state["drags"].extend([*translate(frame, box), area] for *box, area in child["drags"])
    for key, limit in (("boxes", 1500), ("scrolls", 24)):
        for target, x, v, w, h, *flags in child[key]:
            if len(state[key]) >= limit:
                break
            l, t = max(x, left), max(v, top)
            w, h = min(x + w, right) - l, min(v + h, bottom) - t
            if w > 0 and h > 0:
                box = translate(frame, (l, t, w, h))
                state[key].append([target, *box, *flags[:-1], frame["panel"]])
    if pointer := child.get("pointer"):
        if pointer.get("box"):
            pointer["box"] = translate(frame, pointer["box"])
        state["pointer"] = dict(pointer, x=state["pointer"]["x"], v=state["pointer"]["v"])
    state["editors"].extend(child["editors"])
    if (login := child.get("login")) and not (state.get("login") or {}).get("sure"):
        state["login"] = login
    if rich := child.get("rich"):
        rich["box"] = translate(frame, rich["box"])
        state["rich"] = rich
    if field := child.get("field"):
        field["box"] = translate(frame, field["box"])
        state["field"] = field


class Gecko:
    def __init__(self, browser):
        self.b = browser
        self.routes = {}
        self.points = {}
        self.pointer = None
        # What frames from other sites had painted before the last capture,
        # which can also be a strip or fail.
        self.framed = 0
        # The frames around the document that got the press, from the outside in.
        self.grabbed = ()

    def run(self, op, **params):
        args = dict(op=op, **params)
        if op in ("hover", "point"):
            self.pointer = {k: params[k] for k in ("rev", "x", "v")}
        elif op == "mouseDrag":
            self.pointer = None
        elif op == "grab":
            self.pointer = None
            if params["step"] != "start":
                return self.follow(args)
            self.grabbed = ()
        elif op == "leave":
            if self.pointer and self.pointer["rev"] == params["rev"] and self.routes:
                args.update(self.pointer)
                self.pointer = None
                return self.frame_action(args)
            self.pointer = None
        elif op == "map" and self.pointer and "top" not in params:
            args["pointer"] = self.pointer
        if params.get("id", 0) >= FRAME_BASE or (
            self.routes and op in ("hover", "drag", "range", "grab", "drop", "menu", "image") and "id" not in params
        ):
            return self.frame_action(args)
        state = self.content(args)
        if "frames" in state:
            # A remote frame can paint without repainting its parent. Its new
            # map may postdate the pixels, so compare picks with the paint
            # observed in the last map, before this capture started.
            self.previous_paints = {
                rev: frame["childPaint"] for route in self.routes.values() for frame, rev, _ in route
            }
            self.routes = {}
            self.remaining = 12
            self.wanted = params.get("wanted")
            self.project(state, params.get("privateInput", False))
            # Key and edit commands carry no coordinates. Keep a visible
            # point for rechecking the embedding at each level.
            self.points = {
                target: (x + w / 2, v + h / 2)
                for target, x, v, w, h, *_ in state["boxes"] + state["scrolls"]
                if target >= FRAME_BASE
            }
            for item in state.get("controls", []):
                if item["id"] >= FRAME_BASE:
                    self.points[item["id"]] = (item["x"], item["v"])
            if pointer := state.get("pointer"):
                if pointer.get("id", 0) >= FRAME_BASE:
                    self.points[pointer["id"]] = (pointer["x"], pointer["v"])
        return state

    def content(self, args):
        if self.b.uploads:
            args["uploads"] = True
        reply = self.b.content(CALL, args)
        if reply is False:
            if args.get("embedded"):
                return {"refused": "changed"}
            if "clip" in args or args.get("depth"):
                args["base"] = next(FRAME_IDS) * FRAME_BASE
            reply = self.b.content(CONTROLS, args)
        if not reply or reply == "null":
            raise BrowserError("changed")
        return json.loads(reply)

    def login(self, q):
        """Fill the described fields. They all belong to one document."""
        route = ()
        if (target := q["values"][0]["id"]) >= FRAME_BASE:
            route = self.routes.get(target // FRAME_BASE)
            if not route:
                return {"refused": "changed"}
        with ExitStack() as stack:
            for frame, rev, _ in route:
                if not stack.enter_context(self.inside(frame)):
                    return {"refused": "changed"}
                q = dict(q, rev=rev, embedded=True)
            return self.content(q)

    def keep(self, q, kept, live):
        """Remember a control of the current view. The description is for this worker alone."""
        target = q["id"]
        route = self.routes.get(target // FRAME_BASE) if target >= FRAME_BASE else ()
        if route is None:
            return {"refused": "moved"}
        args = dict(op="keep", kept=kept, live=live)
        here = dict(rev=q["rev"], y=q["y"])
        sites = []
        with ExitStack() as stack:
            for frame, rev, y in route:
                step = self.content(dict(args, **here, frame=frame["id"]))
                if "refused" in step:
                    return step
                sites.append(step["site"])
                if not stack.enter_context(self.inside(frame)):
                    return {"refused": "changed"}
                here = dict(rev=rev, y=y)
            result = self.content(dict(args, **here, id=target, embedded=bool(route)))
        if "refused" in result:
            return result
        # The site of every frame around the field, without the page itself.
        field = {"details": result["details"], "frames": [*sites, result["site"]][1:]}
        # Two of a kind stay two of a kind, even if one is gone later.
        if len(self.search(dict(kept="", field=field, live=live), q["rev"]) or ()) != 1:
            field["details"] = None
        return {"field": field}

    def search(self, q, rev):
        """The way to every field that fits, at most two. None if that is uncertain."""
        until = time.monotonic() + SOUGHT_SECONDS
        found = []
        left = SOUGHT_FRAMES

        def seek(rev, route=()):
            nonlocal left
            ms = 1000 * (until - time.monotonic())
            if ms <= 0:
                raise BrowserError("changed")
            here = self.content(dict(q, op="seek", rev=rev, depth=len(route), left=left, ms=ms))
            if "count" not in here:
                raise BrowserError("changed")
            found.extend([route] * here["count"])
            left -= len(here["frames"])
            for frame in here["frames"]:
                if len(found) > 1:
                    return
                with self.inside(frame) as entered:
                    if not entered:
                        raise BrowserError("changed")
                    if child := self.document():
                        seek(child, (*route, (frame, child)))

        return found if self.certain(seek, rev) else None

    @staticmethod
    def certain(work, *args):
        """Whether the page stood still meanwhile."""
        try:
            work(*args)
            return True
        except BrowserError as exc:
            if exc.args[0] not in ("changed", "no such frame", "stale element reference"):
                raise
            return False

    def reveal(self, kept, field, live, rev, still=False):
        """Scroll to the one field that fits and measure it. None if that is not certain."""
        q = dict(kept=kept, field=field, live=live, still=still)
        found = self.search(q, rev)
        if not found or len(found) > 1:
            return None
        spot = {}

        def show(rev, route):
            if not route:
                return self.content(dict(q, op="show", rev=rev))
            (frame, child), *rest = route
            with self.inside(frame) as entered:
                inner = show(child, rest) if entered else {}
            if "box" not in inner:
                return inner
            outer = self.content(dict(q, op="show", rev=rev, within=frame["id"], box=inner["box"]))
            return dict(outer, id=inner["id"])

        self.certain(lambda: spot.update(show(rev, found[0])))
        return {k: spot[k] for k in ("id", "box", "y")} if "box" in spot else None

    def document(self):
        """The ID of the document in this frame, or None if nobody may see it."""
        document = self.b.content(DOCUMENT)
        if not document:
            raise BrowserError("changed")  # The frame is still loading. Its paint brings it back.
        url, rev = document
        if url not in ("about:blank", "about:srcdoc"):
            try:
                address(url)
            except ValueError:
                return None
        return rev

    @contextmanager
    def inside(self, frame, points=None, *, held=False):
        element = self.b.content(FRAME, frame, points, "held" if held else True)
        if not element:
            yield False
            return
        self.b.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
        try:
            yield True
        finally:
            self.b.driver("WebDriver:SwitchToParentFrame")

    def project(self, state, private_input, route=()):
        controls = state.get("controls")
        options = state.pop("optionsLeft", None)
        for frame in state.pop("frames"):
            if len(route) >= 4 or not self.remaining:
                break
            self.remaining -= 1
            try:
                with self.inside(frame) as entered:
                    if not entered:
                        continue
                    # Check the real document URI before installing the sandbox.
                    # An internal Firefox error page can retain the requested URL.
                    rev = self.document()
                    if not rev:
                        continue
                    child = self.content(
                        {
                            "op": "map",
                            "thread": controls is not None,
                            "privateInput": private_input,
                            "clip": frame["clip"],
                            "pointer": frame.get("pointer"),
                            "options": options,
                            "wanted": self.wanted,
                            "context": frame["id"],
                            "rev": rev,
                        }
                    )
                    frame["childPaint"] = child["paint"]
                    path = (*route, (frame, child["rev"], child["y"]))
                    self.routes[child["base"] // FRAME_BASE] = path
                    options = self.project(child, private_input, path)
            except BrowserError as exc:
                if exc.args[0] in ("changed", "no such frame", "stale element reference"):
                    continue
                raise
            geometry(state, child, frame)
            if controls is None:
                continue
            if child.get("found"):
                state["found"] = True
            items = child["controls"] + child["text"]
            points = [
                [round(frame["x"] + c["x"] * frame["sx"]), round(frame["v"] + c["v"] * frame["sy"])]
                for c in items
            ]
            visible = self.b.content(FRAME, frame, points, False)
            if not visible:
                continue
            for item, point, shown in zip(items, points, visible):
                if not shown:
                    continue
                if "text" in item:
                    if route:
                        state["text"].append({"x": point[0], "v": point[1], "text": item["text"]})
                    elif len(state["text"]) < 12000:
                        state["text"] = (state["text"] + " " + item["text"])[:12000].lstrip()
                else:
                    item["x"], item["v"] = point
                    controls.append(item)
        if controls is not None:
            primary = sorted((c for c in controls if not c.get("unnamed")), key=lambda c: (c["v"], c["x"]))[:130]
            room = max(0, 130 - len(primary))
            extra = sorted((c for c in controls if c.get("unnamed")), key=lambda c: (c["v"], c["x"]))[:room]
            merged = sorted(primary + extra, key=lambda c: (c["v"], c["x"]))
            if not route:
                for item in merged:
                    if item.pop("unnamed", None):
                        item["name"] = f'{item["name"]} ({item["x"]}, {item["v"]})'
            state["controls"] = merged
        return options

    def frame_action(self, q):
        target = q.get("id")
        route = ()
        if target:
            route = self.routes.get(target // FRAME_BASE)
            if not route or target not in self.points or q["op"] not in (
                "point", "mouseDrag", "hover", "select", "edit", "paste", "insert", "key", "wheel"
            ):
                return {"refused": "moved"}
            if "x" not in q:
                q = dict(q, x=self.points[target][0], v=self.points[target][1])

        def dispatch(q, depth=0):
            # A viewer can hover or start a selection anywhere. Only descend
            # through a mapped frame that still owns the actual pointer.
            if not target:
                steps = (r[-1] for r in self.routes.values() if r[-1][0]["rev"] == q["rev"])
            elif depth < len(route):
                steps = [route[depth]]
            else:
                return self.content(q)
            points = [[q["x"], q["v"]]]
            if "endX" in q:
                points.append([q["endX"], q["endY"]])
            for frame, rev, y in steps:
                if q["rev"] != frame["rev"] or q.get("y", frame["y"]) != frame["y"]:
                    return {"refused": "changed"}
                local = [
                    ((x - frame["x"]) / frame["sx"], (v - frame["v"]) / frame["sy"])
                    for x, v in points
                ]
                l, t, right, bottom = frame["clip"]
                # A drag can leave the frame in which it began.
                ends = 1 if q["op"] == "grab" else 2
                if not all(l <= x < right and t <= v < bottom for x, v in local[:ends]):
                    continue
                with self.inside(frame, points[:ends]) as entered:
                    if not entered:
                        continue
                    x, v = local[0]
                    child = dict(q, rev=rev, y=y, x=x, v=v, embedded=True)
                    if q.get("describe"):
                        child.update(paint=self.previous_paints.get(rev), clip=frame["clip"], context=frame["id"])
                    if len(local) == 2:
                        child["endX"], child["endY"] = local[1]
                    try:
                        result = dispatch(child, depth + 1)
                    except BrowserError as exc:
                        # A click or key in a dialog frame can remove that frame at once.
                        if exc.args[0] != "changed" or q["op"] not in ("point", "key"):
                            raise
                        result = {}
                # An untouched frame says nothing about the page around it.
                if result.pop("draft", None):
                    result["draft"] = "frame"
                if item := result.get("description"):
                    item["box"] = translate(frame, item["box"])
                    parent = self.b.content(FRAME, frame, points, False, item["box"], q["paint"])
                    if not parent or parent.get("refused"):
                        return {"refused": parent["refused"] if parent else "moved"}
                    item["frames"].insert(0, parent["selector"])
                    item["redacted"] |= parent["redacted"]
                outward(frame, result)
                if q["op"] == "grab":
                    self.grabbed = (frame, rev, y), *self.grabbed
                if choices := result.get("choices"):
                    # select comes back with the coordinates of the whole tab.
                    choices["box"] = translate(frame, choices["box"])
                    choices["x"] = round(frame["x"] + choices["x"] * frame["sx"])
                    choices["v"] = round(frame["v"] + choices["v"] * frame["sy"])
                    choices["y"] = frame["y"]
                return result
            return {"refused": "moved"} if target else self.content(q)

        # Moving the pointer in the child can open an overlay in an ancestor.
        # Wait for the move, then recheck the full path before the only click.
        if q["op"] in ("point", "mouseDrag"):
            hover = dispatch(dict(q, op="hover"))
            if hover.get("hit", {}).get("id") != target:
                return {"refused": hover.get("refused", "moved")}
        result = dispatch(q)
        if (hit := result.get("hit")) and hit.get("id", 0) >= FRAME_BASE:
            self.points[hit["id"]] = (q["x"], q["v"])
        if (focus := result.get("focus")) and focus["id"] != target:
            if not (q["op"] == "insert" or q.get("key") == "Tab") or focus["id"] not in self.points:
                result["focus"] = None
        return result

    def follow(self, q):
        """Move or release the pointer in the document that got the press, wherever its frame is now."""
        ids = [frame["id"] for frame, *_ in self.grabbed]
        route = next((r for r in self.routes.values() if [f["id"] for f, *_ in r] == ids), self.grabbed)
        child = q
        with ExitStack() as stack:
            for frame, rev, _ in route:
                if not stack.enter_context(self.inside(frame, held=True)):
                    return {"refused": "hold"}
                child = dict(child, rev=rev, embedded=True)
                if "x" in q:
                    *child["path"], (child["x"], child["v"]) = [
                        [(x - frame["x"]) / frame["sx"], (v - frame["v"]) / frame["sy"]]
                        for x, v in (*child["path"], (child["x"], child["v"]))
                    ]
            result = self.content(child)
        if q["step"] != "move" and result.get("refused") != "hold":  # That belongs to another drag.
            self.grabbed = ()
        if route:
            for frame, *_ in reversed(route):
                outward(frame, result)
            if result.pop("draft", None):
                result["draft"] = "frame"
            # An editor there first needs its point from the next map.
            result["focus"] = None
        return result

    def active(self, visible):
        # Several watched tabs can be active at once. Wake the same ones again.
        self.b.window(
            """const active = arguments[0] ? this.resting ?? [] :
                w.gBrowser.browsers.filter(b => b.docShellIsActive)
            for (const b of active) if (b.isConnected) b.docShellIsActive = arguments[0]
            this.resting = active
            if (!arguments[0]) {
                this.bytes = null
                // One trim in our disposable Firefox releases decoded images
                // and unused JS buffers without discarding the active document.
                Services.obs.notifyObservers(null, 'memory-pressure', 'heap-minimize')
            }""",
            visible,
        )

    def image(self, rev, top=0, height=None, *, viewport=True):
        """Capture pixels in place. The next capture overwrites the returned view."""
        self.capture(rev, top, height, viewport=viewport)
        return self.captured(height)

    def capture(self, rev, top=0, height=None, *, viewport=True):
        # Firefox rasterizes in its parent process. The page can answer other
        # questions until captured() collects the pixels.
        shared = self.b.shared
        shared.used = True
        width, screen, density = self.b.layout.size
        height = height or screen
        self.framed = self.b.chrome(
            SNAPSHOT,
            rev,
            str(shared.path),
            width,
            height,
            top,
            density,
            viewport,
            shared.size,
        )

    def expect(self):
        """Number the question for the photos of the picture that is being taken."""
        return self.b.chrome(EXPECT)

    def photos(self):
        """The original files of those photos and the pixels a viewer gets from them."""
        shared = self.b.shared
        photos, at = [], shared.screen
        for x, y, w, h, draw, size in self.b.chrome(COLLECT, at, shared.size, PHOTO_SECONDS * 1000, async_=True):
            file = bytes(shared.view(size, at))
            photos.append(Photo(file, shared.view(w * h * 4, at + size), x, y, w, h, draw))
            at += size + w * h * 4
        return photos

    def frames(self):
        return self.b.chrome("return w.remoteTabFrames(tab)")

    def captured(self, height=None):
        try:
            result = self.b.chrome("this.capturing.then(arguments[0])", async_=True)
        except BrowserError as exc:
            if exc.args[0] == "script timeout":
                self.b.free_graphics()
            raise
        if result != "ok":
            raise BrowserError(result)
        width, screen, density = self.b.layout.size
        return self.b.shared.view(width * (height or screen) * density**2 * 4)
