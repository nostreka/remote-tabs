# SPDX-License-Identifier: MPL-2.0
"""Serve the local viewer and lazily open an authenticated channel to the host."""

import argparse
import contextlib
import html
import json
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .protocol import MAX_COMMAND, address, command, json_bytes, packet, read_reply

STATIC = Path(__file__).parent / "static"
TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
}


@contextlib.contextmanager
def child(cmd):
    # The viewer never constructs a shell command or passes page data in argv.
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        yield proc.stdout, proc.stdin
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.stdout.close()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


def failure(reason):
    return packet({"refused": reason})[4:]


class Bridge:
    def __init__(self, pair):
        self.pair = pair
        self.lock = threading.Lock()
        self.replies = threading.Lock()
        self.lost = False
        self.owner = None
        self.thread = False
        self.session = contextlib.ExitStack()
        self.last = 0

    def close(self):
        with self.replies:
            self.owner = None
            self.thread = False
            self.lost = False
            self.session.close()

    def release(self, owner):
        with self.lock:
            if owner == self.owner:
                if self.thread:
                    self.owner = None
                    self.last = time.monotonic()
                else:
                    self.close()

    def expire(self, idle):
        if (self.owner or self.thread) and self.lock.acquire(False):
            try:
                if not self.replies.locked() and time.monotonic() - self.last > idle:
                    self.close()
            finally:
                self.lock.release()

    def exchange(self, owner, q):
        body = json_bytes(q) + b"\n"
        if len(body) > MAX_COMMAND:
            return failure("request")
        with self.lock:
            try:
                if self.lost:
                    self.close()
                if q["op"] == "attach":
                    if not self.thread:
                        return failure("expired")
                    self.owner = owner
                elif owner != self.owner:
                    if self.thread or q["op"] not in ("go", "sample"):
                        return failure("expired")
                    self.close()
                    self.source, self.sink = self.session.enter_context(self.pair())
                    self.thread = q.get("thread", False)
                    self.owner = owner
                self.sink.write(body)
                self.sink.flush()
                # Reserve our reply before allowing another write. At most
                # one writer can be ahead of the reader, in strict FIFO order.
                self.replies.acquire()
            except (OSError, EOFError, RuntimeError, subprocess.SubprocessError):
                self.close()
                return failure("connection")
        try:
            if not self.lost:
                return read_reply(self.source)
        except (OSError, EOFError):
            # A second request may already be on the wire. Neither operation
            # can be retried or read from a replacement session.
            self.lost = True
        finally:
            self.last = time.monotonic()
            self.replies.release()
        with self.lock:
            if self.lost:
                self.close()
        return failure("connection")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 55

    def log_message(self, *args):
        pass

    def reply(self, body=b"", content_type="application/octet-stream", status=200):
        self.send_response(status)
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'; object-src 'none'",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        if status != 204:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") not in self.server.hosts:
            return self.reply(status=403)
        path = self.path.partition("?")[0]
        if path == "/":
            path = "/index.html"
        file = self.server.files.get(path)
        if file is None:
            return self.reply(status=404)
        body = file.read_bytes()
        if self.server.thread and path == "/index.html":
            with self.server.bridge.lock:
                attached = self.server.bridge.thread
            initial = b"" if attached else html.escape(self.server.initial).encode()
            resume = b" data-resume" if attached else b""
            body = body.replace(
                b"<body>", b'<body data-thread="' + initial + b'"' + resume + b">", 1
            )
        self.reply(body, TYPES[file.suffix] + "; charset=utf-8")

    def do_POST(self):
        host = self.headers.get("Host", "")
        if (
            self.path not in ("/call", "/close", "/alive")
            or host not in self.server.hosts
            or self.headers.get("Origin") != "http://" + host
            or self.headers.get("Content-Type") != "application/json"
            or self.headers.get("Transfer-Encoding") is not None
        ):
            self.close_connection = True
            return self.reply(status=403)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= MAX_COMMAND:
                raise ValueError()
            d = json.loads(self.rfile.read(n))
            owner = d["view"]
            if not isinstance(owner, str) or not re.fullmatch(r"[a-z0-9-]{16,64}", owner):
                raise ValueError()
            if self.path == "/alive":
                bridge = self.server.bridge
                with bridge.lock:
                    if self.server.thread and bridge.owner == owner:
                        bridge.last = time.monotonic()
                return self.reply(status=204)
            if self.path == "/close":
                self.server.bridge.release(owner)
                return self.reply(status=204)
            # Only the operator can opt into returning page text.
            d.pop("thread", None)
            q = command(d)
            if q["op"] == "attach" and not self.server.thread:
                raise ValueError()
            if self.server.thread:
                if q["op"] == "sample":
                    raise ValueError()
                if q["op"] == "go":
                    q["thread"] = True
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            self.close_connection = True
            return self.reply(failure("request"))
        result = self.server.bridge.exchange(owner, q)
        self.reply(result)


class LocalServer(ThreadingHTTPServer):
    def __init__(self, port, pair, idle, *, thread=False, initial=""):
        super().__init__(("127.0.0.1", port), Handler)
        self.hosts = {f"localhost:{self.server_port}", f"127.0.0.1:{self.server_port}"}
        self.files = {
            "/" + f.name: f for f in STATIC.iterdir() if f.suffix in TYPES and f.is_file()
        }
        self.files["/index.html"] = self.files.pop("/embedded.html")
        self.idle = idle
        self.thread = thread
        self.initial = initial
        self.bridge = Bridge(pair)

    def handle_error(self, *args):
        pass

    def server_close(self):
        super().server_close()
        with self.bridge.lock:
            self.bridge.close()


def start(pair, port=57119, idle=600, lifetime=None, *, thread=False, initial=""):
    with LocalServer(port, pair, idle, thread=thread, initial=initial) as app:
        app.timeout = 2
        print(f"http://localhost:{app.server_port}/", flush=True)
        started = time.monotonic()
        try:
            while not lifetime or time.monotonic() - started < lifetime:
                app.handle_request()
                app.bridge.expire(idle)
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=57119, type=int)
    parser.add_argument("--idle", default=600, type=int)
    parser.add_argument(
        "--thread", action="store_true", help="compact viewer with accessible page text"
    )
    parser.add_argument(
        "--url-stdin", action="store_true", help="read the initial HTTPS URL from stdin"
    )
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="trusted channel, e.g. ssh -T host ..."
    )
    args = parser.parse_args()
    cmd = args.command
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        parser.error("supply the host command after --")
    initial = ""
    if args.url_stdin:
        if not args.thread:
            parser.error("--url-stdin requires --thread")
        try:
            initial = address(sys.stdin.readline(4098).rstrip("\n"))
        except ValueError:
            parser.error("expected a public HTTPS URL on stdin")
    start(
        lambda: child(cmd),
        port=args.port,
        idle=args.idle,
        thread=args.thread,
        initial=initial,
    )


if __name__ == "__main__":
    main()
