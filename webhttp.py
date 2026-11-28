"""Shared HTTP helpers for the Vercel functions in api/. The model key stays in Vercel's
environment (LLM_API_KEY) and never reaches the browser."""
import json
from http.server import BaseHTTPRequestHandler

MAX_BODY = 400_000


class Base(BaseHTTPRequestHandler):
    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("too large")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
