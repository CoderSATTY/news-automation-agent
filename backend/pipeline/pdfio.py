"""PDF handling: read each page's embedded text layer when it is usable, otherwise render the page for OCR.

Vector e-paper PDFs (The Hindu) carry clean text with positions, so no OCR is needed: reading a page
takes ~0.05 s. Some PDFs (The Indian Express) embed fonts with broken character maps, so the text layer
is garbage; those pages are rendered to an image and sent to the CPU OCR service.
"""
from __future__ import annotations

import math
import re
import statistics
import unicodedata
from dataclasses import dataclass, field

OCR_SCALE = 2.0                 # 144 dpi; enough for 7-8 pt newsprint (Tesseract wants x-height >= ~20 px)
OCR_MAX_PIXELS = 16_000_000
GOOD_RATIO = 0.85               # share of "normal" characters for the text layer to be trusted
MIN_PAGE_CHARS = 300            # a good text layer with less text than this is an ad / photo page

_NORMAL = re.compile(r"[A-Za-z0-9\s.,;:'\"!?()\[\]{}%&@#*/+=<>$€£₹°|_~^`\\-]|[‘’“”–—•…₹]")


@dataclass
class Page:
    pdf_page: int                          # 1-based
    source: str                            # "text" (embedded layer), "ocr" (needs/has OCR), "skip"
    blocks: list[dict] = field(default_factory=list)
    page_pdf: bytes | None = None          # only for source == "ocr": the page as a one-page PDF
    text_ratio: float = 0.0


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("­", "")
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)          # de-hyphenate line breaks
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    return text.strip()


def normal_ratio(text: str) -> float:
    t = unicodedata.normalize("NFKC", text)
    if not t:
        return 0.0
    return len(_NORMAL.findall(t)) / len(t)


