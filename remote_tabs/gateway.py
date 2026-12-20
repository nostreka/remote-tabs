# SPDX-License-Identifier: MPL-2.0
"""HTTPS-only proxy for isolated browser experiments. No request logs."""

import contextlib
import ipaddress
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def public_address(addr):
    ip = ipaddress.ip_address(addr[0])
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if ip.version == 4:
        return True
    return (
        not ip.ipv4_mapped
        and not ip.sixtofour
        and not ip.teredo
        and ip in ipaddress.ip_network("2000::/3")
    )


class Tunnel(BaseHTTPRequestHandler):
    rbufsize = 0
    timeout = 12

    def log_message(self, *a):
        pass

    def do_CONNECT(self):
        host, _, port = self.path.lower().rpartition(":")
        if (
            port != "443"
            or not host.isascii()
            or not all(c.isalnum() or c in ".-" for c in host)
            or "." not in host
            or host.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa"))
        ):
            return self.send_error(403)
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return self.send_error(502)
        # Connect only to an address from this checked answer, with no second resolution.
        if not all(public_address(item[4]) for item in addresses):
            return self.send_error(403)
        for family, _, _, _, addr in sorted(addresses, key=lambda a: a[0] != socket.AF_INET)[:4]:
            peer = socket.socket(family, socket.SOCK_STREAM)
            peer.settimeout(4)
            try:
                peer.connect(addr)
                break
            except OSError:
                peer.close()
        else:
            return self.send_error(502)
        with peer:
            self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            peer.settimeout(20)
            while True:
                ready, _, _ = select.select([self.connection, peer], [], [], 45)
                if not ready:
                    return
                for src in ready:
                    buf = src.recv(65536)
                    if not buf:
                        return
                    (self.connection if src is peer else peer).sendall(buf)


class Network(ThreadingHTTPServer):
    request_queue_size = 96

    def handle_error(self, *a):
        pass


@contextlib.contextmanager
def gateway():
    with Network(("127.0.0.1", 0), Tunnel) as proxy:
        threading.Thread(target=proxy.serve_forever, args=(0.05,), daemon=True).start()
        try:
            yield proxy
        finally:
            proxy.shutdown()
