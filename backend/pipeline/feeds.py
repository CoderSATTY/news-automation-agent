"""Online sources: RSS feeds (the ~20% online share) and user-supplied links / pasted text."""
from __future__ import annotations

import asyncio
import hashlib
import html
import os
import re
from datetime import datetime, timedelta, timezone

import httpx


IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (compatible; news-digest-agent/1.0)"}

# name|url ; override with FEEDS="Name|url;Name|url"
DEFAULT_FEEDS = [
    ("PIB", "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3"),
    ("RBI", "https://www.rbi.org.in/pressreleases_rss.xml"),
    ("Mint", "https://www.livemint.com/rss/economy"),
    ("Economic Times", "https://economictimes.indiatimes.com/news/economy/policy/rssfeeds/1106944246.cms"),
    ("BusinessLine", "https://www.thehindubusinessline.com/economy/policy/feeder/default.rss"),
    ("BusinessLine", "https://www.thehindubusinessline.com/economy/feeder/default.rss"),
]


def feed_list() -> list[tuple[str, str]]:
    spec = os.environ.get("FEEDS", "").strip()
    if not spec:
        return DEFAULT_FEEDS
    out = []
    for part in filter(None, spec.split(";")):
        name, _, url = part.partition("|")
        if url:
            out.append((name.strip(), url.strip()))
    return out or DEFAULT_FEEDS


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


async def fetch_feed_items(edition: datetime, window_hours: int = 36) -> tuple[list[dict], list[str]]:
    """Items published in the `window_hours` before the end of the edition day (IST)."""
    import feedparser

    end = datetime(edition.year, edition.month, edition.day, 23, 59, tzinfo=IST)
    start = end - timedelta(hours=window_hours)
    is_today = datetime.now(IST).date() == end.date()
    errors: list[str] = []
    items: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers=UA) as client:
        async def one(name: str, url: str):
            try:
                r = await client.get(url)
                r.raise_for_status()
                return name, feedparser.parse(r.content)
            except Exception as e:  # noqa: BLE001 - one bad feed must not break the job
                errors.append(f"{name}: {e}")
                return name, None

        for name, parsed in await asyncio.gather(*(one(n, u) for n, u in feed_list())):
            if parsed is None:
                continue
            for e in parsed.entries:
                t = e.get("published_parsed") or e.get("updated_parsed")
                if t:
                    ts = datetime(*t[:6], tzinfo=timezone.utc)
                    if not (start <= ts <= end + timedelta(hours=8)):
                        continue
                elif not is_today:          # undated items are today's; wrong for an older edition
                    continue
                title = _strip_html(e.get("title", ""))
                if not title:
                    continue
                k = _key(title)
                if k in items:
                    continue
                items[k] = {
                    "id": "on-" + hashlib.md5(k.encode()).hexdigest()[:8],
                    "source": "online",
                    "publication": name,
                    "headline": title,
                    "summary": _strip_html(e.get("summary", ""))[:600],
                    "url": e.get("link", ""),
                }
    return list(items.values()), errors


async def fetch_article_text(url: str) -> str:
    """Main text of a web article (for selected online items and user links)."""
    import trafilatura

    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers=UA) as client:
            r = await client.get(url)
            r.raise_for_status()
        return (trafilatura.extract(r.text, include_comments=False, include_tables=False) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


async def user_items(links: list[str], pasted: str) -> list[dict]:
    """Articles the user added by hand. They are always considered and never count against the online cap."""
    out: list[dict] = []
    texts = await asyncio.gather(*(fetch_article_text(u) for u in links))
    for n, (u, t) in enumerate(zip(links, texts)):
        if not t:
            continue
        first = t.split("\n", 1)[0][:160]
        out.append({"id": f"user-{n}", "source": "user", "publication": re.sub(r"^www\.", "", httpx.URL(u).host),
                    "headline": first, "summary": t[:600], "text": t, "url": u, "pages": []})
    for n, chunk in enumerate(filter(None, (c.strip() for c in re.split(r"\n\s*-{3,}\s*\n", pasted or "")))):
        out.append({"id": f"paste-{n}", "source": "user", "publication": "Pasted article",
                    "headline": chunk.split("\n", 1)[0][:160], "summary": chunk[:600], "text": chunk, "url": "", "pages": []})
    return out
