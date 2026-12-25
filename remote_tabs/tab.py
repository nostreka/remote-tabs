# SPDX-License-Identifier: MPL-2.0
"""A single remote document. Never replay an input after a redirect or reconnect."""

import base64
import functools
import time
from pathlib import Path
from typing import NamedTuple

from .browser import LOAD_POLL, BrowserError
from .gecko import FRAME_BASE, Gecko
from .pixels import Block, Encoder
from .protocol import DPR, HEIGHT, INPUT, NAVIGATION, WIDTH, address

MAX_STRIP_BYTES = 24 * 1024 * 1024


class Strip(NamedTuple):
    top: int
    pixels: Block
    height: int


def improve_base(raw, base, candidate, offset):
    # Compare sampled rows before copying the overlap. The encoder still
    # compares every pixel, so a bad prediction cannot change the image.
    start, end = max(offset, 0), min(len(raw), len(candidate) + offset)
    if start >= end:
        return base
    step = 1013 * 4
    sample = raw[start + 1 : end : step]
    previous = base[start + 1 : end : step]
    shifted = candidate[start - offset + 1 : end - offset : step]
    gain = sum((x == b) - (x == a) for x, a, b in zip(sample, previous, shifted))
    if gain < len(raw) / step * 0.1:
        return base
    data = memoryview(base)
    return b"".join(
        (data[:start], memoryview(candidate)[start - offset : end - offset], data[end:])
    )


def align(raw, base, dy, row):
    # A new banner often moves all content below it by the growth of the page.
    if not dy:
        return base, 0
    moved = improve_base(raw, base, base, dy * row)
    return moved, dy if moved is not base else 0


@functools.cache
def sample():
    data = (Path(__file__).parent.parent / "bench" / "fixture.html").read_bytes()
    return "data:text/html;base64," + base64.b64encode(data).decode()


def with_underlay(answer, data, meta):
    under = meta.pop("under", None)
    anims = meta.pop("anims", None)
    if under is None and anims is None:
        return answer, data
    # Keep occluded areas and animated layers separate from the exact frames used for future deltas.
    payload = [data]
    if under is not None:
        regions = []
        for x, y, encoded in under:
            png = base64.b64decode(encoded, validate=True)
            regions.append([x, y, len(png)])
            payload.append(png)
        answer["under"] = regions
    if anims is not None:
        packed = []
        for item in anims:
            layer = base64.b64decode(item["layerB64"], validate=True)
            payload.append(layer)
            cover = None
            if item["cover"] is not None:
                cx, cy, cw, ch, encoded = item["cover"]
                png = base64.b64decode(encoded, validate=True)
                payload.append(png)
                cover = [cx, cy, cw, ch, len(png)]
            packed.append(
                {
                    "id": item["id"],
                    "box": item["box"],
                    "origin": item["origin"],
                    "clip": item["clip"],
                    "layer": len(layer),
                    "cover": cover,
                    "timing": item["timing"],
                    "easing": item["easing"],
                    "keyframes": item["keyframes"],
                }
            )
        answer["anims"] = packed
    return answer, b"".join(payload)


