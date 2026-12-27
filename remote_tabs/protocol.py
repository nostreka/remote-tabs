# SPDX-License-Identifier: MPL-2.0
"""One JSON command per line, one length-prefixed reply with an optional binary payload."""

import json
import struct
from urllib.parse import urlsplit

MAX_COMMAND = 128 * 1024
MAX_REPLY = 32 * 1024 * 1024
# The size of a tab until its viewer or an agent sets another one.
WIDTH, HEIGHT, DPR = 1280, 800, 2
MIN_WIDTH, MIN_HEIGHT, MAX_WIDTH, MAX_HEIGHT = 320, 240, 2560, 2560
MAX_PIXELS = 1920 * 1080 * 2**2
# How many older points a move of the pointer can bring along.
MAX_TRAIL = 32
NAVIGATION = ("go", "sample", "back", "forward", "reload")
# Input the page cannot take while it waits for an answer to its question.
INPUT = (
    "hover", "leave", "point", "select", "drag", "mouseDrag", "wheel", "escape", "key", "edit", "paste", "insert",
    "menu", "grab",
)
KEYS = (
    "Enter", "Tab", "Escape", " ", "Backspace", "Delete", "Home", "End", "PageUp", "PageDown",
    "ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight",
)
# How a page may hear that the person's device did not sign.
PASSKEY_ERRORS = (
    "AbortError", "ConstraintError", "InvalidStateError", "NotAllowedError", "NotSupportedError",
    "SecurityError", "TimeoutError", "UnknownError",
)
# Page shortcuts with Ctrl. Copy, cut and paste would use the host's clipboard.
SHORTCUTS = set("abdefghijklmnopqrstuwyz0123456789")


def address(url, dev_origin=None):
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 or c == "\\" for c in url):
        raise ValueError("invalid address")
    target = urlsplit(url)
    if dev_origin and target.scheme == "http" and "http://" + target.netloc == dev_origin:
        return url
    if (
        target.scheme != "https"
        or not target.hostname
        or "." not in target.hostname
        or target.username is not None
        or target.port not in (443, None)
    ):
        raise ValueError("public HTTPS addresses only")
    return url


def fitted(width, height, density=2):
    """The page size for a view. Above the limits it keeps the shape and the viewer scales it."""
    # A small step above a whole density is somebody's zoom, not another screen.
    density = 1 if density <= 1.1 else 2 if density <= 2.25 else 3
    if density == 3 and width * height * 3**2 > MAX_PIXELS:
        density = 2
    scale = min(
        1,
        MAX_WIDTH / width,
        MAX_HEIGHT / height,
        (MAX_PIXELS / (width * height * density**2)) ** 0.5,
    )
    # Rounding down keeps the product within the limit.
    w, h = int(width * scale), int(height * scale)
    if w < MIN_WIDTH:
        w, h = MIN_WIDTH, int(h * MIN_WIDTH / max(w, 1))
    return w, min(max(h, MIN_HEIGHT), MAX_HEIGHT), density


