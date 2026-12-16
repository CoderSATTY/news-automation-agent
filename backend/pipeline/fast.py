"""Fast mode: the corpus is cut into page chunks that are read by parallel requests, then one quick request merges.

    chunk 1 ─┐
    chunk 2 ─┤ (all at once, Flash-Lite)      ┌─ merge request: same story across papers / pages,
    ...      ├──────────────────────────────▶ │  prominence, order, online share
    online  ─┘                                └─ code: combine the versions (all facts, all pages, all places)

A full two-paper day is ~12 requests in ~20 s instead of one ~7-minute request.
"""
from __future__ import annotations

import asyncio
import os
import re
from difflib import SequenceMatcher
from types import SimpleNamespace

from .gemini import Gemini, GeminiError

AUDIENCE_DEFAULT = ("a serious reader preparing for India's civil-services and other competitive exams, who "
                    "wants to understand the day's public-policy, governance and economy news fully")
SECTIONS = ("policy", "governance", "economy")

SCOPE = """SCOPE (what counts)
- policy: laws, bills, ordinances, rules, schemes and their changes, regulator decisions (RBI, SEBI, TRAI, CCI...),
  taxes and duties, India's treaties, trade deals and external agreements, defence and security policy,
  environment, energy, health, education, agriculture and technology policy.
- governance: Parliament and state legislatures, elections and the Election Commission, the Supreme Court and High
  Courts and constitutional questions, centre-state relations, federal disputes (water, boundaries), the civil
  services, police and investigative agencies, public institutions, administration and public services.
- economy: growth, inflation, jobs, trade and the current account, fiscal matters and the Budget, banking, markets
  and companies with national impact, industry, infrastructure, commodity prices, the global economy as it
  affects India.
FOREIGN NEWS: only when India is a party (India's talks, deals, disputes, citizens, investments) or the story
directly moves India's economy (a global oil or rate shock, a tariff on Indian goods). A foreign country's own
politics, government, courts, elections, wars or welfare schemes are OUT, however big the headline.
Leave out: crime, accidents and disasters, sport, entertainment, lifestyle, and purely local civic news, UNLESS the
story has a clear policy, governance or economic angle (an official inquiry, a new rule, compensation policy, a
court order, an economic impact)."""

POINT_RULES = """WRITING EACH STORY (be complete: the reader must understand everything without the newspaper)
- title: a factual headline, at most 14 words.
- points: 3 to 6 complete sentences (at most 40 words each), together covering every fact in the report:
  WHAT happened and WHO decided or said it; WHERE (always name the state, city, district or country); WHEN;
  every NUMBER exactly as printed (amounts with units, percentages, dates, votes, counts) and what it measures;
  the laws, sections, schemes, bodies and courts involved; the positions of the main parties; WHAT HAPPENS NEXT.
- In every point wrap the 1-3 most important phrases in **double asterisks**: the key FIGURE (amount, percentage,
  count, with its unit) first, then the decision, law, scheme or body that the point is about. Never bold a bare
  place name or a person's name alone. E.g. "The **Rajasthan Assembly** passed the **Uniform Civil Code Bill** by
  **112 votes to 70**"; "GST collections rose **8.5%** to **₹1.87 lakh crore** in November".
- why_it_matters: one sentence on the significance, using only what the text says or clearly implies.
- places: every place named in the story (states, cities, districts, countries, rivers, reserves).
- Facts only from the input. Never invent, never guess, never add outside knowledge. Correct obvious OCR
  misspellings of names and words. If sources give different figures for different measures, name each measure."""

KIND_RULES = """kind (decide this first, honestly):
  law_or_policy (laws, bills, rules, schemes, regulator decisions), court_or_legal (court rulings, petitions,
  tribunals), government_action (official decisions, appointments to public posts, inquiries, administration),
  economic_data (official statistics), business_or_markets (companies, deals, markets with national impact),
  diplomacy_or_security (India's foreign relations, defence, internal security policy), parliament_or_elections,
  party_politics (party posts, alliances, campaign statements), crime_accident_or_disaster (crimes, arrests,
  accidents, disasters, rescues, unless an official policy response is the news), foreign_without_india (another
  country's own affairs with no Indian party and no direct effect on India's economy), analysis_or_opinion
  (editorials, columns, explainers, interviews), other (sport and its administration, consumer gadgets, apps
  and product launches, foreign companies' own affairs, science curiosities, lifestyle, advertisements and
  notices such as IPO prospectuses or tenders).
  Stories of kind crime_accident_or_disaster, foreign_without_india and other are dropped by the system."""

