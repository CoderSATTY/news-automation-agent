"""Turn every page of every uploaded paper into one compact, clean text corpus for a single LLM request.

No LLM here: everything is deterministic and runs on CPU.
- Page header (top band) is kept as one line: it carries the printed page number and the section name.
- Pages that cannot hold policy / governance / economy news are dropped: sport, classifieds, tenders and
  public notices, puzzles and horoscopes, full-page ads.
- Blocks that are noise are dropped: footers, tiny fragments, OCR garbage, ad-like snippets, repeats.
- Opinion pages are kept but trimmed (headline + opening), news pages keep much more text.
- If the corpus is still over budget, every block cap is tightened until it fits.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

HEADER_BAND = 0.065
FOOTER_BAND = 0.975

SKIP_SECTIONS = re.compile(
    r"\b(sport|sports|classifieds?|tenders?|crossword|calendar|horoscope|royal\s*stars|sudoku|matrimonial|"
    r"entertainment|cinema|lifestyle|obituar\w*)\b", re.I)
PAID = re.compile(r"\b(advertorial|brand\s*connect|consumer\s*connect|impact\s*feature|marketing\s*(initiative|feature)|"
                  r"sponsored|advertisement\s*feature|promotional\s*feature)\b", re.I)
FURNITURE = re.compile(r"^\s*(sudoku|crossword|kakuro|quiz|faith|horoscope|panchang|word\s*(play|search)|"
                       r"solution to (yesterday|previous)|easy\s*medium\s*hard|in brief)\b", re.I)
LIGHT_SECTIONS = re.compile(r"\b(editorial|opinion|ideas page|text\s*&\s*context|explained|science)\b", re.I)
NOTICE_WORDS = re.compile(
    r"\b(tender|e-?tender|bid(?:s|ders?)?|e-?procurement|notice inviting|nit no|proclamation|auction|"
    r"possession notice|corrigendum|public notice|empanelment|rfp|eoi|earnest money)\b", re.I)
PHONE = re.compile(r"(?:\+?91[\s-]?)?\b\d{10}\b|\b\d{3,5}[\s-]\d{6,8}\b")
WORD = re.compile(r"[A-Za-z]+")


@dataclass
class PageText:
    paper_key: str
    paper_name: str
    pdf_page: int
    header: str
    section: str
    body: list[tuple[str, str]]      # (category, text)
    skipped: str = ""


def _junk(text: str) -> bool:
    """OCR garbage, ad-like snippets, puzzle furniture."""
    if FURNITURE.match(text):
        return True
    words = WORD.findall(text)
    if not words:
        return True
    alpha = sum(len(w) for w in words) / max(1, len(text))
    vowelless = sum(1 for w in words if len(w) > 2 and not re.search(r"[aeiouyAEIOUY]", w)) / len(words)
    if alpha < 0.55 or vowelless > 0.3:
        return True
    if len(text) < 400 and (len(PHONE.findall(text)) >= 2 or re.search(r"\b(call|whatsapp|sms)\b.*\d{6}", text, re.I)):
        return True
    return False


def page_text(paper_key: str, paper_name: str, pdf_page: int, blocks: list[dict]) -> PageText:
    head = [b for b in blocks if b["bbox"][1] < HEADER_BAND and len(b["text"]) < 160]
    header = " | ".join(b["text"] for b in head)[:200]
    body_blocks = [b for b in blocks if b not in head and b["bbox"][1] < FOOTER_BAND]
    pt = PageText(paper_key, paper_name, pdf_page, header, "", [])
    m = SKIP_SECTIONS.search(header) or PAID.search(header)
    full = " ".join(b["text"] for b in body_blocks)
    if m:
        pt.skipped = f"section: {m.group(0)}"
        return pt
    if len(full) < 300:
        pt.skipped = "almost no text (advert / photo page)"
        return pt
    notices = len(NOTICE_WORDS.findall(full))
    news_header = re.search(r"\b(nation|news|world|city|politics|economy|business|states|front|second page)\b", header, re.I)
    if not news_header and notices / max(1, len(full) / 1000) > 1.2:
        pt.skipped = "tenders / public notices"
        return pt
    pt.section = "light" if LIGHT_SECTIONS.search(header) else "news"
    drop_cap = ""
    for b in body_blocks:
        t = b["text"].strip()
        if re.fullmatch(r"[A-Z]['’]?", t):           # a drop cap: the big first letter of an article, set apart
            drop_cap = t
            continue
        if drop_cap and t[:1].islower():
            t = drop_cap + t
        drop_cap = ""
        title = b.get("category") == "Title"
        if (len(t) < 25 and not title) or _junk(t):
            continue
        if title and pt.body and pt.body[-1][0] == "Title" and not re.search(r"[.?!:”\"]$", pt.body[-1][1]) \
                and len(pt.body[-1][1]) + len(t) < 180:      # one headline set over several lines
            pt.body[-1] = ("Title", pt.body[-1][1].rstrip(" -—") + " " + t)
            continue
        pt.body.append(("Title" if title else "Text", t))
    return pt


def render_corpus(pages: list[PageText], news_cap: int, light_cap: int) -> str:
    seen: set[str] = set()
    out = []
    for p in pages:
        if p.skipped or not p.body:
            continue
        cap = light_cap if p.section == "light" else news_cap
        lines = [f"=== {p.paper_key} | pdf page {p.pdf_page} | header: {p.header or '-'}"]
        for cat, t in p.body:
            key = re.sub(r"\W+", "", t.lower())[:80]
            if key in seen:
                continue
            seen.add(key)
            if cat == "Title":
                lines.append(f"# {t}")
            else:
                lines.append(t if len(t) <= cap else t[:cap].rsplit(" ", 1)[0] + " …")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def build_corpus(pages: list[PageText], max_chars: int) -> tuple[str, dict]:
    """Compact corpus under max_chars, tightening per-block caps if needed."""
    for news_cap, light_cap in ((2400, 500), (1600, 400), (1200, 300), (900, 250), (650, 200), (450, 150)):
        text = render_corpus(pages, news_cap, light_cap)
        if len(text) <= max_chars:
            break
    else:
        text = text[:max_chars]
    info = {"chars": len(text), "news_cap": news_cap, "light_cap": light_cap,
            "pages_used": sum(1 for p in pages if not p.skipped and p.body),
            "pages_skipped": {f"{p.paper_key} p{p.pdf_page}": p.skipped for p in pages if p.skipped}}
    return text, info
