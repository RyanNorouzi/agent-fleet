# /// script
# requires-python = ">=3.10"
# dependencies = ["fastapi>=0.115", "uvicorn>=0.30", "httpx>=0.27"]
# ///
"""
Council server — a "mixture of agents" gateway in front of FCC.

Exposes an OpenAI-compatible endpoint (default http://127.0.0.1:8099/v1) with:

  * "council"        -> fans the request out to several models IN PARALLEL,
                        then a strong model synthesizes the single best answer.
  * "council-strong" -> just the one strong model (fast, no fan-out).
  * "groq-oss-120b"  -> Groq GPT-OSS 120B, routed DIRECT to Groq.
  * "groq-qwen"      -> Groq Qwen3.8 27B, routed DIRECT to Groq.

Why "direct to Groq": FCC v6.19.55 crashes when processing Groq responses
(Groq returns HTTP 200, then FCC raises TypeError: "Decimal is not JSON
serializable"). Groq itself works fine, so for any Groq model this gateway calls
https://api.groq.com directly, bypassing the bug. The Groq key is read from
~/.fcc/.env at startup and never leaves this machine.

Everything else is routed through FCC (127.0.0.1:8082), using your own keys.

Config via env vars (all optional): FCC_BASE, COUNCIL_MODELS, SYNTH_MODEL,
COUNCIL_PORT, DRAFT_TOKENS, GROQ_API_KEY (overrides the .env lookup).
"""
import os, re, json, time, asyncio, uuid
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx

FCC = os.environ.get("FCC_BASE", "http://127.0.0.1:8082/v1").rstrip("/")
GROQ = "https://api.groq.com/openai/v1"
PORT = int(os.environ.get("COUNCIL_PORT", "8099"))
DRAFT_TOKENS = int(os.environ.get("DRAFT_TOKENS", "1200"))

# Short aliases -> real Groq model ids (routed direct to Groq).
GROQ_ALIASES = {
    "groq-oss-120b": "openai/gpt-oss-120b",
    "groq-oss-20b": "openai/gpt-oss-20b",
    "groq-qwen": "qwen/qwen3.8-27b",
}

# The panel: mix of families for real diversity (NVIDIA Nemotron + Groq GPT-OSS + Qwen).
COUNCIL = [m.strip() for m in os.environ.get(
    "COUNCIL_MODELS",
    "anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b,"
    "groq-oss-120b,"
    "groq-qwen"
).split(",") if m.strip()]
SYNTH = os.environ.get(
    "SYNTH_MODEL", "anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b")


