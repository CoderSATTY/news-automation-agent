"""Digest structure (parts -> sections -> stories) shared by the PDF, Word and Markdown outputs, and the PDF render."""
from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path

TITLE = "Policy, Governance &amp; Economy"
TITLE_PLAIN = "Policy, Governance & Economy"
KICKER = "Daily News Briefing"
SECTION_META = {"policy": "Policy", "governance": "Governance", "economy": "Economy"}
TEMPLATES = Path(__file__).parent.parent / "templates"


def plain(text: str) -> str:
    """Text without the **bold** markers."""
    return re.sub(r"\*\*?", "", text or "").strip()


MAX_BOLD = 4          # bold phrases per sentence; more than that and nothing stands out

_NUM = r"\d[\d,]*(?:\.\d+)?"
_MAG = r"(?:lakh\s+crore|crore|lakh|million|billion|trillion|bn|mn|cr)"
_UNIT = (r"(?:%|per\s?cent|percent|percentage\s+points|basis\s+points|bps|MW|GW|kWh|MT|mt|km|kg|tonnes?|litres?|hectares?"
         r"|acres?|seats?|votes?|people|persons|deaths|dead|villages|districts|states|cases|posts|jobs|households|farmers"
         r"|students|beneficiaries|projects|units|members|MLAs|MPs|judges|countries|nations|days|months|years|hours|times)")
# Figures a reader looks for first: money, shares, quantities with a unit, "x of y" counts.
FIGURE = re.compile(rf"""(?xi)
    (?:₹|Rs\.?\s?|INR\s?|US\$|\$|€|£)\s?{_NUM}(?:\s?{_MAG})?(?:\s?{_MAG})?
  | \b{_NUM}\s?{_MAG}(?:\s+{_UNIT})?\b
  | \b{_NUM}(?:\s?{_UNIT}\b|%)
  | \b{_NUM}\s+(?:out\s+)?of\s+(?:the\s+)?{_NUM}\b
""")


def emphasize(text: str, places: list[str] | None = None) -> str:
    """Normalise the bold marks in one sentence: every key figure is bold, a bare place name is not (the Places
    line lists those), and the model's own key phrases (decision, law, body) fill the rest up to MAX_BOLD."""
    skip = {p.strip().lower() for p in places or []} | {"india", "centre", "the centre", "government"}
    pieces = re.split(r"\*\*(.+?)\*\*", text or "")
    segs: list[list] = []                   # [text, kind]: kind "", "fig" or "key"
    for i, part in enumerate(pieces):
        part = part.replace("*", "")
        if not part:
            continue
        if i % 2 and part.strip().lower().strip(".,;'’s") not in skip and not FIGURE.fullmatch(part.strip()):
            segs.append([part, "key"])
            continue
        last = 0
        for m in FIGURE.finditer(part):
            segs += [[part[last:m.start()], ""], [m.group(0), "fig"]]
            last = m.end()
        segs.append([part[last:], ""])
    figs = [x for x in segs if x[1] == "fig"][:MAX_BOLD]
    keys = [x for x in segs if x[1] == "key"][:max(1, MAX_BOLD - len(figs))]
    keep = {id(x) for x in figs + keys}
    return "".join(f"**{t}**" if id(x) in keep and t.strip() else t for x in segs for t in [x[0]])


def bold_runs(text: str) -> list[tuple[str, bool]]:
    """[(text, is_bold), ...]: the first MAX_BOLD **marked** phrases are bold, the rest plain."""
    out, n = [], 0
    for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text or "")):
        part = part.replace("*", "")
        if not part:
            continue
        bold = i % 2 == 1 and n < MAX_BOLD
        n += i % 2 == 1
        if out and out[-1][1] == bold:
            out[-1] = (out[-1][0] + part, bold)
        else:
            out.append((part, bold))
    return out


def rich(text: str) -> str:
    """HTML-escaped text with the bold phrases in <strong>."""
    return "".join(f"<strong>{html.escape(t)}</strong>" if b else html.escape(t) for t, b in bold_runs(text))


def _pages(pages: list) -> str:
    nums = sorted({int(p) for p in pages or [] if str(p).isdigit()})
    pages = [str(p) for p in nums] + [str(p) for p in pages or [] if not str(p).isdigit()]
    return ("p. " if len(pages) == 1 else "pp. ") + ", ".join(pages) if pages else ""


