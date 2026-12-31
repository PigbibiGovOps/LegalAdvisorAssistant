#!/usr/bin/env python3
"""Deterministic multi-channel evidence packer for LegalAdvisorAssistant.

Modes:
  - email        : merge PDFs and adaptively compress strictly <= --max-kb (default 880 KB)
  - 12388        : render & stitch up to 4 crisp JPGs strictly <= --max-kb (default 950 KB)
  - 12309        : split and pack into 12309 upload slots (<= 4.8 MB each, <= 9.8 MB total)
  - court_online : lossless high-clarity PDF merge validated for 人民法院在线服务 upload limits
  - print        : lossless merge of crisp original PDFs for print-shop forwarding
"""
from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

import pymupdf as fitz
import proof_pages
from PIL import Image


def parse_spec(spec: str) -> tuple[Path, list[int] | None]:
    if ":" not in spec or Path(spec).is_file():
        return Path(spec), None
    fpath, prange = spec.rsplit(":", 1)
    with fitz.open(fpath) as src:
        pages = proof_pages.selection(prange, len(src))
    return Path(fpath), [p - 1 for p in pages]


def _pages(specs):
    for path, selection in map(parse_spec, specs):
        with fitz.open(path) as source:
            for index in selection if selection is not None else range(len(source)):
                yield source[index]


def pack_email_pdf(specs: list[str], output: Path, max_kb: int) -> None:
    from trusted_files import atomic_output
    output.parent.mkdir(parents=True, exist_ok=True)
    tiers = [(130, 62), (115, 52), (100, 44), (90, 38), (80, 32), (72, 28)]
    last_kb = 0.0
    for dpi, q in tiers:
        out_doc = fitz.open()
        expected = []
        for pg in _pages(specs):
            np = out_doc.new_page(width=pg.rect.width, height=pg.rect.height)
            np.insert_image(np.rect, stream=pg.get_pixmap(dpi=dpi, colorspace=fitz.csRGB).tobytes("jpeg", jpg_quality=q))
            expected.append(proof_pages.fingerprint(np))
        out_doc.set_metadata({"subject": "证据副本", "keywords": "evidence-copy"})
        data = out_doc.tobytes(garbage=4, deflate=True)
        n_pages = len(out_doc)
        out_doc.close()
        sz_kb = len(data) / 1024
        last_kb = sz_kb
        if sz_kb <= max_kb:
            with fitz.open(stream=data, filetype="pdf") as saved:
                proof_pages.verify(saved, expected)
            with atomic_output(output) as stream:
                stream.write(data)
            print(f"[PACK:email] OK -> {output} ({n_pages} pages, {sz_kb:.1f} KB @ dpi={dpi}, q={q})")
            return
    raise SystemExit(f"[PACK:email] FAILED: could not compress under {max_kb} KB (final {last_kb:.1f} KB)")


def make_grid(imgs: list[Image.Image], cols: int) -> Image.Image:
    cols = min(cols, len(imgs))
    rows = (len(imgs) + cols - 1) // cols
    w0 = imgs[0].width
    norm = []
    for im in imgs:
        if im.width != w0:
            im = im.resize((w0, int(im.height * w0 / im.width)), Image.LANCZOS)
        norm.append(im)
    row_hs = [max(im.height for im in norm[r * cols : (r + 1) * cols]) for r in range(rows)]
    canvas = Image.new("RGB", (w0 * cols + 16 * (cols - 1), sum(row_hs) + 16 * (rows - 1)), (245, 245, 245))
    y = 0
    for r in range(rows):
        x = 0
        for c in range(cols):
            idx = r * cols + c
            if idx < len(norm):
                canvas.paste(norm[idx], (x, y))
            x += w0 + 16
        y += row_hs[r] + 16
    return canvas


def _verify_grid(canvas, images):
    # Read the actual canvas row by row against the original order, before lossy encoding.
    width, top = images[0].width, 0
    for start in range(0, len(images), 3):
        height = 0
        for col, tile in enumerate(images[start:start + 3]):
            if tile.width != width:
                tile = tile.resize((width, int(tile.height * width / tile.width)), Image.LANCZOS)
            height = max(height, tile.height)
            x = col * (width + 16)
            if canvas.crop((x, top, x + width, top + tile.height)).tobytes() != tile.tobytes():
                raise ValueError(f"拼图第 {start + col + 1} 页与选页不符。")
        top += height + 16


