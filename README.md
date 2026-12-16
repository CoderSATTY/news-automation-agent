# News Automation Agent

Upload the day's newspaper PDFs (The Hindu, The Indian Express, The Economic Times or any English newspaper) and
get back a complete, point-wise **Policy / Governance / Economy** briefing:
- one part per newspaper, each split into Policy / Governance / Economy, with page numbers;
- every story appears once: a story covered by several papers sits under the one that gave it most prominence, with
  page references for all of them;
- a small final part (about 20%) of **other current news** from online sources (PIB, RBI, Mint, Economic Times,
  BusinessLine) that the papers did not cover.

It runs entirely on **Modal**, CPU only. The main link is a plain upload page; an equivalent **n8n** form is also deployed.
- **Text from the PDFs:** clean text layers are read directly; pages with a broken text layer are OCR'd with
  Tesseract on Modal CPUs, every page at once. No GPU. The paper's name and date come from its own masthead,
  never from the file name.
- **LLM step:** Gemini Flash-Lite (free tier) reads the pages in parallel chunks under fixed editorial rules, then
  the same story from different papers is merged (embeddings + one check request).
- **Layout by code:** a typeset PDF (plus Word and Markdown) with the day in brief, one part per paper, and
  every story with its pages, key facts in bold, why it matters and the places involved.

See [PLAN.md](PLAN.md) for the architecture and the processing logic.

## How to use it

**1. Open the link and select the day's PDFs.** Several papers at once is fine. Optionally paste extra article
links or text (separate articles with `---`); those are always included.

![Upload page](docs/screenshots/1-upload.png)

**2. Press Make digest.** The page uploads the files and moves to a status page that updates by itself. It can be
closed and opened again later.

![Status page](docs/screenshots/2-working.png)

**3. Download the digest** as PDF, Word or Markdown. It usually takes 25–100 seconds after the upload.

![Digest ready](docs/screenshots/3-done.png)

The digest opens with the day in brief and a contents table, then one part per newspaper. Every story has its
printed page numbers, the key figures and decisions in bold, why it matters and the places involved.

| Front page | A story page |
|---|---|
| ![Digest front page](docs/screenshots/4-digest-front.png) | ![Digest story page](docs/screenshots/5-digest-story.png) |

Uploaded newspapers are deleted as soon as the digest is made; digests are deleted after 7 days.

## Setup (to run your own copy)

You need:
- a [Modal](https://modal.com) account (the free plan includes $30 of credit a month; a daily digest uses about $1.50);
- Python 3.10+ and the Modal CLI: `pip install modal` then `modal setup` to log in;
- one or more [Gemini API keys](https://aistudio.google.com/apikey) (the free tier is enough).

```bash
git clone https://github.com/CoderSATTY/news-automation-agent && cd news-automation-agent
cp .env.example .env        # paste GEMINI_API_KEY (several keys, comma-separated, are rotated)
bash scripts/deploy.sh      # stores .env as a Modal secret, deploys, prints the link
```

`deploy.sh` fills in any internal secrets left empty, uploads `.env` to Modal as the secret `news-agent-env`
(the file itself never leaves your machine otherwise, and it is git-ignored), and deploys the app. Share the printed
link; there is no login, so anyone with it can make digests on your keys and Modal credit.

Run `bash scripts/deploy.sh` again after any change to `.env`, for example when a key runs out and you replace it.
Free-tier Gemini quota is per Google Cloud project, so several keys from the same project share one quota.

### Settings (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `DIGEST_MODE` | `fast` | `fast` = parallel Flash-Lite reading (25–100 s); `single` = one Gemini 3.8 Flash request (5–8 min) |
| `FAST_MODELS` | `gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-flash-lite-latest` | models for reading, in order; a model that answers "overloaded" twice moves to the back for the rest of the job |
| `FAST_SPREAD` | `1` | spread parallel requests over this many models (each has its own free quota) |
| `FAST_CHUNK_CHARS` | `50000` | newspaper text per request |
| `FAST_HEDGE_S` | `12` | after this many seconds without an answer, the same request also goes to the next model |
| `GEMINI_MODELS` | `gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash` | models for `single` mode |
| `CORPUS_MAX_TOKENS` | `300000` | cap on newspaper text read |
| `DIGEST_MAX_ITEMS` | `30` | maximum stories in the digest (the rest go to "Also in the news") |
| `ONLINE_SHARE` | `0.2` | share of stories from online feeds |
| `DIGEST_AUDIENCE` | civil-services style reader | who the digest is for; changes what counts as important |
| `FEEDS` | PIB, RBI, Mint, ET, BusinessLine | `Name|url;Name|url` |

### API (for scripts)

```bash
curl -H "X-Agent-Key: $AGENT_SHARED_SECRET" -F "files=@paper.pdf" -F "date=2026-12-15" \
     "$API_BASE_URL/api/digest"
# → {"job_id": "...", "status_url": ".../jobs/<id>", "pdf_url": ".../jobs/<id>/digest.pdf"}
```

## Notes

Newspaper PDFs are paid content: use the digests for personal study only and don't publish them. Uploaded PDFs are\ndeleted when each job ends, digests after 7 days. No newspaper PDFs are included in this repository.
