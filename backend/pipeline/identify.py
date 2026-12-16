"""Work out what each uploaded PDF is (newspaper name, short label, edition date) from its own text.

Nothing is guessed from the file name. Each PDF starts with a neutral key (P1, P2, ...); one small model request
reads the mastheads, running headers and the start of the front page of every PDF and names them. If that
request fails, a plain reading of the running headers is used, and the file name is only a last-resort label.
"""
from __future__ import annotations

import os
import re
from collections import Counter
from datetime import date

from .compile import PageText
from .gemini import Gemini, GeminiError

SYSTEM = """You identify newspaper PDFs. For each PDF you get its id, the running header lines of its first pages
and the start of its front page. Return, for every id:
- name: the newspaper's proper name as printed in the masthead, e.g. "The Hindu", "The Economic Times",
  "Hindustan Times". If it is not a newspaper (a magazine, report, circular), give its proper title.
- short: a short citation label of 2 to 5 capital letters the way readers abbreviate it (TH, IE, ET, HT, BS,
  TOI, FE, MINT). Different PDFs of the same newspaper get the same name and short.
- edition: the edition/city if printed (e.g. "Delhi"), else "".
- date: the edition date printed on the paper as YYYY-MM-DD, else "".
Use only what is printed in the text."""

SCHEMA = {"type": "object", "properties": {"papers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "name": {"type": "string"}, "short": {"type": "string"},
    "edition": {"type": "string"}, "date": {"type": "string"}},
    "required": ["id", "name", "short", "date"]}}}, "required": ["papers"]}

MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
     "december"])}


def _sample(pts: list[PageText]) -> str:
    heads = [p.header for p in pts[:6] if p.header]
    first = next((p for p in pts if p.body), None)
    body = " ".join(t for _, t in first.body)[:900] if first else ""
    return " || ".join(heads)[:1200] + "\nFRONT: " + body


def _date_in(text: str) -> str:
    m = re.search(r"(\w+)\s+(\d{1,2}),?\s+(20\d\d)", text)          # December 15, 2026
    if m and m.group(1).lower() in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
        except ValueError:
            pass
    m = re.search(r"(\d{1,2})\s+(\w+),?\s+(20\d\d)", text)           # 15 December 2026
    if m and m.group(2).lower() in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1))).isoformat()
        except ValueError:
            pass
    return ""


def _fallback(paper: dict, pts: list[PageText]) -> dict:
    """No model: the most repeated capitalised phrase in the running headers is usually the masthead."""
    words = Counter()
    for p in pts:
        for m in re.finditer(r"\b(THE\s+)?[A-Z][A-Z]+(\s+[A-Z][A-Z]+){0,3}\b", p.header):
            words[m.group(0).strip()] += 1
    common = [w for w, n in words.most_common(5) if n >= 2 and len(w) > 4 and not re.search(
        r"DELHI|EDITION|PAGE|MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY", w)]
    name = common[0].title() if common else paper["file_label"]
    short = "".join(w[0] for w in re.findall(r"[A-Za-z]+", name) if w.lower() != "the")[:5].upper() or paper["key"]
    return {"name": name, "short": short, "date": _date_in(" ".join(p.header for p in pts[:4]))}


async def identify(papers: list[dict], page_texts: list[PageText]) -> dict:
    """Fills name/short/date/new_key into each paper dict; returns the request usage."""
    by_key = {p["key"]: [t for t in page_texts if t.paper_key == p["key"]] for p in papers}
    found: dict[str, dict] = {}
    g = Gemini()
    try:
        user = "\n\n".join(f"ID {p['key']}\n{_sample(by_key[p['key']])}" for p in papers)
        models = os.environ.get("FAST_MODELS", "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-flash-lite-latest")
        d = await g.json("identify", [m.strip() for m in models.split(",") if m.strip()], SYSTEM, user, SCHEMA,
                         max_output_tokens=800, deadline_s=25)
        found = {str(x.get("id", "")).strip().upper(): x for x in d.get("papers") or []}
    except GeminiError:
        pass
    finally:
        await g.aclose()
    for p in papers:
        x = found.get(p["key"]) or _fallback(p, by_key[p["key"]])
        name = (x.get("name") or "").strip() or p["file_label"]
        short = re.sub(r"[^A-Z0-9]", "", (x.get("short") or "").upper())[:5] or p["key"]
        dt = (x.get("date") or "").strip()
        try:
            date.fromisoformat(dt)
        except ValueError:
            dt = _date_in(" ".join(t.header for t in by_key[p["key"]][:4]))
        p.update(name=name, short=short, date=dt,
                 edition=(x.get("edition") or "").strip())
    # final keys: the short label; repeats of the same paper (several days) get -2, -3 ...
    seen: Counter = Counter()
    for p in papers:
        seen[p["short"]] += 1
        p["new_key"] = p["short"] if seen[p["short"]] == 1 else f"{p['short']}-{seen[p['short']]}"
    if len(seen) < len(papers):
        for p in papers:                         # same paper uploaded for several days: say which day
            if seen[p["short"]] > 1 and p.get("date"):
                p["name"] = f"{p['name']} ({date.fromisoformat(p['date']).strftime('%-d %b')})"
    return g.usage()
