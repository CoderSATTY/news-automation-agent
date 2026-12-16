"""The single LLM request of a run: whole-paper corpus + online headlines in, finished digest (JSON) out.

Gemini native API with a response JSON schema, so the reply is always well-formed. One request per run;
another is sent only if Google answers "overloaded" / "rate limited" / a network error, and every request is
counted in the job stats.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

import httpx

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODELS = "gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash"

AUDIENCE_DEFAULT = ("a serious reader preparing for India's civil-services and other competitive exams, who "
                    "wants the day's important public-policy, governance and economy news")

SYSTEM = """You are the editor of a daily news digest for {audience}.

INPUT
1. NEWSPAPER PAGES. Every page starts with a line
     === <PAPER KEY> | pdf page <n> | header: <text from the top of the page>
   The header usually holds the PRINTED page number and the section name (e.g. "THE HINDU 10 ... Delhi News",
   "THE INDIAN EXPRESS ... TUESDAY, DECEMBER 15, 2026 7"). Lines starting with "# " are headlines. Other lines are
   article text in reading order. Some text comes from OCR and contains errors: read through them, and correct
   obvious misspellings of names. Articles may continue on another page ("Continued on page 12", "FROM PAGE 1").
   Paper keys: {papers}.
2. ONLINE ITEMS (ids O1, O2, ...): headline + summary from official and business news feeds of the last 36 hours.
3. ADDED ARTICLES (ids U1, U2, ...): articles the reader added by hand. Always include each of them.

TASK
Pick the most important stories in three sections:
- policy: laws, bills, ordinances, schemes, regulations and regulator decisions, India's external agreements.
- governance: Parliament and legislatures, elections, courts and constitutional questions, centre-state
  relations, administration and public institutions.
- economy: macro data, prices, growth, trade, banking, markets, fiscal matters, industry and jobs.
Leave out crime, accidents, sport, entertainment and local civic news unless they have a clear policy angle.
Judge importance for the reader above: national significance first, then state-level matters with wider impact.

RULES
- At most {max_items} stories in total.
- Each story appears ONCE. Merge every version of the same story from all papers, pages and online items into
  one entry and list all of its sources.
- "part" is the paper key under which the story is listed: the paper that gave it most prominence (front page,
  bigger headline, longer report); judge each story on its own and do not favour the paper listed first.
  Stories found ONLY in online items (or added articles) get part "OTHER".
- OTHER stories that come from online items must be about {online_pct}% of all stories ({online_min}-{online_max}
  stories): only important, fresh news that the papers do not carry. No explainers, opinion pieces or recaps of
  older events.
- sources: for a paper, use its key and the PRINTED page numbers taken from the page header (first page first,
  e.g. [1, 10] for a front-page story continued on page 10). If a header shows no page number, use the pdf page
  number. For online items use the publication name (e.g. "PIB", "Mint") with no pages; for added articles
  use "Added".
- title: a factual headline, at most 14 words.
- points: 2-4 points, each one sentence of at most 35 words, with the key facts: who decided what, numbers,
  institutions, laws, schemes, dates. Only facts that are in the input; never invent or guess. When sources give
  different figures for different measures (e.g. merchandise vs total trade deficit), name the measure.
- tags: 1-3 short topic tags.
- Order the stories: by part (papers in the order given, then OTHER), then by section (policy, governance,
  economy), then by importance.
- also_in_news: up to 8 further notable one-line items that did not make the cut, with a source label like
  "TH p.4" or "Mint".
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "stories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "part": {"type": "string"},
                    "section": {"type": "string", "enum": ["policy", "governance", "economy"]},
                    "title": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"source": {"type": "string"},
                                           "pages": {"type": "array", "items": {"type": "integer"}}},
                            "required": ["source"],
                        },
                    },
                },
                "required": ["part", "section", "title", "points", "sources"],
            },
        },
        "also_in_news": {
            "type": "array",
            "items": {"type": "object",
                      "properties": {"headline": {"type": "string"}, "source": {"type": "string"}},
                      "required": ["headline", "source"]},
        },
    },
    "required": ["stories"],
}