def cite_labels(sources: list[dict], papers: list[dict]) -> list[dict]:
    """One entry per source: newspapers with their printed pages first, then online / added sources."""
    names = {p["key"]: p["name"] for p in papers}
    out, seen = [], set()
    for x in sorted(sources, key=lambda x: x["source"] not in names):
        src = x["source"]
        if src in names:
            label, kind = (names[src] + (" " + _pages(x.get("pages")) if x.get("pages") else "")), "paper"
        elif src.lower() == "added":
            label, kind = "Article you added", "user"
        else:
            label, kind = f"{src} (online)", "online"
        if label not in seen:
            seen.add(label)
            out.append({"kind": kind, "label": label})
    return out


def pretty_ref(ref: str, papers: list[dict]) -> str:
    """'TH p.4 · IE p.2,3' -> 'The Hindu p. 4 · The Indian Express pp. 2, 3'."""
    names = {p["key"]: p["name"] for p in papers}
    bits = []
    for seg in (ref or "").split(" · "):
        m = re.match(r"^(\S+)\s*(?:p\.\s*([\d,\s]+))?$", seg.strip())
        if m and m.group(1) in names:
            pages = [x for x in re.split(r"[,\s]+", m.group(2) or "") if x]
            bits.append(names[m.group(1)] + (" " + _pages(pages) if pages else ""))
        elif seg.strip():
            bits.append(seg.strip())
    return " · ".join(bits)


def structure(papers: list[dict], digest: dict) -> list[dict]:
    parts = [{"key": p["key"], "title": p["name"], "other": False, "desc": ""} for p in papers]
    parts.append({"key": "OTHER", "title": "Other Current News", "other": True,
                  "desc": "Important developments reported online that the newspapers above did not carry."})
    for p in parts:
        p["sections"] = [{"key": k, "title": t, "stories": []} for k, t in SECTION_META.items()]
    by_key = {p["key"]: p for p in parts}
    for s in digest["stories"]:
        part = by_key.get(s.get("part"), by_key["OTHER"])
        sec = next((x for x in part["sections"] if x["key"] == s.get("section")), part["sections"][0])
        pts = [emphasize(pt, s.get("places")) for pt in s.get("points") or []]
        sec["stories"].append({**s, "points": pts, "cites": cite_labels(s.get("sources") or [], papers)})
    n = 1
    for p in parts:
        for sec in p["sections"]:
            sec["stories"].sort(key=lambda st: -int(st.get("importance") or 3))
            for st in sec["stories"]:
                st["n"] = n
                n += 1
        p["count"] = sum(len(x["stories"]) for x in p["sections"])
    return [p for p in parts if p["count"]]


def top_stories(parts: list[dict], k: int = 6) -> list[dict]:
    all_ = [st for p in parts for sec in p["sections"] for st in sec["stories"]]
    best = sorted(all_, key=lambda st: (-int(st.get("importance") or 3), st["n"]))
    return sorted(best[:k], key=lambda st: st["n"])


def also_list(digest: dict, papers: list[dict]) -> list[dict]:
    return [{"headline": plain(a["headline"]), "source": pretty_ref(a.get("source", ""), papers)}
            for a in digest.get("also_in_news") or []]


def sources_line(papers: list[dict]) -> str:
    return " · ".join(f"{p['name']} ({p['pages']} pages)" for p in papers)


def build_html(edition: datetime, papers: list[dict], digest: dict, footnote: str) -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    from markupsafe import Markup

    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    env.filters["rich"] = lambda t: Markup(rich(t))
    env.filters["plain"] = plain
    parts = structure(papers, digest)
    return env.get_template("digest.html").render(
        title=TITLE, kicker=KICKER, date_label=edition.strftime("%A, %-d %B %Y"), sources_line=sources_line(papers),
        parts=parts, top=top_stories(parts), also=also_list(digest, papers), footnote=footnote,
        fonts=(TEMPLATES / "fonts").as_uri())


def html_to_pdf(html_doc: str) -> bytes:
    from weasyprint import HTML

    return HTML(string=html_doc, base_url=str(TEMPLATES)).write_pdf()
