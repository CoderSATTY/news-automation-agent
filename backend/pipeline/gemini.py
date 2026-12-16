"""Gemini native API: JSON-schema requests with retry / model fallback, and a log of every request."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

import httpx

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiError(RuntimeError):
    pass


class KeyPool:
    """Several API keys used in turn (GEMINI_API_KEY or GEMINI_API_KEYS, comma-separated). A key that gets 429 rests
    until Google's retryDelay (default 60 s) has passed; an invalid key is dropped. Shared by every job in the
    container, so the rotation carries on between runs. Log entries name keys as k1, k2... never the key itself."""

    def __init__(self):
        raw = ",".join(os.environ.get(v, "") for v in ("GEMINI_API_KEYS", "GEMINI_API_KEY"))
        self.keys = list(dict.fromkeys(k.strip() for k in raw.split(",") if k.strip()))
        self.rest_until = {k: 0.0 for k in self.keys}
        self.n = 0

    def name(self, key: str) -> str:
        return f"k{self.keys.index(key) + 1}" if key in self.keys else "k?"

    def next(self, avoid: set[str] = frozenset()) -> str:
        if not self.keys:
            raise GeminiError("GEMINI_API_KEY is not set")
        now = time.monotonic()
        order = [self.keys[(self.n + i) % len(self.keys)] for i in range(len(self.keys))]
        self.n += 1
        fresh = [k for k in order if k not in avoid]
        ready = [k for k in fresh if self.rest_until[k] <= now]
        return (ready or sorted(fresh or order, key=self.rest_until.get))[0]   # all resting: soonest back

    def rest(self, key: str, seconds: float):
        if key in self.rest_until:
            self.rest_until[key] = time.monotonic() + seconds

    def drop(self, key: str):
        if key in self.keys and len(self.keys) > 1:
            self.keys.remove(key)
            self.rest_until.pop(key, None)


_POOL: KeyPool | None = None


def key_pool() -> KeyPool:
    global _POOL
    if _POOL is None:
        _POOL = KeyPool()
    return _POOL


class Gemini:
    """One per job. Every request (successful or not) is appended to self.log."""

    def __init__(self):
        self.keys = key_pool()
        self.keys.next()                    # raises if no key is set
        self.log: list[dict] = []
        self.strikes: dict[str, int] = {}   # 503/429 answers per model in this job: busy models are tried last
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=20),
                                        limits=httpx.Limits(max_connections=40))

    async def aclose(self):
        await self.client.aclose()

    def usage(self) -> dict:
        ok = [c for c in self.log if c.get("status") == 200]
        return {"requests": len(self.log), "successful": len(ok),
                "input_tokens": sum(c.get("input_tokens") or 0 for c in ok),
                "output_tokens": sum(c.get("output_tokens") or 0 for c in ok),
                "thinking_tokens": sum(c.get("thinking_tokens") or 0 for c in ok),
                "calls": self.log}

    async def embed(self, texts: list[str], model: str = "gemini-embedding-001", dims: int = 768) -> list[list[float]]:
        """Unit-length vectors (dot product = cosine similarity); batches of 100 (the API limit) in parallel."""
        parts = await asyncio.gather(*(self._embed_batch(texts[i:i + 100], model, dims)
                                       for i in range(0, len(texts), 100)))
        return [v for p in parts for v in p]

    async def _embed_batch(self, texts: list[str], model: str, dims: int) -> list[list[float]]:
        t = time.monotonic()
        key = self.keys.next()
        entry = {"label": "embed", "model": model, "key": self.keys.name(key)}
        self.log.append(entry)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
        reqs = [{"model": f"models/{model}", "content": {"parts": [{"text": x}]}, "taskType": "CLUSTERING",
                 "outputDimensionality": dims} for x in texts]
        try:
            r = await self.client.post(url, headers={"x-goog-api-key": key}, json={"requests": reqs})
        except httpx.HTTPError as e:
            entry.update(status="network", error=str(e)[:160])
            raise GeminiError(f"embed: {e}") from e
        entry.update(status=r.status_code, seconds=round(time.monotonic() - t, 1))
        if r.status_code != 200:
            entry["error"] = r.text[:200]
            if r.status_code == 429:
                self.keys.rest(key, 60)
            raise GeminiError(f"embed: {r.status_code}")
        out = []
        for e in r.json()["embeddings"]:
            v = e["values"]
            n = sum(x * x for x in v) ** 0.5 or 1.0
            out.append([x / n for x in v])
        return out

    async def json_hedged(self, label: str, models: list[str], *args, hedge_after: float | None = None, **kw) -> dict:
        """Like json(), but if no answer has come after `hedge_after` seconds, the same request is also sent to
        the next model (each model has its own free-tier queue) and the first good answer wins. The free tier
        sometimes parks a request for 30-40 s; this cuts that tail to about hedge_after + 10 s."""
        hedge_after = float(os.environ.get("FAST_HEDGE_S", "12")) if hedge_after is None else hedge_after
        models = sorted(models, key=lambda m: self.strikes.get(m, 0) >= 2)
        first = asyncio.create_task(self.json(label, models, *args, **kw))
        if len(models) < 2 or hedge_after <= 0:
            return await first
        done, _ = await asyncio.wait({first}, timeout=hedge_after)
        if done:
            return first.result()
        second = asyncio.create_task(self.json(f"{label}~hedge", models[1:] + models[:1], *args, **kw))
        pending = {first, second}
        err: Exception | None = None
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.exception() is None:
                    for o in pending:
                        o.cancel()
                    return t.result()
                err = t.exception()
        raise err  # type: ignore[misc]

    async def json(self, label: str, models: list[str], system: str, user: str, schema: dict,
                   thinking: str | None = None, max_output_tokens: int = 16000, tries_per_model: int = 2,
                   deadline_s: float = 240) -> dict:
        gc = {"responseMimeType": "application/json", "responseJsonSchema": schema,
              "temperature": 0.2, "maxOutputTokens": max_output_tokens}
        if thinking:
            gc["thinkingConfig"] = {"thinkingLevel": thinking}
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gc}
        deadline = time.monotonic() + deadline_s
        models = sorted(models, key=lambda m: self.strikes.get(m, 0) >= 2)    # stable: healthy models first
        plan = [m for m in models for _ in range(tries_per_model)]
        last = ""
        n = -1
        limited: dict[str, set[str]] = {}    # model -> keys that got 429 for it in this request
        while n + 1 < len(plan):
            n += 1
            model = plan[n]
            if time.monotonic() > deadline:
                break
            t = time.monotonic()
            key = self.keys.next(limited.get(model, set()))
            entry = {"label": label, "model": model, "key": self.keys.name(key)}
            self.log.append(entry)
            try:
                r = await self.client.post(API.format(model=model), headers={"x-goog-api-key": key}, json=body)
            except asyncio.CancelledError:
                entry.update(status="cancelled", seconds=round(time.monotonic() - t, 1))
                raise
            except httpx.HTTPError as e:
                entry.update(status="network", seconds=round(time.monotonic() - t, 1), error=str(e)[:160])
                last = entry["error"]
                continue
            entry.update(status=r.status_code, seconds=round(time.monotonic() - t, 1))
            if r.status_code == 200:
                data = r.json()
                um = data.get("usageMetadata", {})
                entry.update(input_tokens=um.get("promptTokenCount"), output_tokens=um.get("candidatesTokenCount"),
                             thinking_tokens=um.get("thoughtsTokenCount"))
                cand = (data.get("candidates") or [{}])[0]
                text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
                try:
                    return json.loads(text)
                except json.JSONDecodeError as e:
                    entry["error"] = f"bad json ({cand.get('finishReason')}): {e}"
                    last = entry["error"]
                    continue
            entry["error"] = last = r.text[:240]
            if r.status_code in (400, 404) and "thinking" in r.text.lower() and "thinkingConfig" in gc:
                gc.pop("thinkingConfig")             # model does not take this thinking level: retry without it
                continue
            if r.status_code in (400, 401, 403) and re.search(r"API_KEY_INVALID|API key not valid|PERMISSION_DENIED", r.text):
                self.keys.drop(key)                  # bad key: never use it again in this container
                if self.keys.keys and key not in self.keys.keys:
                    plan.insert(n + 1, model)
                continue
            if r.status_code == 429:
                m = re.search(r'retryDelay"?\s*:\s*"?(\d+(?:\.\d+)?)s', r.text)
                self.keys.rest(key, float(m.group(1)) if m else 60.0)
                tried = limited.setdefault(model, set())
                tried.add(key)
                if len(tried) < len(self.keys.keys):
                    plan.insert(n + 1, model)        # another key has its own quota: same model, next key, no wait
                    continue
            if r.status_code in (429, 500, 502, 503, 504):
                self.strikes[model] = self.strikes.get(model, 0) + 1
                m = re.search(r'retryDelay"?\s*:\s*"?(\d+(?:\.\d+)?)s', r.text)
                # switching model is usually faster than waiting; wait only before retrying the same model
                same_next = n + 1 < len(plan) and plan[n + 1] == model
                if same_next:
                    await asyncio.sleep(min(20.0, float(m.group(1)) if m else 2.0))
                continue
        raise GeminiError(f"{label}: all attempts failed ({last[:200]})")