IMPORTANCE = """importance (1-5, for the reader above): 5 = national headline with lasting consequences (a law passed,
a major court ruling, key economic data, a major treaty); 4 = significant national development; 3 = notable
national or major state development; 2 = minor or routine; 1 = marginal."""

EXTRACT_SYSTEM = """You are a meticulous news analyst writing for {audience}.

You get some pages of one newspaper: {paper_name} (key {paper_key}). Each page starts with
  === {paper_key} | pdf page <n> | header: <text from the top of the page>
The header usually holds the PRINTED page number and the section name. "# " lines are headlines; other lines are
article text in reading order. Some text is OCR output with errors: read through them.

Read EVERY line. Extract EVERY story within the scope below, including short items, boxes and briefs. A story
split across pages here ("Continued on page 12", "FROM PAGE 1") is ONE story with all its pages.

{scope}

For each story also give:
- {kind_rules}
- key: a lowercase slug of 3-6 words naming the underlying event (e.g. "rajasthan-ucc-bill-passed",
  "cpi-inflation-november"), the slug any editor would choose, so the same event in other papers gets the same key.
- section: policy, governance or economy.
- {importance}
- pages: the PRINTED page numbers (from the page header) where this story appears, first page first; include a
  page it says it continues on. If a header shows no page number, use the pdf page number.
- ANALYSIS is not news: editorials, signed columns (often ending "The writer is ..."), interviews, explainers,
  "what the other papers say" and health or advice features. Judge by the content, not only the page header.
  Include one only if it explains a current policy issue in substance; start its title with "Editorial:",
  "Opinion:", "Explained:" or "Interview:" and give importance at most 2.
- Skip paid content entirely: advertorials, "brand connect", "impact feature", sponsored or marketing pages,
  advertisements, public notices and tenders.

{point_rules}

Every article in scope that has its own headline is a STORY, however short. briefs are only for in-scope items
without a headline of their own (a one-paragraph item in a news-in-brief column): one line each, with its printed
page."""

ONLINE_SYSTEM = """You are a meticulous news analyst writing for {audience}.

You get ONLINE ITEMS (ids O1, O2 ...: headline and summary from official and business news feeds of the last 36
hours) and ADDED ARTICLES (ids U1, U2 ...: full articles the reader added by hand).

{scope}

From the ONLINE ITEMS take only real, fresh news (no explainers, opinion, or recaps of older events) and make a
story for each important one. Make a story for EVERY added article, whatever its topic.
For each story: {kind_rules}
ref (the item id; several ids if several items report the same event), key (a lowercase 3-6 word
slug of the event), section, {importance}, and source (the publication name, or "Added" for added articles).

{point_rules}"""

PAIR_MIN_SIM = 0.82
PAIR_AUTO_SIM = 0.95
GROUP_MIN_MEAN = 0.86
ANALYSIS = re.compile(r"^\s*(editorial|opinion|explained|interview|analysis|explainer)\s*:", re.I)
PAIR_SYSTEM = """Each line is a pair of news-story summaries, A and B. A pair is the SAME story only if both report the
same underlying event: the same decision, announcement, data release, court case, deal or incident (they may
differ in wording, detail, angle and even in a figure one of them got wrong; different newspapers covering the
same court petition, bill, data release or summit talks on the same day are the SAME story). Related but
different events are NOT the same (e.g. India's trade deal with
the US vs with Canada; inflation data vs trade data; a court plea vs an analysis of the law).
Return the ids of the pairs that are the same story."""
PAIR_SCHEMA = {"type": "object", "properties": {"same": {"type": "array", "items": {"type": "string"}}},
               "required": ["same"]}