def _load_groq_key():
    if os.environ.get("GROQ_API_KEY"):
        return os.environ["GROQ_API_KEY"]
    path = os.path.expanduser("~/.fcc/.env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if "GROQ_API_KEY" in line:
                    m = re.search(r"gsk_[A-Za-z0-9]+", line)
                    if m:
                        return m.group(0)
    except Exception as e:
        print(f"[council] could not read groq key: {e}")
    return None


GROQ_KEY = _load_groq_key()
FCC_HEADERS = {"Authorization": "Bearer local", "Content-Type": "application/json"}


def _resolve(model):
    """Return (base_url, real_model, headers) for a given virtual model id."""
    if model in GROQ_ALIASES:
        return GROQ, GROQ_ALIASES[model], _groq_headers()
    if "/groq/" in model:
        return GROQ, model.split("/groq/", 1)[1], _groq_headers()
    return FCC, model, FCC_HEADERS


def _groq_headers():
    if not GROQ_KEY:
        raise RuntimeError("Groq key not found in ~/.fcc/.env")
    return {"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"}


EDITOR_SYSTEM = (
    "You are the editor-in-chief of a panel of expert AI models. You receive a user "
    "request and several independent candidate answers to it. Produce the single best "
    "possible answer: merge their strengths, fix mistakes, resolve contradictions, keep "
    "every correct and useful detail, and drop the rest. If candidates disagree on a fact, "
    "reason about which is right rather than averaging. Write a direct, final answer. Never "
    "mention that drafts, candidates, or multiple models were involved."
)

app = FastAPI()


@app.get("/v1/models")
async def list_models():
    ids = ["council", "council-strong"] + list(GROQ_ALIASES.keys())
    return {"object": "list",
            "data": [{"id": i, "object": "model", "owned_by": "council", "created": 0}
                     for i in ids]}


def _flatten(content):
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def _serialize(messages):
    return "\n".join(f"{m.get('role', 'user').upper()}: {_flatten(m.get('content'))}"
                     for m in messages)


async def _call(model, messages, max_tokens=None, timeout=200):
    base, real, headers = _resolve(model)
    payload = {"model": real, "messages": messages, "stream": False}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    async with httpx.AsyncClient() as client:
        r = await client.post(f"{base}/chat/completions", headers=headers,
                              timeout=timeout, json=payload)
        r.raise_for_status()
        return r.json()["choices"][0]["message"].get("content") or ""


async def _draft(model, messages):
    try:
        return (model, await _call(model, messages, max_tokens=DRAFT_TOKENS, timeout=150))
    except Exception as e:
        print(f"[council] draft failed for {model}: {e}")
        return (model, None)


def _chunk(cid, created, model, delta, finish=None):
    obj = {"id": cid, "object": "chat.completion.chunk", "created": created,
           "model": model, "choices": [{"index": 0, "delta": delta,
                                         "finish_reason": finish}]}
    return f"data: {json.dumps(obj)}\n\n"


def _sse(text, model):
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    yield _chunk(cid, created, model, {"role": "assistant"})
    for i in range(0, len(text), 60):
        yield _chunk(cid, created, model, {"content": text[i:i + 60]})
    yield _chunk(cid, created, model, {}, finish="stop")
    yield "data: [DONE]\n\n"


def _full(text, model):
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


def _reply(text, model, stream):
    return StreamingResponse(_sse(text, model), media_type="text/event-stream") \
        if stream else JSONResponse(_full(text, model))


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model", "council")
    stream = bool(body.get("stream"))
    messages = body.get("messages", [])

    # Tool-calling (agentic) can't be synthesized -> transparent proxy.
    if body.get("tools"):
        # route to the real backend for the selected model (groq alias -> groq direct)
        base, real, headers = _resolve(model if model not in ("council", "council-strong")
                                       else SYNTH)
        fwd = dict(body)
        fwd["model"] = real
        if stream:
            async def relay():
                async with httpx.AsyncClient(timeout=None) as client:
                    async with client.stream("POST", f"{base}/chat/completions",
                                             headers=headers, json=fwd) as r:
                        async for raw in r.aiter_raw():
                            yield raw
            return StreamingResponse(relay(), media_type="text/event-stream")
        async with httpx.AsyncClient(timeout=None) as client:
            r = await client.post(f"{base}/chat/completions", headers=headers, json=fwd)
        return JSONResponse(r.json(), status_code=r.status_code)

    # Direct single-model aliases (incl. Groq-direct) and council-strong.
    if model in GROQ_ALIASES or model == "council-strong":
        target = SYNTH if model == "council-strong" else model
        try:
            return _reply(await _call(target, messages), model, stream)
        except Exception as e:
            return JSONResponse({"error": {"message": str(e)}}, 502)

    # The council: parallel drafts -> synthesis.
    results = await asyncio.gather(*[_draft(m, messages) for m in COUNCIL])
    good = [(m, t) for (m, t) in results if t]
    if not good:
        return JSONResponse({"error": {"message": "all council members failed"}}, 502)
    if len(good) == 1:
        final = good[0][1]
    else:
        ctx = _serialize(messages)
        blocks = "\n\n".join(f"=== Candidate {chr(65 + i)} ===\n{t}"
                             for i, (m, t) in enumerate(good))
        synth_messages = [
            {"role": "system", "content": EDITOR_SYSTEM},
            {"role": "user", "content":
                f"USER REQUEST (full conversation so far):\n{ctx}\n\n"
                f"Here are {len(good)} independent candidate answers:\n\n{blocks}\n\n"
                f"Now write the single best final answer to the user's latest request."},
        ]
        try:
            final = await _call(SYNTH, synth_messages)
        except Exception as e:
            final = good[0][1]
            print(f"[council] synthesis failed, returning first draft: {e}")
    return _reply(final, model, stream)


if __name__ == "__main__":
    import uvicorn
    print(f"[council] panel = {COUNCIL}")
    print(f"[council] synth = {SYNTH}")
    print(f"[council] groq key loaded: {bool(GROQ_KEY)}")
    print(f"[council] listening on http://127.0.0.1:{PORT}/v1")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
