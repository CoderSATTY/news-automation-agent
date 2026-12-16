"""news-agent on Modal, CPU only: OCR (Tesseract), digest jobs, job API + status pages, and the n8n front end.

Deploy:   bash scripts/deploy.sh        (syncs .env to the Modal secret, then `modal deploy backend/app.py`)
Test OCR: modal run backend/app.py::ocr_test --pdf samples/x.pdf --pages 1,2
"""

import os
from pathlib import Path

import modal

HERE = Path(__file__).parent
ROOT = HERE.parent
APP_NAME = "news-agent"
OCR_CPU = float(os.environ.get("OCR_CPU", "8"))   # one Tesseract process per page strip
WEB_LABEL = "daily-news-digest"
OCR_MAX_CONTAINERS = int(os.environ.get("OCR_MAX_CONTAINERS", "32"))
N8N_VERSION = "2.50.14"

app = modal.App(APP_NAME)

data_vol = modal.Volume.from_name("news-agent-data", create_if_missing=True)
jobs = modal.Dict.from_name("news-agent-jobs", create_if_missing=True)
env_secret = modal.Secret.from_name("news-agent-env")   # created from .env by scripts/deploy.sh

ocr_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("tesseract-ocr", "tesseract-ocr-eng")
    .uv_pip_install("pillow", "pytesseract", "pymupdf")
    .env({"OMP_THREAD_LIMIT": "1"})
    .add_local_dir(HERE / "pipeline", "/root/pipeline")
)

cpu_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libpango-1.0-0", "libpangoft2-1.0-0", "libharfbuzz-subset0", "fonts-dejavu-core", "fonts-dejavu-extra")
    .uv_pip_install("pillow", "pymupdf", "httpx", "feedparser", "trafilatura", "jinja2", "weasyprint",
                    "fastapi[standard]", "python-multipart", "python-docx")
    .add_local_dir(HERE / "pipeline", "/root/pipeline")
    .add_local_dir(HERE / "templates", "/root/templates")
)


# ================================================================ OCR (CPU, Tesseract)
@app.function(image=ocr_image, cpu=OCR_CPU, memory=3072, timeout=600, max_containers=OCR_MAX_CONTAINERS,
              scaledown_window=5, retries=1)      # one burst per job: idle containers would only cost money
def ocr_page(page_pdf: bytes) -> dict:
    """Render a one-page PDF and OCR it as parallel horizontal strips. Returns blocks in column order."""
    import time

    from pipeline.pdfio import ocr_banded, render_for_ocr

    t = time.time()
    img = render_for_ocr(page_pdf)
    return {"blocks": ocr_banded(img, bands=int(OCR_CPU)), "seconds": round(time.time() - t, 1)}


# ================================================================ job helpers
def _job_dir(job_id: str) -> Path:
    return Path("/data/jobs") / job_id


def _update(job_id: str, **fields):
    cur = jobs.get(job_id) or {}
    prog = dict(cur.get("progress") or {})
    prog.update(fields.pop("progress", {}) or {})
    cur.update(fields)
    cur["progress"] = prog
    jobs[job_id] = cur


# ================================================================ digest job (CPU orchestrator)
WARM = "__warm__"

@app.function(image=cpu_image, secrets=[env_secret], volumes={"/data": data_vol}, timeout=60 * 60, cpu=1, memory=2048,
              scaledown_window=300)
async def run_digest(job_id: str):
    import shutil
    import time
    import traceback

    from pipeline.orchestrator import run_job

    if job_id == WARM:          # opened upload page: start this container (and load the libraries) ahead of the job
        import weasyprint  # noqa: F401
        return

    data_vol.reload()
    job = jobs.get(job_id)
    d = _job_dir(job_id)
    files = [(p.name.split("_", 1)[1], p.read_bytes()) for p in sorted((d / "in").glob("*.pdf"))]
    (d / "out").mkdir(parents=True, exist_ok=True)
    _update(job_id, status="running", started=time.time(), progress={"stage": "starting"})
    keep_debug = os.environ.get("KEEP_DEBUG_FILES") == "1"

    async def ocr(page_pdf: bytes) -> dict:
        return await ocr_page.remote.aio(page_pdf)

    def progress(stage: str, info: dict):
        _update(job_id, progress={"stage": stage, **info})

    def save(name: str, data: bytes):
        if name in ("digest.pdf", "digest.docx", "digest.md") or keep_debug:
            (d / "out" / name).write_bytes(data)

    try:
        stats = await run_job(job, files, ocr, progress, save)
        _update(job_id, status="done", finished=time.time(), stats=stats, date=stats.get("date"),
                progress={"stage": "done"})
    except Exception as e:  # noqa: BLE001
        _update(job_id, status="error", finished=time.time(), error=f"{type(e).__name__}: {e}",
                trace=traceback.format_exc()[-3000:])
        raise
    finally:
        files.clear()
        shutil.rmtree(d / "in", ignore_errors=True)    # uploaded newspapers are deleted as soon as the job ends
        data_vol.commit()


