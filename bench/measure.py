# SPDX-License-Identifier: MPL-2.0
"""Offline host cost and encoded payload, including the wire header."""

import os
import statistics
import time
from collections import defaultdict

from remote_tabs.browser import firefox
from remote_tabs.protocol import command, packet
from remote_tabs.tab import Tab


def measure(tab):
    results = defaultdict(list)

    def request(label, op, **args):
        q = command(dict(op=op, rev=tab.rev, frame=tab.frame, **args))
        start = time.perf_counter()
        response, pixels = tab.request(q)
        size = len(packet(response, pixels))
        elapsed = (time.perf_counter() - start) * 1000
        if response.get("refused"):
            raise RuntimeError(response["refused"])
        results[label].append((elapsed, size))
        return response

    scene = request("First two screens", "sample")
    print(f"Firefox {scene['version']}  ·  2560 × 1600  ·  local fixture")
    # Locate the actual button in the current font environment.
    x, v = tab.b.content("""
        const r=document.getElementById("toggle").getBoundingClientRect()
        return [Math.floor(r.x+r.width/2),Math.floor(r.y+r.height/2)]
    """)
    target = request("Hover", "hover", x=x, v=v, y=0)["hit"]["id"]
    for _ in range(6):
        request("Click and update", "point", x=x, v=v, y=0, id=target)
    strips = {0: scene["strip"], 800: scene["ahead"]["id"]}
    for y in range(1600, 4801, 800):
        strips[y] = request("Prefetch", "strip", y=y)["strip"]
    for y in (330, 1550, 2370, 3005, 1940, 45):
        first = y // 800 * 800
        ids = [strips[first], strips[first + 800]]
        request("Scroll and correct", "sync", y=y, scroll=True, strips=ids)
    time.sleep(0.5)
    for _ in range(6):
        request("Stationary poll", "sync", y=45)
    print(f"{'Operation':<22} {'n':>3} {'median ms':>12} {'median bytes':>14}")
    for label, samples in results.items():
        elapsed, size = map(statistics.median, zip(*samples))
        print(f"{label:<22} {len(samples):>3} {elapsed:>12.1f} {size:>14,.0f}")


if __name__ == "__main__":
    with firefox(os.environ.get("FIREFOX", "firefox")) as browser:
        measure(Tab(browser))