MERGE_SYSTEM = """You are the chief editor assembling the day's digest for {audience}.

You get candidate stories found in different newspapers and online, one per line:
  <id> | <source and pages> | <section> | importance <n> | <key> | <title> | <first fact>
Paper keys: {papers}.

1. GROUP candidates that report the same underlying event (same decision, same data release, same case),
   whatever their wording. Different events stay separate, even on the same topic.
2. For each group choose "lead": the id of the version from the paper that gave the event most prominence (front
   page, more pages, more detail). Do not favour the paper listed first; judge each event on its own.
3. Give each group its section and an overall importance (1-5), considering all versions.
4. Return ALL groups, most important first. Do not drop any candidate: every id must appear in exactly one group."""

KINDS = ["law_or_policy", "court_or_legal", "government_action", "economic_data", "business_or_markets",
         "diplomacy_or_security", "parliament_or_elections", "party_politics", "crime_accident_or_disaster",
         "foreign_without_india", "analysis_or_opinion", "other"]
DROP_KINDS = {"crime_accident_or_disaster", "foreign_without_india", "other"}     # never in the digest
LOW_KINDS = {"party_politics", "analysis_or_opinion"}                             # ranked below the day's news
STORY_SCHEMA_PROPS = {
    "kind": {"type": "string", "enum": KINDS},
    "key": {"type": "string"},
    "section": {"type": "string", "enum": list(SECTIONS)},
    "importance": {"type": "integer"},
    "title": {"type": "string"},
    "points": {"type": "array", "items": {"type": "string"}},
    "why_it_matters": {"type": "string"},
    "places": {"type": "array", "items": {"type": "string"}},
}
EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "stories": {"type": "array", "items": {"type": "object", "properties": {
            **STORY_SCHEMA_PROPS, "pages": {"type": "array", "items": {"type": "integer"}}},
            "required": ["kind", "key", "section", "importance", "title", "points", "pages"]}},
        "briefs": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "page": {"type": "integer"}}, "required": ["text"]}},
    },
    "required": ["stories"],
}
ONLINE_SCHEMA = {
    "type": "object",
    "properties": {"stories": {"type": "array", "items": {"type": "object", "properties": {
        **STORY_SCHEMA_PROPS, "ref": {"type": "array", "items": {"type": "string"}}, "source": {"type": "string"}},
        "required": ["key", "section", "importance", "title", "points", "source"]}}},
    "required": ["stories"],
}
MERGE_SCHEMA = {
    "type": "object",
    "properties": {"groups": {"type": "array", "items": {"type": "object", "properties": {
        "ids": {"type": "array", "items": {"type": "string"}}, "lead": {"type": "string"},
        "section": {"type": "string", "enum": list(SECTIONS)}, "importance": {"type": "integer"}},
        "required": ["ids", "lead", "section", "importance"]}}},
    "required": ["groups"],
}


def _models(var: str, default: str) -> list[str]:
    return [m.strip() for m in (os.environ.get(var) or default).split(",") if m.strip()]


def _rotate(models: list[str], n: int) -> list[str]:
    """Spread parallel requests over the first FAST_SPREAD models (each has its own free-tier quota). Default 1:
    in Dec 2026 only 3.1 Flash-Lite answered reliably; the others mostly said "overloaded"."""
    spread = int(os.environ.get("FAST_SPREAD", "1"))
    k = n % max(1, min(spread, len(models))) if models else 0
    return models[k:] + models[:k]


def chunk_pages(corpus: str, max_chars: int) -> list[tuple[str, str]]:
    """Split the corpus into (paper_key, text) chunks of whole pages, never mixing papers."""
    pages = re.split(r"\n\n(?==== )", corpus.strip()) if corpus.strip() else []
    chunks: list[tuple[str, list[str]]] = []
    for pg in pages:
        key = pg[4:].split(" |", 1)[0].strip()
        if chunks and chunks[-1][0] == key and sum(map(len, chunks[-1][1])) + len(pg) <= max_chars:
            chunks[-1][1].append(pg)
        else:
            chunks.append((key, [pg]))
    return [(k, "\n\n".join(ps)) for k, ps in chunks]


def _words(t: str) -> set[str]:
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "is", "at", "by", "with", "as", "from", "its", "has"}
    return {w for w in re.findall(r"[a-z0-9]+", t.lower().replace("**", "")) if w not in stop and len(w) > 2}


def _similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / max(1, min(len(wa), len(wb))) >= 0.6 or \
        SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.75