@app.function(image=cpu_image, volumes={"/data": data_vol}, schedule=modal.Cron("30 22 * * *"))
def cleanup_old_jobs(days: int = 7):
    """Daily: delete finished digests older than `days`, and any upload left behind by a crashed job."""
    import shutil
    import time

    data_vol.reload()
    now = time.time()
    for d in Path("/data/jobs").glob("*"):
        if d.stat().st_mtime < now - days * 86400:
            shutil.rmtree(d, ignore_errors=True)
            jobs.pop(d.name, None)
        elif (d / "in").exists() and d.stat().st_mtime < now - 6 * 3600:
            shutil.rmtree(d / "in", ignore_errors=True)
    data_vol.commit()


# ================================================================ web app: upload page, status page, PDF, machine API
PAGE_CSS = """
*{box-sizing:border-box}body{font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;max-width:640px;margin:0 auto;
padding:40px 18px;color:#1d1d1f;background:#fafafa}h1{font-size:24px;margin:0 0 4px}p.sub{color:#666;margin:0 0 24px}
.card{background:#fff;border:1px solid #e5e5e5;border-radius:12px;padding:22px}
label{display:block;font-weight:600;margin:0 0 6px}input[type=file]{width:100%;padding:18px;border:2px dashed #c9c9c9;
border-radius:10px;background:#fcfcfc}textarea{width:100%;min-height:90px;border:1px solid #d5d5d5;border-radius:8px;
padding:10px;font:inherit}.field{margin-bottom:18px}.hint{color:#777;font-size:14px}
button,.btn{display:inline-block;background:#1f4e79;color:#fff;border:0;border-radius:8px;padding:12px 20px;
font:600 16px system-ui;cursor:pointer;text-decoration:none}button:disabled{opacity:.6}.btn2{background:#eee;color:#222}
.bar{height:8px;background:#eee;border-radius:6px;overflow:hidden;margin:14px 0}.bar div{height:100%;background:#1f4e79;
transition:width .4s}.err{color:#a32}.ok{color:#2f6b3a;font-weight:600}
iframe{width:100%;height:80vh;border:1px solid #ddd;border-radius:8px;margin-top:16px}
body.wide{max-width:none;margin:0;padding:16px 20px 0;height:100vh;display:flex;flex-direction:column}
.wide .top{display:flex;flex-wrap:wrap;align-items:center;gap:10px 18px}.wide .top h1{margin:0}
.wide .top p{margin:0}.wide .top .btns{display:flex;flex-wrap:wrap;gap:8px;margin-left:auto}
.wide iframe{flex:1;min-height:0;height:auto;margin:14px 0 16px}
"""

