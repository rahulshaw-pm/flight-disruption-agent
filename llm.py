"""Minimal chat client for open-weight models. Standard library only.

LLM_PROVIDER=ollama (default)  -> local Ollama, e.g. qwen3:4b
LLM_PROVIDER=openai_compat     -> any hosted OpenAI-compatible endpoint serving an
                                  open-weight model (Groq, Together, OpenRouter,
                                  vLLM, LM Studio...). Set LLM_BASE_URL, LLM_API_KEY.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER = os.environ.get("LLM_PROVIDER", "ollama")
MODEL = os.environ.get("LLM_MODEL", "qwen3:4b-instruct")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
BASE_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "")
TIMEOUT = int(os.environ.get("LLM_TIMEOUT", 300))
RATE_LIMIT_BUDGET = float(os.environ.get("LLM_RATE_LIMIT_WAIT", 45))  # seconds of 429 back-off per call


class LLMError(Exception):
    pass


def _post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          # Groq's CDN rejects the default "Python-urllib" agent (error 1010)
                                          "User-Agent": "flight-disruption-agent/1.0",
                                          **(headers or {})})
    waited = 0.0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            # Free tiers (e.g. Groq: 8k tokens/min) answer 429 with a short wait. Wait it out
            # instead of failing the turn, within a budget that fits a serverless time limit.
            if e.code == 429 and waited < RATE_LIMIT_BUDGET:
                m = re.search(r"try again in ([\d.]+)s", detail)
                pause = min(float(e.headers.get("retry-after") or (m.group(1) if m else 5)) + 0.5, 20)
                time.sleep(pause)
                waited += pause
                continue
            if e.code == 429:
                raise LLMError("The free model tier is busy right now. Please wait a minute and try again.")
            raise LLMError(f"{e.code}: {detail[:300]}")
        except urllib.error.URLError as e:
            raise LLMError(f"Cannot reach the model server ({e.reason}). Is Ollama running? Try: ollama serve")


def strip_think(text):
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def chat(messages, tools):
    """messages use one internal format:
         {"role": "system"|"user"|"assistant"|"tool", "content": str,
          "tool_calls": [{"id", "name", "arguments": dict}],   # assistant only
          "tool_call_id", "name"}                                 # tool only
       Returns {"content": str, "tool_calls": [...], "usage": {...}}"""
    if PROVIDER == "ollama":
        return _ollama(messages, tools)
    return _openai_compat(messages, tools)


def _ollama(messages, tools):
    msgs = []
    for m in messages:
        out = {"role": m["role"], "content": m.get("content", "")}
        if m.get("tool_calls"):
            out["tool_calls"] = [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in m["tool_calls"]]
        if m["role"] == "tool":
            out["tool_name"] = m["name"]
        msgs.append(out)
    r = _post(f"{OLLAMA_URL}/api/chat", {
        "model": MODEL, "messages": msgs, "tools": tools, "stream": False,
        "think": False, "keep_alive": "30m",
        "options": {"temperature": 0.2, "num_ctx": 6144, "num_predict": 400},
    })
    m = r.get("message", {})
    calls = []
    for i, c in enumerate(m.get("tool_calls") or []):
        fn = c.get("function", {})
        args = fn.get("arguments") or {}
        if isinstance(args, str):
            args = _loads(args)
        calls.append({"id": f"call_{i}", "name": fn.get("name", ""), "arguments": args})
    return {"content": strip_think(m.get("content", "")), "tool_calls": calls,
            "usage": {"prompt_tokens": r.get("prompt_eval_count", 0), "output_tokens": r.get("eval_count", 0)}}


def _openai_compat(messages, tools):
    if not BASE_URL:
        raise LLMError("LLM_BASE_URL is not set for LLM_PROVIDER=openai_compat")
    msgs = []
    for m in messages:
        out = {"role": m["role"], "content": m.get("content", "")}
        if m.get("tool_calls"):
            out["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                 for c in m["tool_calls"]]
        if m["role"] == "tool":
            out["tool_call_id"] = m["tool_call_id"]
        msgs.append(out)
    body = {"model": MODEL, "messages": msgs, "tools": tools, "temperature": 0.2, "max_tokens": 600}
    if "groq.com" in BASE_URL and "qwen3" in MODEL:
        body["reasoning_effort"] = "none"  # skip Qwen3's hidden <think> pass: faster, same tool use
    r = _post(f"{BASE_URL}/chat/completions", body,
              {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None)
    m = r["choices"][0]["message"]
    calls = [{"id": c.get("id") or f"call_{i}", "name": c["function"]["name"],
              "arguments": _loads(c["function"].get("arguments") or "{}")}
             for i, c in enumerate(m.get("tool_calls") or [])]
    u = r.get("usage", {})
    return {"content": strip_think(m.get("content") or ""), "tool_calls": calls,
            "usage": {"prompt_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0)}}


def _loads(s):
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def health():
    if PROVIDER != "ollama":
        host = urllib.parse.urlparse(BASE_URL).hostname or ""
        label = next((n for k, n in (("groq", "Groq"), ("together", "Together AI"), ("openrouter", "OpenRouter"),
                                     ("fireworks", "Fireworks")) if k in host), host)
        return {"ok": bool(BASE_URL and API_KEY), "provider": PROVIDER, "model": MODEL,
                "host": f"{label} · open-weight, hosted" if label else PROVIDER,
                "hint": None if API_KEY else "LLM_API_KEY is not set"}
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as r:
            names = [m["name"] for m in json.loads(r.read()).get("models", [])]
        return {"ok": MODEL in names or f"{MODEL}:latest" in names, "provider": "ollama", "model": MODEL,
                "installed": names, "hint": None if MODEL in names else f"Run: ollama pull {MODEL}"}
    except Exception:
        return {"ok": False, "provider": "ollama", "model": MODEL, "hint": "Ollama is not running. Run: ollama serve"}
