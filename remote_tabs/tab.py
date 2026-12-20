# SPDX-License-Identifier: MPL-2.0
"""A single remote document. Never replay an input after a redirect or reconnect."""

import base64
import functools
from pathlib import Path

from .browser import BrowserError
from .gecko import Gecko
from .pixels import Encoder
from .protocol import DPR, HEIGHT, NAVIGATION, WIDTH, address

ROW = WIDTH * DPR * 4


@functools.cache
def sample():
    data = (Path(__file__).parent.parent / "bench" / "fixture.html").read_bytes()
    return "data:text/html;base64," + base64.b64encode(data).decode()


class Tab:
    def __init__(self, browser):
        self.b = browser
        self.gecko = Gecko(browser)
        self.encode = Encoder(WIDTH * DPR, HEIGHT * DPR)
        self.serial = 0
        self.clear()

    def clear(self):
        self.rev = 0
        self.frame = 0
        self.raw = None
        self.state = {}
        self.strips = {}

    def inspect(self, op="state", **args):
        state = self.gecko.run(op, **args)
        if state["url"].startswith("data:") and state["url"].split("#", 1)[0] == sample():
            state["url"] = ""
        else:
            address(state["url"])
        if not HEIGHT <= state["height"] <= 34_000_000:
            raise BrowserError("dimensions")
        return state

    def remember(self, y, raw):
        self.serial += 1
        self.strips = {k: v for k, v in self.strips.items() if v[0] != y}
        self.strips[self.serial] = (y, raw)
        if len(self.strips) > 5:
            del self.strips[next(iter(self.strips))]
        return self.serial

    def reference(self, q, y):
        if q.get("frame") and q["frame"] == self.frame and self.state.get("y") == y:
            return self.raw, "frame"
        # Reconstruct the very same window from acknowledged document strips on
        # both peers. Missing or evicted strips always produce a self-contained reply.
        ids = q.get("strips", [])
        if not ids or not all(i in self.strips for i in ids):
            return None, None
        first = self.strips[ids[0]][0]
        if not first <= y < first + HEIGHT:
            return None, None
        pos = round((y - first) * DPR) * ROW
        n = HEIGHT * DPR * ROW
        data = self.strips[ids[0]][1][pos : pos + n]
        if len(data) < n and len(ids) > 1 and self.strips[ids[1]][0] == first + HEIGHT:
            data += self.strips[ids[1]][1][: n - len(data)]
        return (data, ids) if len(data) == n else (None, None)

    def viewport(self, q, *, reset=False):
        for attempt in range(2):
            meta = self.inspect("map")
            rev, y = meta["rev"], meta["y"]
            if rev != self.rev or reset:
                reset = True
                self.clear()
            try:
                raw = self.gecko.image(rev)
            except BrowserError as exc:
                if exc.args[0] == "changed" and not attempt:
                    continue
                raise
            after = self.inspect()
            if after["rev"] != rev or after["y"] != y:
                continue
            base, source = self.reference(q, y)
            patches, data = self.encode.patches(raw, base)
            self.serial += 1
            self.rev, self.frame, self.raw = rev, self.serial, raw
            route_changed = self.state.get("url") != meta["url"]
            self.state = meta
            answer = dict(meta, frame=self.frame, patches=patches, base=source)
            if reset:
                answer.update(reset=True, version=self.b.version)
            if reset or route_changed:
                answer.update(
                    self.b.chrome("""
                    const sh=w.gBrowser.selectedBrowser.browsingContext.sessionHistory;
                    const back=sh && sh.index>0 &&
                      sh.getEntryAtIndex(sh.index-1).URI.scheme!=='about';
                    return {back:!!back,forward:w.gBrowser.canGoForward}
                """)
                )
            if y == 0 and (reset or 0 in meta["stale"]):
                answer.update(strip=self.remember(0, raw))
            return answer, data
        return {"refused": "moved"}, b""

    def strip(self, q):
        top = q["y"]
        meta = self.inspect("map", top=top)
        if meta["rev"] != self.rev:
            return {"refused": "changed"}, b""
        h = min(HEIGHT, meta["height"] - top)
        if h <= 0:
            return {"refused": "range"}, b""
        raw = self.gecko.image(self.rev, top, h)
        patches, data = self.encode.patches(raw)
        return dict(
            strip=self.remember(top, raw),
            rev=self.rev,
            top=top,
            boxes=meta["boxes"],
            height=meta["height"],
            patches=patches,
        ), data

    def request(self, q):
        op = q["op"]
        if op not in ("go", "sample") and q["rev"] != self.rev:
            return {"refused": "stale"}, b""
        if op in NAVIGATION:
            self.clear()
            try:
                self.b.navigate(
                    "go" if op == "sample" else op, sample() if op == "sample" else q.get("url")
                )
            except BrowserError as exc:
                if exc.args[0] != "timeout":
                    raise
            return self.viewport(q, reset=True)
        if op == "strip":
            return self.strip(q)
        if op == "sync":
            s = self.inspect()
            if s["rev"] != self.rev:
                return self.viewport(q, reset=True)
            if q["scroll"] and abs(s["y"] - q["y"]) > 0.25:
                self.gecko.run("scroll", rev=self.rev, y=q["y"])
            elif (
                not q["force"]
                and q["frame"] == self.frame
                and all(self.state[k] == s[k] for k in ("paint", "height", "locked", "y", "url"))
            ):
                return dict(unchanged=True, rev=self.rev), b""
            return self.viewport(q)

        if op == "key":
            focus = self.gecko.run("focus", rev=self.rev).get("focus")
            if not focus or focus["id"] != q["id"]:
                return {"refused": "focus"}, b""
            self.gecko.key(q["key"])
            result = self.gecko.run("focus", rev=self.rev, bind=True)
        else:
            if op in ("hover", "point", "drag", "wheel"):
                state = self.inspect()
                if state["rev"] != self.rev:
                    return {"refused": "changed"}, b""
                if abs(q["y"] - state["y"]) > 0.25:
                    # An input can overtake a scroll acknowledgement.
                    pos = self.gecko.run("scroll", rev=self.rev, y=q["y"])
                    if "y" not in pos or abs(pos["y"] - q["y"]) > 1:
                        return {"refused": "moved"}, b""
                    q = dict(q, y=pos["y"])
            result = self.gecko.run(**q)
        if "refused" in result or op in ("hover", "leave", "edit", "paste") or result.get("focus"):
            return dict(rev=self.rev, **result), b""
        meta, data = self.viewport(q)
        if not meta.get("reset"):
            meta.update(result)
        return meta, data
