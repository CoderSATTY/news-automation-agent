# News Automation Agent — Plan (v6: CPU only, parallel Flash-Lite reading)

An n8n workflow that turns the day's newspaper PDFs (The Hindu, The Indian Express), plus optional articles
or links, into a short, point-wise **Policy / Governance / Economy** digest PDF. Each item cites its source
paper and printed page. About 20% of the digest comes from online feeds.

Everything runs on **Modal (serverless, CPU only, no GPU)**. Your friend only needs one link: a minimal upload page
served by the Modal app. An equivalent n8n form is deployed too, as an alternative front end.

---

## 1. What the samples taught us

| | The Hindu (Delhi) | The Indian Express (Delhi) |
|---|---|---|
| Pages | 18 | 26 |
| Layout | Dense 5–6 column broadsheet, full-page ads, "continued on page X" jumps | Same, plus picture-heavy pages and boxed sidebars |
| Text layer | **Clean**: real Unicode text with positions (every page passes the quality check) | **Unusable**: fonts have no Unicode mapping, so only 20–60% of characters are normal text |

So each page is read the cheapest way that works:
- **Good text layer** (The Hindu): PyMuPDF returns text blocks with coordinates and font sizes in ~0.05 s a page.
  Blocks are sorted into column order; big-font blocks are marked as titles. No OCR at all.
- **Broken text layer** (The Indian Express): the page is rendered to a grayscale image (144 dpi) and read by
  **Tesseract on Modal CPU**, one page per container, up to 16 in parallel. Word boxes are grouped into paragraph
  blocks with coordinates.

Either way the LLM gets the same input: numbered blocks with category, position and text. It decides which
blocks form an article, so the OCR itself does not need to understand the layout.

Measured on the hardest sample page (IE "The World"), Tesseract on 2 CPUs read it in 23 s and recovered 92% of the
vocabulary a GPU layout model (dots.mocr) found, with each column kept as its own block. A 26-page IE paper takes
under 2 minutes in parallel and costs about $0.02 of CPU time.

Options checked and rejected:
- **GPU OCR models** (dots.mocr on vLLM): best quality, but they cost GPU money every day.
- **Mistral OCR**: no free tier any more (a new key gets HTTP 402).
- **Hugging Face Inference** with a free token: no free Inference Providers credits. ZeroGPU Spaces give only
  5 min/day.
- **Gemini vision OCR**: the free Flash-Lite quota (~500 requests/day) is better spent on article extraction, and
  newsprint at 7–8 pt is near the limit of what it reads reliably. It can be added later as a fallback.

## 2. Deployed architecture

```mermaid
flowchart LR
    U([Friend's browser]) -->|"1 open link, upload PDFs<br/>(main path)"| A
    U -.->|"or the n8n form"| F

    subgraph MODAL["Modal (serverless, scales to zero)"]
        direction LR
        F["n8n front end<br/>web_server · CPU<br/>label: news-digest<br/>Form Trigger workflow"]
        A["Upload page + status page + downloads<br/>FastAPI · CPU<br/>label: daily-news-digest"]
        J["run_digest<br/>orchestrator · CPU<br/>one container per job"]
        O["ocr_page<br/>Tesseract · CPU<br/>one page per call · up to 32 containers"]
        V[("Volume news-agent-data<br/>uploads (deleted when the job ends)<br/>digests (deleted after 7 days)")]
        D[("Dict news-agent-jobs<br/>job status / progress")]
        C["cleanup_old_jobs<br/>daily cron"]
        S{{"Secret news-agent-env<br/>(from your .env)"}}
    end

    F -->|"2 create job, upload each PDF,<br/>start (X-Agent-Key)"| A
    F -.->|"3 redirect to status page"| U
    A --> V
    A --> D
    A -->|spawn| J
    J -->|"one-page PDFs, only for pages<br/>with a broken text layer"| O
    J -->|"page chunks in parallel,<br/>online items, dedupe"| L["Gemini API (free tier)<br/>gemini-3.1 / 3.5 Flash-Lite"]
    J -->|RSS| R["Online feeds<br/>PIB · RBI · Mint · ET · BusinessLine"]
    J -->|"digest .pdf .docx .md"| V
    J -->|progress| D
    U -->|"4 status page polls,<br/>then downloads PDF / Word / Markdown"| A
    C --> V
    S -.-> F & A & J
```

