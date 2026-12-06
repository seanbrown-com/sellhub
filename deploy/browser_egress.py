"""HTTPS-only forward proxy for a private marketplace viewer."""
import ipaddress
import os
import re
import select
import socket
import socketserver

from .viewer_policy import SELLER_COMPOSERS, composer_host, craigslist_host, facebook_host, offerup_host, offerup_upload_host


def public_addresses(host):
    addresses = []
    for family, _, _, _, address in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
            raise OSError("Non-public marketplace destination.")
        addresses.append((family, address))
    return addresses


class Relay(socketserver.StreamRequestHandler):
    timeout = 8

    @staticmethod
    def allows(host):
        marketplace = os.getenv("SELLHUB_VIEWER_MARKETPLACE", "offerup")
        if marketplace == "craigslist":
            return craigslist_host(host)
        if marketplace == "facebook":
            return facebook_host(host)
        if marketplace in SELLER_COMPOSERS:
            return composer_host(marketplace, host)
        return marketplace == "offerup" and bool(host) and (offerup_host(host) or host == offerup_upload_host())

    def handle(self):
        line = self.rfile.readline(4096)
        match = re.fullmatch(rb"CONNECT ([a-z0-9.-]{1,253}):443 HTTP/1\.[01]\r\n", line)
        host = match[1].decode() if match else ""
        if not self.allows(host):
            self.connection.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            return
        for _ in range(24):
            header = self.rfile.readline(4096)
            if header == b"\r\n":
                break
            if not header.endswith(b"\r\n"):
                return
        else:
            return
        try:
            addresses = public_addresses(host)
        except OSError:
            self.connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return
        for family, address in addresses:
            with socket.socket(family, socket.SOCK_STREAM) as peer:
                peer.settimeout(6)
                try:
                    peer.connect(address)
                except OSError:
                    continue
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                try:
                    self.relay(peer)
                except OSError:
                    pass
                return
        self.connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")

    def relay(self, peer):
        endpoints = {self.connection: peer, peer: self.connection}
        while ready := select.select(list(endpoints), [], [], 45)[0]:
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                endpoints[source].sendall(data)


if __name__ == "__main__":
    with socketserver.ThreadingTCPServer(("0.0.0.0", 3002), Relay) as server:
        server.daemon_threads = True
        server.serve_forever()
