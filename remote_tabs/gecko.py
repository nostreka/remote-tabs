# SPDX-License-Identifier: MPL-2.0
"""The Gecko integration. Scripts are fixed, caller input travels only as arguments."""

import itertools
import json
from contextlib import contextmanager
from pathlib import Path

from .browser import BrowserError
from .protocol import DPR, HEIGHT, WIDTH, address

HERE = Path(__file__).parent
CONTROLS = "\n".join((HERE / f).read_text() for f in ("map.js", "text.js", "controls.js"))
# Only an explicit cache miss can install the script and run the operation.
# An interrupted navigation can yield null after dispatching a click.
CALL = """if (!this.remoteTabs || this.state?.doc !== document) return false;
    return Promise.resolve(this.remoteTabs(arguments[0])).then(result => JSON.stringify(result));"""
SNAPSHOT = (HERE / "capture.js").read_text()
FRAME = "return this.state?.doc === document ? this.remoteFrame(...arguments) : null"
DOCUMENT = "return [document.documentURI, window.windowGlobalChild.innerWindowId]"
# Each child sandbox gets its own range of safe integer node and option IDs.
# A replacement at the same position must never inherit its predecessor's refs.
FRAME_IDS = itertools.count(1)
FRAME_BASE = 2**32


class Gecko:
    def __init__(self, browser):
        self.b = browser
        self.raw = self.b.scratch / "frame.bgra"
        self.routes = {}

    def run(self, op, **params):
        args = dict(op=op, **params)
        if params.get("id", 0) >= FRAME_BASE:
            return self.frame_action(args)
        state = self.content(args)
        if "frames" in state:
            self.routes = {}
            self.remaining = 12
            self.project(state)
            for item in state["controls"]:
                if "route" in item:
                    self.routes[item["id"]] = item.pop("route")
        return state

    def content(self, args):
        reply = self.b.content(CALL, args)
        if reply is False:
            if args.get("embedded"):
                return {"refused": "changed"}
            if "clip" in args:
                args["base"] = next(FRAME_IDS) * FRAME_BASE
            reply = self.b.content(CONTROLS, args)
        if not reply or reply == "null":
            raise BrowserError("changed")
        return json.loads(reply)

    @contextmanager
    def inside(self, frame, points=None):
        element = self.b.content(FRAME, frame, points, True)
        if not element:
            yield False
            return
        self.b.driver("WebDriver:SwitchToFrame", element=next(iter(element.values())))
        try:
            yield True
        finally:
            self.b.driver("WebDriver:SwitchToParentFrame")

    def project(self, state, depth=0):
        controls = state["controls"]
        options = state.pop("optionsLeft")
        for frame in state.pop("frames"):
            if depth >= 4 or not self.remaining or len(controls) >= 130:
                break
            self.remaining -= 1
            try:
                with self.inside(frame) as entered:
                    if not entered:
                        continue
                    # Check the real document URI before installing the sandbox.
                    # An internal Firefox error page can retain the requested URL.
                    url, rev = self.b.content(DOCUMENT)
                    try:
                        address(url)
                    except ValueError:
                        continue
                    child = self.content(
                        {
                            "op": "map",
                            "thread": True,
                            "clip": frame["clip"],
                            "options": options,
                            "context": frame["id"],
                            "rev": rev,
                        }
                    )
                    options = self.project(child, depth + 1)
            except BrowserError as exc:
                if exc.args[0] in ("changed", "no such frame", "stale element reference"):
                    continue
                raise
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
                    if depth:
                        state["text"].append({"x": point[0], "v": point[1], "text": item["text"]})
                    elif len(state["text"]) < 12000:
                        state["text"] = (state["text"] + " " + item["text"])[:12000].lstrip()
                elif len(controls) < 130:
                    route = item.setdefault("route", [])
                    route.insert(0, (frame, point, child["rev"], child["y"], item["x"], item["v"]))
                    item["x"], item["v"] = point
                    controls.append(item)
        controls.sort(key=lambda c: (c["v"], c["x"]))
        return options

    def frame_action(self, q):
        route = self.routes.get(q["id"])
        if not route or q["op"] not in ("point", "hover", "select", "edit", "paste", "key", "wheel"):
            return {"refused": "moved"}

        def dispatch(q, index=0):
            if index == len(route):
                return self.content(q)
            frame, point, rev, y, x, v = route[index]
            if q["rev"] != frame["rev"] or q.get("y", frame["y"]) != frame["y"]:
                return {"refused": "changed"}
            if "x" in q and [q["x"], q["v"]] != point:
                return {"refused": "moved"}
            with self.inside(frame, [point]) as entered:
                if not entered:
                    return {"refused": "moved"}
                child = dict(q, rev=rev, y=y, x=x, v=v, embedded=True, privateInput=False)
                result = dispatch(child, index + 1)
            if focus := result.get("focus"):
                if focus["id"] != q["id"]:
                    result["focus"] = None
                else:
                    l, t, w, h = focus["box"]
                    focus["box"] = [
                        frame["x"] + l * frame["sx"],
                        frame["v"] + t * frame["sy"],
                        w * frame["sx"],
                        h * frame["sy"],
                    ]
            return result

        # Moving the pointer in the child can open an overlay in an ancestor.
        # Wait for the move, then recheck the full path before the only click.
        if q["op"] == "point":
            hover = dispatch(dict(q, op="hover"))
            if hover.get("hit", {}).get("id") != q["id"]:
                return {"refused": hover.get("refused", "moved")}
        return dispatch(q)

    def active(self, visible):
        self.b.chrome(
            """w.gBrowser.selectedBrowser.docShellIsActive = arguments[0]
            if (!arguments[0]) {
                this.bytes = null
                // One trim in our disposable Firefox releases decoded images
                // and unused JS buffers without discarding the active document.
                Services.obs.notifyObservers(null, 'memory-pressure', 'heap-minimize')
            }""",
            visible,
        )

    def image(self, rev, top=0, height=HEIGHT, *, viewport=True):
        result = self.b.chrome(
            SNAPSHOT,
            rev,
            str(self.raw),
            WIDTH,
            height,
            top,
            DPR,
            viewport,
            WIDTH * HEIGHT * DPR**2 * 4,
            async_=True,
        )
        if result != "ok":
            raise BrowserError(result)
        size = WIDTH * DPR * height * DPR * 4
        with self.raw.open("rb") as frame:
            data = frame.read(size)
        if len(data) != size:
            raise BrowserError("short frame")
        return data