def _layer_blocks(page) -> list[dict]:
    """Text blocks with normalised bboxes; big-font blocks are marked Title."""
    import fitz

    W, H = page.rect.width, page.rect.height
    d = page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)
    raw = []
    for b in d["blocks"]:
        if b.get("type") != 0:
            continue
        lines, sizes = [], []
        for ln in b["lines"]:
            s = "".join(sp["text"] for sp in ln["spans"])
            if s.strip():
                lines.append(s)
                sizes += [sp["size"] for sp in ln["spans"] if sp["text"].strip()]
        text = clean_text("\n".join(lines))
        if not text or not sizes:
            continue
        raw.append((b["bbox"], text, max(sizes), statistics.median(sizes)))
    if not raw:
        return []
    body = statistics.median([r[3] for r in raw for _ in range(max(1, len(r[1]) // 200))])
    raw.sort(key=lambda r: (int(r[0][0] / W * 24), r[0][1]))      # column-ish order: left to right, top to bottom
    out = []
    for (x1, y1, x2, y2), text, mx, _ in raw:
        cat = "Title" if mx >= body * 1.6 and len(text) < 300 else "Text"
        out.append({"id": len(out), "category": cat,
                    "bbox": [round(x1 / W, 4), round(y1 / H, 4), round(x2 / W, 4), round(y2 / H, 4)], "text": text})
    return out


def render_for_ocr(page_pdf: bytes):
    """Render a one-page PDF to a grayscale PIL image for Tesseract (runs inside the OCR container)."""
    import fitz
    from PIL import Image

    with fitz.open(stream=page_pdf, filetype="pdf") as doc:
        page = doc[0]
        zoom = OCR_SCALE
        w, h = page.rect.width, page.rect.height
        if w * h * zoom * zoom > OCR_MAX_PIXELS:
            zoom = math.sqrt(OCR_MAX_PIXELS / (w * h))
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False, colorspace=fitz.csGRAY)
        return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def read_pdf(pdf_bytes: bytes, force_ocr: bool = False) -> list[Page]:
    import fitz

    out: list[Page] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for i, page in enumerate(doc):
            text = page.get_text("text")
            ratio = normal_ratio(text)
            if not force_ocr and ratio >= GOOD_RATIO and len(text.strip()) >= 40:
                blocks = _layer_blocks(page)
                chars = sum(len(b["text"]) for b in blocks)
                src = "text" if chars >= MIN_PAGE_CHARS else "skip"
                out.append(Page(i + 1, src, blocks if src == "text" else [], text_ratio=round(ratio, 3)))
            else:
                one = fitz.open()
                one.insert_pdf(doc, from_page=i, to_page=i)
                out.append(Page(i + 1, "ocr", page_pdf=one.tobytes(garbage=3, deflate=True), text_ratio=round(ratio, 3)))
                one.close()
    return out


def ocr_blocks_from_tesseract(data: dict, width: int, height: int) -> list[dict]:
    """Group Tesseract word boxes (image_to_data dict) into paragraph blocks, in Tesseract's reading order."""
    paras: dict[tuple, dict] = {}
    for i, w in enumerate(data["text"]):
        if not str(w).strip() or float(data["conf"][i]) < 0:
            continue
        k = (data["block_num"][i], data["par_num"][i])
        p = paras.setdefault(k, {"lines": {}, "box": [1e9, 1e9, 0, 0], "h": []})
        p["lines"].setdefault(data["line_num"][i], []).append(str(w))
        L, T, Wd, Ht = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        b = p["box"]
        b[0], b[1], b[2], b[3] = min(b[0], L), min(b[1], T), max(b[2], L + Wd), max(b[3], T + Ht)
        p["h"].append(Ht)
    if not paras:
        return []
    body_h = statistics.median([h for p in paras.values() for h in p["h"]])
    out = []
    for p in paras.values():
        text = clean_text("\n".join(" ".join(ws) for _, ws in sorted(p["lines"].items())))
        if len(text) < 2:
            continue
        cat = "Title" if statistics.median(p["h"]) >= body_h * 1.7 and len(text) < 300 else "Text"
        x1, y1, x2, y2 = p["box"]
        out.append({"id": len(out), "category": cat,
                    "bbox": [round(x1 / width, 4), round(y1 / height, 4), round(x2 / width, 4), round(y2 / height, 4)],
                    "text": text})
    return out


def ocr_banded(img, bands: int = 4, overlap: int = 80) -> list[dict]:
    """OCR a page as `bands` horizontal strips in parallel threads (one Tesseract process each), then merge.

    Each word is kept only from the strip whose core (non-overlap) region holds its centre, so nothing is lost
    or doubled at the cuts. Blocks are re-sorted into column order because paragraphs can span two strips.
    """
    from concurrent.futures import ThreadPoolExecutor

    import pytesseract

    W, H = img.size
    step = H / bands
    jobs = []
    for i in range(bands):
        core0, core1 = int(i * step), int((i + 1) * step) if i < bands - 1 else H
        top, bot = max(0, core0 - overlap), min(H, core1 + overlap)
        jobs.append((i, core0, core1, top, img.crop((0, top, W, bot))))

    def run(job):
        i, core0, core1, top, crop = job
        d = pytesseract.image_to_data(crop, config="--oem 1 --psm 3", output_type=pytesseract.Output.DICT)
        keep = {k: [] for k in ("text", "conf", "block_num", "par_num", "line_num", "left", "top", "width", "height")}
        for j, w in enumerate(d["text"]):
            cy = top + d["top"][j] + d["height"][j] / 2
            if not (core0 <= cy < core1):
                continue
            keep["text"].append(w)
            keep["conf"].append(d["conf"][j])
            keep["block_num"].append(i * 10000 + d["block_num"][j])
            keep["par_num"].append(d["par_num"][j])
            keep["line_num"].append(d["line_num"][j])
            keep["left"].append(d["left"][j])
            keep["top"].append(top + d["top"][j])
            keep["width"].append(d["width"][j])
            keep["height"].append(d["height"][j])
        return keep

    with ThreadPoolExecutor(bands) as ex:
        parts = list(ex.map(run, jobs))
    merged = {k: [v for p in parts for v in p[k]] for k in parts[0]}
    blocks = ocr_blocks_from_tesseract(merged, W, H)
    blocks.sort(key=lambda b: (int(b["bbox"][0] * 24), b["bbox"][1]))
    for n, b in enumerate(blocks):
        b["id"] = n
    return blocks
