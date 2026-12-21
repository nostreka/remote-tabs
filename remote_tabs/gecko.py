# SPDX-License-Identifier: MPL-2.0
"""The Gecko integration. Scripts are fixed, caller input travels only as arguments."""

import json
from pathlib import Path

from .browser import BrowserError
from .protocol import DPR, HEIGHT, WIDTH

HERE = Path(__file__).parent
CONTROLS = "\n".join((HERE / f).read_text() for f in ("map.js", "text.js", "controls.js"))
# Only an explicit cache miss can install the script and run the operation.
# An interrupted navigation can yield null after dispatching a click.
CALL = """if (!this.remoteTabs || this.state?.doc !== document) return false;
    return Promise.resolve(this.remoteTabs(arguments[0])).then(result => JSON.stringify(result));"""
SNAPSHOT = (HERE / "capture.js").read_text()


class Gecko:
    def __init__(self, browser):
        self.b = browser
        self.raw = self.b.scratch / "frame.bgra"

    def run(self, op, **params):
        args = dict(op=op, **params)
        reply = self.b.content(CALL, args)
        if reply is False:
            reply = self.b.content(CONTROLS, args)
        if not reply or reply == "null":
            raise BrowserError("changed")
        return json.loads(reply)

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
        if not visible:
            self.raw.unlink(missing_ok=True)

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
