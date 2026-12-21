# SPDX-License-Identifier: MPL-2.0
"""Run the browser side over a trusted binary stdio channel."""

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait

from .browser import BrowserError, firefox
from .protocol import MAX_COMMAND, command, packet
from .tab import Tab


def render(tab, line):
    start = time.monotonic()
    try:
        meta, pixels = tab.request(command(json.loads(line)))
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


def serve(tab, source, sink):
    # Only this thread touches Gecko. Allow one more capture while the
    # preceding reply is going over the wire, without queuing large images.
    with ThreadPoolExecutor(max_workers=2) as io:
        writing = None
        while True:
            # Wait on the buffered reader itself. Polling its file descriptor
            # can miss the second command already in the read-ahead buffer.
            incoming = io.submit(source.readline, MAX_COMMAND + 1)
            inactive = tab.rev and not wait([incoming], timeout=8).done
            if inactive:
                tab.active(False)
            line = incoming.result()
            if len(line) > MAX_COMMAND or not line.endswith(b"\n"):
                break
            if inactive:
                tab.active(True)
            reply = render(tab, line)
            if writing:
                writing.result()
            writing = io.submit(send, sink, *reply)
            del reply, line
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