Why this shape:
- **Long jobs never block a web request.** A job takes several minutes, which is longer than a web request
  should be held open. So the form only creates and starts a job, then redirects to a status page that
  refreshes itself and offers the PDF when it is ready. The link can be closed and reopened later.
- **No GPU anywhere.** Every container is CPU-only and scales to zero when idle, so a quiet day costs nothing.
- **One `.env`, one secret.** API keys live only in your `.env`. `scripts/deploy.sh` copies it to the
  Modal secret, which n8n, the API and the jobs all read. To rotate a key: edit `.env`, run the script.
- **n8n is stateless.** Each cold start re-imports the workflow from `n8n/workflows/news-digest.json` and
  publishes it, so the deployed workflow always matches the repo.

## 3. The n8n workflow

```mermaid
flowchart LR
    T["Form Trigger<br/>/form/news-digest<br/>PDFs · extra articles"] --> C["HTTP: create job"]
    C --> S["Code: one item per PDF"]
    S --> P{"Has a PDF?"}
    P -- yes --> U["HTTP: upload PDF<br/>(multipart, one per item)"]
    P -- no --> M
    U --> M["Code: back to one item"]
    M --> G["HTTP: start job"]
    G --> R["Form ending:<br/>redirect to status page"]
```

## 4. Processing logic (one job)

Three stages: **text from the PDFs**, the **LLM step with fixed editorial rules**, and **layout by code**.
Nothing depends on file names: which newspaper a PDF is, and its date, are read from its own masthead.

```mermaid
flowchart TD
    IN["PDFs (any number, any paper) + optional links / pasted text"] --> H{"duplicate or unreadable file?"}
    H -- skip, note it --> X(( ))
    H --> Q{"Text layer usable?<br/>≥85% normal characters"}
    Q -- yes --> TL["PyMuPDF text blocks<br/>font size → headline / body, column order"]
    Q -- no --> OCR["One-page PDF → Modal CPU container (4 cores)<br/>144 dpi → Tesseract on 4 horizontal strips in parallel<br/>all pages of all papers at once"]
    TL --> CP
    OCR --> CP["Compile (code)<br/>keep page header (printed page no. + section)<br/>drop sport / classifieds / tenders / puzzles / advertorial pages<br/>rejoin drop caps, join split headlines, drop OCR junk and repeats<br/>trim opinion pages"]
    CP -->|"each paper as soon as it is read"| MAP["Flash-Lite reads page chunks in parallel<br/>(~50k chars each, spread over two models,<br/>slow answers hedged to a second model)"]
    CP --> ID["Masthead check (1 small request):<br/>paper name, short label, edition date"]
    RSS["RSS feeds, 36 h before the edition<br/>PIB · RBI · Mint · ET · BusinessLine"] --> ON["Flash-Lite: online items in batches of 20;<br/>each added article on its own"]
    ADD["Added links (fetched) + pasted text"] --> ON
    MAP --> DD["Dedupe: same slug → same story;<br/>embeddings shortlist look-alike pairs;<br/>one Flash-Lite request judges them; union-find"]
    ON --> DD
    ID --> DD
    DD --> SEL["Code: lead = most prominent paper version;<br/>merge facts (new figures / names only), all pages, places;<br/>pick up to 30 stories, online ≤ 20%, added always kept"]
    SEL --> R["Render: PDF (WeasyPrint, embedded Source Serif / Source Sans) · Word · Markdown"]
```

The rules every story follows (in `fast.py`): scope of policy / governance / economy; foreign news only when India
is a party or India's economy is directly hit; analysis pieces (editorials, columns, explainers) marked and ranked
below the day's news; paid content skipped; every figure exactly as printed with the measure it refers to; every
place named; what happens next; a one-line "why it matters"; 1-3 key phrases in bold per sentence.

### Online share (the "20%")
About 20% of stories: online-only news that the papers did not carry. Code caps it. Articles the user adds by
hand are always included and do not count against it.

## 5. Output

- PDF, Word (.docx) and Markdown with the same structure, downloadable from the status page.
- Front page: title, date, sources; **The day in brief** (the top six stories) and the contents.
- **One part per uploaded newspaper**, each split into **Policy / Governance / Economy**; then **Other current
  news**; then **Also in the news** (one-line items, with pages).
- **Deduplicated:** each story appears once, under the paper that gave it most prominence, citing the printed pages
  of every paper that carried it (e.g. `The Hindu pp. 1, 10 · The Indian Express p. 3`).
- Each story: factual headline, sources, 3-7 complete sentences with the key phrases in bold, **Why it matters**,
  **Places**. Typeset like a printed briefing (serif text, small-caps section labels, hairline rules).

