"""Stateless chat for the hosted version (Vercel).

Serverless functions keep no memory between requests, so each visitor's copy
of the airline (World) and their chat (Session) travel with the browser as two
signed tokens. The server checks the signature, rebuilds the state, runs one
agent turn, and hands back fresh tokens.

The HMAC signature matters: without it a visitor could edit their token to
mark someone else's booking as verified and bypass the identity guardrail.
Each visitor gets a private sandbox, so nobody can change anyone else's demo.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import zlib

import agent
import tools

SECRET = (os.environ.get("STATE_SECRET") or secrets.token_hex(32)).encode()
WORLD_FIELDS = ("flights", "bookings", "vouchers", "refunds", "claims", "human_queue")
SESSION_FIELDS = ("messages", "turn", "verified_ref", "offered")
MAX_TURNS = 25        # per chat, keeps one visitor from burning the model quota
MAX_TOKEN = 300_000   # bytes


class BadToken(Exception):
    pass


def _sign(kind, data):
    raw = base64.urlsafe_b64encode(zlib.compress(json.dumps(data, separators=(",", ":")).encode())).decode()
    mac = hmac.new(SECRET, f"{kind}.{raw}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{mac}"


def _verify(kind, token):
    if not token:
        return None
    try:
        raw, mac = str(token)[:MAX_TOKEN].rsplit(".", 1)
        good = hmac.new(SECRET, f"{kind}.{raw}".encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(mac, good):
            raise BadToken(kind)
        return json.loads(zlib.decompress(base64.urlsafe_b64decode(raw)))
    except BadToken:
        raise
    except Exception:
        raise BadToken(kind)


def load_world(token):
    w = tools.World()
    data = _verify("world", token)
    if data:
        for k in WORLD_FIELDS:
            setattr(w, k, data[k])
    return w


def load_session(token):
    s = tools.Session("web")
    data = _verify("session", token)
    if data:
        for k in SESSION_FIELDS:
            setattr(s, k, data[k])
    return s


def world_token(w):
    return _sign("world", {k: getattr(w, k) for k in WORLD_FIELDS})


def session_token(s):
    return _sign("session", {k: getattr(s, k) for k in SESSION_FIELDS})


def fresh():
    """A brand-new sandbox: what a first-time visitor (or Reset) gets."""
    w = tools.World()
    return {"world": world_token(w), "snapshot": w.snapshot()}


def snapshot(token):
    w = load_world(token)
    return {"world": world_token(w), "snapshot": w.snapshot()}


def chat(data, emit):
    """Run one agent turn. data = {"message", "world": token|None, "session": token|None}.
    Streams the usual agent events, then a final {"type": "tokens", ...} event."""
    msg = str(data.get("message") or "").strip()[:2000]
    if not msg:
        emit({"type": "error", "message": "Type a message first."})
        return
    try:
        world = load_world(data.get("world"))
        session = load_session(data.get("session"))
    except BadToken:
        emit({"type": "error", "message": "Your demo session expired. Press Reset to start a fresh one."})
        emit({"type": "expired"})
        return
    if agent.llm.PROVIDER != "ollama" and not agent.llm.API_KEY:
        emit({"type": "error", "message": "The model isn't connected yet (LLM_API_KEY is not set on the server)."})
        return
    if session.turn >= MAX_TURNS:
        emit({"type": "error", "message": f"This chat hit the {MAX_TURNS}-message demo limit. Pick a passenger to start a new chat."})
        return

    tools.use_world(world)

    def relay(ev):
        if ev.get("type") == "state":  # no shared /api/state here: ship the visitor's snapshot inline
            ev = {**ev, "snapshot": world.snapshot()}
        emit(ev)

    agent.run_turn(session, msg, relay)
    emit({"type": "tokens", "world": world_token(world), "session": session_token(session),
          "snapshot": world.snapshot()})
