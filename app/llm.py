"""Free AI providers behind one function. Both speak the OpenAI chat format, so swapping is a config change."""
import logging
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait

import httpx

log = logging.getLogger("llm")

GEMINI = dict(url="https://generativelanguage.googleapis.com/v1beta/openai", key="GEMINI_API_KEY")
GROQ = dict(url="https://api.groq.com/openai/v1", key="GROQ_API_KEY")
# Tried in this order. Free Gemini models are often overloaded one at a time, and each Groq model has
# its own small limit per minute, so both have a spare.
PROVIDERS = {
    "gemini": dict(GEMINI, model_env="GEMINI_MODEL", model="gemini-3.5-flash-lite"),
    "gemini-spare": dict(GEMINI, model_env="GEMINI_SPARE_MODEL", model="gemini-3.1-flash-lite"),
    "groq": dict(GROQ, model_env="GROQ_MODEL", model="openai/gpt-oss-120b"),
    "groq-spare": dict(GROQ, model_env="GROQ_SPARE_MODEL", model="openai/gpt-oss-20b"),
}


class AIDown(Exception):
    """No provider could answer."""


def available():
    return [n for n, p in PROVIDERS.items() if os.getenv(p["key"])]


def model_of(name):
    return os.getenv(PROVIDERS[name]["model_env"]) or PROVIDERS[name]["model"]


# Google's documented placeholder for tool calls that another model made.
OTHER_MODEL = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def _clean(messages, name):
    """Gemini attaches a signature to its tool calls and needs one back; Groq rejects it. This lets either continue the other's work."""
    out = []
    for m in messages:
        if m.get("tool_calls"):
            calls = [{k: c[k] for k in ("id", "type", "function") if k in c} for c in m["tool_calls"]]
            if name.startswith("gemini"):
                signed = any(c.get("extra_content") for c in m["tool_calls"])
                for i, c in enumerate(m["tool_calls"]):          # parallel calls carry one signature, on the first
                    if c.get("extra_content") or (i == 0 and not signed):
                        calls[i]["extra_content"] = c.get("extra_content") or OTHER_MODEL
            m = {"role": "assistant", "content": m.get("content") or "", "tool_calls": calls}
        out.append(m)
    return out


def _post(name, messages, tools):
    p = PROVIDERS[name]
    body = {"model": model_of(name), "messages": _clean(messages, name), "temperature": 0}
    if tools:
        body["tools"] = tools
    try:
        r = httpx.post(p["url"] + "/chat/completions", json=body, timeout=25, headers={"Authorization": f"Bearer {os.environ[p['key']]}"})
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        d = r.json()
        msg = d["choices"][0]["message"]
        if not (msg.get("content") or msg.get("tool_calls")):
            return None, "empty reply"
        return (msg, name, (d.get("usage") or {}).get("total_tokens", 0)), ""
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as x:
        return None, type(x).__name__


_pool = ThreadPoolExecutor(24)
_failed = {}          # provider -> when it last failed
PATIENCE = 5          # seconds before the next provider is asked as well; normal replies take 2 to 5


def chat(messages, tools, names, post=_post):
    """Asks the first provider. If it fails or is slow, also asks the next, and uses whichever answers first.
    Returns (message, provider used, tokens). Raises AIDown if none work."""
    errors = []
    for wait in (2, 8, 0):
        # A provider that failed in the last minute goes to the back of the queue.
        queue, running = sorted(names, key=lambda n: time.time() - _failed.get(n, 0) < 60), {}
        while queue or running:
            if queue:
                name = queue.pop(0)
                running[_pool.submit(post, name, messages, tools)] = name
            done, _ = futures_wait(running, timeout=PATIENCE if queue else None, return_when=FIRST_COMPLETED)
            for f in done:
                name, (answer, error) = running.pop(f), f.result()
                if answer:
                    if errors:
                        log.info("%s answered after: %s", name, "; ".join(errors))
                    return answer
                _failed[name] = time.time()
                errors.append(f"{name}: {error}")
        if names:
            time.sleep(wait)          # overloads and per-minute limits often clear after a short wait
    raise AIDown("; ".join(errors) or "no AI key is set")


def transcribe(audio: bytes, filename="voice.ogg") -> str:
    """Voice note to text with Whisper on Groq. The prompt teaches it our names."""
    r = httpx.post(PROVIDERS["groq"]["url"] + "/audio/transcriptions", timeout=60,
                   headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
                   files={"file": (filename, audio)},
                   data={"model": os.getenv("WHISPER_MODEL") or "whisper-large-v3", "temperature": "0",
                         "prompt": "Restaurant finance question, English or Hinglish. Zomato, Swiggy, vendor, overdue, payout, outlet, "
                                   "Koramangala, Indiranagar, HSR Layout, Whitefield, Jayanagar, JP Nagar, Malleshwaram, Electronic City, lakh, crore."})
    r.raise_for_status()
    return r.json()["text"].strip()
