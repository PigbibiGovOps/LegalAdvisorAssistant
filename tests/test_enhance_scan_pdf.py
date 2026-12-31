#!/usr/bin/env python3
"""Offline unit tests for scripts/enhance_scan_pdf.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path

import numpy as np
import pymupdf as fitz
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import document_page_checks
import enhance_scan_pdf as esp  # noqa: E402


def _make_clean_scan(path: Path) -> None:
    img = Image.new("RGB", (400, 550), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for y in range(70, 410, 24):
        draw.line([(45, y), (350, y)], fill=(25, 25, 25), width=2)
    # Red seal circle
    draw.ellipse([(260, 390), (340, 470)], outline=(215, 25, 25), width=4)
    img.save(path, "JPEG", quality=95)


def _make_mobile_photo(path: Path) -> None:
    # Simulate uneven warm/grey paper background + black text + red seal
    h, w = 550, 400
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    bg_r = 212.0 - 30.0 * (xx / w) - 18.0 * (yy / h)
    bg_g = 205.0 - 28.0 * (xx / w) - 18.0 * (yy / h)
    bg_b = 188.0 - 25.0 * (xx / w) - 16.0 * (yy / h)
    arr = np.stack([bg_r, bg_g, bg_b], axis=2).clip(0, 255).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    for y in range(75, 390, 25):
        draw.line([(45, y), (350, y)], fill=(35, 35, 35), width=2)
    draw.ellipse([(260, 390), (340, 470)], outline=(195, 30, 30), width=5)
    img.save(path, "JPEG", quality=90)


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        document_page_checks.run(tmp, check)
        import paper_checks
        paper_checks.enhanced(check, tmp)
        clean_path = tmp / "clean.jpg"
        photo_path = tmp / "photo.jpg"
        _make_clean_scan(clean_path)
        _make_mobile_photo(photo_path)

        with Image.open(clean_path) as im_c:
            is_clean, m_c = esp.detect_clean_scan(im_c)
        with Image.open(photo_path) as im_p:
            is_photo_clean, m_p = esp.detect_clean_scan(im_p)
        check(
            "SCAN-1 自动区分干净扫描件与暗黄阴影实拍图",
            is_clean is True and is_photo_clean is False,
            f"clean={m_c} photo={m_p}",
        )

        # Photo enhancement whitens paper while preserving red seal saturation & dark ink
        proc_photo, info_p = esp.process_scan_image(photo_path, mode="auto", deskew=False)
        arr_p = np.asarray(proc_photo, dtype=np.float32)
        bg_sample = float(np.median(arr_p[10:40, 10:40]))
        red_region = arr_p[390:470, 260:340]
        red_pixels = int(np.sum((red_region[:, :, 0] - np.maximum(red_region[:, :, 1], red_region[:, :, 2])) > 55))
        check(
            "SCAN-2 手机实拍增强后背景变白且红章鲜艳不丢色",
            info_p["applied_mode"] == "photo" and bg_sample >= 242.0 and red_pixels >= 375,
            f"bg={bg_sample:.1f} red_pixels={red_pixels}",
        )

        # Clean scan bypass does not wash out red seal or apply photo mode
        _, info_c = esp.process_scan_image(clean_path, mode="auto", deskew=False)
        check(
            "SCAN-3 干净扫描件自动直通clean模式不做破坏性滤波",
            info_c["applied_mode"] == "clean" and info_c["detected_clean_scan"] is True,
            str(info_c["applied_mode"]),
        )

        # Build crisp multi-page A4 PDF
        out_pdf = tmp / "out.pdf"
        res = esp.build_a4_pdf([clean_path, photo_path], out_pdf, mode="auto", deskew=True)
        doc = fitz.open(str(out_pdf))
        dims = [(round(p.rect.width), round(p.rect.height)) for p in doc]
        doc.close()
        check(
            "SCAN-4 生成标准A4多页高清PDF",
            res["ok"] and res["pages"] == 2 and dims == [(595, 842), (595, 842)] and out_pdf.stat().st_size > 10_000,
            f"pages={res['pages']} size_kb={res['size_kb']} dims={dims}",
        )

    # This deploy suite runs with all three eager runtime dependencies.
    import deployment_checks
    deployment_checks.run(check)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nENHANCE_SCAN_PDF SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
