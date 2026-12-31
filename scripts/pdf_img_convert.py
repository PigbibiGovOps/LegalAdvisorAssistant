#!/usr/bin/env python3
"""Bidirectional PDF <-> image converter with automatic file-size control.

Designed for government/court/medicare portals that either require JPG/PNG
images under a strict per-file MB limit or require multi-page A4 PDF bundles.
Uses PyMuPDF (`pymupdf`) and Pillow (`PIL`), both pre-installed in the advisor venv.

Examples:
  python3 scripts/pdf_img_convert.py pdf2img --input invoice.pdf --fmt jpg --dpi 200 --max-mb 2 --json
  python3 scripts/pdf_img_convert.py img2pdf --inputs p1.jpg p2.png --output bundle.pdf --page-size a4 --max-mb 5 --json
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

try:
    import pymupdf as fitz  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    import fitz  # type: ignore[import-not-found,no-redef]


A4_WIDTH_PT = 595.2756
A4_HEIGHT_PT = 841.8898
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def _natural_key(path: Path) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", path.name)]


def parse_page_spec(spec: str | None, total_pages: int) -> list[int]:
    """Parse 1-based page range spec like '1,3-5' into sorted unique 0-based indices."""
    if not spec or not spec.strip():
        return list(range(total_pages))
    indices: set[int] = set()
    for part in spec.split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            lo_s, hi_s = tok.split("-", 1)
            lo = max(1, int(lo_s.strip()))
            hi = min(total_pages, int(hi_s.strip()))
            for p in range(lo, hi + 1):
                indices.add(p - 1)
        else:
            p = int(tok)
            if 1 <= p <= total_pages:
                indices.add(p - 1)
    if not indices:
        raise ValueError(f"页码范围 '{spec}' 超出总页数 {total_pages}")
    return sorted(indices)


def _save_image_under_limit(
    img: Image.Image,
    out_path: Path,
    *,
    fmt: str,
    max_bytes: int | None,
    initial_quality: int = 92,
) -> int:
    """Save image as JPG or PNG, stepping down quality/scale if max_bytes is set."""
    norm_fmt = "JPEG" if fmt.lower() in {"jpg", "jpeg"} else "PNG"
    work = img.convert("RGB") if norm_fmt == "JPEG" else img

    if norm_fmt == "PNG":
        buf = io.BytesIO()
        work.save(buf, format="PNG", optimize=True)
        if max_bytes is None or buf.tell() <= max_bytes:
            out_path.write_bytes(buf.getvalue())
            return buf.tell()
        # Scale down PNG if it exceeds max_bytes
        scale = 0.85
        for _ in range(8):
            w = max(320, int(work.width * scale))
            h = max(320, int(work.height * scale))
            resized = work.resize((w, h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG", optimize=True)
            if buf.tell() <= max_bytes:
                out_path.write_bytes(buf.getvalue())
                return buf.tell()
            scale *= 0.82
        if max_bytes is not None and buf.tell() > max_bytes:
            raise ValueError(f"无法将 PNG 图片压缩至上限 {max_bytes} 字节以内（当前最小 {buf.tell()} 字节）")
        out_path.write_bytes(buf.getvalue())
        return buf.tell()

    # JPEG path: try stepping down quality first, then dimensions
    for q in (initial_quality, 85, 78, 70, 62, 54):
        buf = io.BytesIO()
        work.save(buf, format="JPEG", quality=q, optimize=True, progressive=True)
        if max_bytes is None or buf.tell() <= max_bytes:
            out_path.write_bytes(buf.getvalue())
            return buf.tell()

    scale = 0.85
    best_bytes = buf.getvalue()
    for _ in range(8):
        w = max(480, int(work.width * scale))
        h = max(480, int(work.height * scale))
        resized = work.resize((w, h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=68, optimize=True, progressive=True)
        best_bytes = buf.getvalue()
        if max_bytes is None or len(best_bytes) <= max_bytes:
            break
        scale *= 0.82
    if max_bytes is not None and len(best_bytes) > max_bytes:
        raise ValueError(f"无法将 JPEG 图片压缩至上限 {max_bytes} 字节以内（当前最小 {len(best_bytes)} 字节）")
    out_path.write_bytes(best_bytes)
    return len(best_bytes)


def pdf_to_images(
    input_pdf: Path,
    *,
    out_dir: Path | None = None,
    fmt: str = "jpg",
    dpi: int = 200,
    max_mb: float | None = None,
    pages: str | None = None,
    prefix: str | None = None,
) -> dict[str, Any]:
    """Render PDF pages to JPG or PNG images with optional per-image MB cap."""
    src = Path(input_pdf).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"PDF 文件不存在: {src}")

    ext = "jpg" if fmt.lower() in {"jpg", "jpeg"} else "png"
    clamped_dpi = max(72, min(600, int(dpi)))
    target_dir = Path(out_dir).expanduser().resolve() if out_dir else src.parent / f"{src.stem}_pages"
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = (prefix or src.stem).strip() or "page"
    max_bytes = int(float(max_mb) * 1024 * 1024) if max_mb and float(max_mb) > 0 else None

    doc = fitz.open(str(src))
    try:
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("PDF 不含任何页面")
        indices = parse_page_spec(pages, total_pages)
        zoom = clamped_dpi / 72.0
        mat = fitz.Matrix(zoom, zoom)

        written: list[dict[str, Any]] = []
        total_bytes = 0
        width_digits = max(2, len(str(total_pages)))
        for idx in indices:
            page = doc[idx]
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            out_name = f"{stem}_p{idx + 1:0{width_digits}d}.{ext}"
            out_path = target_dir / out_name
            size = _save_image_under_limit(img, out_path, fmt=ext, max_bytes=max_bytes)
            total_bytes += size
            written.append(
                {
                    "page": idx + 1,
                    "path": str(out_path),
                    "size_bytes": size,
                    "width": img.width,
                    "height": img.height,
                }
            )
    finally:
        doc.close()

    return {
        "ok": True,
        "mode": "pdf2img",
        "input": str(src),
        "out_dir": str(target_dir),
        "format": ext,
        "dpi": clamped_dpi,
        "page_count": len(written),
        "total_bytes": total_bytes,
        "files": written,
    }


def _build_pdf_bytes(
    images: list[Image.Image],
    *,
    page_size: str,
    jpeg_quality: int | None,
) -> bytes:
    out_doc = fitz.open()
    try:
        for img in images:
            buf = io.BytesIO()
            if jpeg_quality is not None:
                img.convert("RGB").save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            else:
                img.convert("RGB").save(buf, format="PNG", optimize=True)
            img_bytes = buf.getvalue()

            if page_size == "a4":
                is_landscape = img.width > img.height * 1.15
                pw = A4_HEIGHT_PT if is_landscape else A4_WIDTH_PT
                ph = A4_WIDTH_PT if is_landscape else A4_HEIGHT_PT
                page = out_doc.new_page(width=pw, height=ph)
                margin = 18.0
                avail_w = pw - 2 * margin
                avail_h = ph - 2 * margin
                scale = min(avail_w / img.width, avail_h / img.height)
                draw_w = img.width * scale
                draw_h = img.height * scale
                x0 = (pw - draw_w) / 2.0
                y0 = (ph - draw_h) / 2.0
                rect = fitz.Rect(x0, y0, x0 + draw_w, y0 + draw_h)
                page.insert_image(rect, stream=img_bytes)
            else:
                # Preserve exact aspect ratio at 150 DPI equivalent points
                pw = img.width * 72.0 / 150.0
                ph = img.height * 72.0 / 150.0
                page = out_doc.new_page(width=pw, height=ph)
                page.insert_image(fitz.Rect(0, 0, pw, ph), stream=img_bytes)
        return out_doc.tobytes(garbage=4, deflate=True)
    finally:
        out_doc.close()


def images_to_pdf(
    input_paths: list[Path],
    *,
    output_pdf: Path,
    page_size: str = "a4",
    max_mb: float | None = None,
) -> dict[str, Any]:
    """Combine one or more images into a PDF with EXIF auto-rotation and optional MB cap."""
    resolved = [Path(p).expanduser().resolve() for p in input_paths]
    if not resolved:
        raise ValueError("至少需要一张输入图片")
    for p in resolved:
        if not p.is_file():
            raise FileNotFoundError(f"图片文件不存在: {p}")

    out_path = Path(output_pdf).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    norm_page_size = "a4" if str(page_size).lower() == "a4" else "original"
    max_bytes = int(float(max_mb) * 1024 * 1024) if max_mb and float(max_mb) > 0 else None

    loaded: list[Image.Image] = []
    max_initial_edge = 2600
    for p in resolved:
        with Image.open(p) as raw:
            fixed = ImageOps.exif_transpose(raw).convert("RGB")
            if max(fixed.width, fixed.height) > max_initial_edge:
                fixed.thumbnail((max_initial_edge, max_initial_edge), Image.Resampling.LANCZOS)
            loaded.append(fixed)

    # First try high-quality JPEG (92) for compact crisp output; step down if over max_bytes
    qualities: tuple[int | None, ...] = (92, 84, 76, 68, 58)
    pdf_bytes = b""
    used_quality: int | None = 92
    for q in qualities:
        pdf_bytes = _build_pdf_bytes(loaded, page_size=norm_page_size, jpeg_quality=q)
        used_quality = q
        if max_bytes is None or len(pdf_bytes) <= max_bytes:
            break

    if max_bytes is not None and len(pdf_bytes) > max_bytes:
        scale = 0.8
        for _ in range(6):
            shrunk = [
                im.resize((max(480, int(im.width * scale)), max(480, int(im.height * scale))), Image.Resampling.LANCZOS)
                for im in loaded
            ]
            pdf_bytes = _build_pdf_bytes(shrunk, page_size=norm_page_size, jpeg_quality=65)
            used_quality = 65
            if len(pdf_bytes) <= max_bytes:
                break
            scale *= 0.8

    if max_bytes is not None and len(pdf_bytes) > max_bytes:
        raise ValueError(f"无法将 PDF 压缩至上限 {max_bytes} 字节以内（当前最小 {len(pdf_bytes)} 字节）")
    out_path.write_bytes(pdf_bytes)
    return {
        "ok": True,
        "mode": "img2pdf",
        "output": str(out_path),
        "page_size": norm_page_size,
        "page_count": len(loaded),
        "size_bytes": len(pdf_bytes),
        "jpeg_quality": used_quality,
        "inputs": [str(p) for p in resolved],
    }


def _collect_dir_images(input_dir: Path) -> list[Path]:
    d = Path(input_dir).expanduser().resolve()
    if not d.is_dir():
        raise FileNotFoundError(f"图片目录不存在: {d}")
    files = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    return sorted(files, key=_natural_key)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bidirectional PDF <-> image converter")
    sub = parser.add_subparsers(dest="command", required=True)

    p2i = sub.add_parser("pdf2img", help="Convert PDF pages to JPG/PNG images")
    p2i.add_argument("--input", required=True, help="Source PDF path")
    p2i.add_argument("--out-dir", default="", help="Output directory (defaults to <stem>_pages)")
    p2i.add_argument("--fmt", default="jpg", choices=["jpg", "jpeg", "png"], help="Output image format")
    p2i.add_argument("--dpi", type=int, default=200, help="Render DPI (72-600, default 200)")
    p2i.add_argument("--max-mb", type=float, default=None, help="Optional max size per image in MB")
    p2i.add_argument("--pages", default="", help="Optional 1-based page range, e.g. '1,3-5'")
    p2i.add_argument("--prefix", default="", help="Optional output filename prefix")
    p2i.add_argument("--json", action="store_true", help="Print JSON summary")

    i2p = sub.add_parser("img2pdf", help="Combine images into a single PDF")
    i2p.add_argument("--inputs", nargs="*", default=[], help="Ordered input image paths")
    i2p.add_argument("--input-dir", default="", help="Directory of images (natural-sorted)")
    i2p.add_argument("--output", required=True, help="Output PDF path")
    i2p.add_argument("--page-size", default="a4", choices=["a4", "original"], help="PDF page sizing")
    i2p.add_argument("--max-mb", type=float, default=None, help="Optional max total PDF size in MB")
    i2p.add_argument("--json", action="store_true", help="Print JSON summary")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "pdf2img":
        res = pdf_to_images(
            Path(args.input),
            out_dir=Path(args.out_dir) if args.out_dir else None,
            fmt=args.fmt,
            dpi=args.dpi,
            max_mb=args.max_mb,
            pages=args.pages or None,
            prefix=args.prefix or None,
        )
    else:
        inputs = [Path(p) for p in (args.inputs or [])]
        if args.input_dir:
            inputs.extend(_collect_dir_images(Path(args.input_dir)))
        res = images_to_pdf(
            inputs,
            output_pdf=Path(args.output),
            page_size=args.page_size,
            max_mb=args.max_mb,
        )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res["mode"] == "pdf2img":
            print(f"已导出 {res['page_count']} 张 {res['format'].upper()} 图片到 {res['out_dir']}（共 {res['total_bytes'] / 1024:.1f} KB）")
        else:
            print(f"已合成 {res['page_count']} 页 PDF：{res['output']}（{res['size_bytes'] / 1024:.1f} KB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
