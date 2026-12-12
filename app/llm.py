"""Thin Gemini wrapper (google-genai). Works with an AI Studio key (GEMINI_API_KEY)
or Vertex AI on Cloud Run (GOOGLE_GENAI_USE_VERTEXAI=true + GOOGLE_CLOUD_PROJECT/LOCATION).

Free-tier friendly:
* responses are cached in SQLite by prompt hash, so re-running the same documents costs no quota;
* each model has its own daily quota, so on a daily 429 the call moves to the next model in GEMINI_MODELS;
* short per-minute 429s are waited out using the server's retryDelay.
"""
import hashlib
import json
import re
import threading
import time

from . import config, store

_client = None
_exhausted = {}  # model -> unix time when its quota resets
_lock = threading.Lock()
last_model = None  # model that served the most recent call (shown in the audit trail)

store.ex("CREATE TABLE IF NOT EXISTS llm_cache (key TEXT PRIMARY KEY, model TEXT, response TEXT, created_at REAL)")


def _get():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client()
    return _client


def _retry_seconds(err):
    m = re.search(r"retryDelay'?:\s*'(\d+)s", err) or re.search(r"retry in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s", err)
    if not m:
        return 60.0
    if len(m.groups()) == 1:
        return float(m.group(1))
    h, mi, s = m.groups()
    return int(h or 0) * 3600 + int(mi or 0) * 60 + float(s)


def _models():
    now = time.time()
    return [m for m in config.GEMINI_MODELS if _exhausted.get(m, 0) <= now]


def _call(build_contents, want_json, cache_key):
    global last_model
    hit = store.one("SELECT model, response FROM llm_cache WHERE key = ?", (cache_key,))
    if hit:
        last_model = f"{hit['model']} (cached)"
        return json.loads(hit["response"]) if want_json else hit["response"]

    from google.genai import types
    cfg = types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json" if want_json else None)
    errors = []
    for model in _models():
        for attempt in range(3):
            try:
                with _lock:  # one request at a time keeps us under per-minute limits
                    resp = _get().models.generate_content(model=model, contents=build_contents(), config=cfg)
                out = json.loads(resp.text) if want_json else (resp.text or "")
                store.ex("INSERT OR REPLACE INTO llm_cache VALUES (?, ?, ?, ?)",
                         (cache_key, model, resp.text or "", time.time()))
                last_model = model
                return out
            except json.JSONDecodeError as e:
                errors.append(f"{model}: bad JSON")
                continue
            except Exception as e:
                msg = str(e)
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                    wait = _retry_seconds(msg)
                    if "PerDay" in msg or wait > 90:
                        _exhausted[model] = time.time() + wait
                        errors.append(f"{model}: daily quota exhausted")
                        break  # next model
                    time.sleep(min(wait, 60))
                    continue
                if "404" in msg or "NOT_FOUND" in msg:
                    _exhausted[model] = time.time() + 86400
                    errors.append(f"{model}: not available")
                    break
                errors.append(f"{model}: {msg[:120]}")
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("all Gemini models failed: " + "; ".join(errors[-4:]) if errors else "no Gemini model available (all quotas exhausted)")


def generate_json(prompt, parts=None):
    key = hashlib.sha256(("json|" + prompt).encode()).hexdigest()
    return _call(lambda: [prompt] + list(parts or []), True, key)


def transcribe(data, mime_type):
    """OCR a scanned PDF or image into plain text with Gemini's multimodal input."""
    from google.genai import types
    instr = ("Transcribe all text in this document verbatim. Render tables as pipe-separated rows. "
             "Keep footnote markers next to the values they qualify. Output plain text only.")
    key = hashlib.sha256(b"ocr|" + data).hexdigest()
    return _call(lambda: [instr, types.Part.from_bytes(data=data, mime_type=mime_type)], False, key)


def seed_cache(path):
    """Load bundled responses (samples/llm_cache.json) so the hosted sample demo costs no quota."""
    import os
    if os.path.exists(path) and not store.one("SELECT key FROM llm_cache LIMIT 1"):
        for r in json.load(open(path, encoding="utf-8")):
            store.ex("INSERT OR IGNORE INTO llm_cache VALUES (?, ?, ?, ?)", (r["key"], r["model"], r["response"], r["created_at"]))


def status():
    now = time.time()
    return {m: ("exhausted, resets in %dm" % ((_exhausted[m] - now) // 60) if _exhausted.get(m, 0) > now else "ok")
            for m in config.GEMINI_MODELS}