UPLOAD_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily News Digest</title><link rel="icon" href="data:,"><style>%CSS%</style></head><body>
<h1>Daily News Digest</h1><p class="sub">Upload today's newspaper PDFs. You'll get a short PDF of the key policy,
governance and economy news.</p>
<form id="f" class="card">
<div class="field"><label for="files">Newspaper PDFs</label>
<input id="files" name="files" type="file" accept="application/pdf,.pdf" multiple>
<div class="hint">You can select several PDFs at once.</div></div>
<div class="field"><label for="extra">Extra articles <span class="hint">(optional)</span></label>
<textarea id="extra" name="extra" placeholder="Paste links or article text. Separate articles with ---"></textarea></div>
<button id="go" type="submit">Make digest</button>
<div id="up" style="display:none"><div class="bar"><div id="pb" style="width:0"></div></div><span id="msg" class="hint"></span></div>
</form>
<script>
const f=document.getElementById('f'),go=document.getElementById('go'),up=document.getElementById('up'),
pb=document.getElementById('pb'),msg=document.getElementById('msg');
f.addEventListener('submit',e=>{e.preventDefault();
 const files=document.getElementById('files').files, extra=document.getElementById('extra').value.trim();
 if(!files.length&&!extra){alert('Add at least one PDF, link or article.');return;}
 const fd=new FormData(); for(const x of files) fd.append('files',x); fd.append('extra',extra);
 const x=new XMLHttpRequest(); x.open('POST','/submit'); go.disabled=true; up.style.display='block'; msg.textContent='Uploading…';
 x.upload.onprogress=ev=>{if(ev.lengthComputable){const p=Math.round(ev.loaded*100/ev.total);pb.style.width=p+'%';
   msg.textContent=p<100?'Uploading… '+p+'%':'Starting…';}};
 x.onload=()=>{try{const r=JSON.parse(x.responseText); if(x.status==200){location.href=r.status_url;return;}
   msg.textContent=r.detail||'Upload failed. Please try again.';}catch(_){msg.textContent='Upload failed. Please try again.';}
   msg.className='err';go.disabled=false;};
 x.onerror=()=>{msg.textContent='Upload failed. Check your connection and try again.';msg.className='err';go.disabled=false;};
 x.send(fd);});
