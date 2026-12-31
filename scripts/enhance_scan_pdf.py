#!/usr/bin/env python3
"""High-fidelity legal document scan-to-A4-PDF processor (red-seal preserving).

Designed specifically for official legal documents (court rulings, arbitration notices,
red-seal administrative replies, mailed scans, and mobile photos):
  - Auto-detects whether an input image is ALREADY a clean white-background scan
    (e.g. CamScanner / iOS Notes scan). If so, NEVER applies destructive binarization
    or contrast stretching that eats thin strokes or fades red seals.
  - For real mobile camera photos (grey/yellow paper cast, uneven lighting/shadows),
    uses illumination division (background normalization) + red-seal chroma protection
    + gentle black/white level polish so thin Songti strokes stay crisp and red seals
    remain vivid.
  - Optional gentle deskew (small-angle projection variance optimization) for slightly
    tilted scans, filled with pure white.
  - Outputs crisp standard A4 PDFs (595x842 pt) with high JPEG quality (default 92)
    and zero aggressive downsampling.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pymupdf as fitz
from PIL import Image, ImageFilter, ImageOps

A4_WIDTH_PT = 595.0
A4_HEIGHT_PT = 842.0


def detect_clean_scan(img: Image.Image) -> tuple[bool, dict[str, float]]:
    """Return (is_clean_scan, metrics).

    A clean scan has a dominant near-white, low-saturation paper background
    (high 75th-percentile luminance and large fraction of pixels >= 236 with low chroma).
    """
    small = img.convert("RGB")
    small.thumbnail((400, 400), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    chroma = arr.max(axis=2) - arr.min(axis=2)

    p50 = float(np.percentile(lum, 50))
    p80 = float(np.percentile(lum, 80))
    white_bg_ratio = float(np.mean((lum >= 235.0) & (chroma <= 22.0)))
    # Check lighting uniformity across 4 quadrants (real photos have shadow gradients)
    h, w = lum.shape
    quads = [
        float(np.percentile(lum[: h // 2, : w // 2], 80)),
        float(np.percentile(lum[: h // 2, w // 2 :], 80)),
        float(np.percentile(lum[h // 2 :, : w // 2], 80)),
        float(np.percentile(lum[h // 2 :, w // 2 :], 80)),
    ]
    quad_spread = max(quads) - min(quads)

    is_clean = white_bg_ratio >= 0.72 and p50 >= 235.0 and p80 >= 244.0 and quad_spread <= 14.0
    return is_clean, {
        "p50_lum": round(p50, 1),
        "p80_lum": round(p80, 1),
        "white_bg_ratio": round(white_bg_ratio, 3),
        "quad_spread": round(quad_spread, 1),
    }


def estimate_skew_angle(img: Image.Image, *, max_angle: float = 5.0) -> float:
    """Estimate small document skew angle in degrees via horizontal projection variance.

    Returns 0.0 when confidence is low or skew is negligible (< 0.35 deg).
    """
    gray = img.convert("L")
    gray.thumbnail((600, 800), Image.Resampling.BILINEAR)
    arr = np.asarray(gray, dtype=np.float32)
    # Focus on central 80% to ignore outer page border artifacts
    h, w = arr.shape
    crop = arr[int(h * 0.1) : int(h * 0.9), int(w * 0.1) : int(w * 0.9)]
    # Dark ink mask (text lines)
    thresh = min(200.0, float(np.percentile(crop, 25)) + 35.0)
    ink = (crop < thresh).astype(np.float32)
    if float(ink.mean()) < 0.01 or float(ink.mean()) > 0.45:
        return 0.0

    ink_img = Image.fromarray((ink * 255).astype(np.uint8))

    def _score(angle: float) -> float:
        rot = ink_img.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        proj = np.asarray(rot, dtype=np.float32).sum(axis=1)
        return float(np.var(proj))

    base_score = _score(0.0)
    # Coarse search every 0.5 deg
    best_angle = 0.0
    best_score = base_score
    step = 0.5
    ang = -max_angle
    while ang <= max_angle + 1e-6:
        sc = _score(ang)
        if sc > best_score:
            best_score = sc
            best_angle = ang
        ang += step

    # Fine search around best_angle every 0.1 deg
    fine_best = best_angle
    fine_score = best_score
    for delta in (-0.4, -0.3, -0.2, -0.1, 0.1, 0.2, 0.3, 0.4):
        cand = best_angle + delta
        if abs(cand) > max_angle:
            continue
        sc = _score(cand)
        if sc > fine_score:
            fine_score = sc
            fine_best = cand

    # Require meaningful improvement over 0 deg to avoid rotating already straight scans
    if abs(fine_best) < 0.35 or fine_score < base_score * 1.04:
        return 0.0
    return round(fine_best, 2)


def enhance_photo_preserve_red_seal(img: Image.Image) -> Image.Image:
    """Remove grey/yellow paper cast & shadows while keeping thin strokes & red seals crisp."""
    rgb = img.convert("RGB")
    arr = np.asarray(rgb, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

    # Detect red-seal pixels (high R relative to G and B)
    redness = r - np.maximum(g, b)
    red_mask = np.clip((redness - 22.0) / 35.0, 0.0, 1.0)

    # Smooth illumination background estimation via downscale -> blur -> upscale
    bg_small = rgb.copy()
    bg_small.thumbnail((120, 160), Image.Resampling.BILINEAR)
    bg_small = bg_small.filter(ImageFilter.GaussianBlur(radius=6))
    bg = np.asarray(bg_small.resize(rgb.size, Image.Resampling.BILINEAR), dtype=np.float32)
    bg = np.maximum(bg, 45.0)

    # Illumination normalization: brings uneven paper background to ~250 while keeping ink proportional
    norm = np.clip((arr / bg) * 248.0, 0.0, 255.0)

    # Gentle levels polish on non-red pixels: pull near-white paper (>=228) cleanly to 255,
    # deepen dark ink gently without hard thresholding (preserves anti-aliased thin strokes)
    white_pt = 232.0
    black_pt = 18.0
    leveled = np.clip((norm - black_pt) * (255.0 / (white_pt - black_pt)), 0.0, 255.0)

    # For red seal pixels: preserve natural vivid red and boost slight saturation
    red_boost = norm.copy()
    red_boost[:, :, 0] = np.clip(red_boost[:, :, 0] * 1.04, 0.0, 255.0)
    red_boost[:, :, 1] = np.clip(red_boost[:, :, 1] * 0.90, 0.0, 255.0)
    red_boost[:, :, 2] = np.clip(red_boost[:, :, 2] * 0.90, 0.0, 255.0)

    mask3 = red_mask[:, :, None]
    blended = leveled * (1.0 - mask3) + red_boost * mask3
    out = Image.fromarray(np.clip(blended, 0, 255).astype(np.uint8), mode="RGB")
    # Mild unsharp mask to keep text strokes crisp without ringing halos
    return out.filter(ImageFilter.UnsharpMask(radius=1.0, percent=75, threshold=4))


def process_scan_image(
    path: Path,
    *,
    mode: str = "auto",
    deskew: bool = True,
    max_long_edge: int = 2400,
) -> tuple[Image.Image, dict[str, Any]]:
    """Load, EXIF-orient, optionally deskew & enhance one scan image."""
    with Image.open(path) as raw:
        img = ImageOps.exif_transpose(raw).convert("RGB")

    is_clean, metrics = detect_clean_scan(img)
    applied_mode = mode
    if mode == "auto":
        applied_mode = "clean" if is_clean else "photo"

    angle = 0.0
    if deskew:
        angle = estimate_skew_angle(img)
        if abs(angle) >= 0.35:
            img = img.rotate(
                angle,
                resample=Image.Resampling.BICUBIC,
                expand=False,
                fillcolor=(255, 255, 255),
            )

    if applied_mode == "photo":
        img = enhance_photo_preserve_red_seal(img)

    # Bound extreme camera resolutions (>2400px long edge) smoothly with LANCZOS; never upscale
    w, h = img.size
    long_edge = max(w, h)
    if max_long_edge > 0 and long_edge > max_long_edge:
        scale = max_long_edge / float(long_edge)
        img = img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)

    info = {
        "source": str(path),
        "detected_clean_scan": is_clean,
        "applied_mode": applied_mode,
        "deskew_angle": angle,
        "output_px": [img.width, img.height],
        "metrics": metrics,
    }
    return img, info


def build_a4_pdf(
    inputs: list[Path],
    output: Path,
    *,
    mode: str = "auto",
    deskew: bool = True,
    jpeg_quality: int = 92,
    margin_pt: float = 12.0,
    max_long_edge: int = 2400,
) -> dict[str, Any]:
    """Convert one or more scan images into a crisp, high-fidelity A4 PDF."""
    output.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page_infos: list[dict[str, Any]] = []

    for src in inputs:
        img, info = process_scan_image(src, mode=mode, deskew=deskew, max_long_edge=max_long_edge)
        page_infos.append(info)

        # Match portrait/landscape orientation to the image
        landscape = img.width > img.height * 1.15
        pw = A4_HEIGHT_PT if landscape else A4_WIDTH_PT
        ph = A4_WIDTH_PT if landscape else A4_HEIGHT_PT
        page = doc.new_page(width=pw, height=ph)

        avail_w = max(100.0, pw - 2.0 * margin_pt)
        avail_h = max(100.0, ph - 2.0 * margin_pt)
        scale = min(avail_w / float(img.width), avail_h / float(img.height))
        draw_w = img.width * scale
        draw_h = img.height * scale
        x0 = (pw - draw_w) / 2.0
        y0 = (ph - draw_h) / 2.0

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(75, min(96, int(jpeg_quality))), subsampling=0, optimize=True)
        page.insert_image(fitz.Rect(x0, y0, x0 + draw_w, y0 + draw_h), stream=buf.getvalue())

    import hashlib
    sources = [hashlib.sha256(src.read_bytes()).hexdigest() for src in inputs]
    doc.set_metadata({"subject": "扫描增强副本", "keywords": "evidence-copy " + " ".join(sources)})
    doc.save(str(output), garbage=4, deflate=True)
    n_pages = len(doc)
    doc.close()
    size_kb = round(output.stat().st_size / 1024.0, 1)
    return {
        "ok": True,
        "output": str(output), "is_copy": True, "source_hashes": sources,
        "pages": n_pages,
        "size_kb": size_kb,
        "jpeg_quality": jpeg_quality,
        "details": page_infos,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="High-fidelity legal document scan-to-A4-PDF processor")
    ap.add_argument("--input", "-i", action="append", required=True, help="Input scan/photo path (repeatable)")
    ap.add_argument("--output", "-o", required=True, help="Output A4 PDF path")
    ap.add_argument("--mode", choices=["auto", "clean", "photo"], default="auto")
    ap.add_argument("--no-deskew", action="store_true", help="Disable automatic small-angle deskew")
    ap.add_argument("--quality", type=int, default=92, help="JPEG quality (75-96, default 92, 4:4:4 subsampling)")
    ap.add_argument("--margin", type=float, default=12.0, help="A4 page margin in points (default 12)")
    ap.add_argument("--max-long-edge", type=int, default=2400, help="Max pixel long edge (default 2400)")
    args = ap.parse_args(argv)

    res = build_a4_pdf(
        [Path(p).expanduser() for p in args.input],
        Path(args.output).expanduser(),
        mode=args.mode,
        deskew=not args.no_deskew,
        jpeg_quality=args.quality,
        margin_pt=args.margin,
        max_long_edge=args.max_long_edge,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
