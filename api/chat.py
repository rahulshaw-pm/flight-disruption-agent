"""POST /api/chat {"message", "world", "session"} -> NDJSON agent events."""
import json

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # project root: agent, tools, ...

from webhttp import Base  # noqa: E402

import webstate  # noqa: E402


class handler(Base):
    def do_POST(self):
        try:
            data = self._body()
        except ValueError:
            return self._json(400, {"error": "Send a JSON object with a 'message' field."})
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def emit(ev):
            try:
                self.wfile.write((json.dumps(ev) + "\n").encode())
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        try:
            webstate.chat(data, emit)
        except Exception as e:  # never leave the browser hanging on a half-written stream
            emit({"type": "error", "message": f"Server error: {e}"})

    def do_GET(self):
        self._json(405, {"error": "Use POST."})