class Tab:
    def __init__(self, browser, encoder=None):
        self.b = browser
        self.gecko = Gecko(browser)
        self.encode = encoder or Encoder(WIDTH * DPR, HEIGHT * DPR)
        self.serial = 0
        self.shape = browser.layout.shape
        self.thread = False
        self.animations = False
        # Whether the viewer can draw original photo files.
        self.photos = False
        # Whether the last request reached the document. A later failure or
        # refusal then leaves its outcome unknown rather than refused.
        self.acted = False
        self.clear()

    def clear(self):
        self.rev = 0
        self.frame = 0
        self.raw = None
        self.state = {}
        self.strips = {}
        self.band = None
        # Where a held button was in the last picture, and since then.
        self.trail = []
        self.full_at = 0.0
        self.partial = False
        # What frames from other sites had painted in the last delivered picture.
        self.framed = 0
        self.anims = []
        self.anim_end = None

    @property
    def row(self):
        """Bytes in one line of pixels."""
        width, _, density = self.b.layout.size
        return width * density * 4

    def release_scratch(self):
        # Empty polls must not keep trimming the heap. Retain the acknowledged
        # frame and strip cache.
        if self.b.shared.used:
            self.b.shared.release()
            self.encode.release()

    def active(self, visible):
        self.gecko.active(visible)
        if visible:
            self.state["paint"] = -1
            self.band = None

    def inspect(self, op="state", **args):
        # A redirect can briefly leave Marionette between two documents.
        # Only inspection may be retried, never a click or an edit.
        for attempt in range(5):
            try:
                state = self.gecko.run(op, **args)
                break
            except BrowserError as exc:
                if exc.args[0] != "changed" or attempt == 4:
                    raise
                time.sleep(0.025 * (attempt + 1))
        if state["url"].startswith("data:") and state["url"].split("#", 1)[0] == sample():
            state["url"] = ""
        elif state["url"] != "about:blank":  # A window starts without an address.
            address(state["url"])
        if not self.b.layout.size[1] <= state["height"] <= 34_000_000:
            raise BrowserError("dimensions")
        return state

    def remember(self, y, raw, height):
        self.serial += 1
        self.strips = {k: v for k, v in self.strips.items() if v.top != y}
        self.strips[self.serial] = Strip(y, self.encode.pack(raw), height)
        while (
            len(self.strips) > 20
            or sum(len(v.pixels.data) for v in self.strips.values()) > MAX_STRIP_BYTES
        ):
            del self.strips[next(iter(self.strips))]
        return self.serial

    def keep(self, raw, patches, base):
        # The next capture overwrites raw. Bring the previous copy up to date
        # by copying only the rows that changed.
        if base is None or base is not self.raw:
            self.raw = bytearray(raw)
        elif raw is not base:
            for _, y, _, _, h in patches:
                rows = slice(y * self.row, (y + h) * self.row)
                memoryview(base)[rows] = raw[rows]

    def current(self, q):
        # A chained request follows every frame already sent to this viewer.
        frame = q.get("frame")
        return bool(frame) and self.raw is not None and (frame == self.frame or "chain" in q)

    def reference(self, q, y):
        if self.current(q) and self.state.get("y") == y:
            return self.raw, "frame"
        # Reconstruct the very same window from acknowledged document strips on
        # both peers. Missing or evicted strips always produce a self-contained reply.
        ids = q.get("strips", [])
        if not ids or not all(i in self.strips for i in ids):
            return None, None
        _, height, density = self.b.layout.size
        first = self.strips[ids[0]].top
        if not first <= y < first + height:
            return None, None
        pos = round((y - first) * density) * self.row
        n = height * density * self.row
        data = self.encode.unpack(self.strips[ids[0]].pixels, pos, n)
        if len(data) == n:
            return data, ids[:1]
        # An infinite feed can grow beyond a once-partial last strip. We may
        # only join adjacent rows, never close the gap with a later strip.
        if len(data) != n - pos or len(ids) < 2 or self.strips[ids[1]].top != first + height:
            return None, None
        data += self.encode.unpack(self.strips[ids[1]].pixels, 0, n - len(data))
        return (data, ids) if len(data) == n else (None, None)

    def narrow(self, q):
        return (
            q["op"] == "sync"
            and not (q["force"] or q["scroll"])
            and self.current(q)
            and time.monotonic() - self.full_at <= 0.7
        )

    def animation_band(self, q, meta):
        # A ticker/caret often changes just a few scanlines. Limit speculative
        # reads to background polls with the same geometry and a recent full view.
        if (
            not self.band
            or not self.narrow(q)
            or any(
                self.state.get(k) != meta.get(k)
                for k in (
                    "rev",
                    "y",
                    "url",
                    "height",
                    "locked",
                    "panels",
                    "scrolls",
                    "field",
                    "pointer",
                )
            )
            or any(abs(top - meta["y"]) < self.b.layout.size[1] for top in meta["stale"])
        ):
            return None
        top, h = self.band

        def outside(boxes):
            return [b for b in boxes if b[2] < top or b[2] + b[4] > top + h]

        return self.band if outside(self.state["boxes"]) == outside(meta["boxes"]) else None

    def follow(self, raw, base, density):
        # A dragged map moves with the pointer. The page can show it one move late.
        ways = {}
        for new in reversed(range(len(self.trail))):
            for old in range(min(new, 2)):
                way = tuple(round((b - a) * density) for a, b in zip(self.trail[old], self.trail[new]))
                if any(way):
                    ways.setdefault(way, new)
        if not ways:
            return None
        found = self.encode.follow(raw, base, list(ways)[:12])
        self.trail = self.trail[ways[tuple(found[-2:])] if found else -2 :]
        return found

    def viewport(self, q, *, reset=False):
        if q.get("metadataOnly"):
            # Agent actions do not consume the viewer's next delta. Keep its
            # acknowledged pixels until the viewer asks to see this change.
            meta = self.inspect()
            if reset or meta["rev"] != self.rev:
                self.clear()
                self.rev = meta["rev"]
                meta["reset"] = True
            self.partial = True
            return meta, b""
        layout = self.b.layout
        _, height, density = layout.size
        row = self.row
        reset = reset or self.shape != layout.shape
        refresh_top = False
        for attempt in range(2):
            # Firefox rasterizes the page while the page itself maps its
            # targets. Only a narrow band has to wait for the map.
            before = self.inspect()
            fresh = reset or before["rev"] != self.rev
            early = not self.band or attempt or fresh or not self.narrow(q)
            photos = 0
            if early:
                self.gecko.capture(before["rev"])
                # Only a new photo, or a viewer without this part of the page, is worth the look.
                bare = not q.get("strips") and (q.get("scroll") or not self.current(q))
                if self.photos and (fresh or bare or before["photos"] != self.state.get("photos")):
                    photos = self.gecko.expect()
            meta = self.inspect(
                "map",
                previous=0 if reset or refresh_top else self.rev,
                since=before["photos"],
                thread=self.thread,
                privateInput=q.get("privateInput", False),
                animations=self.animations,
                **({"photos": photos} if photos else {}),
            )
            rev, y = meta["rev"], meta["y"]
            if early:
                # The picture is as old as this state. A target that moved since
                # causes a paint, and the next look brings both together again.
                meta.update({k: before[k] for k in ("paint", "loads", "drawn")})
            reset = reset or rev != self.rev
            refresh_top = not y and (reset or refresh_top or 0 in meta["stale"])
            band = self.animation_band(q, meta) if not (attempt or reset) else None
            top, h = band or (0, height)
            try:
                if early and not band and (before["rev"], before["y"]) == (rev, y):
                    raw = self.gecko.captured()
                else:
                    raw = self.gecko.image(rev, top, h)
            except BrowserError as exc:
                if exc.args[0] in ("changed", "capture") and not attempt:
                    continue
                raise
            framed = self.gecko.framed
            after = self.inspect("verify")
            if after["rev"] != rev or after["y"] != y:
                continue
            # One retry is enough for a layout shift. Carousels can move
            # continuously, so send the second frame and check again on poll.
            moved = after["moved"] or after["locked"] != meta["locked"] or after["height"] < h
            if moved and not attempt:
                continue
            if reset:
                self.clear()
                self.shape = layout.shape
            photos = self.gecko.photos() if photos and not band else ()
            base, source = self.reference(q, y)
            shift = 0
            followed = None
            self.partial = bool(band) or moved
            if band:
                a = top * density * row
                b = a + len(raw)
                patches, data = self.encode.patches(raw, memoryview(base)[a:b], offset=top * density)
                memoryview(base)[a:b] = raw
                if not patches:
                    # A different part of the page may have woken the poller.
                    # Check the whole viewport on the next poll before idling.
                    self.band = None
                raw = base
            else:
                if source == "frame":
                    base, shift = align(raw, base, (meta["height"] - self.state["height"]) * density, row)
                    if not shift and (followed := self.follow(raw, base, density)):
                        # It moved in place. The viewer still has the old picture,
                        # so nothing may build on this one if the rest fails.
                        self.raw = None
                patches, data = self.encode.patches(raw, base, photos=photos)
                if followed:
                    self.raw = base
                self.full_at = time.monotonic()
                self.band = None
                if patches and source == "frame" and not meta.get("anims"):
                    first = max(0, min(p[1] for p in patches) // density - 12)
                    end = min(height, (max(p[1] + p[4] for p in patches) + density - 1) // density + 12)
                    if end - first <= 128:
                        self.band = (first, end - first)
            if (
                "wait" in q
                and source == "frame"
                and not (patches or shift or followed or meta["stale"])
                and bool(self.anims) == bool(meta.get("anims"))
            ):
                # Firefox painted the same picture again. Keep waiting.
                quiet = ("paint", "loads", "photos", "drawn", "mutated", "animsOk", "anims")
                if all(self.state.get(k) == v for k, v in meta.items() if k not in quiet):
                    self.state, self.framed = meta, framed
                    return dict(unchanged=True, rev=rev), b""
            on = self.frame
            self.serial += 1
            self.rev, self.frame = rev, self.serial
            self.keep(raw, patches, base)
            route_changed = self.state.get("url") != meta["url"]
            anims = meta.get("anims") or []
            remaining = [a["remaining"] for a in anims if a.get("remaining") is not None]
            self.anim_end = time.monotonic() + min(remaining) / 1000 + 0.025 if remaining else None
            self.state, self.framed = meta, framed
            answer = dict(meta, frame=self.frame, patches=patches, base=source, shift=shift)
            if source == "frame":
                answer["on"] = on
            if followed:
                answer["followed"] = followed
            if reset:
                answer.update(reset=True, version=self.b.version, platform=self.b.platform)
            if reset or route_changed:
                answer.update(
                    self.b.chrome("""
                    const sh=tab.browsingContext.sessionHistory;
                    const back=sh && sh.index>0 &&
                      sh.getEntryAtIndex(sh.index-1).URI.scheme!=='about';
                    return {back:!!back,forward:tab.canGoForward}
                """)
                )
            if refresh_top:
                answer.update(strip=self.remember(0, raw, meta["height"]))
            answer, data = with_underlay(answer, data, meta)
            self.anims = answer.get("anims", [])
            return answer, data
        return {"refused": "moved"}, b""

    def strip(self, q):
        top = q["y"]
        _, height, density = self.b.layout.size
        if self.shape != self.b.layout.shape:
            return {"refused": "moved"}, b""
        # Let IntersectionObserver and lazy-loaded images see a long gesture
        # while it is happening. Never move a newer viewport for an old strip.
        if "follow" in q and q["frame"] == self.frame:
            self.acted = True
            self.gecko.run("scroll", rev=self.rev, y=q["follow"], immediate=True)
        for _ in range(2):
            photos = self.gecko.expect() if self.photos else 0
            asked = {"photos": photos} if photos else {}
            meta = self.inspect("map", top=top, privateInput=q.get("privateInput", False), **asked)
            if meta["rev"] != self.rev:
                return {"refused": "changed"}, b""
            h = min(height, meta["height"] - top)
            if h <= 0:
                return {"refused": "range"}, b""
            raw = self.gecko.image(self.rev, top, h, viewport=False)
            after = self.inspect("verify")
            if after["rev"] != self.rev:
                return {"refused": "changed"}, b""
            if not after["moved"] and h == min(height, after["height"] - top):
                break
        # A late image or banner invalidates the region, but often changes
        # only a small fraction of its pixels. Use the exact acknowledged
        # strip as a base, including its length on a growing or shrinking page.
        source = q.get("strip")
        cached = self.strips.get(source)
        base = None
        shift = 0
        if cached and cached.top == top:
            candidate = self.encode.unpack(cached.pixels, 0, len(raw) + 1)
            if len(candidate) == len(raw):
                base, shift = align(
                    raw, candidate, (meta["height"] - cached.height) * density, self.row
                )
        # Photos loaded during a scroll may already have crossed the link
        # in a viewport correction. Copy the overlap only if both versions
        # still match, then patch any differences such as pinned controls.
        overlay = None
        if base is not None and not shift and q.get("copyFrame") == self.frame:
            offset = round((self.state["y"] - top) * density) * self.row
            better = improve_base(raw, base, self.raw, offset)
            if better is not base:
                overlay = self.frame
                base = better
        patches, data = self.encode.patches(raw, base, photos=self.gecko.photos() if photos else ())
        answer = dict(
            strip=self.remember(top, raw, meta["height"]),
            base=source if base is not None else None,
            shift=shift,
            rev=self.rev,
            top=top,
            boxes=meta["boxes"],
            height=meta["height"],
            patches=patches,
        )
        if overlay:
            answer["copyFrame"] = overlay
        return with_underlay(answer, data, meta)

    def request(self, q):
        reply = self.begin(q)
        while reply is None:
            time.sleep(LOAD_POLL)
            if self.loaded():
                reply = self.arrive()
        return reply

    def reply(self, q, question):
        self.acted = True
        self.band = None
        leaving = question["type"] == "beforeunload" and q["accept"]
        if leaving:
            self.navigation, self.load = q, self.b.follow()
        self.b.answer(question, q["accept"], q["text"])
        return None if leaving else self.viewport(q)

    def loaded(self):
        return self.b.loaded(self.load)

    def arrive(self):
        if self.load.failed:
            raise BrowserError("load")
        return self.viewport(self.navigation, reset=True)

    def begin(self, q):
        """Run one command. A navigation returns None and ends with arrive() once loaded()."""
        op = q["op"]
        self.acted = False
        if "photos" in q:
            self.photos = q["photos"]
        if question := self.b.dialog():
            if op == "dialog" and q["id"] == question["id"]:
                return self.reply(q, question)
            if op in NAVIGATION:
                self.b.answer(question, False)  # Leaving closes it, as in any browser.
            elif op in INPUT or q.get("describe"):
                return {"refused": "dialog"}, b""
            elif op == "sync":
                q = dict(q, scroll=False)
        if op == "dialog":
            return {"refused": "changed"}, b""
        if op == "attach":
            # The new viewer has no acknowledged pixels. Read the current
            # document without navigating, scrolling or replaying an action.
            if not self.thread:
                return {"refused": "expired"}, b""
            self.encode.jxl = q["jxl"]
            self.animations = q.get("animations", False)
            return self.viewport(q, reset=True)
        if op not in ("go", "sample") and q["rev"] != self.rev:
            # A reset may have been lost during a redirect. A stale sync can
            # recover the view, but may never scroll or replay an interaction.
            if op == "sync" and "wait" not in q:
                return self.viewport(q, reset=True)
            return {"refused": "stale"}, b""
        if op in NAVIGATION:
            if op in ("go", "sample"):
                self.encode.jxl = q.get("jxl", False)
                self.animations = q.get("animations", False)
                self.thread = q.get("thread", False)
            self.acted = True
            self.navigation = q
            self.load = self.b.start(
                "go" if op == "sample" else op, sample() if op == "sample" else q.get("url")
            )
            return None
        if op == "strip":
            return self.strip(q)
        if op == "sync":
            s = self.inspect()
            if s["rev"] != self.rev or self.shape != self.b.layout.shape:
                return self.viewport(q, reset=True)
            if q["scroll"] and abs(s["y"] - q["y"]) > 0.25:
                self.acted = True
                self.gecko.run("scroll", rev=self.rev, y=q["y"])
            elif (
                not q["force"]
                and not self.partial
                and self.current(q)
                and all(
                    self.state[k] == s[k]
                    for k in ("loads", "height", "locked", "y", "url", "title", "loading")
                )
                and (
                    (self.state["paint"] == s["paint"] and self.state["drawn"] == s["drawn"])
                    or (
                        self.anims
                        and s.get("animsOk")
                        and self.state.get("mutated") == s.get("mutated")
                        and s["drawn"] - s["paint"] == self.state["drawn"] - self.state["paint"]
                    )
                )
                and not (s["framed"] and self.gecko.frames() != self.framed)
            ):
                self.state["paint"] = s["paint"]
                self.state["drawn"] = s["drawn"]
                return dict(unchanged=True, rev=self.rev), b""
            return self.viewport(q)

        if q.get("describe"):
            if q["frame"] != self.frame or self.partial:
                return {"refused": "changed"}, b""
            q = dict(q, paint=self.state["paint"])
        if op == "scheme":
            self.acted = True
            self.b.chrome("tab.browsingContext.prefersColorSchemeOverride = arguments[0]", q["scheme"])
            return self.viewport(q)
        if op == "login":
            self.acted = True
            result = self.gecko.login(q)
            self.acted = "refused" not in result
            return dict(rev=self.rev, **result), b""
        if op in ("range", "find"):
            return dict(rev=self.rev, **self.gecko.run(**q)), b""

        self.band = None
        if op == "grab":
            if q["step"] == "start":
                self.trail = [(q["x"], q["v"]), (q["endX"], q["endY"])]
            elif q["step"] != "cancel" and self.trail[-1:] != [(q["x"], q["v"])]:
                self.trail = [*self.trail[-15:], (q["x"], q["v"])]
        elif op not in ("hover", "leave"):
            self.trail = []
        if op in ("hover", "point", "mouseDrag", "drag", "wheel", "menu", "image") or q.get("step") == "start":
            state = self.inspect()
            if state["rev"] != self.rev:
                return {"refused": "changed"}, b""
            if abs(q["y"] - state["y"]) > 0.25:
                if q.get("id", 0) >= FRAME_BASE or op == "mouseDrag" or (
                    op in ("hover", "point") and q.get("metadataOnly")
                ):
                    return {"refused": "moved"}, b""
                # An input can overtake a scroll acknowledgement.
                pos = self.gecko.run("scroll", rev=self.rev, y=q["y"])
                if "y" not in pos or abs(pos["y"] - q["y"]) > 1:
                    return {"refused": "moved"}, b""
                q = dict(q, y=pos["y"])
        try:
            result = self.gecko.run(**q)
        except BrowserError as exc:
            # The page asked something in the middle of this input.
            if exc.args[0] != "changed" or not self.b.dialog():
                raise
            result = {}
            if op in ("mouseDrag", "grab") or q.get("clickCount", 1) > 1:
                result = {"refused": "dialog", "outcome": "unknown"}
        self.acted = "refused" not in result or result.get("outcome") == "unknown"
        if file := result.pop("image", None):
            data = base64.urlsafe_b64decode(file.pop("data"))
            return dict(rev=self.rev, image=dict(file, size=len(data))), data
        if result.get("exited"):
            # Firefox sent focus into its own toolbar. The viewer takes over
            # at the boundary. Keep content ready for a later return.
            self.b.chrome("w.gBrowser.selectedBrowser.focus()")
        if (
            "refused" in result
            or "choices" in result
            or op in ("hover", "leave", "edit", "paste", "drag", "mouseDrag", "grab", "menu")
            or "length" in q
            or (result.get("focus") and not (op == "key" and q["key"] == "Tab"))
        ):
            return dict(rev=self.rev, **result), b""
        meta, data = self.viewport(q)
        if not meta.get("reset"):
            if not q.get("metadataOnly"):
                # This state was read after the input, so its caret is newer.
                result.pop("rich", None)
            meta.update(result)
        return meta, data