def _facts(text: str) -> tuple[set[str], set[str]]:
    """(numbers, names) in a sentence: the facts that make a point worth keeping."""
    t = re.sub(r"[*]", "", text)
    nums = {re.sub(r"[,\s]", "", m) for m in re.findall(r"\d[\d,.]*\d|\d", t)}
    names = {w.lower() for w in re.findall(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-zA-Z]{2,}", t)}
    return nums, names


def _adds_facts(p: str, have: list[str]) -> bool:
    """A point from another paper's version is kept only if at least a third of its figures and names are new."""
    hn, hw = set(), set()
    for q in have:
        a, b = _facts(q)
        hn |= a
        hw |= b
    n, w = _facts(p)
    total = len(n) + len(w)
    if not total:
        return False
    return (len(n - hn) + len(w - hw)) / total >= 0.34


def combine(group: list[dict], lead: dict, max_points: int = 7) -> dict:
    """One story from all its versions: lead's write-up + every extra fact + all pages, places and sources."""
    points = list(lead["points"])
    for v in group:
        if v is lead:
            continue
        for p in v["points"]:
            if len(points) >= max_points:
                break
            if not any(_similar(p, q) for q in points) and _adds_facts(p, points):
                points.append(p)
    sources: dict[str, list[int]] = {}
    for v in [lead] + [g for g in group if g is not lead]:
        pages = sources.setdefault(v["source"], [])
        for p in v.get("pages") or []:
            if p not in pages:
                pages.append(p)
    places: list[str] = []
    for v in group:
        for pl in v.get("places") or []:
            if pl and pl.lower() not in (x.lower() for x in places):
                places.append(pl)
    return {"title": lead["title"], "points": points, "why_it_matters": lead.get("why_it_matters") or "",
            "places": places[:10], "sources": [{"source": s, "pages": p} for s, p in sources.items()]}


def _same_event(a: dict, b: dict) -> bool:
    """Code check on an LLM grouping: same slug, or titles / opening facts clearly overlap."""
    if a["key"] == b["key"]:
        return True
    ta, tb = _words(a["title"]), _words(b["title"])
    fa, fb = _words(a["title"] + " " + a["points"][0]), _words(b["title"] + " " + b["points"][0])
    return (len(ta & tb) / max(1, min(len(ta), len(tb))) >= 0.34
            or len(fa & fb) / max(1, min(len(fa), len(fb))) >= 0.3)


INDIA_MARKERS = re.compile(
    r"\b(india|indian|indians|centre|union government|union minister|lok sabha|rajya sabha|parliament of india|"
    r"rbi|sebi|niti aayog|cag|election commission|eci|cbi|enforcement directorate|nia|isro|drdo|rupee|crore|lakh|"
    r"andhra|arunachal|assam|bihar|chhattisgarh|goa|gujarat|haryana|himachal|jharkhand|karnataka|kerala|keralam|"
    r"madhya pradesh|maharashtra|manipur|meghalaya|mizoram|nagaland|odisha|punjab|rajasthan|sikkim|tamil nadu|"
    r"telangana|tripura|uttar pradesh|u\.p\.|uttarakhand|west bengal|delhi|jammu|kashmir|ladakh|puducherry|"
    r"chandigarh|andaman|lakshadweep|dadra|daman|mumbai|kolkata|chennai|bengaluru|hyderabad|ahmedabad|pune|"
    r"lucknow|patna|jaipur|bhopal|srinagar|guwahati|thiruvananthapuram)\b|₹", re.I)


def india_linked(story: dict) -> bool:
    """Code check on the foreign-news rule: some Indian party, place or money must appear in the story."""
    text = " ".join([story["title"], *story["points"], story.get("why_it_matters") or "", *(story.get("places") or [])])
    return bool(INDIA_MARKERS.search(text))


def prominence(v: dict) -> tuple:
    pages = v.get("pages") or []
    return (v["importance"], 1 in pages, len(pages), len(v["points"]))


def fallback_groups(cands: list[dict]) -> list[dict]:
    groups: list[list[dict]] = []
    for c in sorted(cands, key=lambda c: -c["importance"]):
        for g in groups:
            if c["key"] == g[0]["key"] or _similar(c["title"], g[0]["title"]):
                g.append(c)
                break
        else:
            groups.append([c])
    return [{"ids": [c["id"] for c in g], "lead": g[0]["id"], "section": g[0]["section"],
             "importance": max(c["importance"] for c in g)} for g in groups]


def start_fast():
    """Start the LLM step before all papers are read: add_paper() sends a paper's chunks to the model at once,
    add_online() the online items; finish() waits for everything, dedupes and selects the stories."""
    audience = os.environ.get("DIGEST_AUDIENCE") or AUDIENCE_DEFAULT
    map_models = _models("FAST_MODELS", "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-flash-lite-latest")
    merge_models = _models("MERGE_MODELS", "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-flash-lite-latest")
    chunk_chars = int(os.environ.get("FAST_CHUNK_CHARS", "50000"))
    names: dict[str, str] = {}
    g = Gemini()
    warnings: list[str] = []
    cands: list[dict] = []
    briefs: list[dict] = []
    tasks: list[asyncio.Task] = []
    counter = [0]

    async def read_chunk(n: int, key: str, text: str, depth: int = 0):
        system = EXTRACT_SYSTEM.format(audience=audience, paper_name=names.get(key, key), paper_key=key,
                                       scope=SCOPE, importance=IMPORTANCE, point_rules=POINT_RULES,
                                       kind_rules=KIND_RULES)
        try:
            d = await g.json_hedged(f"chunk{n}", _rotate(map_models, n), system, text, EXTRACT_SCHEMA)
        except GeminiError as e:
            pages = re.split(r"\n\n(?==== )", text)
            if depth == 0 and len(pages) > 1:     # retry as two halves
                half = len(pages) // 2
                await asyncio.gather(read_chunk(n, key, "\n\n".join(pages[:half]), 1),
                                     read_chunk(n, key, "\n\n".join(pages[half:]), 1))
            else:
                warnings.append(f"{key}: some pages could not be read ({str(e)[:120]})")
            return
        for s in d.get("stories") or []:
            if s.get("title") and s.get("points"):
                if s.get("kind") in DROP_KINDS:
                    continue
                imp = max(1, min(5, int(s.get("importance") or 3)))
                if ANALYSIS.match(s["title"]) or s.get("kind") in LOW_KINDS:
                    imp = min(imp, 2)               # ranks below the day's news, whatever the model said
                cands.append({**s, "source": key, "id": f"S{len(cands) + 1}", "importance": imp})
        for b in d.get("briefs") or []:
            if b.get("text"):
                briefs.append({"headline": b["text"], "source": f"{key} p.{b['page']}" if b.get("page") else key})

    async def read_online(label: str, items: list[dict], adds: list[dict]):
        """One batch of online items and/or added articles. Small batches answer fast and fail alone."""
        lines = [f"{o['ref']} | {o['publication']} | {o['headline']} — {o['summary'][:400]}" for o in items]
        user = "ONLINE ITEMS\n" + ("\n".join(lines) or "(none)")
        if adds:
            user += "\n\nADDED ARTICLES\n" + "\n\n".join(
                f"{u['ref']} | {u['publication']} | {u['headline']}\n{u['text'][:6000]}" for u in adds)
        system = ONLINE_SYSTEM.format(audience=audience, scope=SCOPE, importance=IMPORTANCE, point_rules=POINT_RULES,
                                       kind_rules=KIND_RULES)
        try:
            d = await g.json_hedged(label, _rotate(map_models, len(label)), system, user, ONLINE_SCHEMA,
                                    deadline_s=90 if adds else 40)
        except GeminiError as e:
            warnings.append(f"{label}: skipped ({str(e)[:120]})")
            return
        for s in d.get("stories") or []:
            if s.get("title") and s.get("points"):
                if s.get("kind") in DROP_KINDS and not any(r.startswith("U") for r in s.get("ref") or []):
                    continue
                src = "Added" if (s.get("source") or "").lower() == "added" or any(
                    r.startswith("U") for r in s.get("ref") or []) else (s.get("source") or "Online")
                cands.append({**s, "source": src, "pages": [], "id": f"S{len(cands) + 1}",
                              "importance": max(1, min(5, int(s.get("importance") or 3)))})

    def add_paper(key: str, text: str, name: str = "an Indian newspaper"):
        names[key] = name
        for k, t in chunk_pages(text, chunk_chars):
            counter[0] += 1
            tasks.append(asyncio.create_task(read_chunk(counter[0], k, t)))

    def add_online(online: list[dict], added: list[dict]):
        for i in range(0, len(online), 20):
            tasks.append(asyncio.create_task(read_online(f"online{i // 20 + 1}", online[i:i + 20], [])))
        for i, u in enumerate(added):                       # every added article on its own
            tasks.append(asyncio.create_task(read_online(f"added{i + 1}", [], [u])))

    async def cancel():
        for t in tasks:
            t.cancel()
        await g.aclose()

    async def finish(papers: list[dict], max_items: int, share: float, rekey: dict | None = None
                     ) -> tuple[dict, dict]:
        await asyncio.gather(*tasks)
        if rekey:                                           # neutral keys (P1, P2) -> the papers' own labels
            for c in cands:
                c["source"] = rekey.get(c["source"], c["source"])
            for b in briefs:
                k, _, more = b["source"].partition(" ")
                b["source"] = (rekey.get(k, k) + (" " + more if more else ""))
        if not cands:
            await g.aclose()
            raise GeminiError("no stories found")

        # ---- dedupe: embeddings shortlist look-alike pairs, one quick request judges them, union-find groups
        by_id = {c["id"]: c for c in cands}
        ids = [c["id"] for c in cands]
        parent = {i: i for i in ids}

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(a, b):
            parent[find(a)] = find(b)

        for i, a in enumerate(cands):                     # identical slugs from the extraction step
            for b2 in cands[i + 1:]:
                if a["key"] == b2["key"]:
                    union(a["id"], b2["id"])
        texts = [re.sub(r"[*]", "", f"{c['title']}. {' '.join(c['points'][:2])}")[:700] for c in cands]
        vecs: dict[int, list[float]] = {}
        pos = {c["id"]: n for n, c in enumerate(cands)}

        def safe_union(i: int, j: int):
            """Join two groups only if they are close on average: one wrong "same" verdict must not chain
            unrelated stories together (seen: a cattle bill absorbing the delimitation ratification)."""
            ra, rb = find(ids[i]), find(ids[j])
            if ra == rb:
                return
            ga = [pos[x] for x in ids if find(x) == ra and pos[x] in vecs]
            gb = [pos[x] for x in ids if find(x) == rb and pos[x] in vecs]
            sims = [sum(a * b for a, b in zip(vecs[x], vecs[y])) for x in ga for y in gb]
            if not sims or sum(sims) / len(sims) >= GROUP_MIN_MEAN:
                union(ids[i], ids[j])

        try:
            # free tier embeds at most ~100 texts a minute: embed the 100 most important, match the rest by code
            order = sorted(range(len(cands)), key=lambda i: -cands[i]["importance"])
            emb_idx, rest_idx = order[:100], order[100:]
            vecs.update(zip(emb_idx, await g.embed([texts[i] for i in emb_idx])))
            pairs = []
            for x, i in enumerate(emb_idx):
                for j in emb_idx[x + 1:]:
                    sim = sum(a * b for a, b in zip(vecs[i], vecs[j]))
                    if sim >= PAIR_MIN_SIM and find(ids[i]) != find(ids[j]):
                        pairs.append((sim, min(i, j), max(i, j)))
            pairs += [(0.9, min(i, j), max(i, j)) for i in rest_idx for j in range(len(cands))
                      if i != j and _same_event(cands[i], cands[j])]
            pairs.sort(reverse=True)
            pairs = list(dict.fromkeys(pairs))[:200]
        except GeminiError as e:
            warnings.append(f"embeddings unavailable ({str(e)[:80]})")
            pairs = [(1.0, i, j) for i in range(len(cands)) for j in range(i + 1, len(cands))
                     if _same_event(cands[i], cands[j])][:120]
        for sim, i, j in pairs:                         # near-identical write-ups: same story, no need to ask
            if sim >= PAIR_AUTO_SIM:
                safe_union(i, j)
        pairs = [x for x in pairs if x[0] < PAIR_AUTO_SIM]

        async def judge(b: int, batch: list):
            lines = [f"P{n + 1} | A: {texts[i][:420]} | B: {texts[j][:420]}" for n, (_, i, j) in enumerate(batch)]
            try:
                d = await g.json_hedged(f"dedupe{b + 1}", _rotate(merge_models, b), PAIR_SYSTEM, "\n".join(lines),
                                        PAIR_SCHEMA, max_output_tokens=1500, hedge_after=8)
                same = {str(x).strip().upper() for x in d.get("same") or []}
            except GeminiError as e:
                warnings.append(f"dedupe judged by code ({str(e)[:80]})")
                same = {f"P{n + 1}" for n, (sim, i, j) in enumerate(batch) if _same_event(cands[i], cands[j])}
            approved.extend((sim, i, j) for n, (sim, i, j) in enumerate(batch) if f"P{n + 1}" in same)

        # small batches: with a long list the model drops ids from its answer
        approved: list[tuple] = []
        await asyncio.gather(*(judge(b, pairs[k:k + 50]) for b, k in enumerate(range(0, len(pairs), 50))))
        for _, i, j in sorted(approved, reverse=True):     # strongest matches first
            safe_union(i, j)
        groups_map: dict[str, list[str]] = {}
        for i in ids:
            groups_map.setdefault(find(i), []).append(i)
        clean = []
        for members in groups_map.values():
            lead = max(members, key=lambda i: prominence(by_id[i]))
            clean.append({"ids": members, "lead": lead, "section": by_id[lead]["section"],
                          "importance": max(by_id[i]["importance"] for i in members)})

        # ---- build stories; choose the main list and the "in brief" list
        keys = {p["key"] for p in papers}
        stories = []
        for gr in clean:
            group = [by_id[i] for i in gr["ids"]]
            paper_versions = [v for v in group if v["source"] in keys]
            lead = max(paper_versions, key=prominence) if paper_versions else by_id[gr["lead"]]
            st = combine(group, lead)
            if not india_linked(st) and not any(v["source"] == "Added" for v in group):
                continue                                # foreign news with no Indian angle
            st.update(section=gr["section"], importance=gr["importance"],
                      part=lead["source"] if lead["source"] in keys else "OTHER",
                      added=any(v["source"] == "Added" for v in group))
            stories.append(st)
        stories.sort(key=lambda s: (-s["importance"], -len(s["sources"])))
        cap_online = max(1, round(max_items * share)) if share > 0 else 0
        main, rest, n_online = [], [], 0
        for s in stories:
            if s["added"]:
                main.append(s)
            elif s["part"] == "OTHER":
                n_online += 1
                (main if n_online <= cap_online and s["importance"] >= 3 else rest).append(s)
            elif len([m for m in main if m["part"] != "OTHER"]) < max_items - cap_online and s["importance"] >= 2:
                main.append(s)
            else:
                rest.append(s)
        also = [{"headline": re.sub(r"[*]", "", s["title"]),
                 "source": " · ".join(f"{x['source']} p.{','.join(map(str, x['pages']))}" if x["pages"] else x["source"]
                                      for x in s["sources"])} for s in rest if s["importance"] >= 2]
        def covered(text: str) -> bool:
            w = _words(text)
            return any(len(w & _words(s["title"] + " " + s["points"][0])) / max(1, len(w)) >= 0.4 for s in stories)
        also += [b for b in briefs if not covered(b["headline"])]
        await g.aclose()
        return {"stories": main, "also_in_news": also[:40]}, {**g.usage(), "chunks": counter[0],
                                                              "candidates": len(cands), "warnings": warnings}

    return SimpleNamespace(add_paper=add_paper, add_online=add_online, finish=finish, cancel=cancel)


async def run_fast(corpus: str, papers: list[dict], online: list[dict], added: list[dict],
                   max_items: int, share: float) -> tuple[dict, dict]:
    """Whole-corpus entry point (tests and single-shot use)."""
    f = start_fast()
    texts: dict[str, list[str]] = {}
    for k, t in chunk_pages(corpus, 10 ** 9):
        texts.setdefault(k, []).append(t)
    names = {p["key"]: p["name"] for p in papers}
    for k, ts in texts.items():
        f.add_paper(k, "\n\n".join(ts), names.get(k, "an Indian newspaper"))
    f.add_online(online, added)
    return await f.finish(papers, max_items, share)