def command(d, size=(WIDTH, HEIGHT), *, dev_origin=None):
    """Check a command. Without a size, coordinates may reach the limits of any tab."""
    width, height = size[:2] if size else (MAX_WIDTH, MAX_HEIGHT)

    def number(key, maximum=2**53 - 1, *, minimum=0, fraction=False, positive=False):
        v = d[key]
        if (type(v) is not int and not (fraction and type(v) is float)) or not minimum <= v <= maximum:
            raise ValueError()
        if positive and v == 0:
            raise ValueError()
        return v

    if type(d) is not dict:
        raise ValueError()
    op = d["op"]
    if op == "popups":
        return dict(op=op)
    if op == "passkey":
        # The request names one document. A newer page never gets this answer.
        q = dict(op=op, id=number("id", positive=True))
        if "credential" not in d:
            if d["error"] not in PASSKEY_ERRORS:
                raise ValueError()
            return dict(q, error=d["error"])
        credential = d["credential"]
        if type(credential) is not dict or type(credential["response"]) is not dict:
            raise ValueError()
        return dict(q, credential=credential)
    if op in ("attach", "resize"):
        q = dict(op=op, jxl=d.get("jxl") is True)
        if d.get("play") is True:
            q["play"] = True
        if op == "attach":
            q["fit"] = d.get("fit") is True
            if d.get("room") is None:
                return q
            d = d["room"]
        elif d.get("fill") is True:
            return dict(q, fill=True)
        density = d.get("density", DPR)
        if type(density) not in (int, float) or not 0.1 <= density <= 10:
            raise ValueError()
        sides = [number(key, 20_000, minimum=1) for key in ("width", "height")]
        # The standalone viewer checks a command before its host does it again.
        room = dict(zip(("width", "height", "density"), fitted(*sides, density)))
        return dict(q, room=room) if op == "attach" else q | room
    if op in ("go", "sample"):
        q = dict(op=op, jxl=d.get("jxl") is True)
        if d.get("play") is True:
            q["play"] = True
        if op == "go":
            q["url"] = address(d["url"], dev_origin) if dev_origin else address(d["url"])
        if d.get("thread") is True:
            q["thread"] = True
        return q
    if op not in (
        *NAVIGATION,
        "sync",
        "strip",
        "hover",
        "leave",
        "point",
        "select",
        "drag",
        "mouseDrag",
        "scheme",
        "grab",
        "range",
        "find",
        "escape",
        "key",
        "edit",
        "paste",
        "insert",
        "wheel",
        "dialog",
        "login",
        "menu",
        "image",
    ):
        raise ValueError()
    q = dict(op=op, rev=number("rev", positive=True))
    if "shape" in d:
        q["shape"] = number("shape")
    if op in NAVIGATION or op == "leave":
        return q
    if op == "grab":
        # One drag of a person: a start, any number of moves, an end or a cancel.
        # The viewer picks the number that ties them together.
        step = q["step"] = d["step"]
        q["hold"] = number("hold", positive=True)
        if step == "start":
            q.update(y=number("y", 34_000_000, fraction=True))
            q.update((key, number(key, width - 1)) for key in ("x", "endX"))
            q.update((key, number(key, height - 1)) for key in ("v", "endY"))
        elif step in ("move", "end"):
            # The pointer can leave the view. Older points lead the way to the newest.
            points = [*d.get("path", []), [d["x"], d["v"]]]
            if len(points) > MAX_TRAIL + 1:
                raise ValueError()
            for x, v in points:
                if type(x) is not int or type(v) is not int or max(abs(x), abs(v)) > 2 * MAX_WIDTH:
                    raise ValueError()
            *q["path"], (q["x"], q["v"]) = points
        elif step != "cancel":
            raise ValueError()
        return q
    if op == "login":
        values = d["values"]
        if type(values) is not list or not 1 <= len(values) <= 6:
            raise ValueError()
        for item in values:
            text = item["text"]
            if type(item["id"]) is not int or not 0 < item["id"] < 2**53:
                raise ValueError()
            if not isinstance(text, str) or len(text) > 4096 or any(ord(c) < 32 for c in text):
                raise ValueError()
        values = [dict(id=item["id"], text=item["text"]) for item in values]
        return dict(q, values=values, submit=d.get("submit") is True)
    if op == "find":
        text = d["text"]
        if not isinstance(text, str) or not text or len(text.encode("utf-16-le")) > 512:
            raise ValueError()
        return dict(q, text=text)
    if op in ("point", "select", "drag", "mouseDrag", "range", "wheel", "hover", "menu", "image", "sync", "strip"):
        q.update(y=number("y", 34_000_000, fraction=op != "strip"))
    if op == "strip":
        if size and q["y"] % height:
            raise ValueError()
        if "strip" in d:
            q["strip"] = number("strip", positive=True)
            if "copyFrame" in d:
                q["copyFrame"] = number("copyFrame", positive=True)
        if "follow" in d:
            q.update(
                follow=number("follow", 34_000_000, fraction=True),
                frame=number("frame", positive=True),
            )
        return q
    if op in ("point", "select", "drag", "mouseDrag", "range", "wheel", "hover", "menu", "image"):
        q.update(x=number("x", width - 1), v=number("v", height - 1))
    if op in ("point", "mouseDrag", "select", "wheel", "edit", "paste", "insert", "dialog") or (
        op == "hover" and "id" in d
    ):
        q.update(id=number("id", positive=True))
    if op == "image":
        q["image"] = number("image", positive=True)
    if op == "point":
        if d.get("button") == "middle":
            q["button"] = "middle"
        else:
            if "clickCount" in d:
                q["clickCount"] = number("clickCount", 3, positive=True)
            if d.get("ctrl") is True:
                q["ctrl"] = True
            if d.get("shift") is True:
                q["shift"] = True
    if op == "select" and "options" in d:
        options = d["options"]
        if type(options) is not list or len(options) > 1000:
            raise ValueError()
        if any(type(n) is not int or not 0 < n < 2**53 for n in options):
            raise ValueError()
        q["options"] = options
    elif op == "select":
        q["option"] = None if d["option"] is None else number("option", positive=True)
    if op == "scheme":
        if d["scheme"] not in ("dark", "light", "none"):
            raise ValueError()
        return dict(q, scheme=d["scheme"])
    if op == "drag" and d.get("word") is True:
        return dict(q, word=True)
    if op in ("drag", "mouseDrag", "range"):
        q.update(endX=number("endX", width - 1), endY=number("endY", height - 1))
    if op == "mouseDrag" and "endId" in d:
        q["endId"] = number("endId", positive=True)
    if op == "range" and d.get("describe") is True:
        q.update(describe=True, frame=number("frame", positive=True))
    if op == "wheel":
        if "deltaY" in d:
            q.update(deltaY=number("deltaY", 34_000_000, minimum=-34_000_000, fraction=True))
        else:
            q.update(top=number("top", 34_000_000, fraction=True))
    if op in ("sync", "point", "wheel", "key", "escape", "dialog") or (
        op in ("select", "insert") and "frame" in d
    ):
        ids = d.get("strips", [])
        if (
            type(ids) is not list
            or len(ids) > 2
            or any(type(i) is not int or i < 1 or i >= 2**53 for i in ids)
        ):
            raise ValueError()
        q.update(frame=number("frame"), strips=ids)
        if d.get("chain") is True:
            # The viewer applies replies in order, so patches may build on the
            # newest frame even if that one is still on its way.
            q["chain"] = True
    if op == "sync":
        q.update(scroll=d.get("scroll") is True, force=d.get("force") is True)
        if "wait" in d and not (q["scroll"] or q["force"]):
            q["wait"] = number("wait", 10000)
    if op == "dialog":
        text = d.get("text")
        if type(d["accept"]) is not bool or not (
            text is None or isinstance(text, str) and len(text.encode("utf-16-le")) <= 32000
        ):
            raise ValueError()
        q.update(accept=d["accept"], text=text)
    if op == "insert" and "length" not in d:
        # Rich text goes in at the caret. Only a paste can contain line breaks.
        text = d["text"]
        paste = d.get("paste") is True
        if (
            not isinstance(text, str)
            or not text
            or len(text.encode("utf-16-le")) > 32000
            or not paste
            and any(ord(c) < 32 for c in text)
        ):
            raise ValueError()
        q.update(text=text, paste=paste)
    elif op == "insert":
        # A private editor sends only the change and code point offsets. Never
        # copy a field's previous value into the command or its reply.
        n = number("length", 16000)
        text = d["text"]
        if (
            not isinstance(text, str)
            or "\n" in text
            or "\r" in text
            or len(text.encode("utf-16-le")) > 32000
        ):
            raise ValueError()
        start, end = number("start", n), number("end", n)
        if start > end or n - (end - start) + len(text) > 16000:
            raise ValueError()
        q.update(text=text, length=n, start=start, end=end, paste=d.get("paste") is True)
    if op in ("edit", "paste"):
        value = d["value"]
        if not isinstance(value, str):
            raise ValueError()
        n = len(value.encode("utf-16-le")) // 2
        if n > 16000:
            raise ValueError()
        q.update(value=value, start=number("start", n), end=number("end", n))
        if q["start"] > q["end"]:
            raise ValueError()
        if op == "paste":
            text = d["text"]
            if not isinstance(text, str) or not text or len(text.encode("utf-16-le")) > 32000:
                raise ValueError()
            q["text"] = text
        elif "from" in d:
            if not isinstance(d["from"], str) or len(d["from"]) > 16000:
                raise ValueError()
            q["from"] = d["from"]
    if op == "key":
        ctrl = d.get("ctrl") is True
        if d["key"] not in KEYS and not (ctrl and d["key"] in SHORTCUTS):
            raise ValueError()
        if d["key"] != "Tab" or "id" in d:
            q.update(id=number("id", positive=True))
        q.update(key=d["key"], shift=d.get("shift") is True, ctrl=ctrl)
        if "count" in d:
            q.update(count=number("count", 100, positive=True))
    return q


def json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def packet(meta, data=b""):
    encoded = json_bytes(meta)
    size = 4 + len(encoded) + len(data)
    if size > MAX_REPLY:
        raise ValueError("oversized reply")
    return struct.pack("!II", size, len(encoded)) + encoded + data


def read_reply(stream):
    header = stream.read(4)
    if len(header) != 4:
        raise ConnectionError("peer disconnected")
    size = struct.unpack("!I", header)[0]
    if not 4 <= size <= MAX_REPLY:
        raise ConnectionError("invalid reply length")
    reply = stream.read(size)
    if len(reply) != size:
        raise ConnectionError("short reply")
    return reply
