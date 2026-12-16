"""Markdown and Word versions of the digest (same structure and wording as the PDF)."""
from __future__ import annotations

import io
from datetime import datetime

from .render import KICKER, TITLE_PLAIN, also_list, bold_runs, plain, sources_line, structure, top_stories


def to_markdown(edition: datetime, papers: list[dict], digest: dict) -> str:
    parts = structure(papers, digest)
    out = [f"# {TITLE_PLAIN}", "", f"*{KICKER} · {edition.strftime('%A, %-d %B %Y')}*  ", sources_line(papers), ""]
    out += ["## The day in brief", ""] + [f"{st['n']}. {plain(st['title'])}" for st in top_stories(parts)] + [""]
    for p in parts:
        out += ["---", "", f"## {p['title']}", ""]
        if p["desc"]:
            out += [f"*{p['desc']}*", ""]
        for sec in p["sections"]:
            if not sec["stories"]:
                continue
            out += [f"### {sec['title']}", ""]
            for st in sec["stories"]:
                out += [f"#### {st['n']}. {plain(st['title'])}", "", "*" + " · ".join(c["label"] for c in st["cites"]) + "*", ""]
                out += [f"- {pt}" for pt in st["points"]]
                out.append("")
                if st.get("why_it_matters"):
                    out += [f"> **Why it matters:** {st['why_it_matters']}", ""]
                if st.get("places"):
                    out += [f"Places: {', '.join(st['places'])}", ""]
    also = also_list(digest, papers)
    if also:
        out += ["---", "", "## Also in the news", ""] + [f"- {a['headline']} — *{a['source']}*" for a in also] + [""]
    return "\n".join(out)


def to_docx(edition: datetime, papers: list[dict], digest: dict) -> bytes:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.shared import Mm, Pt, RGBColor

    ink, muted, accent = RGBColor(0x1A, 0x1A, 0x1A), RGBColor(0x5F, 0x5F, 0x5F), RGBColor(0x1F, 0x33, 0x52)
    serif, sans = "Georgia", "Calibri"            # present on every Word install; the PDF embeds its own fonts
    doc = Document()
    for s in doc.sections:
        s.left_margin = s.right_margin = Mm(19)
        s.top_margin, s.bottom_margin = Mm(20), Mm(18)
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size, normal.font.color.rgb = serif, Pt(10), ink
    normal.paragraph_format.space_after = Pt(2)
    normal.paragraph_format.line_spacing = 1.15

    def para(text="", *, font=serif, size=10, bold=False, italic=False, color=ink, align=None, after=2, before=0,
             caps=False):
        p = doc.add_paragraph()
        p.paragraph_format.space_after, p.paragraph_format.space_before = Pt(after), Pt(before)
        if align:
            p.alignment = align
        if text:
            r = p.add_run(text)
            r.font.name, r.font.size, r.bold, r.italic, r.font.color.rgb = font, Pt(size), bold, italic, color
            r.font.all_caps = caps
        return p

    def rich_runs(p, text, size=10, italic=False):
        for t, b in bold_runs(text):
            r = p.add_run(t)
            r.font.name, r.font.size, r.bold, r.italic = serif, Pt(size), b, italic

    parts = structure(papers, digest)
    para(KICKER, font=sans, size=8, bold=True, color=accent, align=WD_ALIGN_PARAGRAPH.CENTER, caps=True)
    para(TITLE_PLAIN, size=24, align=WD_ALIGN_PARAGRAPH.CENTER, after=4)
    para(f"{edition.strftime('%A, %-d %B %Y')}  ·  {sources_line(papers)}", font=sans, size=8.5, color=muted,
         align=WD_ALIGN_PARAGRAPH.CENTER, after=10)
    para("The day in brief", font=sans, size=8, bold=True, color=accent, caps=True, after=3)
    for st in top_stories(parts):
        para(f"{st['n']}.  {plain(st['title'])}", after=2)

    for p in parts:
        doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        para(p["title"], size=18, after=2)
        if p["desc"]:
            para(p["desc"], italic=True, size=9, color=muted, after=4)
        for sec in p["sections"]:
            if not sec["stories"]:
                continue
            para(sec["title"], font=sans, size=8.5, bold=True, color=accent, caps=True, before=8, after=4)
            for st in sec["stories"]:
                h = para(f"{st['n']}.  {plain(st['title'])}", size=12, bold=True, before=4, after=1)
                h.paragraph_format.keep_with_next = True
                src = para(" · ".join(c["label"] for c in st["cites"]), font=sans, size=8, color=muted, after=3)
                src.paragraph_format.keep_with_next = True
                for pt in st["points"]:
                    b = doc.add_paragraph(style="List Bullet")
                    b.paragraph_format.space_after = Pt(1.5)
                    rich_runs(b, pt)
                if st.get("why_it_matters"):
                    w = para(after=1, before=2)
                    r = w.add_run("WHY IT MATTERS  ")
                    r.font.name, r.font.size, r.bold, r.font.color.rgb = sans, Pt(7.5), True, accent
                    rich_runs(w, st["why_it_matters"], italic=True)
                if st.get("places"):
                    pl = para(after=6)
                    r = pl.add_run("PLACES  ")
                    r.font.name, r.font.size, r.bold, r.font.color.rgb = sans, Pt(7.5), True, accent
                    r2 = pl.add_run(", ".join(st["places"]))
                    r2.font.name, r2.font.size, r2.font.color.rgb = sans, Pt(8.5), muted
    also = also_list(digest, papers)
    if also:
        para("Also in the news", font=sans, size=8.5, bold=True, color=accent, caps=True, before=14, after=4)
        for a in also:
            b = doc.add_paragraph(style="List Bullet")
            b.paragraph_format.space_after = Pt(1.5)
            b.add_run(a["headline"])
            r = b.add_run(f"  — {a['source']}")
            r.font.size, r.font.color.rgb = Pt(8), muted
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
