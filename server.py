"""Local web server (standard library only).

  python3 server.py            -> http://localhost:8010

GET  /api/health   model + provider status
GET  /api/state    mock airline systems (bookings, vouchers, refunds, human queue)
POST /api/chat     {"session_id", "message"} -> streams NDJSON agent events (shared world; used by evals)
POST /api/chat     {"message", "world", "session"} -> same, with per-visitor signed state (web app)
POST /api/snapshot {"world"} -> {"world", "snapshot"}; a null world starts a fresh sandbox
POST /api/reset    restore mock data and clear all chats
"""
import json
import os
import pathlib
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import agent  # noqa: E402
import llm  # noqa: E402
import tools  # noqa: E402
import webstate  # noqa: E402

PORT = int(os.environ.get("PORT", 8010))
SESSIONS = {}
SESSION_LOCKS = {}


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "public"), **kw)

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            sys.stderr.write("%s\n" % (fmt % args))

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def _emit(self, ev):
        try:
            self.wfile.write((json.dumps(ev) + "\n").encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/api/health":
            return self._json(200, llm.health())
        if self.path == "/api/state":
            return self._json(200, tools.WORLD.snapshot())
        return super().do_GET()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})

        if self.path == "/api/reset":
            tools.WORLD.reset()
            SESSIONS.clear()
            return self._json(200, {"ok": True})

        if self.path == "/api/snapshot":
            try:
                return self._json(200, webstate.snapshot(data.get("world")))
            except webstate.BadToken:
                return self._json(200, webstate.fresh())

        if self.path == "/api/chat" and "world" in data:
            self._stream_headers()
            return webstate.chat(data, self._emit)

        if self.path == "/api/chat":
            sid = str(data.get("session_id") or "default")[:64]
            msg = str(data.get("message") or "").strip()[:2000]
            if not msg:
                return self._json(400, {"error": "empty message"})
            session = SESSIONS.setdefault(sid, tools.Session(sid))
            lock = SESSION_LOCKS.setdefault(sid, threading.Lock())

            self._stream_headers()
            with lock:
                agent.run_turn(session, msg, self._emit)
            return

        return self._json(404, {"error": "not found"})


if __name__ == "__main__":
    h = llm.health()
    print(f"Flight Disruption Agent on http://localhost:{PORT}  ·  model: {h['provider']} / {h['model']}"
          + ("" if h["ok"] else f"  ·  WARNING: {h.get('hint')}"))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