## 6. The LLM step (measured)

See section 9 for the measured runs. `DIGEST_MODE=single` switches back to the earlier design (one large request
to Gemini 3.8 Flash; ~110k input tokens; 5-8 minutes on the free tier).

## 7. Deployment and operations

### First deploy (owner)
```bash
cp .env.example .env            # add GEMINI_API_KEY (several keys, comma-separated, are rotated)
bash scripts/deploy.sh          # syncs the secret, deploys, prints the link
```

### Daily use
Open the link → select the day's PDFs (several at once) → Make digest → the status page shows progress, then
the PDF with Word and Markdown downloads. Usually 25-100 s after the upload.

### When a key runs out
Edit `.env` (add or replace keys) → `bash scripts/deploy.sh`. Free-tier quota is per Google Cloud project, so
keys from the same project share one quota.

### Cost per run (measured, Dec 2026)
| Item | Cost |
|---|---|
| Gemini (10-38 requests, 43k-197k tokens in) | **$0** on the free tier; ≈ $0.08-0.09 with a paid Flash-Lite key |
| Modal OCR (8 cores per page, only pages without a clean text layer) | ≈ $0.04 for a 25-page scanned paper; $0 otherwise |
| Modal job container, incl. 5-minute warm window | ≈ $0.006 |
| Modal web page (incl. early warm-up of the job container) | ≈ $0.005 |
| **Total** | **≈ $0.05 a run with a scanned paper, ≈ $0.01 without**, inside Modal's $30/month free credit |

### Measured times (live link, processing after upload)
| Upload | Read | LLM | Total |
|---|---|---|---|
| The Hindu, 18 pages (text layer) | 6.5 s | 11-15 s | 24-27 s |
| Indian Express + The Hindu, 49 pages (IE needs OCR) | 19-21 s | 18-39 s | 38-68 s |
| ET + IE + TH, 78 pages | 33 s | 20 s | 58-76 s |

The LLM time depends on how busy Google's free tier is (503 / 429 answers are retried on the next model or key).

## 8. Repo layout

```
news-automation-agent/
├── PLAN.md · README.md · .env.example
├── backend/
│   ├── app.py                      Modal app: upload/status pages, CPU OCR, run_digest, n8n host, cleanup cron
│   ├── pipeline/
│   │   ├── pdfio.py                text-layer check + blocks, page render + banded Tesseract OCR → blocks
│   │   ├── compile.py              pages → clean text (headers kept; adverts, puzzles, tenders, sport dropped)
│   │   ├── identify.py             paper name, short label and date from each PDF's own masthead
│   │   ├── feeds.py                RSS headlines, added links / pasted text
│   │   ├── gemini.py               Gemini client: JSON schema, key rotation, model fallback, hedging, request log
│   │   ├── fast.py                 parallel chunk reading, online items, cross-paper dedupe, story selection
│   │   ├── digest_llm.py           the older single-request mode (DIGEST_MODE=single)
│   │   ├── orchestrator.py         the job end to end
│   │   ├── render.py               digest structure, bold emphasis, PDF
│   │   └── export.py               Word + Markdown
│   └── templates/                  digest.html (PDF layout) + fonts/ (Source Serif 4, Source Sans 3, OFL)
├── docs/screenshots/               UI and digest screenshots used in the README
├── n8n/                            optional n8n form (start.sh, workflows/news-digest.json)
└── scripts/deploy.sh
```

## 9. Status

- [x] CPU-only page reading (text layer + Tesseract on Modal), tested on 9 sample papers (TH, IE, ET)
- [x] Paper name and date from the masthead; no file-name logic
- [x] Parallel Flash-Lite reading, cross-paper dedupe, scope rules enforced in code; tested end to end on the live link
- [x] Typeset PDF / Word / Markdown with key figures in bold
- [x] Several API keys rotated
- [x] Uploads deleted at the end of each job; digests after 7 days
- [ ] OCR occasionally drops a decimal point on scanned pages; a few off-scope items (crime, accidents) still slip in

## 10. Notes

- The newspaper PDFs are paid content. The digest is for personal study use. Uploaded PDFs are deleted as soon as
  the job ends, digests after 7 days, and job links are unguessable. The upload page is open (no code), so anyone
  with the link can use it; don't post it publicly. Don't share the digests publicly.
- Free LLM tiers may log prompts. That's fine here, since the inputs are already-published news.
