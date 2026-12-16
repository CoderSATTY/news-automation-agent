"""One digest job: PDFs (+ optional links / text) in, digest PDF / DOCX / Markdown out.

1. Text from the PDFs: the embedded text layer when it is clean, otherwise OCR on Modal CPUs (all pages at once).
2. Name each paper from its own masthead (identify.py), then compile one clean corpus (compile.py).
3. Fetch online headlines (RSS) and any added links / pasted text.
4. The LLM step, guided by fixed editorial rules (fast.py): parallel reading of page chunks, then dedupe.
5. Code lays the result out by paper and section and renders PDF, DOCX and Markdown.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from .compile import build_corpus, page_text
from .digest_llm import build_prompt, generate
from .fast import start_fast
from .export import to_docx, to_markdown
from .feeds import fetch_feed_items, user_items
from .identify import identify
from .pdfio import read_pdf
from .render import build_html, html_to_pdf

OcrFn = Callable[[bytes], Awaitable[dict]]     # one-page PDF -> {"blocks": [...]}
Progress = Callable[[str, dict], None]
FORCE_OCR = os.environ.get("FORCE_OCR", "") == "1"


def tidy(digest: dict, papers: list[dict], max_items: int, share: float) -> dict:
    """Validate the model's JSON and enforce the rules that code can check."""
    keys = {p["key"] for p in papers}
    stories = []
    for s in digest.get("stories") or []:
        pts = [str(p).strip() for p in s.get("points") or [] if str(p).strip()]
        title = str(s.get("title") or "").strip()
        if not title or not pts:
            continue
        part = str(s.get("part") or "").strip().upper()
        srcs = []
        for x in s.get("sources") or []:
            name = str(x.get("source") or "").strip()
            if not name:
                continue
            pages = [int(p) for p in x.get("pages") or [] if isinstance(p, (int, float)) and 0 < int(p) < 200]
            srcs.append({"source": name.upper() if name.upper() in keys else name, "pages": list(dict.fromkeys(pages))})
        paper_srcs = [x for x in srcs if x["source"] in keys]
        if part not in keys:
            part = paper_srcs[0]["source"] if paper_srcs else "OTHER"
        section = s.get("section") if s.get("section") in ("policy", "governance", "economy") else "policy"
        stories.append({"part": part, "section": section, "title": title, "points": pts[:4],
                        "tags": [str(t) for t in s.get("tags") or []][:3], "sources": srcs})
    # online-only share: keep the first (most important) ones up to the cap; added articles always stay
    cap = max(1, round(max_items * share)) if share > 0 else 0
    kept, n_online = [], 0
    for s in stories:
        if s["part"] == "OTHER" and not any(x["source"] == "Added" for x in s["sources"]):
            n_online += 1
            if n_online > cap:
                continue
        kept.append(s)
    also = [{"headline": str(a.get("headline") or "").strip(), "source": str(a.get("source") or "").strip()}
            for a in digest.get("also_in_news") or [] if str(a.get("headline") or "").strip()][:8]
    return {"stories": kept[: max_items + 4], "also_in_news": also}


