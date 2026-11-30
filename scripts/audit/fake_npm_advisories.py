"""Serve a fixture as npm's bulk advisory response, so `npm audit` judges a known report.

Usage: python3 fake_npm_advisories.py FIXTURE.json PORT
Only the bulk advisory endpoint answers; package metadata requests get 404.
"""

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BULK = "/-/npm/v1/security/advisories/bulk"


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        if self.path != BULK:
            return self._send(404, b"")
        with open(sys.argv[1], "rb") as f:
            self._send(200, f.read())

    def do_GET(self):
        self._send(404, b"")

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
