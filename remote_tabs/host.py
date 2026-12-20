# SPDX-License-Identifier: MPL-2.0
"""Run the browser side over a trusted binary stdio channel."""

import argparse
import json
import select
import sys
import time

from .browser import BrowserError, firefox
from .protocol import MAX_COMMAND, command, packet
from .tab import Tab


def serve(tab, source, sink):
    # The channel is lockstep. While a visible viewer polls, Firefox stays
    # active. Silence means the viewer is hidden, idle, or disconnected.
    channel = select.poll()
    channel.register(source, select.POLLIN)
    while True:
        inactive = tab.rev and not channel.poll(8000)
        if inactive:
            tab.gecko.active(False)
        line = source.readline(MAX_COMMAND + 1)
        if len(line) > MAX_COMMAND or not line.endswith(b"\n"):
            return
        start = time.monotonic()
        try:
            if inactive:
                tab.gecko.active(True)
                tab.state["paint"] = -1
                tab.band = None
            q = command(json.loads(line))
            meta, pixels = tab.request(q)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            meta, pixels = dict(refused="request"), b""
        except BrowserError as exc:
            reason = (
                "changed"
                if exc.args[0] in ("changed", "no such window", "no such frame")
                else "render"
            )
            meta, pixels = dict(refused=reason), b""
        meta["ms"] = round(1000 * (time.monotonic() - start), 1)
        sink.write(packet(meta, pixels))
        sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firefox", default="firefox")
    args = parser.parse_args()
    with firefox(args.firefox) as b:
        serve(Tab(b), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
