# SPDX-License-Identifier: MPL-2.0
"""The Gecko integration. Scripts are fixed, caller input travels only as arguments."""

import json
from pathlib import Path

from .browser import BrowserError
from .protocol import DPR, HEIGHT, KEYS, WIDTH

HERE = Path(__file__).parent
CONTROLS = "\n".join((HERE / f).read_text() for f in ("map.js", "controls.js"))
CALL = """if (this.remoteTabs) return Promise.resolve(this.remoteTabs(arguments[0]))
    .then(result => JSON.stringify(result)); return null;"""
SNAPSHOT = (HERE / "capture.js").read_text()


class Gecko:
    def __init__(self, browser):
        self.b = browser
        self.raw = self.b.scratch / "frame.bgra"

    def run(self, op, **params):
        args = dict(op=op, **params)
        reply = self.b.content(CALL, args)
        if reply is None:
            reply = self.b.content(CONTROLS, args)
        return json.loads(reply)

    def image(self, rev, top=0, height=HEIGHT, *, viewport=True):
        result = self.b.chrome(
            SNAPSHOT, rev, str(self.raw), WIDTH, height, top, DPR, viewport, async_=True
        )
        if result != "ok":
            raise BrowserError(result)
        data = self.raw.read_bytes()
        if len(data) != WIDTH * DPR * height * DPR * 4:
            raise BrowserError("short frame")
        return data

    def key(self, key):
        self.b.switch("content")
        self.b.driver(
            "WebDriver:PerformActions",
            actions=[
                {
                    "type": "key",
                    "id": "keys",
                    "actions": [
                        {"type": kind, "value": KEYS[key]} for kind in ("keyDown", "keyUp")
                    ],
                }
            ],
        )
