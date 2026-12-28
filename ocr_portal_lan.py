"""Use the verified workplace connection for the OCR input portal only."""

import http.client
import ipaddress
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


import os
import re

PORTAL_HOST = os.environ.get('OCR_PORTAL_HOST', '').strip().lower()

def portal_url():
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*', PORTAL_HOST):
        raise ValueError('Укажите имя хоста портала в OCR_PORTAL_HOST')
    return 'https://' + PORTAL_HOST


def _portal_reachable(source_address=None):
    connection = http.client.HTTPSConnection(PORTAL_HOST, timeout=3, source_address=source_address)
    try:
        connection.request('HEAD', '/')
        return connection.getresponse().status < 500
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def verified_lan_address():
    if not PORTAL_HOST:
        return None
    if _portal_reachable():
        return None
    try:
        interfaces = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return None
    for address in dict.fromkeys(entry[4][0] for entry in interfaces):
        ipv4 = ipaddress.IPv4Address(address)
        if ipv4.is_private and not ipv4.is_loopback and not ipv4.is_link_local:
            if _portal_reachable((address, 0)):
                return address
    return None


class _PortalRequest(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Chrome performs its own TLS authentication. Do not log tunnel payloads.
        pass

    def do_GET(self):
        if self.path != '/portal.pac':
            self.send_error(404)
            return
        script = (
            'function FindProxyForURL(url, host) {\n'
            f'  if (host === "{PORTAL_HOST}" && url.substring(0, 6) === "https:") '
            f'return "PROXY 127.0.0.1:{self.server.server_port}";\n'
            '  return "DIRECT";\n'
            '}\n'
        ).encode('ascii')
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ns-proxy-autoconfig')
        self.send_header('Content-Length', str(len(script)))
        self.end_headers()
        self.wfile.write(script)

    def do_CONNECT(self):
        if self.path.casefold() != f'{PORTAL_HOST}:443':
            self.send_error(403)
            return
        try:
            upstream = socket.create_connection((PORTAL_HOST, 443), timeout=5,
                                                source_address=(self.server.lan_address, 0))
        except OSError:
            self.send_error(502, 'Workplace connection unavailable')
            return
        with upstream:
            self.send_response_only(200, 'Connection Established')
            self.end_headers()
            client = self.connection
            client.settimeout(15)
            try:
                while True:
                    ready, _, _ = select.select([client, upstream], [], [], 90)
                    if not ready:
                        return
                    for peer in ready:
                        block = peer.recv(64 * 1024)
                        if not block:
                            return
                        other = upstream if peer is client else client
                        other.sendall(block)
            except OSError:
                return


class PortalLanRoute:
    def __init__(self, address):
        server = ThreadingHTTPServer(('127.0.0.1', 0), _PortalRequest)
        server.lan_address = address
        self._server = server
        self.pac_url = f'http://127.0.0.1:{server.server_port}/portal.pac'
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .2},
                         name='ocr-portal-lan', daemon=True).start()

    def close(self):
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