class DigestLLMError(RuntimeError):
    pass


def build_prompt(corpus: str, papers: list[dict], online: list[dict], added: list[dict],
                 max_items: int, share: float) -> tuple[str, str]:
    target = max_items * share
    lo, hi = max(0, int(target) - 1), int(-(-target // 1))
    system = SYSTEM.format(
        audience=os.environ.get("DIGEST_AUDIENCE") or AUDIENCE_DEFAULT,
        papers=", ".join(f"{p['key']} = {p['name']}" for p in papers) or "(no papers today)",
        max_items=max_items, online_pct=round(share * 100), online_min=lo, online_max=hi)
    parts = ["NEWSPAPER PAGES\n\n" + (corpus or "(none)")]
    parts.append("ONLINE ITEMS\n" + ("\n".join(
        f"{o['ref']} | {o['publication']} | {o['headline']} — {o['summary'][:260]}" for o in online) or "(none)"))
    if added:
        parts.append("ADDED ARTICLES\n" + "\n\n".join(
            f"{u['ref']} | {u['publication']} | {u['headline']}\n{u['text'][:4000]}" for u in added))
    return system, "\n\n\n".join(parts)


async def generate(system: str, user: str, max_output_tokens: int = 24000) -> tuple[dict, dict]:
    """One request (more only on overload / rate-limit / network errors). Returns (digest, usage stats)."""
    from .gemini import GeminiError, key_pool
    try:
        key = key_pool().next()
    except GeminiError as e:
        raise DigestLLMError(str(e)) from e
    models = [m.strip() for m in (os.environ.get("GEMINI_MODELS") or DEFAULT_MODELS).split(",") if m.strip()]
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": SCHEMA,
                             "temperature": 0.2, "maxOutputTokens": max_output_tokens},
    }
    level = os.environ.get("GEMINI_THINKING_LEVEL", "").strip()     # empty = the model's default (best quality)
    if level:
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": level}
    log: list[dict] = []
    deadline = time.monotonic() + float(os.environ.get("LLM_DEADLINE_S", "900"))
    attempt = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20)) as client:
        while time.monotonic() < deadline:
            model = models[min(attempt // 2, len(models) - 1)]   # two tries per model, then the next model
            attempt += 1
            t = time.monotonic()
            try:
                r = await client.post(API.format(model=model), headers={"x-goog-api-key": key}, json=body)
            except httpx.HTTPError as e:
                log.append({"model": model, "status": "network", "seconds": round(time.monotonic() - t, 1),
                            "error": str(e)[:200]})
                await asyncio.sleep(5)
                continue
            entry = {"model": model, "status": r.status_code, "seconds": round(time.monotonic() - t, 1)}
            log.append(entry)
            if r.status_code == 200:
                data = r.json()
                um = data.get("usageMetadata", {})
                entry.update({"input_tokens": um.get("promptTokenCount"), "output_tokens": um.get("candidatesTokenCount"),
                              "thinking_tokens": um.get("thoughtsTokenCount"), "total_tokens": um.get("totalTokenCount")})
                cand = (data.get("candidates") or [{}])[0]
                text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
                try:
                    digest = json.loads(text)
                except json.JSONDecodeError as e:
                    entry["error"] = f"bad json ({cand.get('finishReason')}): {e}"
                    continue
                return digest, {"requests": len(log), "calls": log}
            entry["error"] = r.text[:300]
            if r.status_code in (429, 500, 502, 503, 504):
                m = re.search(r'retryDelay"?\s*:\s*"?(\d+(?:\.\d+)?)s', r.text)
                await asyncio.sleep(min(60.0, float(m.group(1)) if m else 8.0 * attempt))
                continue
            if r.status_code in (400, 404) and len(models) > 1 and attempt < 2 * len(models):
                attempt = (attempt + 1) // 2 * 2       # this model is unusable: skip to the next one
                continue
            break
    raise DigestLLMError(f"digest request failed: {json.dumps(log)[:800]}")