</script></body></html>""".replace("%CSS%", PAGE_CSS)


@app.function(image=cpu_image, secrets=[env_secret], volumes={"/data": data_vol}, scaledown_window=300, memory=2048)
@modal.concurrent(max_inputs=20)
@modal.asgi_app(label=WEB_LABEL)
def api():
    import html as htmlmod
    import re
    import secrets as pysecrets
    import time

    from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

    web = FastAPI(title="Daily News Digest", docs_url=None, redoc_url=None, openapi_url=None)
    MAX_FILE = 150 * 1024 * 1024
    MAX_FILES = 10

    def auth(key: str | None):
        if not key or key != os.environ.get("AGENT_SHARED_SECRET"):
            raise HTTPException(401, "unauthorised")

    def get_job(job_id: str) -> dict:
        j = jobs.get(job_id)
        if not j:
            raise HTTPException(404, "This digest link has expired or does not exist.")
        return j

    def new_job(extra: str = "", links: str = "", text: str = "") -> str:
        job_id = pysecrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
        blob = "\n".join(x for x in (links, extra) if x)
        link_list = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"']+", blob)))
        # pasted text = extra minus lines that are only a link
        extra_text = "\n".join(ln for ln in (extra or "").splitlines() if not re.fullmatch(r"\s*https?://\S+\s*", ln))
        body = "\n---\n".join(x.strip() for x in (text, extra_text) if x and x.strip())
        jobs[job_id] = {"id": job_id, "status": "uploading", "created": time.time(), "date": None,
                        "links": link_list[:20], "text": body[:60000], "files": [], "progress": {}}
        (_job_dir(job_id) / "in").mkdir(parents=True, exist_ok=True)
        return job_id

    async def store(job_id: str, f: UploadFile) -> dict:
        data = await f.read()
        if len(data) > MAX_FILE:
            raise HTTPException(413, f"{f.filename} is too large (over 150 MB).")
        if not data.startswith(b"%PDF"):
            raise HTTPException(415, f"{f.filename} is not a PDF.")
        j = jobs[job_id]
        n = len(j["files"])
        if n >= MAX_FILES:
            raise HTTPException(413, f"At most {MAX_FILES} PDFs at a time.")
        safe = re.sub(r"[^A-Za-z0-9. _-]", "", f.filename or f"file{n}.pdf")[:80] or f"file{n}.pdf"
        (_job_dir(job_id) / "in" / f"{n:02d}_{safe}").write_bytes(data)
        j["files"].append({"name": safe, "bytes": len(data)})
        jobs[job_id] = j
        return {"name": safe, "bytes": len(data)}

    def start(job_id: str) -> dict:
        j = jobs[job_id]
        if not j["files"] and not j["links"] and not j["text"]:
            raise HTTPException(400, "Add at least one PDF, link or article.")
        data_vol.commit()
        _update(job_id, status="queued")
        run_digest.spawn(job_id)
        base = os.environ.get("API_BASE_URL", "").rstrip("/")
        return {"job_id": job_id, "status_url": f"{base}/jobs/{job_id}", "pdf_url": f"{base}/jobs/{job_id}/digest.pdf"}

    # --- the page your friend uses -------------------------------------------
    @web.get("/", response_class=HTMLResponse)
    async def home():
        try:                     # warm the job container while the user picks files (~$0.005, idles out in 5 min)
            await run_digest.spawn.aio(WARM)
        except Exception:  # noqa: BLE001
            pass
        return UPLOAD_PAGE

    @web.post("/submit")
    async def submit(files: list[UploadFile] = File(default=[]), extra: str = Form("")):
        pdfs = [f for f in files if f.filename]
        if len(pdfs) > MAX_FILES:
            raise HTTPException(413, f"At most {MAX_FILES} PDFs at a time.")
        job_id = new_job(extra=extra)
        for f in pdfs:
            await store(job_id, f)
        return start(job_id)

    # --- machine API (used by the optional n8n form) ---------------------------
    @web.post("/api/jobs")
    async def create(payload: dict, x_agent_key: str | None = Header(None)):
        auth(x_agent_key)
        return {"job_id": new_job(extra=payload.get("extra") or "", links=payload.get("links") or "",
                                  text=payload.get("text") or "")}

    @web.post("/api/jobs/{job_id}/files")
    async def upload(job_id: str, file: UploadFile = File(...), x_agent_key: str | None = Header(None)):
        auth(x_agent_key)
        get_job(job_id)
        return await store(job_id, file)

    @web.post("/api/jobs/{job_id}/start")
    async def start_job(job_id: str, x_agent_key: str | None = Header(None)):
        auth(x_agent_key)
        get_job(job_id)
        return start(job_id)

    @web.get("/api/jobs/{job_id}")
    async def status_json(job_id: str, x_agent_key: str | None = Header(None)):
        auth(x_agent_key)                      # full details (errors, stats) only with the key
        return JSONResponse({k: v for k, v in get_job(job_id).items() if k != "trace"})

    # --- status page + PDF ------------------------------------------------------
    FORMATS = {"pdf": ("application/pdf", "inline"),
               "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "attachment"),
               "md": ("text/markdown; charset=utf-8", "attachment")}

    @web.get("/jobs/{job_id}/digest.{ext}")
    async def download(job_id: str, ext: str, download: int = 0):
        if ext not in FORMATS:
            raise HTTPException(404, "Unknown format.")
        j = get_job(job_id)
        if j["status"] != "done":
            raise HTTPException(409, "The digest is not ready yet.")
        p = _job_dir(job_id) / "out" / f"digest.{ext}"
        if not p.exists():
            data_vol.reload()
        if not p.exists():
            raise HTTPException(404, "This file is no longer available.")
        mime, disp = FORMATS[ext]
        if download:
            disp = "attachment"          # the download buttons: always a file, never the browser's PDF viewer
        return FileResponse(p, media_type=mime, filename=f"news-digest-{j.get('date') or 'today'}.{ext}",
                            content_disposition_type=disp)

    @web.get("/jobs/{job_id}", response_class=HTMLResponse)
    async def status_page(job_id: str):
        j = get_job(job_id)
        st, pr = j["status"], j.get("progress") or {}
        tot, rd, ex = pr.get("pages_total") or 0, pr.get("pages_ocr") or 0, pr.get("pages_extracted") or 0
        stage = pr.get("stage") or st
        label = {"ranking": "Writing your digest (this is the longest step)",
                 "rendering": "Preparing your files"}.get(stage, "Reading the newspapers" if tot else "Getting started")
        pct = 4 + int(36 * (rd + ex) / (2 * tot)) if tot else 3
        if stage == "ranking":       # the single digest request: creep forward while it runs
            since = time.time() - (pr.get("ranking_started") or time.time())
            pct = min(95, 45 + int(since / 6))
        pct = {"rendering": 97}.get(stage, pct)
        wide = ""
        if st == "done":
            name = f"news-digest-{j.get('date') or 'today'}"
            dl = lambda ext, text: (f'<a class="btn" href="/jobs/{job_id}/digest.{ext}?download=1" '
                                    f'download="{name}.{ext}">{text}</a>')
            date = htmlmod.escape(j.get("date") or "")
            return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily News Digest</title><link rel="icon" href="data:,"><style>{PAGE_CSS}</style></head><body class="wide">
<div class="top"><h1>Daily News Digest</h1><p class="sub" style="margin:0">{date}</p><p class="ok">Your digest is ready.</p>
<div class="btns">{dl("pdf", "Download PDF")}{dl("docx", "Word")}{dl("md", "Markdown")}
<a class="btn btn2" href="/">Make another</a></div></div>
<iframe src="/jobs/{job_id}/digest.pdf#view=FitH" title="Digest"></iframe></body></html>"""
        elif st == "error":
            body = ('<p class="err">Sorry, the digest could not be made this time.</p>'
                    '<p><a class="btn" href="/">Try again</a></p>')
            refresh = ""
        else:
            body = (f'<p>{label}…</p><div class="bar"><div style="width:{pct}%"></div></div>'
                    '<p class="hint">This page updates by itself. You can close it and open this link again later.</p>')
            refresh = '<meta http-equiv="refresh" content="5">'
        return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
{refresh}<title>Daily News Digest</title><link rel="icon" href="data:,"><style>{PAGE_CSS}</style></head><body{wide}>
<h1>Daily News Digest</h1><p class="sub">{htmlmod.escape(j.get("date") or "")}</p>{body}</body></html>"""

    return web


# ================================================================ n8n front end (the link your friend uses)
n8n_image = (
    # Python 3.11: n8n's bundled node-gyp still imports distutils (gone in 3.12) to compile isolated-vm
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("curl", "ca-certificates", "gnupg", "build-essential")
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_24.x | bash -",
        "apt-get install -y nodejs",
        f"npm install -g n8n@{N8N_VERSION}",
    )
    .apt_install("socat")      # exposes port 5678 only once the form is live (n8n/start.sh)
    .add_local_dir(ROOT / "n8n", "/app/n8n")
)


@app.function(image=n8n_image, secrets=[env_secret], cpu=1, memory=2048, max_containers=1,
              scaledown_window=15 * 60, timeout=24 * 3600)
@modal.concurrent(max_inputs=50)
@modal.web_server(5678, startup_timeout=300, label="news-digest")
def n8n():
    import subprocess

    subprocess.Popen(["bash", "/app/n8n/start.sh"])


# ================================================================ local tests
@app.function(image=cpu_image, timeout=60 * 30)
def ocr_pdf_test(pdf_bytes: bytes, pages: list[int]) -> list[dict]:
    from pipeline.pdfio import read_pdf

    sel = [p for p in read_pdf(pdf_bytes) if p.pdf_page in pages]
    todo = [p for p in sel if p.source == "ocr"]
    res = list(ocr_page.map([p.page_pdf for p in todo]))
    by = {p.pdf_page: r for p, r in zip(todo, res)}
    return [{"pdf_page": p.pdf_page, "source": p.source, "text_ratio": p.text_ratio,
             "blocks": by[p.pdf_page]["blocks"] if p.pdf_page in by else p.blocks,
             "seconds": by.get(p.pdf_page, {}).get("seconds", 0)} for p in sel]


@app.local_entrypoint()
def ocr_test(pdf: str, pages: str = "1", out: str = "out/ocr_cpu"):
    """modal run backend/app.py::ocr_test --pdf samples/x.pdf --pages 1,2"""
    import json
    import time

    want = [int(p) for p in pages.split(",")]
    t = time.time()
    res = ocr_pdf_test.remote(Path(pdf).read_bytes(), want)
    print(f"wall {time.time() - t:.1f}s")
    Path(out).mkdir(parents=True, exist_ok=True)
    for r in res:
        stem = f"{Path(pdf).stem.replace(' ', '_')}_p{r['pdf_page']}"
        Path(out, stem + ".blocks.json").write_text(json.dumps(r["blocks"], indent=1, ensure_ascii=False))
        print(f"p{r['pdf_page']} source={r['source']} ratio={r['text_ratio']} ocr_s={r['seconds']} "
              f"blocks={len(r['blocks'])} chars={sum(len(b['text']) for b in r['blocks'])}")