def _grid_bytes(specs, dpi, quality):
    imgs = []
    for page in _pages(specs):
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB)
        imgs.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
    canvas = imgs[0] if len(imgs) == 1 else make_grid(imgs, cols=min(3, len(imgs)))
    _verify_grid(canvas, imgs)
    buffer = io.BytesIO()
    canvas.save(buffer, "JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


def pack_12388_jpgs(groups: list[str], out_dir: Path, max_kb: int) -> None:
    if len(groups) > 4:
        raise SystemExit("12388 supports at most 4 image files")
    out_dir.mkdir(parents=True, exist_ok=True)
    tiers = [(140, 72), (120, 62), (105, 52), (90, 44), (80, 38)]
    for group in groups:
        for spec in group.split("=", 1)[1].split("|"):
            parse_spec(spec.strip())
    for dpi, q in tiers:
        total_bytes = 0
        staged: list[tuple[Path, bytes]] = []
        for g in groups:
            out_name, rhs = g.split("=", 1)
            selections = [sp.strip() for sp in rhs.split("|")]
            dest = out_dir / out_name
            expected = _grid_bytes(selections, dpi, q)
            total_bytes += len(expected)
            staged.append((dest, expected))
        if total_bytes <= max_kb * 1024 and all(len(blob) <= 450 * 1024 for _, blob in staged):
            from trusted_files import atomic_output
            for dest, expected in staged:
                with atomic_output(dest) as stream:
                    stream.write(expected)
                if dest.read_bytes() != expected:
                    raise ValueError(f"{dest.name} 与选页不符。")
            print(f"[PACK:12388] OK -> {len(staged)} JPGs, total {total_bytes/1024:.1f} KB @ dpi={dpi}, q={q}")
            for dest, blob in staged:
                print(f"  - {dest.name}: {len(blob)/1024:.1f} KB")
            return
    raise SystemExit(f"[PACK:12388] FAILED: could not fit total under {max_kb} KB")


def pack_lossless_pdf(specs: list[str], output: Path, label: str, max_mb: float | None = None) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    out_doc = fitz.open()
    expected = []
    for sp in specs:
        fp, pages = parse_spec(sp)
        with fitz.open(str(fp)) as src:
            indices = range(len(src)) if pages is None else pages
            expected.extend(proof_pages.fingerprint(src[i]) for i in indices)
            if pages is None:
                out_doc.insert_pdf(src)
            else:
                for pno in indices:
                    out_doc.insert_pdf(src, from_page=pno, to_page=pno)
    out_doc.set_metadata({"subject": "证据副本", "keywords": "evidence-copy"})
    data = out_doc.tobytes(garbage=4, deflate=True)
    n_pages = len(out_doc)
    out_doc.close()
    sz_mb = len(data) / 1024 / 1024
    if max_mb is not None and sz_mb > max_mb:
        # Fall back to crisp compression before touching output so oversized lossless output never lands on disk
        pack_email_pdf(specs, output, int(max_mb * 1024 * 0.95))
        return
    from trusted_files import atomic_output
    with fitz.open(stream=data, filetype="pdf") as saved:
        proof_pages.verify(saved, expected)
    with atomic_output(output) as stream:
        stream.write(data)
    print(f"[PACK:{label}] OK -> {output} ({n_pages} pages, {sz_mb:.2f} MB)")


SLOT_12309_OUTPUT_NAMES: dict[str, str] = {
    "application": "监督申请书.pdf",
    "identity": "申请人身份证明.pdf",
    "legal_doc": "原审裁判及行政文书.pdf",
    "evidence": "证据材料.pdf",
}


def classify_12309_slot(path: Path) -> str:
    """Classify a PDF path into one of 12309's 4 upload slots based on filename."""
    name = path.name
    if any(kw in name for kw in ("身份证明", "身份证", "主体资格", "经济困难证明")):
        return "identity"
    if any(kw in name for kw in ("申请书", "申诉书", "控告")):
        return "application"
    if any(kw in name for kw in ("判决", "裁定", "决定", "终止调查", "法律文书", "通知书", "复议")):
        return "legal_doc"
    return "evidence"


def _slot_error(written, single, total):
    sizes = {slot: path.stat().st_size for slot, path in written.items()}
    parts = ", ".join(f"{k}={v} B" for k, v in sizes.items())
    return f"[PACK:12309] FAILED: {parts}, total={sum(sizes.values())} B; limits {single} MiB each, {total} MiB total"


def validate_inputs(groups):
    for items in groups:
        for spec in items:
            parse_spec(spec)


def pack_12309_slots(specs: list[str], out_dir: Path, max_single_mb: float = 4.8, max_total_mb: float = 9.8) -> dict[str, Path]:
    """Pack input PDFs into 12309's 4 upload slots under single-file and total byte caps."""
    out_dir.mkdir(parents=True, exist_ok=True)
    buckets: dict[str, list[str]] = {k: [] for k in SLOT_12309_OUTPUT_NAMES}
    for raw in specs:
        if "=" in raw and raw.split("=", 1)[0].strip() in buckets:
            slot, rhs = raw.split("=", 1)
            for item in rhs.split("|"):
                if item.strip():
                    buckets[slot.strip()].append(item.strip())
        else:
            fp, _ = parse_spec(raw)
            buckets[classify_12309_slot(fp)].append(raw)

    validate_inputs(buckets.values())
    written: dict[str, Path] = {}
    for slot, items in buckets.items():
        if not items:
            continue
        dest = out_dir / SLOT_12309_OUTPUT_NAMES[slot]
        pack_lossless_pdf(items, dest, label=f"12309:{slot}", max_mb=max_single_mb)
        written[slot] = dest

    total_bytes = sum(p.stat().st_size for p in written.values())
    if total_bytes > int(max_total_mb * 1024 * 1024) and "evidence" in written and buckets["evidence"]:
        budget_kb = max(400, int((max_total_mb * 1024 * 1024 - (total_bytes - written["evidence"].stat().st_size)) / 1024 * 0.92))
        try:
            pack_email_pdf(buckets["evidence"], written["evidence"], budget_kb)
        except SystemExit as exc:
            raise SystemExit(f"{_slot_error(written, max_single_mb, max_total_mb)} ({exc})") from exc

    sizes = [path.stat().st_size for path in written.values()]
    total_bytes = sum(sizes)
    if max(sizes, default=0) > max_single_mb * 1024**2 or total_bytes > max_total_mb * 1024**2:
        raise SystemExit(_slot_error(written, max_single_mb, max_total_mb))

    print(
        f"[PACK:12309] OK -> {len(written)} slot files in {out_dir} "
        f"(total {total_bytes / 1024 / 1024:.2f} MB)"
    )
    for slot, dest in written.items():
        print(f"  - [{slot}] {dest.name}: {dest.stat().st_size / 1024:.1f} KB")
    return written


def main() -> int:
    ap = argparse.ArgumentParser(description="Deterministic multi-channel evidence packer")
    ap.add_argument("--mode", required=True, choices=["email", "12388", "12309", "court_online", "print"])
    ap.add_argument("--input", action="append", required=True, help="Input file spec (or group/slot spec for 12388/12309)")
    ap.add_argument("--output", required=True, help="Output PDF path (email/court_online/print) or directory (12388/12309)")
    ap.add_argument("--max-kb", type=int, default=880, help="Max target size in KB (email default 880, 12388 default 950)")
    args = ap.parse_args()

    if args.mode == "email":
        pack_email_pdf(args.input, Path(args.output), args.max_kb)
    elif args.mode == "12388":
        pack_12388_jpgs(args.input, Path(args.output), args.max_kb if args.max_kb != 880 else 950)
    elif args.mode == "12309":
        pack_12309_slots(args.input, Path(args.output))
    elif args.mode == "court_online":
        from gate_check import load_channel_config
        cap = load_channel_config()["channels"][args.mode].get("max_single_file_bytes")
        pack_lossless_pdf(args.input, Path(args.output), label=args.mode, max_mb=cap / 1024**2 if cap else None)
    elif args.mode == "print":
        pack_lossless_pdf(args.input, Path(args.output), label="print")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:
        message = str(exc) if str(exc).startswith(("请", "选中", "页码", "合订本")) else "合订失败，请核对原文件和页码。"
        sys.exit(" ".join(message.splitlines()))
