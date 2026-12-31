#!/usr/bin/env python3
"""
Reusable Chinese legal pleading renderer (Word .docx + print-ready A4 .pdf).
Supports:
  - mode="tabular": Supreme People's Court element-based table pleadings
    (element-based complaints and answers) + optional continuation pages.
  - mode="narrative": Traditional Chinese court/reconsideration pleadings
    (appeals, reconsideration applications, supplemental briefs, evidence lists).

Usage:
  uv run --with python-docx --with pymupdf --with pillow python3 build_pleading.py \
      --input /path/to/pleading.json --output-dir /path/to/out
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pleading_model as model

try:
    from docx import Document
    from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Cm, Mm, Pt
except ImportError:  # Allow importing pure layout helpers in lightweight test envs without python-docx
    Document = WD_ALIGN_VERTICAL = WD_TABLE_ALIGNMENT = WD_ALIGN_PARAGRAPH = None  # type: ignore[assignment]
    OxmlElement = parse_xml = nsdecls = qn = Cm = Mm = Pt = None  # type: ignore[assignment]

WORD_FANGSONG = Path("/Applications/Microsoft Word.app/Contents/Resources/DFonts/Fangsong.ttf")
WORD_SIMHEI = Path("/Applications/Microsoft Word.app/Contents/Resources/DFonts/SimHei.ttf")
WORD_STZHONGS = Path("/Applications/Microsoft Word.app/Contents/Resources/DFonts/STZHONGS.ttf")
MAC_TIMES = Path("/System/Library/Fonts/Supplemental/Times New Roman.ttf")
MAC_TIMES_BOLD = Path("/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf")


def resolve_chrome_bin() -> Path | None:
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin and Path(env_bin).exists():
        return Path(env_bin)
    home_bin = Path.home() / ".local" / "bin"
    candidates = [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        home_bin / "chromium",
        home_bin / "google-chrome",
        home_bin / "chromium-browser",
    ]
    for c in candidates:
        if c.exists():
            return c
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def resolve_signature(spec: dict[str, Any]) -> Path | None:
    closing = spec.get("closing", spec)
    if isinstance(closing, list):
        closing = closing[0] if closing else {}
    if not closing:
        return None
    if "signature_image" in closing:
        explicit = closing.get("signature_image")
        if not explicit or (isinstance(explicit, str) and explicit.strip().lower() in ("none", "false", "null")):
            return None
        p = Path(str(explicit)).expanduser()
        if not p.exists():
            raise FileNotFoundError("找不到签名图片。")
        return p
    profile_dir = os.environ.get("LEGAL_PROFILE_DIR")
    template_dir = os.environ.get("LEGAL_TEMPLATE_DIR")
    candidates = []
    if profile_dir:
        candidates.append(Path(profile_dir).expanduser() / "电子签名.png")
    home = Path.home()
    candidates.append(home / "legal-advisor" / "private_profile" / "电子签名.png")
    if template_dir:
        candidates.append(Path(template_dir).expanduser() / "电子签名.png")
    candidates.extend([
        home / "Dropbox" / "通用模板" / "电子签名.png",
        home / "Library" / "CloudStorage" / "Dropbox" / "通用模板" / "电子签名.png",
    ])
    for c in candidates:
        if c.exists():
            return c
    return None


# ---------------------------------------------------------------------------
# Word (.docx) Helpers
# ---------------------------------------------------------------------------

def set_run_font(
    run,
    font_name: str = "仿宋",
    size_pt: float = 12,
    bold: bool = False,
    ascii_font: str = "Times New Roman",
):
    run.font.name = ascii_font
    run.font.size = Pt(size_pt)
    run.bold = bold
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), font_name)
    rFonts.set(qn("w:cs"), ascii_font)


def set_cell_borders(cell, color: str = "000000", sz: str = "4"):
    tcPr = cell._tc.get_or_add_tcPr()
    tcBorders = parse_xml(
        f'<w:tcBorders {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:left w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:bottom w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:right w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f"</w:tcBorders>"
    )
    existing = tcPr.find(qn("w:tcBorders"))
    if existing is not None:
        tcPr.remove(existing)
    tcPr.append(tcBorders)


def set_cell_margins(cell, top: int = 100, bottom: int = 100, left: int = 140, right: int = 140):
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = parse_xml(
        f'<w:tcMar {nsdecls("w")}>'
        f'  <w:top w:w="{top}" w:type="dxa"/>'
        f'  <w:bottom w:w="{bottom}" w:type="dxa"/>'
        f'  <w:left w:w="{left}" w:type="dxa"/>'
        f'  <w:right w:w="{right}" w:type="dxa"/>'
        f"</w:tcMar>"
    )
    existing = tcPr.find(qn("w:tcMar"))
    if existing is not None:
        tcPr.remove(existing)
    tcPr.append(tcMar)


def set_cell_width(cell, mm_val: float):
    cell.width = Mm(mm_val)
    tcPr = cell._tc.get_or_add_tcPr()
    tcW = tcPr.find(qn("w:tcW"))
    if tcW is None:
        tcW = OxmlElement("w:tcW")
        tcPr.append(tcW)
    tcW.set(qn("w:w"), str(int(mm_val * 56.6929)))
    tcW.set(qn("w:type"), "dxa")


def prevent_row_split(row):
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))


def add_page_number_footer(section):
    footer = section.footer
    p = footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)

    r1 = p.add_run("第 ")
    set_run_font(r1, "仿宋", 10.5, False)

    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")

    r_page = p.add_run()
    set_run_font(r_page, "仿宋", 10.5, False)
    r_page._r.append(fld_begin)
    r_page._r.append(instr)
    r_page._r.append(fld_sep)
    r_page._r.append(fld_end)

    r2 = p.add_run(" 页")
    set_run_font(r2, "仿宋", 10.5, False)


def add_docx_closing(
    doc: Document, closing: dict[str, Any], sig_path: Path | None, body_font: str = "仿宋"
):
    recipient = closing.get("recipient")
    if recipient:
        p_ci = doc.add_paragraph()
        p_ci.paragraph_format.first_line_indent = Pt(28)
        p_ci.paragraph_format.space_before = Pt(14)
        p_ci.paragraph_format.space_after = Pt(4)
        p_ci.paragraph_format.line_spacing = 1.45
        p_ci.paragraph_format.keep_with_next = True
        r = p_ci.add_run("此致")
        set_run_font(r, body_font, 14, False)

        p_court = doc.add_paragraph()
        p_court.paragraph_format.space_before = Pt(0)
        p_court.paragraph_format.space_after = Pt(18)
        p_court.paragraph_format.line_spacing = 1.45
        p_court.paragraph_format.keep_with_next = True
        r = p_court.add_run(recipient)
        set_run_font(r, body_font, 14, False)

    signer_label = closing.get("signer_label", "具状人：")
    date_str = closing.get("date", "")

    p_sig = doc.add_paragraph()
    p_sig.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_sig.paragraph_format.space_before = Pt(8)
    p_sig.paragraph_format.space_after = Pt(4)
    p_sig.paragraph_format.right_indent = Cm(0.8)
    p_sig.paragraph_format.keep_with_next = True
    r_lbl = p_sig.add_run(signer_label)
    set_run_font(r_lbl, body_font, 14, False)
    if sig_path and sig_path.exists():
        p_sig.add_run("  ")
        r_img = p_sig.add_run()
        r_img.add_picture(str(sig_path), height=Cm(1.15))

    p_date = doc.add_paragraph()
    p_date.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_date.paragraph_format.space_before = Pt(2)
    p_date.paragraph_format.space_after = Pt(0)
    p_date.paragraph_format.right_indent = Cm(0.8)
    r_d = p_date.add_run(date_str)
    set_run_font(r_d, body_font, 14, False)


SUB_HEADING_RE = re.compile(r"^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十0-9]+[）)]|\d+[.、])")


def use_meta_indent(spec: dict[str, Any]) -> bool:
    """Use 2-char first-line indent for prose party lines unless disabled or paired with tables."""
    explicit = spec.get("meta_indent")
    if isinstance(explicit, bool):
        return explicit
    return not bool(spec.get("tables"))


def resolve_heading_align(blk: dict[str, Any], default_align: str = "left") -> str:
    """Resolve narrative block heading alignment ('center' for top sections, 'left' for numbered items)."""
    explicit = blk.get("align")
    if explicit in ("center", "left"):
        return explicit
    if default_align == "center":
        heading = str(blk.get("heading") or "").strip()
        if SUB_HEADING_RE.match(heading):
            return "left"
        return "center"
    return "left"


def add_narrative_blocks_docx(
    doc: Document, blocks: list[dict[str, Any]], default_heading_align: str = "left"
):
    for blk in blocks:
        heading = blk.get("heading")
        if heading:
            align = resolve_heading_align(blk, default_heading_align)
            p_h = doc.add_paragraph()
            if align == "center":
                p_h.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_h.paragraph_format.first_line_indent = Pt(0)
                p_h.paragraph_format.space_before = Pt(14)
                p_h.paragraph_format.space_after = Pt(6)
            else:
                p_h.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                p_h.paragraph_format.first_line_indent = Pt(28)
                p_h.paragraph_format.space_before = Pt(8)
                p_h.paragraph_format.space_after = Pt(4)
            p_h.paragraph_format.line_spacing = 1.45
            p_h.paragraph_format.keep_with_next = True
            r_h = p_h.add_run(heading)
            set_run_font(r_h, "黑体", 14, False)

        for para_text in blk.get("paragraphs", []):
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            p.paragraph_format.first_line_indent = Pt(28)
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(4)
            p.paragraph_format.line_spacing = 1.45
            parts = para_text.split("**")
            for idx, part in enumerate(parts):
                if not part:
                    continue
                r = p.add_run(part)
                set_run_font(r, "仿宋", 14, bold=(idx % 2 == 1))


def build_docx(spec: dict[str, Any], out_path: Path, sig_path: Path | None):
    checked = model.checked(spec, sig_path)
    spec = checked.layout
    doc = Document()
    sec = doc.sections[0]
    sec.page_width = Mm(210)
    sec.page_height = Mm(297)
    sec.top_margin = Mm(25.4)
    sec.bottom_margin = Mm(24.0)
    sec.left_margin = Mm(26.0)
    sec.right_margin = Mm(26.0)
    add_page_number_footer(sec)

    mode = spec.get("mode", "tabular")
    use_song = (mode == "tabular") or (spec.get("font_style") == "song")
    body_font = "宋体" if use_song else "仿宋"

    normal = doc.styles["Normal"]
    normal.font.name = body_font
    normal.font.size = Pt(14)

    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(0)
    p_title.paragraph_format.space_after = Pt(4 if spec.get("subtitle") else 12)
    r_t = p_title.add_run(spec["title"])
    set_run_font(r_t, "华文中宋", 20, False)

    if spec.get("subtitle"):
        p_sub = doc.add_paragraph()
        p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_sub.paragraph_format.space_before = Pt(0)
        p_sub.paragraph_format.space_after = Pt(12)
        r_s = p_sub.add_run(spec["subtitle"])
        set_run_font(r_s, body_font, 15, False)

    content_width_mm = 210.0 - 26.0 - 26.0

    if mode == "tabular":
        left_mm = 38.0
        right_mm = content_width_mm - left_mm

        table = doc.add_table(rows=0, cols=2)
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False

        tblPr = table._tbl.tblPr
        tblW = OxmlElement("w:tblW")
        tblW.set(qn("w:w"), str(int(content_width_mm * 56.6929)))
        tblW.set(qn("w:type"), "dxa")
        tblPr.append(tblW)

        for section in spec.get("sections", []):
            row_h = table.add_row()
            prevent_row_split(row_h)
            c0, c1 = row_h.cells[0], row_h.cells[1]
            merged = c0.merge(c1)
            set_cell_width(merged, content_width_mm)
            set_cell_borders(merged)
            set_cell_margins(merged, top=110, bottom=110, left=140, right=140)
            merged.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = merged.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            r = p.add_run(section["header"])
            set_run_font(r, "黑体", 13, False)

            for rspec in section.get("rows", []):
                row = table.add_row()
                prevent_row_split(row)
                if rspec.get("span") == 2:
                    merged = row.cells[0].merge(row.cells[1])
                    set_cell_width(merged, content_width_mm)
                    set_cell_borders(merged)
                    set_cell_margins(merged, top=100, bottom=100, left=140, right=140)
                    merged.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                    lines = rspec.get("lines", [])
                    for idx, line in enumerate(lines):
                        p = merged.paragraphs[0] if idx == 0 else merged.add_paragraph()
                        p.paragraph_format.space_before = Pt(0)
                        p.paragraph_format.space_after = Pt(2 if idx < len(lines) - 1 else 0)
                        p.paragraph_format.line_spacing = 1.35
                        formatted(p, line, "宋体", 11.5)
                else:
                    c_left, c_right = row.cells[0], row.cells[1]
                    set_cell_width(c_left, left_mm)
                    set_cell_width(c_right, right_mm)
                    set_cell_borders(c_left)
                    set_cell_borders(c_right)
                    set_cell_margins(c_left, top=100, bottom=100, left=120, right=100)
                    set_cell_margins(c_right, top=100, bottom=100, left=140, right=140)
                    c_left.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                    c_right.vertical_alignment = WD_ALIGN_VERTICAL.CENTER

                    label_lines = str(rspec.get("label", "")).split("\n")
                    for idx, ll in enumerate(label_lines):
                        p = c_left.paragraphs[0] if idx == 0 else c_left.add_paragraph()
                        p.paragraph_format.space_before = Pt(0)
                        p.paragraph_format.space_after = Pt(1 if idx < len(label_lines) - 1 else 0)
                        p.paragraph_format.line_spacing = 1.3
                        formatted(p, ll, "宋体", 11.5)

                    lines = rspec.get("lines", [])
                    for idx, line in enumerate(lines):
                        p = c_right.paragraphs[0] if idx == 0 else c_right.add_paragraph()
                        p.paragraph_format.space_before = Pt(0)
                        p.paragraph_format.space_after = Pt(2 if idx < len(lines) - 1 else 0)
                        p.paragraph_format.line_spacing = 1.35
                        formatted(p, line, "宋体", 11.5)

        cont = spec.get("continuation")
        if cont:
            doc.add_page_break()
            p_ct = doc.add_paragraph()
            p_ct.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p_ct.paragraph_format.space_before = Pt(0)
            p_ct.paragraph_format.space_after = Pt(12)
            r_ct = p_ct.add_run(cont.get("title", "事实与理由续页"))
            set_run_font(r_ct, "黑体", 15, False)
            add_narrative_blocks_docx(doc, cont.get("blocks", []))

    else:
        indent_meta = use_meta_indent(spec)
        for line in spec.get("meta_lines", []):
            p = doc.add_paragraph()
            if indent_meta:
                p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                p.paragraph_format.first_line_indent = Pt(28)
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(4)
                meta_pt = 14
            else:
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(3)
                meta_pt = 13.5
            p.paragraph_format.line_spacing = 1.45
            formatted(p, line, "仿宋", meta_pt)

        for para_text in spec.get("lead_paragraphs", []):
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            p.paragraph_format.first_line_indent = Pt(28)
            p.paragraph_format.space_before = Pt(6)
            p.paragraph_format.space_after = Pt(4)
            p.paragraph_format.line_spacing = 1.45
            formatted(p, para_text, "仿宋", 14)

        add_narrative_blocks_docx(doc, spec.get("blocks", []), default_heading_align="center")

        for tbl_spec in spec.get("tables", []):
            if tbl_spec.get("caption"):
                p_cap = doc.add_paragraph()
                p_cap.paragraph_format.space_before = Pt(10)
                p_cap.paragraph_format.space_after = Pt(6)
                p_cap.paragraph_format.keep_with_next = True
                r_cap = p_cap.add_run(tbl_spec["caption"])
                set_run_font(r_cap, "黑体", 13, False)

            headers = tbl_spec.get("headers", [])
            rows_data = tbl_spec.get("rows", [])
            ncols = len(headers)
            pcts = tbl_spec.get("col_widths_pct") or [100 / ncols] * ncols
            col_mms = [content_width_mm * (p / 100.0) for p in pcts]

            t = doc.add_table(rows=1 + len(rows_data), cols=ncols)
            t.alignment = WD_TABLE_ALIGNMENT.CENTER
            t.autofit = False

            prevent_row_split(t.rows[0])
            for ci, htxt in enumerate(headers):
                c = t.rows[0].cells[ci]
                set_cell_width(c, col_mms[ci])
                set_cell_borders(c)
                set_cell_margins(c, top=80, bottom=80, left=100, right=100)
                c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                p = c.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                r = p.add_run(htxt)
                set_run_font(r, "黑体", 11, False)

            for ri, rdata in enumerate(rows_data):
                row = t.rows[ri + 1]
                prevent_row_split(row)
                for ci, val in enumerate(rdata):
                    c = row.cells[ci]
                    set_cell_width(c, col_mms[ci])
                    set_cell_borders(c)
                    set_cell_margins(c, top=80, bottom=80, left=100, right=100)
                    c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                    p = c.paragraphs[0]
                    p.paragraph_format.line_spacing = 1.3
                    formatted(p, str(val), "宋体", 11)

        add_narrative_blocks_docx(doc, spec.get("post_blocks", []), default_heading_align="center")

    for i, closing in enumerate(spec["closing"]):
        add_docx_closing(doc, closing, None if i else sig_path, body_font=body_font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=f".{out_path.stem}.", suffix=".docx", dir=str(out_path.parent))
    os.close(fd)
    tmp_docx = Path(tmp_raw)
    try:
        doc.save(str(tmp_docx))
        model.check_word(checked, tmp_docx, sig_path)
        os.replace(tmp_docx, out_path)
    finally:
        tmp_docx.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# PDF (HTML + Headless Chrome) Helpers
# ---------------------------------------------------------------------------

def formatted(paragraph, value, font, size):
    for i, part in enumerate(value.split("**")):
        if part:
            set_run_font(paragraph.add_run(part), font, size, bold=bool(i % 2))


def fmt_html_text(text: str) -> str:
    """Keep checkboxes as searchable characters in both outputs."""
    parts = text.split("**")
    out_parts = []
    for idx, part in enumerate(parts):
        esc = html.escape(part)
        if idx % 2 == 1:
            out_parts.append(f"<strong>{esc}</strong>")
        else:
            out_parts.append(esc)
    return "".join(out_parts)


def append_narrative_blocks_html(
    body_chunks: list[str], blocks: list[dict[str, Any]], default_heading_align: str = "left"
) -> None:
    """Append narrative section headings and indented body paragraphs to HTML output."""
    for blk in blocks:
        if blk.get("heading"):
            align = resolve_heading_align(blk, default_heading_align)
            cls = "blk-heading-center" if align == "center" else "blk-heading"
            body_chunks.append(f'<div class="{cls}">{html.escape(blk["heading"])}</div>')
        for p in blk.get("paragraphs", []):
            body_chunks.append(f'<p class="body-p">{fmt_html_text(p)}</p>')


def build_html(spec: dict[str, Any], sig_path: Path | None) -> str:
    checked = model.checked(spec, sig_path)
    spec = checked.layout
    font_css = []
    if MAC_TIMES.exists():
        font_css.append(
            f'@font-face {{ font-family: "CourtLatin"; src: url("file://{MAC_TIMES}"); font-weight: 400; font-style: normal; }}'
        )
    if MAC_TIMES_BOLD.exists():
        font_css.append(
            f'@font-face {{ font-family: "CourtLatin"; src: url("file://{MAC_TIMES_BOLD}"); font-weight: 700; font-style: normal; }}'
        )
    if WORD_STZHONGS.exists():
        font_css.append(
            f'@font-face {{ font-family: "CourtTitle"; src: url("file://{WORD_STZHONGS}"); font-weight: 400; font-style: normal; }}'
        )
        font_css.append(
            f'@font-face {{ font-family: "CourtTitle"; src: url("file://{WORD_STZHONGS}"); font-weight: 700; font-style: normal; }}'
        )
    if WORD_FANGSONG.exists():
        font_css.append(
            f'@font-face {{ font-family: "CourtFangsong"; src: url("file://{WORD_FANGSONG}"); font-weight: 400; font-style: normal; }}'
        )
    if WORD_SIMHEI.exists():
        font_css.append(
            f'@font-face {{ font-family: "CourtSimHei"; src: url("file://{WORD_SIMHEI}"); font-weight: 400; font-style: normal; }}'
        )
    font_face_block = "\n".join(font_css)

    mode = spec.get("mode", "tabular")
    use_song = (mode == "tabular") or (spec.get("font_style") == "song")
    song_stack = '"CourtLatin", "Times New Roman", "Songti SC", "SimSun", "STSong", serif'
    fangsong_stack = '"CourtLatin", "Times New Roman", "CourtFangsong", "FangSong", "STFangsong", "Songti SC", serif'
    body_stack = song_stack if use_song else fangsong_stack
    title_stack = '"CourtLatin", "CourtTitle", "STZhongsong", "Songti SC", "SimSun", serif'
    heading_stack = '"CourtLatin", "Times New Roman", "CourtSimHei", "SimHei", "STHeiti", sans-serif'

    sig_data_uri = ""
    if sig_path and sig_path.exists():
        b64 = base64.b64encode(sig_path.read_bytes()).decode("ascii")
        ext = sig_path.suffix.lstrip(".").lower() or "png"
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
        sig_data_uri = f"data:{mime};base64,{b64}"

    body_chunks: list[str] = []
    body_chunks.append(f'<div class="doc-title">{html.escape(spec["title"])}</div>')
    if spec.get("subtitle"):
        body_chunks.append(f'<div class="doc-subtitle">{html.escape(spec["subtitle"])}</div>')

    if mode == "tabular":
        body_chunks.append('<table class="element-table">')
        body_chunks.append('<colgroup><col style="width:24%;"><col style="width:76%;"></colgroup>')
        for section in spec.get("sections", []):
            body_chunks.append(
                f'<tr class="sec-row"><td colspan="2" class="sec-cell">{html.escape(section["header"])}</td></tr>'
            )
            for rspec in section.get("rows", []):
                lines_html = "".join(
                    f'<div class="cell-line">{fmt_html_text(line)}</div>' for line in rspec.get("lines", [])
                )
                if rspec.get("span") == 2:
                    body_chunks.append(f'<tr><td colspan="2" class="val-cell">{lines_html}</td></tr>')
                else:
                    label_html = "<br/>".join(
                        fmt_html_text(x) for x in str(rspec.get("label", "")).split("\n")
                    )
                    body_chunks.append(
                        f'<tr><td class="lbl-cell">{label_html}</td><td class="val-cell">{lines_html}</td></tr>'
                    )
        body_chunks.append("</table>")

        cont = spec.get("continuation")
        if cont:
            body_chunks.append('<div class="cont-page">')
            body_chunks.append(
                f'<div class="cont-title">{html.escape(cont.get("title", "事实与理由续页"))}</div>'
            )
            append_narrative_blocks_html(body_chunks, cont.get("blocks", []), default_heading_align="left")
            body_chunks.append("</div>")
    else:
        meta_cls = "meta-line-indented" if use_meta_indent(spec) else "meta-line"
        for line in spec.get("meta_lines", []):
            body_chunks.append(f'<div class="{meta_cls}">{fmt_html_text(line)}</div>')
        for p in spec.get("lead_paragraphs", []):
            body_chunks.append(f'<p class="body-p">{fmt_html_text(p)}</p>')
        append_narrative_blocks_html(body_chunks, spec.get("blocks", []), default_heading_align="center")
        for tbl_spec in spec.get("tables", []):
            if tbl_spec.get("caption"):
                body_chunks.append(f'<div class="tbl-caption">{html.escape(tbl_spec["caption"])}</div>')
            headers = tbl_spec.get("headers", [])
            pcts = tbl_spec.get("col_widths_pct") or [100 / len(headers)] * len(headers)
            cols = "".join(f'<col style="width:{p}%;">' for p in pcts)
            body_chunks.append(f'<table class="data-table"><colgroup>{cols}</colgroup><thead><tr>')
            for h in headers:
                body_chunks.append(f"<th>{html.escape(h)}</th>")
            body_chunks.append("</tr></thead><tbody>")
            for row in tbl_spec.get("rows", []):
                body_chunks.append("<tr>" + "".join(f"<td>{fmt_html_text(str(v))}</td>" for v in row) + "</tr>")
            body_chunks.append("</tbody></table>")
        append_narrative_blocks_html(body_chunks, spec.get("post_blocks", []), default_heading_align="center")

    for closing in spec["closing"]:
        body_chunks.append('<div class="closing-block">')
        if closing.get("recipient"):
            body_chunks.append('<div class="ci-zhi">此致</div>')
            body_chunks.append(f'<div class="recipient">{html.escape(closing["recipient"])}</div>')
        lbl = html.escape(closing.get("signer_label", "具状人："))
        if sig_data_uri:
            sig_html = f'<img class="sig-img" src="{sig_data_uri}" alt="电子签名"/>'
            sig_data_uri = ""
        else:
            sig_html = ""
        body_chunks.append(
            f'<div class="sign-area">'
            f'  <div class="sign-row"><span class="sign-label">{lbl}</span>{sig_html}</div>'
            f'  <div class="sign-date">{html.escape(closing.get("date", ""))}</div>'
            f"</div>"
        )
        body_chunks.append("</div>")

    rendered = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<style>
{font_face_block}

@page {{
  size: A4;
  margin: 22mm 24mm 21mm 24mm;
  @bottom-center {{
    content: "第 " counter(page) " 页";
    font-family: {body_stack};
    font-size: 10.5pt;
    color: #222;
  }}
}}

* {{
  box-sizing: border-box;
}}

body {{
  margin: 0;
  padding: 0;
  color: #000;
  font-family: {body_stack};
  font-size: 14pt;
  line-height: 1.55;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}}

.doc-title {{
  text-align: center;
  font-family: {title_stack};
  font-size: 21pt;
  font-weight: normal;
  letter-spacing: 2px;
  line-height: 1.3;
  margin-bottom: 4pt;
}}

.doc-subtitle {{
  text-align: center;
  font-family: {body_stack};
  font-size: 15pt;
  line-height: 1.3;
  margin-bottom: 12pt;
}}

.element-table {{
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  font-family: {song_stack};
  font-size: 11.2pt;
  line-height: 1.42;
}}

.element-table tr {{
  break-inside: avoid;
  page-break-inside: avoid;
}}

.element-table td {{
  border: 0.75pt solid #000;
  padding: 5pt 7.5pt;
  vertical-align: middle;
  word-break: normal;
  overflow-wrap: break-word;
}}

.sec-cell {{
  text-align: center;
  font-family: {heading_stack};
  font-size: 12.8pt;
  font-weight: normal;
  padding: 6pt 8pt;
  background-color: #fff;
}}

.lbl-cell {{
  text-align: left;
  padding-left: 8pt;
}}

.val-cell {{
  text-align: justify;
}}

.cell-line {{
  margin: 0 0 2pt 0;
}}

.cell-line:last-child {{
  margin-bottom: 0;
}}

.cont-page {{
  break-before: page;
  page-break-before: always;
}}

.cont-title {{
  text-align: center;
  font-family: {heading_stack};
  font-size: 15.5pt;
  margin-bottom: 14pt;
  letter-spacing: 1px;
}}

.blk-heading-center {{
  font-family: {heading_stack};
  font-size: 14pt;
  text-align: center;
  text-indent: 0;
  margin-top: 14pt;
  margin-bottom: 6pt;
  line-height: 1.45;
  break-after: avoid;
  page-break-after: avoid;
}}

.blk-heading {{
  font-family: {heading_stack};
  font-size: 14pt;
  text-indent: 2em;
  text-align: justify;
  margin-top: 8pt;
  margin-bottom: 4pt;
  line-height: 1.45;
  break-after: avoid;
  page-break-after: avoid;
}}

.body-p {{
  font-family: {body_stack};
  font-size: 14pt;
  line-height: 1.48;
  text-indent: 2em;
  text-align: justify;
  margin: 0 0 4pt 0;
}}

.body-p strong, .meta-line-indented strong, .meta-line strong {{
  font-family: {song_stack};
  font-weight: 700;
}}

.meta-line-indented {{
  font-family: {body_stack};
  font-size: 14pt;
  line-height: 1.48;
  text-indent: 2em;
  text-align: justify;
  margin: 0 0 4pt 0;
}}

.meta-line {{
  font-family: {song_stack};
  font-size: 13pt;
  line-height: 1.45;
  margin-bottom: 2pt;
}}

.tbl-caption {{
  font-family: {heading_stack};
  font-size: 13pt;
  margin-top: 10pt;
  margin-bottom: 6pt;
  break-after: avoid;
}}

.data-table {{
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  font-family: {song_stack};
  font-size: 10.8pt;
  line-height: 1.4;
  margin-top: 8pt;
  margin-bottom: 10pt;
}}

.data-table th, .data-table td {{
  border: 0.75pt solid #000;
  padding: 5pt 6pt;
  vertical-align: middle;
  word-break: normal;
  overflow-wrap: break-word;
}}

.data-table th {{
  font-family: {heading_stack};
  font-weight: normal;
  text-align: center;
}}

.data-table tr {{
  break-inside: avoid;
}}

.closing-block {{
  margin-top: 12pt;
  break-inside: avoid;
  page-break-inside: avoid;
}}

.ci-zhi {{
  text-indent: 2em;
  font-size: 14pt;
  line-height: 1.45;
}}

.recipient {{
  font-size: 14pt;
  line-height: 1.45;
  margin-bottom: 10pt;
}}

.sign-area {{
  margin-left: auto;
  width: 62%;
  text-align: right;
  padding-right: 12pt;
}}

.sign-row {{
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8pt;
  margin-bottom: 6pt;
}}

.sign-label {{
  font-size: 14pt;
}}

.sig-img {{
  height: 11.5mm;
  width: auto;
  display: inline-block;
  vertical-align: middle;
}}

.sign-date {{
  white-space: pre-wrap;
  font-size: 14pt;
  padding-right: 4pt;
}}
</style>
</head>
<body>
{"".join(body_chunks)}
</body>
</html>
"""
    model.check_html(checked, rendered)
    return rendered


