# SPDX-License-Identifier: MPL-2.0
"""Run the browser side over a trusted binary stdio channel."""

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait

from .browser import BrowserError, firefox
from .protocol import HEIGHT, MAX_COMMAND, command, packet
from .tab import Tab


def render(tab, line, prepared=None):
    start = time.monotonic()
    try:
        q = command(json.loads(line))
        meta, pixels = prepared[1] if prepared and q == prepared[0] else tab.request(q)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        meta, pixels = dict(refused="request"), b""
    except BrowserError as exc:
        reason = (
            "changed" if exc.args[0] in ("changed", "no such window", "no such frame") else "render"
        )
        meta, pixels = dict(refused=reason), b""
    meta["ms"] = round(1000 * (time.monotonic() - start), 1)
    return meta, pixels


def send(sink, meta, pixels):
    sink.write(packet(meta, pixels))
    sink.flush()


def prefetch(tab, incoming):
    # The first response already contains two screens. Prepare the next
    # one while those pixels travel to the viewer. Only the very next
    # command can consume it, and only if it requests exactly this strip.
    q = dict(op="strip", rev=tab.rev, y=2 * HEIGHT)
    start = time.monotonic()
    try:
        reply = tab.request(q)
    except (BrowserError, ValueError):
        return None
    elapsed = time.monotonic() - start
    if "strip" in reply[0] and wait([incoming], timeout=0.5).done:
        reply[0]["preparedMs"] = round(1000 * elapsed, 1)
        return q, reply


def serve(tab, source, sink):
    # Only this thread touches Gecko. Allow one more capture while the
    # preceding reply is going over the wire, without queuing large images.
    with ThreadPoolExecutor(max_workers=2) as io:
        writing = None
        ahead = False
        while True:
            # Wait on the buffered reader itself. Polling its file descriptor
            # can miss the second command already in the read-ahead buffer.
            incoming = io.submit(source.readline, MAX_COMMAND + 1)
            prepared = prefetch(tab, incoming) if ahead and not incoming.done() else None
            # A reader can stay on the same screen for minutes while the
            # viewer continues polling for changes. Drop scratch space between
            # gestures, but only suspend Firefox when polling has also stopped.
            inactive = False
            if tab.rev and not wait([incoming], timeout=1).done:
                tab.release_scratch()
                inactive = not wait([incoming], timeout=7).done
                if inactive:
                    tab.active(False)
            line = incoming.result()
            if len(line) > MAX_COMMAND or not line.endswith(b"\n"):
                break
            if inactive:
                tab.active(True)
            reply = render(tab, line, prepared)
            ahead = "ahead" in reply[0] and reply[0]["height"] > 2 * HEIGHT
            if writing:
                writing.result()
            writing = io.submit(send, sink, *reply)
            del reply, line, prepared
        if writing:
            writing.result()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firefox", default="firefox")
    args = parser.parse_args()
    with firefox(args.firefox) as b:
        serve(Tab(b), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