async def run_job(job: dict, files: list[tuple[str, bytes]], ocr: OcrFn, progress: Progress,
                  save: Callable[[str, bytes], None]) -> dict:
    t0 = time.time()
    max_items = int(os.environ.get("DIGEST_MAX_ITEMS", "30"))
    share = float(os.environ.get("ONLINE_SHARE", "0.2"))
    max_tokens = int(os.environ.get("CORPUS_MAX_TOKENS", "300000"))
    ist_today = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
    edition = datetime.fromisoformat(job.get("date") or ist_today.isoformat())
    warnings: list[str] = []
    id_usage: dict = {}

    # ---- 1. text from every PDF, all files at once: the text layer where it is clean, OCR on Modal CPUs where not.
    # Every PDF gets a neutral key (P1, P2 ...); which paper it is comes later from its own masthead (identify.py),
    # never from the file name. In fast mode a paper's pages go to the model as soon as that paper is read.
    fast_mode = os.environ.get("DIGEST_MODE", "fast") != "single"
    fast = start_fast() if fast_mode else None
    online_task = asyncio.create_task(fetch_feed_items(edition))
    added_task = asyncio.create_task(user_items(job.get("links") or [], job.get("text") or ""))
    budget = int(max_tokens * 4.4)
    papers: list[dict] = []
    corpora: dict[str, tuple[str, dict]] = {}
    page_texts: list = []
    count = {"total": 0, "done": 0}
    unique, seen_hashes = [], set()
    for name, data in files:
        h = hashlib.sha1(data).hexdigest()
        if h in seen_hashes:                                  # the same file uploaded twice
            warnings.append(f"{name}: duplicate upload ignored")
            continue
        seen_hashes.add(h)
        unique.append((name, data))

    async def read_file(n: int, name: str, data: bytes):
        try:
            pgs = await asyncio.to_thread(read_pdf, data, FORCE_OCR)
        except Exception as e:  # noqa: BLE001  (encrypted, damaged or not a PDF)
            warnings.append(f"{name}: could not be opened ({str(e)[:100]})")
            return
        if not pgs:
            return
        key = f"P{n}"
        label = re.sub(r"[_\-]+", " ", re.sub(r"\.pdf$", "", name, flags=re.I)).strip() or key
        paper = {"key": key, "name": label, "file_label": label, "file": name, "order": n, "pages": len(pgs),
                 "ocr_pages": sum(p.source == "ocr" for p in pgs)}
        papers.append(paper)
        count["total"] += len(pgs)
        progress("ocr+extract", {"pages_total": count["total"], "pages_ocr": count["done"],
                                 "pages_extracted": count["done"]})

        async def read_page(pg):
            blocks = pg.blocks
            if pg.source == "ocr":
                try:
                    blocks = (await ocr(pg.page_pdf))["blocks"]
                except Exception as e:  # noqa: BLE001
                    warnings.append(f"{key} p{pg.pdf_page}: OCR failed ({str(e)[:120]})")
                    blocks = []
                pg.page_pdf = None
            count["done"] += 1
            progress("ocr+extract", {"pages_ocr": count["done"], "pages_extracted": count["done"]})
            return page_text(key, label, pg.pdf_page, blocks)

        pts = sorted(await asyncio.gather(*(read_page(pg) for pg in pgs)), key=lambda p: p.pdf_page)
        page_texts.extend(pts)
        corpora[key] = build_corpus(pts, max_chars=max(200_000, budget // max(1, len(unique))))
        if fast:
            fast.add_paper(key, corpora[key][0])

    try:
        await asyncio.gather(*(read_file(i + 1, nm, dt) for i, (nm, dt) in enumerate(unique)))
        papers.sort(key=lambda p: p["order"])
        if not papers and not (job.get("links") or job.get("text")):
            raise RuntimeError("none of the uploaded files could be read as a PDF")
        total = count["total"]
        t_read = time.time() - t0

        # ---- 2. name the papers from their mastheads (one small request; the model is already reading)
        id_usage = await identify(papers, page_texts) if papers else {}
        rekey = {p["key"]: p["new_key"] for p in papers}
        for p in papers:
            p["key"] = p.pop("new_key")
        if not job.get("date"):
            dates = sorted({p["date"] for p in papers if p.get("date")})
            if dates:
                edition = datetime.fromisoformat(dates[-1])
        if edition.date() != ist_today:              # older papers: the online news of that day, not of today
            online_task.cancel()
            online_task = asyncio.create_task(fetch_feed_items(edition))
        corpus = "\n\n".join(corpora[k][0] for k in rekey if k in corpora)
        for old, new in rekey.items():
            corpus = corpus.replace(f"=== {old} |", f"=== {new} |")
        save("corpus.txt", corpus.encode())
        cinfo = {"chars": len(corpus), "pages_used": sum(c[1]["pages_used"] for c in corpora.values()),
                 "pages_skipped": {f"{rekey[k]} {pk.split(' ', 1)[1]}": v for k, c in corpora.items()
                                   for pk, v in c[1]["pages_skipped"].items()}}

        # ---- 3. online headlines and added articles
        try:
            online, errs = await online_task
            warnings.extend(f"feed {e}" for e in errs)
        except Exception as e:  # noqa: BLE001
            online = []
            warnings.append(f"feeds failed: {e}")
        online = online[:60]
        for n, o in enumerate(online):
            o["ref"] = f"O{n + 1}"
        added = await added_task
        for n, u in enumerate(added):
            u["ref"] = f"U{n + 1}"

        # ---- 4. the LLM step: fast = parallel reading of page chunks + dedupe (default); single = one request
        progress("ranking", {"ranking_started": time.time()})
        t1 = time.time()
        if fast:
            fast.add_online(online, added)
            digest, llm_stats = await fast.finish(papers, max_items, share, rekey)
            warnings.extend(llm_stats.pop("warnings", []))
        else:
            system, user = build_prompt(corpus, papers, online, added, max_items, share)
            raw, llm_stats = await generate(system, user)
            digest = tidy(raw, papers, max_items, share)
    except BaseException:
        if fast:
            await fast.cancel()
        raise
    llm_stats["identify"] = id_usage
    t_llm = time.time() - t1
    save("digest.json", json.dumps(digest, ensure_ascii=False, indent=1).encode())
    if not digest["stories"]:
        raise RuntimeError("no stories in the model output")

    # ---- 5. render
    progress("rendering", {})
    mins = (time.time() - t0) / 60
    footnote = (f"Made from {total} newspaper pages ({cinfo['pages_used']} with news) and {len(online)} online "
                f"headlines. For personal study use.")
    html = build_html(edition, papers, digest, footnote)
    save("digest.pdf", html_to_pdf(html))
    save("digest.md", to_markdown(edition, papers, digest).encode())
    save("digest.docx", to_docx(edition, papers, digest))
    return {"stories": len(digest["stories"]), "pages": total, "pages_used": cinfo["pages_used"],
            "pages_skipped": cinfo["pages_skipped"], "corpus_chars": cinfo["chars"], "online_items": len(online),
            "added_items": len(added), "minutes": round(mins, 1), "read_seconds": round(t_read, 1),
            "llm_seconds": round(t_llm, 1), "llm": llm_stats, "warnings": warnings,
            "date": edition.date().isoformat(), "papers": [{"key": p["key"], "name": p["name"]} for p in papers]}