def build_pdf(spec: dict[str, Any], out_path: Path, sig_path: Path | None):
    checked = model.checked(spec, sig_path)
    chrome = resolve_chrome_bin()
    if chrome is None:
        raise FileNotFoundError("找不到浏览器，无法生成 PDF。")

    html_content = build_html(checked, sig_path)
    tmp_dir = Path(tempfile.mkdtemp(prefix="pleading_"))
    try:
        os.chmod(tmp_dir, 0o700)
    except OSError:
        pass
    tmp_html = tmp_dir / "render.html"
    tmp_html.write_text(html_content, encoding="utf-8")
    try:
        os.chmod(tmp_html, 0o600)
    except OSError:
        pass

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd_pdf, tmp_pdf_raw = tempfile.mkstemp(prefix=f".{out_path.stem}.", suffix=".pdf", dir=str(out_path.parent))
    os.close(fd_pdf)
    tmp_pdf = Path(tmp_pdf_raw)
    tmp_pdf.unlink(missing_ok=True)
    try:
        cmd = [
            str(chrome),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--allow-file-access-from-files",
            "--no-pdf-header-footer",
            f"--print-to-pdf={tmp_pdf}",
            f"file://{tmp_html}",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
        if res.returncode == 0 and tmp_pdf.exists():
            model.check_pdf(checked, tmp_pdf)
            os.replace(tmp_pdf, out_path)
        elif res.returncode == 0 and out_path.exists():
            model.check_pdf(checked, out_path)
        else:
            raise RuntimeError("浏览器没有生成 PDF，请检查打印设置。")
    finally:
        tmp_pdf.unlink(missing_ok=True)
        tmp_html.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def main():
    parser = model.Arguments(description="Build court-ready Chinese legal pleadings (.docx + .pdf)")
    parser.add_argument("--input", required=True, help="Path to pleading JSON spec")
    parser.add_argument("--output-dir", required=True, help="Directory for output .docx and .pdf")
    parser.add_argument("--skip-pdf", action="store_true", help="Only generate .docx")
    args = parser.parse_args()

    in_path = Path(args.input).resolve()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    spec = json.loads(in_path.read_text(encoding="utf-8"))
    raw_stem = str(spec.get("filename_stem") or in_path.stem).strip()
    if not raw_stem or "/" in raw_stem or "\\" in raw_stem or ".." in raw_stem:
        raise ValueError("文件名不能包含路径分隔符或连续的两个点。")
    stem = raw_stem
    import proof_package
    spec, package = proof_package.prepare(spec, in_path.parent)
    sig_path = resolve_signature(spec)
    checked = model.checked(spec, sig_path)
    bundle = out_dir / f"{stem}证据合订本.pdf"
    if package:
        proof_package.build_bundle(package, checked, bundle)

    docx_path = out_dir / f"{stem}.docx"
    build_docx(checked, docx_path, sig_path)

    if not args.skip_pdf:
        pdf_path = out_dir / f"{stem}.pdf"
        build_pdf(checked, pdf_path, sig_path)

    if package:
        outputs = [docx_path] if args.skip_pdf else [docx_path, pdf_path]
        proof_package.finish(package, checked, outputs)
    return f"已生成《{stem}》。"


if __name__ == "__main__":
    model.run_cli(main)
