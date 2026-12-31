#!/usr/bin/env python3
"""Build a single print-ready PDF bundle with exact court copy counts.

Features:
  - Repeats each input PDF/image according to required copy count.
  - Supports 'by-set' (grouped into complete court/service sets) and 'by-doc' ordering.
  - Supports 'duplex' mode (auto-pads odd-page documents with a blank back page so
    the next document always starts on a fresh front sheet) and 'simplex' mode.
  - Optional Chinese cover checklist page showing print settings and exact page ranges.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pymupdf as fitz

A4_W = 595.28
A4_H = 841.89
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


@dataclass
class BundleItem:
    path: Path
    copies: int
    label: str
    page_count: int = 0


@dataclass
class SegmentRecord:
    group_name: str
    label: str
    orig_pages: int
    padded_blank: bool
    start_page: int  # 1-based in final PDF
    end_page: int    # 1-based in final PDF (excluding trailing blank)


def parse_cli_item(spec: str) -> BundleItem:
    """Parse 'path::copies' or 'path::copies::label'."""
    parts = spec.split("::")
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError(f"Invalid --item format: {spec!r}. Expected 'path::copies[::label]'.")
    path = Path(parts[0]).expanduser()
    copies = int(parts[1])
    if copies < 1:
        raise ValueError(f"Copies must be >= 1 for {path}: got {copies}")
    label = parts[2].strip() if len(parts) == 3 and parts[2].strip() else path.stem
    return BundleItem(path=path, copies=copies, label=label)


def load_manifest(manifest_path: Path) -> dict:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    items: list[BundleItem] = []
    for raw in data.get("items", []):
        p = Path(raw["path"]).expanduser()
        if not p.is_absolute() and not p.exists():
            candidate = base_dir / p
            if candidate.exists():
                p = candidate
        copies = int(raw.get("copies", 1))
        if copies < 1:
            raise ValueError(f"Copies must be >= 1 for {p}: got {copies}")
        label = str(raw.get("label") or p.stem).strip()
        items.append(BundleItem(path=p, copies=copies, label=label))
    data["parsed_items"] = items
    return data


def probe_page_count(path: Path) -> int:
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    if path.suffix.lower() in IMAGE_EXTS:
        return 1
    with fitz.open(str(path)) as doc:
        return len(doc)


def append_file(out_doc: fitz.Document, path: Path) -> tuple[int, tuple[float, float]]:
    """Append a PDF or image to out_doc. Returns (pages_added, (last_w, last_h))."""
    if path.suffix.lower() in IMAGE_EXTS:
        page = out_doc.new_page(width=A4_W, height=A4_H)
        margin = 28.0
        box = fitz.Rect(margin, margin, A4_W - margin, A4_H - margin)
        page.insert_image(box, filename=str(path), keep_proportion=True)
        return 1, (A4_W, A4_H)

    with fitz.open(str(path)) as src:
        count = len(src)
        if count == 0:
            return 0, (A4_W, A4_H)
        last_rect = src[-1].rect
        out_doc.insert_pdf(src)
        return count, (last_rect.width, last_rect.height)


def build_sequence(items: list[BundleItem], order: str) -> list[tuple[str, BundleItem]]:
    """Expand items into ordered (group_name, item) entries."""
    seq: list[tuple[str, BundleItem]] = []
    if order == "by-set":
        max_sets = max(it.copies for it in items)
        for s in range(1, max_sets + 1):
            if max_sets == 1:
                gname = "第 1 套"
            elif s == 1:
                gname = "第 1 套（法院留存/主套）"
            else:
                gname = f"第 {s} 套（副本/送达套）"
            for it in items:
                if it.copies >= s:
                    seq.append((gname, it))
    elif order == "by-doc":
        for it in items:
            for c in range(1, it.copies + 1):
                gname = f"{it.label}（第 {c}/{it.copies} 份）"
                seq.append((gname, it))
    else:
        raise ValueError(f"Unsupported order: {order}")
    return seq


def render_cover_doc(
    title: str,
    mode: str,
    order: str,
    items: list[BundleItem],
    segments: list[SegmentRecord],
    body_pages: int,
    cover_page_count: int,
    cover_padded_blank: bool,
) -> fitz.Document:
    """Render a clean Chinese printing checklist cover page (or pages)."""
    doc = fitz.open()
    total_pages = cover_page_count + (1 if cover_padded_blank else 0) + body_pages
    sheets = math.ceil(total_pages / 2) if mode == "duplex" else total_pages
    mode_label = "双面打印（长边翻转，已自动补空白防串页）" if mode == "duplex" else "单面打印（不补空白页）"
    order_label = "按套配齐（每套含对应份数材料）" if order == "by-set" else "按件归类（同类材料连续排列）"

    def new_cover_page(is_first: bool) -> tuple[fitz.Page, float]:
        pg = doc.new_page(width=A4_W, height=A4_H)
        y = 46.0
        if is_first:
            pg.insert_text(
                fitz.Point(42, y),
                title,
                fontsize=16,
                fontname="china-ss",
                color=(0.08, 0.08, 0.08),
            )
            y += 24
            pg.draw_line(fitz.Point(42, y), fitz.Point(A4_W - 42, y), color=(0.2, 0.2, 0.2), width=1.0)
            y += 20

            meta_lines = [
                f"打印指令：打印机选「打印 1 份」｜{mode_label}",
                f"排布方式：{order_label}",
                f"页数统计：共 {total_pages} 页（含本清单，约用 A4 纸 {sheets} 张）；打完撕掉本清单即可按序装订",
            ]
            for line in meta_lines:
                pg.insert_text(fitz.Point(42, y), line, fontsize=10.5, fontname="china-ss", color=(0.15, 0.15, 0.15))
                y += 17

            y += 8
            pg.insert_text(fitz.Point(42, y), "一、材料份数汇总", fontsize=11.5, fontname="china-ss", color=(0.08, 0.08, 0.08))
            y += 17
            for idx, it in enumerate(items, 1):
                if y > A4_H - 54:
                    pg, y = new_cover_page(False)
                summary_line = f"  {idx}. {it.label}：{it.copies} 份（单份 {it.page_count} 页）"
                pg.insert_text(fitz.Point(42, y), summary_line, fontsize=10, fontname="china-ss", color=(0.2, 0.2, 0.2))
                y += 15

            if y > A4_H - 64:
                pg, y = new_cover_page(False)
            y += 10
            pg.insert_text(fitz.Point(42, y), "二、分拆页码对照（打完按起止页抽分）", fontsize=11.5, fontname="china-ss", color=(0.08, 0.08, 0.08))
            y += 18
        else:
            pg.insert_text(fitz.Point(42, y), f"{title}（续）", fontsize=12, fontname="china-ss", color=(0.2, 0.2, 0.2))
            y += 24
        return pg, y

    page, y = new_cover_page(True)
    current_group = None
    for seg in segments:
        if order == "by-set" and seg.group_name != current_group:
            if y > A4_H - 72:
                page, y = new_cover_page(False)
            current_group = seg.group_name
            y += 4
            page.insert_text(fitz.Point(42, y), f"【{current_group}】", fontsize=10.5, fontname="china-ss", color=(0.05, 0.25, 0.55))
            y += 16

        if y > A4_H - 54:
            page, y = new_cover_page(False)

        page_range = f"P{seg.start_page}" if seg.start_page == seg.end_page else f"P{seg.start_page}-P{seg.end_page}"
        pad_note = " +1空白背页" if seg.padded_blank else ""
        if order == "by-set":
            row = f"  • {seg.label}（{seg.orig_pages}页）  →  {page_range}{pad_note}"
        else:
            row = f"  • {seg.group_name}（{seg.orig_pages}页）  →  {page_range}{pad_note}"
        page.insert_text(fitz.Point(42, y), row, fontsize=9.8, fontname="china-ss", color=(0.15, 0.15, 0.15))
        y += 15

    if cover_padded_blank:
        doc.new_page(width=A4_W, height=A4_H)
    return doc


def build_bundle(
    items: list[BundleItem],
    output: Path,
    mode: str = "duplex",
    order: str = "by-set",
    include_cover: bool = True,
    title: str = "材料一键打印包",
) -> dict:
    if not items:
        raise ValueError("No input items provided.")

    for it in items:
        it.page_count = probe_page_count(it.path)
        if it.page_count == 0:
            raise ValueError(f"Empty PDF: {it.path}")

    seq = build_sequence(items, order)

    # First build the body document to compute exact page offsets.
    body_doc = fitz.open()
    raw_segments: list[SegmentRecord] = []
    for idx, (group_name, it) in enumerate(seq):
        start_rel = len(body_doc) + 1
        added, (lw, lh) = append_file(body_doc, it.path)
        end_rel = start_rel + added - 1
        is_last = idx == len(seq) - 1
        need_blank = (mode == "duplex") and (added % 2 == 1) and (not is_last)
        if need_blank:
            body_doc.new_page(width=lw, height=lh)
        raw_segments.append(
            SegmentRecord(
                group_name=group_name,
                label=it.label,
                orig_pages=added,
                padded_blank=need_blank,
                start_page=start_rel,
                end_page=end_rel,
            )
        )

    body_pages = len(body_doc)
    final_doc = fitz.open()

    cover_offset = 0
    if include_cover:
        # Two-pass cover render to know exact cover page count (usually 1 page).
        probe_cover = render_cover_doc(
            title=title,
            mode=mode,
            order=order,
            items=items,
            segments=raw_segments,
            body_pages=body_pages,
            cover_page_count=1,
            cover_padded_blank=False,
        )
        cover_raw_pages = len(probe_cover)
        probe_cover.close()

        cover_padded = (mode == "duplex") and (cover_raw_pages % 2 == 1)
        cover_offset = cover_raw_pages + (1 if cover_padded else 0)

        adjusted_segments = [
            SegmentRecord(
                group_name=s.group_name,
                label=s.label,
                orig_pages=s.orig_pages,
                padded_blank=s.padded_blank,
                start_page=s.start_page + cover_offset,
                end_page=s.end_page + cover_offset,
            )
            for s in raw_segments
        ]
        cover_doc = render_cover_doc(
            title=title,
            mode=mode,
            order=order,
            items=items,
            segments=adjusted_segments,
            body_pages=body_pages,
            cover_page_count=cover_raw_pages,
            cover_padded_blank=cover_padded,
        )
        final_doc.insert_pdf(cover_doc)
        cover_doc.close()
        segments_final = adjusted_segments
    else:
        segments_final = raw_segments

    final_doc.insert_pdf(body_doc)
    body_doc.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    total_pages = len(final_doc)
    pdf_bytes = final_doc.tobytes(garbage=3, deflate=True)
    final_doc.close()
    tmp_out = output.parent / f".{output.name}.{os.getpid()}.tmp"
    try:
        tmp_out.write_bytes(pdf_bytes)
        os.replace(tmp_out, output)
    finally:
        tmp_out.unlink(missing_ok=True)

    sheets = math.ceil(total_pages / 2) if mode == "duplex" else total_pages
    size_kb = output.stat().st_size / 1024.0
    return {
        "output": str(output),
        "mode": mode,
        "order": order,
        "cover": include_cover,
        "total_pages": total_pages,
        "sheets": sheets,
        "size_kb": round(size_kb, 1),
        "segments": [
            {
                "group": s.group_name,
                "label": s.label,
                "orig_pages": s.orig_pages,
                "padded_blank": s.padded_blank,
                "page_range": f"P{s.start_page}" if s.start_page == s.end_page else f"P{s.start_page}-P{s.end_page}",
            }
            for s in segments_final
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a single print-ready PDF bundle with exact copy counts.")
    parser.add_argument("--manifest", type=Path, help="Optional JSON manifest file.")
    parser.add_argument(
        "--item",
        action="append",
        default=[],
        help="Repeatable item spec: 'path::copies' or 'path::copies::label'.",
    )
    parser.add_argument("--mode", choices=["duplex", "simplex"], default=None, help="Print mode (default: duplex).")
    parser.add_argument("--order", choices=["by-set", "by-doc"], default=None, help="Ordering (default: by-set).")
    parser.add_argument("--title", default=None, help="Cover checklist title.")
    parser.add_argument("--cover", dest="cover", action="store_true", default=None, help="Include cover checklist (default).")
    parser.add_argument("--no-cover", dest="cover", action="store_false", help="Omit cover checklist.")
    parser.add_argument("--output", "-o", type=Path, required=True, help="Output PDF path.")
    parser.add_argument("--json", action="store_true", help="Print JSON summary.")
    args = parser.parse_args()

    items: list[BundleItem] = []
    mode = "duplex"
    order = "by-set"
    include_cover = True
    title = "材料一键打印包"

    if args.manifest:
        m = load_manifest(args.manifest)
        items.extend(m["parsed_items"])
        mode = m.get("mode", mode)
        order = m.get("order", order)
        include_cover = bool(m.get("cover", include_cover))
        title = str(m.get("title", title))

    for spec in args.item:
        items.append(parse_cli_item(spec))

    if args.mode is not None:
        mode = args.mode
    if args.order is not None:
        order = args.order
    if args.cover is not None:
        include_cover = args.cover
    if args.title is not None:
        title = args.title

    result = build_bundle(
        items=items,
        output=args.output.expanduser(),
        mode=mode,
        order=order,
        include_cover=include_cover,
        title=title,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mode_cn = "双面打印（长边翻转）" if result["mode"] == "duplex" else "单面打印"
        print(f"[PRINT-BUNDLE] OK -> {result['output']}")
        print(f"打印设置：打印机选「打印 1 份」｜{mode_cn}｜共 {result['total_pages']} 页（约 {result['sheets']} 张 A4 纸，{result['size_kb']} KB）")
        for seg in result["segments"]:
            pad = " (+1空白背页)" if seg["padded_blank"] else ""
            print(f"  - [{seg['group']}] {seg['label']}: {seg['page_range']}{pad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
