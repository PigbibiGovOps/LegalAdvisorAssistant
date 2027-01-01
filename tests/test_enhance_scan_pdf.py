#!/usr/bin/env python3
"""Offline unit tests for scripts/enhance_scan_pdf.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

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


def _make_mailing_envelope_photo(path: Path) -> None:
    """Synthetic registered-mail kraft envelope + stamps + teal receipt on marble table."""
    h, w = 360, 520
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # Textured beige marble desk background
    marble = 175.0 + 18.0 * np.sin(xx / 15.0 + yy / 22.0) + 12.0 * np.cos(yy / 11.0)
    arr = np.stack([marble + 8.0, marble + 2.0, marble - 14.0], axis=2).clip(0, 255).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    # Kraft envelope body
    draw.rectangle([(40, 30), (480, 330)], fill=(182, 154, 112))
    # Postage stamps (blue + yellow-green)
    draw.rectangle([(340, 45), (400, 95)], fill=(75, 130, 205))
    draw.rectangle([(408, 45), (465, 95)], fill=(185, 195, 95))
    # Teal/white registered mail receipt taped in center
    draw.rectangle([(180, 155), (360, 255)], fill=(212, 224, 226))
    draw.rectangle([(180, 155), (360, 182)], fill=(52, 118, 128))
    draw.ellipse([(195, 190), (255, 245)], outline=(55, 60, 68), width=2)
    for y in range(195, 245, 14):
        draw.line([(270, y), (345, y)], fill=(45, 50, 60), width=2)
    img.save(path, "JPEG", quality=92)


def _make_colorful_ui_screenshot(path: Path) -> None:
    """Synthetic mobile app screenshot with colorful header & flat UI cards."""
    img = Image.new("RGB", (360, 560), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Colorful illustration banner at top
    draw.rectangle([(0, 0), (360, 165)], fill=(235, 182, 195))
    draw.ellipse([(115, 25), (245, 145)], fill=(135, 95, 88))
    # Flat UI cards & pastel badges
    draw.rectangle([(20, 190), (340, 245)], fill=(246, 247, 249))
    draw.rectangle([(28, 205), (170, 230)], fill=(255, 225, 190))
    draw.rectangle([(20, 270), (340, 390)], fill=(218, 236, 252))
    draw.rectangle([(20, 415), (340, 520)], fill=(248, 248, 248))
    for y in range(435, 505, 18):
        draw.line([(36, y), (290, y)], fill=(45, 45, 45), width=2)
    img.save(path, "PNG")


def _make_tungsten_bordered_doc(path: Path) -> None:
    """Synthetic mobile document photo under warm tungsten lamp with top/bottom desk borders,
    black text, red official seal, and blue signature."""
    h, w = 640, 420
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # Warm tungsten white paper (strong yellow/red cast + bottom shadow ramp)
    bg_r = 228.0 - 50.0 * (yy / h)
    bg_g = 212.0 - 48.0 * (yy / h)
    bg_b = 178.0 - 42.0 * (yy / h)
    arr = np.stack([bg_r, bg_g, bg_b], axis=2).clip(0, 255).astype(np.uint8)
    # Dark brown wooden desk strip at top (0..44) and dark desk edge at bottom (604..640)
    arr[:44, :, 0] = 88
    arr[:44, :, 1] = 68
    arr[:44, :, 2] = 52
    arr[604:, :, 0] = 42
    arr[604:, :, 1] = 38
    arr[604:, :, 2] = 36
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    # Black Chinese-like text lines safely inside paper region
    for y in range(110, 470, 28):
        draw.line([(48, y), (370, y)], fill=(46, 44, 40), width=3)
    # Red official seal
    draw.ellipse([(250, 480), (336, 566)], outline=(205, 42, 34), width=5)
    # Blue ink signature
    draw.line([(75, 520), (145, 505), (125, 545), (185, 528)], fill=(38, 86, 178), width=4)
    img.save(path, "JPEG", quality=92)


def _make_sloped_top_doc(path: Path) -> None:
    """Synthetic document with a sloping top desk border (y=18 on left -> y=66 on right)
    and a red header marker inside the upper-left paper wedge (y=36..54) that an
    inscribed rectangular crop would wrongly cut off."""
    h, w = 600, 420
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    arr = np.full((h, w, 3), (218, 212, 198), dtype=np.uint8)
    slope_y = 18.0 + 48.0 * (xx / float(w))
    desk_mask = yy < slope_y
    arr[desk_mask] = (82, 62, 48)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    # Red stamp/header block in the upper-left wedge (y=38..56, strictly below slope_y~24..32 at x=40..120,
    # yet ABOVE the right-side desk corner y=66!)
    draw.rectangle([(42, 38), (118, 56)], fill=(205, 35, 35))
    for y in range(110, 520, 28):
        draw.line([(45, y), (370, y)], fill=(38, 38, 38), width=3)
    img.save(path, "JPEG", quality=92)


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

        # SCAN-5: Mailing / kraft envelope / receipt photo must NEVER be bleached even with generic filename
        mail_generic = tmp / "IMG_20270101.jpg"
        mail_named = tmp / "挂号信邮寄回执.jpg"
        _make_mailing_envelope_photo(mail_generic)
        _make_mailing_envelope_photo(mail_named)
        orig_mail_arr = np.asarray(Image.open(mail_generic).convert("RGB"), dtype=np.float32)
        proc_mail_g, info_mg = esp.process_scan_image(mail_generic, mode="auto")
        proc_mail_n, info_mn = esp.process_scan_image(mail_named, mode="auto")
        diff_mail = float(np.mean(np.abs(np.asarray(proc_mail_g, dtype=np.float32) - orig_mail_arr)))
        check(
            "SCAN-5 邮寄信封与回执实拍照自动原图保真不漂白",
            info_mg["applied_mode"] == "original"
            and info_mn["applied_mode"] == "original"
            and diff_mail < 1.0,
            f"generic={info_mg['applied_mode']} named={info_mn['applied_mode']} diff={diff_mail:.2f}",
        )

        # SCAN-6: Colorful UI screenshot preserved untouched
        ui_path = tmp / "IMG_UI_0001.png"
        _make_colorful_ui_screenshot(ui_path)
        orig_ui_arr = np.asarray(Image.open(ui_path).convert("RGB"), dtype=np.float32)
        proc_ui, info_ui = esp.process_scan_image(ui_path, mode="auto")
        diff_ui = float(np.mean(np.abs(np.asarray(proc_ui, dtype=np.float32) - orig_ui_arr)))
        check(
            "SCAN-6 彩色界面截图自动保真不漂白",
            info_ui["applied_mode"] in {"original", "clean"} and diff_ui < 1.0,
            f"mode={info_ui['applied_mode']} diff={diff_ui:.2f}",
        )

        # SCAN-7: Warm tungsten bordered legal document trims desk strips, removes pink/yellow cast, keeps black ink + red/blue seals
        bordered_doc = tmp / "IMG_DOC_0002.jpg"
        _make_tungsten_bordered_doc(bordered_doc)
        proc_doc, info_doc = esp.process_scan_image(bordered_doc, mode="auto", deskew=False)
        arr_d = np.asarray(proc_doc, dtype=np.float32)
        # Paper background should be pure neutral white (no yellow/pink cast)
        lum_d = 0.299 * arr_d[:, :, 0] + 0.587 * arr_d[:, :, 1] + 0.114 * arr_d[:, :, 2]
        bg_med_rgb = np.median(arr_d[lum_d >= np.percentile(lum_d, 65)], axis=0)
        bg_neutral_spread = float(bg_med_rgb.max() - bg_med_rgb.min())
        ink_dark_p5 = float(np.percentile(lum_d[lum_d < 160.0], 5)) if np.any(lum_d < 160.0) else 255.0
        red_cnt = int(np.sum((arr_d[:, :, 0] - np.maximum(arr_d[:, :, 1], arr_d[:, :, 2])) > 55))
        blue_cnt = int(np.sum((arr_d[:, :, 2] - np.maximum(arr_d[:, :, 0], arr_d[:, :, 1])) > 35))
        edges_d = info_doc["crop"].get("edges", {})
        check(
            "SCAN-7 暖光带桌边文书自动裁边、纯白底无偏粉、深黑字且保留红章蓝签",
            info_doc["applied_mode"] == "photo"
            and info_doc["crop"].get("rectified") is True
            and edges_d.get("top") is True
            and edges_d.get("bot") is True
            and proc_doc.height < 600
            and float(bg_med_rgb.min()) >= 248.0
            and bg_neutral_spread <= 3.0
            and ink_dark_p5 <= 65.0
            and red_cnt >= 400
            and blue_cnt >= 120,
            f"crop={info_doc['crop']} bg={bg_med_rgb.round(1).tolist()} ink_p5={ink_dark_p5:.1f} red={red_cnt} blue={blue_cnt}",
        )

        # SCAN-8: Explicit mode overrides + pure-Pillow/NumPy perspective fallback (preserves sloped paper wedges!)
        sloped_doc = tmp / "IMG_SLOPED_0003.jpg"
        _make_sloped_top_doc(sloped_doc)
        _, info_force_orig = esp.process_scan_image(bordered_doc, mode="original")
        _, info_force_doc = esp.process_scan_image(mail_generic, mode="document", deskew=False)
        with patch.object(esp, "cv2", None):
            _, info_pil_mail = esp.process_scan_image(mail_generic, mode="auto")
            proc_pil_doc, info_pil_doc = esp.process_scan_image(bordered_doc, mode="auto", deskew=False)
            proc_pil_sloped, info_pil_sloped = esp.process_scan_image(sloped_doc, mode="auto", deskew=False)
        pil_arr = np.asarray(proc_pil_doc, dtype=np.float32)
        pil_bg = float(np.percentile(pil_arr.mean(axis=2), 75))
        sloped_arr = np.asarray(proc_pil_sloped, dtype=np.float32)
        # Upper-left red marker must survive perspective warp (not clipped by inscribed rectangle!)
        sloped_top_red = int(
            np.sum(
                (sloped_arr[:90, :180, 0] - np.maximum(sloped_arr[:90, :180, 1], sloped_arr[:90, :180, 2])) > 55
            )
        )
        check(
            "SCAN-8 显式覆盖、无OpenCV透视纠偏回退且保留斜边页顶文字区域",
            info_force_orig["applied_mode"] == "original"
            and info_force_doc["applied_mode"] == "photo"
            and info_pil_mail["applied_mode"] == "original"
            and info_pil_doc["applied_mode"] == "photo"
            and info_pil_doc["crop"].get("method") == "pillow_perspective"
            and pil_bg >= 248.0
            and info_pil_sloped["crop"].get("method") == "pillow_perspective"
            and info_pil_sloped["crop"].get("edges", {}).get("top") is True
            and sloped_top_red >= 500,
            f"force=({info_force_orig['applied_mode']},{info_force_doc['applied_mode']}) "
            f"pil_crop={info_pil_doc['crop']} sloped_crop={info_pil_sloped['crop']} sloped_top_red={sloped_top_red}",
        )

        # SCAN-9: Mixed PDF combining landscape mailing photo + portrait legal document preserves per-page orientation & modes
        mixed_pdf = tmp / "mixed.pdf"
        res_mix = esp.build_a4_pdf([mail_generic, bordered_doc], mixed_pdf, mode="auto", deskew=False)
        doc_m = fitz.open(str(mixed_pdf))
        dims_m = [(round(p.rect.width), round(p.rect.height)) for p in doc_m]
        doc_m.close()
        modes_m = [d["applied_mode"] for d in res_mix["details"]]
        check(
            "SCAN-9 混合邮寄原图与文书扫描件生成A4 PDF各保其式且横竖自适应",
            res_mix["ok"]
            and modes_m == ["original", "photo"]
            and dims_m == [(842, 595), (595, 842)],
            f"modes={modes_m} dims={dims_m}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nENHANCE_SCAN_PDF SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
