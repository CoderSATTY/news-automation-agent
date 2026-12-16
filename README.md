# News Automation Agent

Upload the day's newspaper PDFs (The Hindu, The Indian Express, The Economic Times or any English newspaper) and
get back a complete, point-wise **Policy / Governance / Economy** briefing as PDF, Word or Markdown:
- one part per newspaper, each split into Policy / Governance / Economy, with printed page numbers;
- every story appears once: a story covered by several papers sits under the one that gave it most prominence,
  with page references for all of them;
- a small final part (about 20%) of **other current news** from online sources (PIB, RBI, Mint, Economic Times,
  BusinessLine) that the papers did not cover.

It runs on **[Modal](https://modal.com)**, CPU only (no GPU), and uses the **Gemini API free tier**. A digest is
ready 25–100 seconds after the upload, and costs about $0.01–0.05 of Modal credit.

## Contents

- [How it works](#how-it-works)
- [The interface](#the-interface)
- [The digest](#the-digest)
- [Backend architecture](#backend-architecture)
- [Processing pipeline](#processing-pipeline)
- [Optional n8n front end](#optional-n8n-front-end)
- [Setup](#setup)
- [Settings](#settings)
- [Speed and cost](#speed-and-cost)
- [API](#api)
- [Repository layout](#repository-layout)
- [Limitations and notes](#limitations-and-notes)

## How it works

```mermaid
flowchart LR
    A["Open the link"] --> B["Select the day's PDFs<br/>(+ optional links or<br/>pasted articles)"]
    B --> C["Make digest:<br/>upload with progress bar"]
    C --> D["Status page<br/>(updates by itself;<br/>can be closed and reopened)"]
    D --> E["Digest preview"]
    E --> F["Download PDF · Word · Markdown"]
```

There is no login: anyone with the link can make a digest. Uploaded newspapers are deleted as soon as the digest is
made, and digests after 7 days.

## The interface

**1. Upload.** Select one or more newspaper PDFs. Optionally paste extra article links or text (separate articles
with `---`); those are always included.

![Upload page](docs/screenshots/1-upload.png)

**2. Status.** After the upload the page moves to a status page that refreshes itself.

![Status page](docs/screenshots/2-working.png)

**3. Result.** The digest opens full width, with buttons that save it as PDF, Word or Markdown.

![Digest ready](docs/screenshots/3-done.png)

## The digest

The digest opens with **The day in brief** (the top six stories) and a contents table, then one part per
newspaper, then **Other current news** and a short **Also in the news** list. Each story has a factual headline,
the printed pages of every paper that carried it, 3–7 complete sentences with the **key figures and decisions in
bold**, a **Why it matters** line and the **places** involved. It is typeset like a printed briefing (Source Serif 4
and Source Sans 3, embedded).

| Front page | A story page |
|---|---|
| ![Digest front page](docs/screenshots/4-digest-front.png) | ![Digest story page](docs/screenshots/5-digest-story.png) |

## Backend architecture

```mermaid
flowchart LR
    U([Browser]) -->|"upload PDFs"| A
    U -.->|"or the optional n8n form"| F

    subgraph MODAL["Modal (serverless, CPU only, scales to zero)"]
        direction LR
        F["n8n front end<br/>Form Trigger workflow"]
        A["Web app (FastAPI)<br/>upload page · status page · downloads · job API"]
        J["run_digest<br/>orchestrator, one container per job"]
        O["ocr_page<br/>Tesseract, 8 cores per page<br/>up to 32 containers in parallel"]
        V[("Volume news-agent-data<br/>uploads: deleted when the job ends<br/>digests: deleted after 7 days")]
        D[("Dict news-agent-jobs<br/>job status and progress")]
        C["cleanup_old_jobs<br/>daily cron"]
        S{{"Secret news-agent-env<br/>(from your .env)"}}
    end

    F -->|"create job, upload, start<br/>(X-Agent-Key)"| A
    A --> V
    A --> D
    A -->|spawn| J
    J -->|"only pages with a<br/>broken text layer"| O
    J -->|"page chunks in parallel,<br/>online items, dedupe"| L["Gemini API (free tier)<br/>Flash-Lite models,<br/>several keys rotated"]
    J -->|RSS| R["Online feeds<br/>PIB · RBI · Mint · ET · BusinessLine"]
    J -->|"digest .pdf .docx .md"| V
    J -->|progress| D
    C --> V
    S -.-> F & A & J
```

- **Long jobs never block a web request.** The upload starts a job and returns at once; the status page polls
  until the digest is ready.
- **No GPU anywhere.** Every container is CPU-only and scales to zero, so a quiet day costs nothing. Opening the
  upload page warms the job container while the user picks files.
- **One `.env`, one secret.** API keys live only in your `.env`, which `scripts/deploy.sh` copies into the Modal
  secret. It is git-ignored and never pushed.
- **Resilient on the free tier.** Each request rotates to the next API key; a rate-limited key rests while the others
  carry on. A model that answers "overloaded" moves to the back of the queue, and a request with no answer after
  12 s is also sent to the next model (the first good answer wins).

## Processing pipeline

Three stages: **text from the PDFs**, the **LLM step under fixed editorial rules**, and **layout by code**. Nothing
depends on file names: which newspaper a PDF is, and its date, are read from its own masthead.

```mermaid
flowchart TD
    IN["PDFs (any number, any paper) + optional links / pasted text"] --> H{"Duplicate or<br/>unreadable file?"}
    H -- yes --> X["Skipped"]
    H -- no --> Q{"Text layer usable?<br/>≥85% normal characters"}
    Q -- yes --> TL["PyMuPDF text blocks<br/>font size → headline / body, column order"]
    Q -- no --> OCR["One-page PDF → Modal CPU container<br/>144 dpi → Tesseract on 8 strips in parallel<br/>all pages of all papers at once"]
    TL --> CP
    OCR --> CP["Compile (code)<br/>keep page header (printed page no. + section)<br/>drop sport, classifieds, tenders, puzzles, advertorials<br/>rejoin drop caps and split headlines, drop OCR junk"]
    CP -->|"each paper as soon as it is read"| MAP["Flash-Lite reads ~50k-character chunks in parallel<br/>each article → story with category, facts, places"]
    CP --> ID["Masthead check (1 small request):<br/>paper name, label, edition date"]
    RSS["RSS feeds around the edition date"] --> ON["Flash-Lite: online items in batches of 20;<br/>each added article on its own"]
    ADD["Added links (fetched) + pasted text"] --> ON
    MAP --> DD["Dedupe across papers: embeddings shortlist look-alike pairs,<br/>near-identical pairs merge, one request judges the rest"]
    ON --> DD
    ID --> DD
    DD --> SEL["Code: drop out-of-scope categories (crime, foreign news with no India link);<br/>lead = most prominent paper; merge only new facts; all pages and places;<br/>up to 30 stories, online ≤ 20%, added articles always kept"]
    SEL --> R["Render: bold key figures; PDF (WeasyPrint) · Word · Markdown"]
```

**Editorial rules** (in `backend/pipeline/fast.py`):
- **Scope:** policy, governance and economy only.
- **Foreign news:** only when India is a party or India's economy is directly hit.
- **Analysis pieces** (editorials, columns, explainers) are marked and ranked below the day's news.
- **Paid content** (advertorials, brand features) is skipped.
- **Every figure** is kept exactly as printed, with the measure it refers to.
- **Every place** is named, along with what happens next.
- **Why it matters:** one line per story.
- **Facts only from the source:** nothing invented, nothing from outside knowledge.

The renderer then bolds the key figures and the model's key phrases (at most four per sentence), and never a bare
place name.

## Optional n8n front end

The main link above does not use n8n: the web app handles uploads itself, which is faster and has a progress bar.
n8n is deployed alongside it as a **second, optional front end** for anyone who prefers an n8n form or wants to
extend the flow in n8n (for example, add an email step). It lives at
`https://<workspace>--news-digest.modal.run/form/news-digest` and calls the same job API. Its container starts
only when someone opens the form, and the workflow is re-imported from `n8n/workflows/news-digest.json` on every
start, so the deployed workflow always matches the repository.

```mermaid
flowchart LR
    T["Upload form<br/>(Form Trigger)<br/>PDFs · extra articles"] --> C["Create job<br/>POST /api/jobs"]
    C --> S["One item per PDF<br/>(Code)"]
    S --> P{"Has a PDF?"}
    P -- yes --> U["Upload PDF<br/>POST /api/jobs/{id}/files"]
    P -- no --> M
    U --> M["Back to one item<br/>(Code)"]
    M --> G["Start job<br/>POST /api/jobs/{id}/start"]
    G --> R["Go to status page<br/>(Form ending: redirect)"]
```

| The n8n form | The workflow in the n8n editor |
|---|---|
| ![n8n form](docs/screenshots/6-n8n-form.png) | ![n8n workflow](docs/screenshots/7-n8n-workflow.png) |

After the form is sent, n8n redirects to the same status page shown above. To open the editor, sign in at
`https://<workspace>--news-digest.modal.run` with `N8N_OWNER_EMAIL` / `N8N_OWNER_PASSWORD` from your `.env`
(`deploy.sh` generates them if empty).

## Setup

You need:
- a [Modal](https://modal.com) account (the free plan includes $30 of credit a month; a daily digest uses about $1.50);
- Python 3.10+ and the Modal CLI: `pip install modal`, then `modal setup` to log in;
- one or more [Gemini API keys](https://aistudio.google.com/apikey) (the free tier is enough).

```bash
git clone https://github.com/CoderSATTY/news-automation-agent && cd news-automation-agent
cp .env.example .env        # paste GEMINI_API_KEY (several keys, comma-separated, are rotated)
bash scripts/deploy.sh      # stores .env as a Modal secret, deploys, prints the link
```

`deploy.sh` fills in any internal secrets left empty, uploads `.env` to Modal as the secret `news-agent-env` and
deploys the app. Share the printed link (`https://<workspace>--daily-news-digest.modal.run`). There is no login, so
anyone with it can make digests on your keys and Modal credit.

Run `bash scripts/deploy.sh` again after any change to `.env`, for example when a key runs out and you replace it.
Free-tier Gemini quota is per Google Cloud project, so several keys from the same project share one quota.

## Settings

All settings live in `.env` (see `.env.example`).

| Setting | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | (required) | one key, or several comma-separated keys used in turn |
| `DIGEST_MODE` | `fast` | `fast` = parallel Flash-Lite reading (25–100 s); `single` = one Gemini 3.8 Flash request (5–8 min) |
| `FAST_MODELS` | `gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-flash-lite-latest` | models for reading, in order; a model that answers "overloaded" twice moves to the back for the rest of the job |
| `FAST_SPREAD` | `1` | spread parallel requests over this many models |
| `FAST_CHUNK_CHARS` | `50000` | newspaper text per request |
| `FAST_HEDGE_S` | `12` | after this many seconds without an answer, the same request also goes to the next model |
| `GEMINI_MODELS` | `gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash` | models for `single` mode |
| `CORPUS_MAX_TOKENS` | `300000` | cap on newspaper text read |
| `DIGEST_MAX_ITEMS` | `30` | maximum stories in the digest (the rest go to "Also in the news") |
| `ONLINE_SHARE` | `0.2` | share of stories from online feeds |
| `DIGEST_AUDIENCE` | civil-services style reader | who the digest is for; changes what counts as important |
| `FEEDS` | PIB, RBI, Mint, ET, BusinessLine | `Name\|url;Name\|url` |

## Speed and cost

Measured on the live deployment in December 2026 (processing time after the upload; the upload itself takes
10–25 s on a normal connection):

| Upload | Reading pages | LLM step | Total |
|---|---|---|---|
| The Hindu, 18 pages (clean text layer) | 6.5 s | 11–15 s | 24–27 s |
| Indian Express + The Hindu, 49 pages (IE needs OCR) | 19–21 s | 18–39 s | 38–68 s |
| Economic Times + Indian Express + The Hindu, 78 pages | 33 s | 20 s | 58–76 s |

The LLM step depends on how busy Gemini's free tier is.

| Cost per run | |
|---|---|
| Gemini | **$0** on the free tier (10–38 requests a run); about $0.08–0.09 with a paid Flash-Lite key |
| Modal, with a paper that needs OCR | about $0.05 |
| Modal, papers with a clean text layer | about $0.01 |

One digest a day is about $1.50 a month, inside Modal's $30 monthly credit.

## API

For scripts, with the `AGENT_SHARED_SECRET` from your `.env` (the optional n8n form uses the same calls):

```bash
H="X-Agent-Key: $AGENT_SHARED_SECRET"
JOB=$(curl -s -H "$H" -H "Content-Type: application/json" -d '{"links": ""}' "$BASE/api/jobs" | jq -r .job_id)
curl -s -H "$H" -F "file=@paper.pdf" "$BASE/api/jobs/$JOB/files"      # once per PDF
curl -s -H "$H" -X POST "$BASE/api/jobs/$JOB/start"                   # → status_url, pdf_url
curl -s -H "$H" "$BASE/api/jobs/$JOB"                                 # status, stats
curl -s -o digest.pdf "$BASE/jobs/$JOB/digest.pdf?download=1"         # also .docx and .md
```

## Repository layout

```
news-automation-agent/
├── README.md · .env.example · .gitignore
├── backend/
│   ├── app.py                  Modal app: upload / status pages, downloads, job API, CPU OCR, run_digest,
│   │                           n8n host, cleanup cron
│   ├── pipeline/
│   │   ├── pdfio.py            text-layer check and blocks; page render and banded Tesseract OCR
│   │   ├── compile.py          pages → clean text (headers kept; adverts, puzzles, tenders, sport dropped)
│   │   ├── identify.py         paper name, label and date from each PDF's own masthead
│   │   ├── feeds.py            RSS headlines, added links and pasted text
│   │   ├── gemini.py           Gemini client: JSON schema, key rotation, model fallback, hedging, request log
│   │   ├── fast.py             editorial rules, parallel reading, online items, dedupe, story selection
│   │   ├── digest_llm.py       the older single-request mode (DIGEST_MODE=single)
│   │   ├── orchestrator.py     one job end to end
│   │   ├── render.py           digest structure, bold emphasis, PDF
│   │   └── export.py           Word and Markdown
│   └── templates/              digest.html (PDF layout) and fonts/ (Source Serif 4, Source Sans 3, OFL)
├── docs/screenshots/           screenshots used in this README
├── n8n/                        optional n8n form (start.sh, workflows/news-digest.json)
└── scripts/deploy.sh           syncs .env to the Modal secret and deploys
```

## Limitations and notes

- OCR on scanned pages occasionally misreads a digit or drops a decimal point; check key figures against the paper.
- A few out-of-scope items (crime, accidents) still slip through on some days.
- On busy days the free tier answers slowly or rate-limits; the run still finishes, just later.
- Newspaper PDFs are paid content: use the digests for personal study only and don't publish them. No newspaper
  PDFs are included in this repository.
