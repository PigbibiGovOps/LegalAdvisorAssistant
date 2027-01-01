#!/usr/bin/env python3
"""High-fidelity legal document scan & evidence photo to A4 PDF processor.

Auto-classifies input images into three distinct workflows so physical/mailing/scene
evidence photos are NEVER destructively bleached, while mobile photos of paper legal
documents receive flatbed-scan quality enhancement:

  1. ``original`` (mailing envelopes, registered-mail receipts, courier labels, parcels,
     scene/physical photos, IDs/certificates, dark-mode or colorful UI screenshots):
     Preserves 100% original photographic color, contrast, and framing on a clean A4 page
     (no bleaching, no cropping, no deskew).
  2. ``clean`` (already clean white flatbed/CamScanner scans or white-background digital
     screenshots): Passes straight through with zero destructive filtering; optional
     gentle deskew only for non-screenshot scans.
  3. ``photo`` / ``document`` (mobile camera photos of paper legal documents):
     - Trims frame-attached desk/kraft-folder borders & rectifies perspective tilt
       without ever clipping shaded paper or printed text.
     - Removes uneven illumination & warm/grey paper cast via halo-free morphological
       closing background normalization.
     - Produces crisp deep-black neutral text on pure white paper while keeping red
       official seals, blue stamps/signatures, and color QR/mini-program codes vivid.
     - Straightens residual small-angle skew after whitening (zero grey corner seams).

Uses OpenCV when installed for fast perspective rectification and morphological ops,
and falls back cleanly to pure NumPy + Pillow when ``cv2`` is unavailable.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pymupdf as fitz
from PIL import Image, ImageFilter, ImageOps

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None

A4_WIDTH_PT = 595.0
A4_HEIGHT_PT = 842.0
DEFAULT_SCAN_MARGIN_PT = 12.0
DEFAULT_ORIGINAL_MARGIN_PT = 22.0

NON_DOC_NAME_RE = re.compile(
    r"(?:邮寄回执|挂号信回执|寄件回执|快递回执|邮寄|挂号信|信封|快递|面单|包裹|寄件|邮戳|邮局|寄递|"
    r"物流|签收轨迹|详情单|交寄|底单|ems|顺丰|邮政|实拍照片|现场|实景|环境|地图|位置|"
    r"截图|screenshot|screen_?shot|身份证|残疾人?证|特困|户口本?|营业执照|证件)",
    re.IGNORECASE,
)
DOC_NAME_RE = re.compile(
    r"(?:裁定书|判决书|决定书|告知书|通知书|答复书|处理意见书|答辩状|起诉状|上诉状|"
    r"申请书|复议|确认书|协议|合同|清单|目录|扫描件|笔录|传票|调解书|送达回证)",
    re.IGNORECASE,
)


def _rgb_to_lab_cv_scale(arr_u8: np.ndarray) -> np.ndarray:
    """Convert uint8 RGB image to float32 Lab in OpenCV scale: L,a,b in [0, 255]."""
    if cv2 is not None:
        return cv2.cvtColor(arr_u8, cv2.COLOR_RGB2LAB).astype(np.float32)
    rgb = arr_u8.astype(np.float32) / 255.0
    lin = np.where(rgb <= 0.04045, rgb / 12.92, np.power((rgb + 0.055) / 1.055, 2.4))
    r, g, b = lin[:, :, 0], lin[:, :, 1], lin[:, :, 2]
    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    y = (0.2126729 * r + 0.7151522 * g + 0.0721750 * b) / 1.00000
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883
    eps = 0.008856
    kappa = 903.3
    fx = np.where(x > eps, np.cbrt(np.maximum(x, 0.0)), (kappa * x + 16.0) / 116.0)
    fy = np.where(y > eps, np.cbrt(np.maximum(y, 0.0)), (kappa * y + 16.0) / 116.0)
    fz = np.where(z > eps, np.cbrt(np.maximum(z, 0.0)), (kappa * z + 16.0) / 116.0)
    L = (116.0 * fy - 16.0) * 2.55
    a = 500.0 * (fx - fy) + 128.0
    b_ch = 200.0 * (fy - fz) + 128.0
    return np.stack([L, a, b_ch], axis=2).astype(np.float32)


def _np_max_filter_2d(arr: np.ndarray, k: int) -> np.ndarray:
    """Fast separable 2D max filter in pure NumPy (supports 2D or 3D HxWxC)."""
    pad = k // 2
    if arr.ndim == 2:
        p = np.pad(arr, ((0, 0), (pad, pad)), mode="edge")
        out = np.lib.stride_tricks.sliding_window_view(p, k, axis=1).max(axis=-1)
        p2 = np.pad(out, ((pad, pad), (0, 0)), mode="edge")
        return np.lib.stride_tricks.sliding_window_view(p2, k, axis=0).max(axis=-1)
    p = np.pad(arr, ((0, 0), (pad, pad), (0, 0)), mode="edge")
    out = np.lib.stride_tricks.sliding_window_view(p, k, axis=1).max(axis=-1)
    p2 = np.pad(out, ((pad, pad), (0, 0), (0, 0)), mode="edge")
    return np.lib.stride_tricks.sliding_window_view(p2, k, axis=0).max(axis=-1)


def _np_min_filter_2d(arr: np.ndarray, k: int) -> np.ndarray:
    """Fast separable 2D min filter in pure NumPy (supports 2D or 3D HxWxC)."""
    pad = k // 2
    if arr.ndim == 2:
        p = np.pad(arr, ((0, 0), (pad, pad)), mode="edge")
        out = np.lib.stride_tricks.sliding_window_view(p, k, axis=1).min(axis=-1)
        p2 = np.pad(out, ((pad, pad), (0, 0)), mode="edge")
        return np.lib.stride_tricks.sliding_window_view(p2, k, axis=0).min(axis=-1)
    p = np.pad(arr, ((0, 0), (pad, pad), (0, 0)), mode="edge")
    out = np.lib.stride_tricks.sliding_window_view(p, k, axis=1).min(axis=-1)
    p2 = np.pad(out, ((pad, pad), (0, 0), (0, 0)), mode="edge")
    return np.lib.stride_tricks.sliding_window_view(p2, k, axis=0).min(axis=-1)


def _morph_close_gray(gray_u8: np.ndarray, k: int = 15) -> np.ndarray:
    k = max(3, int(k) | 1)
    if cv2 is not None:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        return cv2.morphologyEx(gray_u8, cv2.MORPH_CLOSE, kernel)
    return _np_min_filter_2d(_np_max_filter_2d(gray_u8, k), k)


def _morph_close_rgb(arr_u8: np.ndarray, radius: int = 13) -> np.ndarray:
    """Estimate smooth ink-free paper illumination via downscaled morphological closing."""
    h, w, _ = arr_u8.shape
    scale = min(1.0, 420.0 / max(h, w))
    sw, sh = max(32, int(round(w * scale))), max(32, int(round(h * scale)))
    k = max(9, int(round(radius * 2 + 1)) | 1)
    if cv2 is not None:
        small = cv2.resize(arr_u8, (sw, sh), interpolation=cv2.INTER_AREA)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        closed = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
        blur_k = max(5, (k // 2) | 1)
        closed = cv2.GaussianBlur(closed, (blur_k, blur_k), 0)
        return cv2.resize(closed, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    small_pil = Image.fromarray(arr_u8, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR)
    small_arr = np.asarray(small_pil, dtype=np.uint8)
    closed_arr = _np_min_filter_2d(_np_max_filter_2d(small_arr, k), k)
    closed_pil = Image.fromarray(closed_arr, mode="RGB").filter(
        ImageFilter.GaussianBlur(radius=max(2.0, k / 5.0))
    )
    return np.asarray(closed_pil.resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)


def detect_clean_scan(img: Image.Image) -> tuple[bool, dict[str, float]]:
    """Return (is_clean_scan, metrics).

    A clean scan has a dominant near-white, low-saturation paper background
    (high median/80th-percentile luminance and uniform brightness across quadrants).
    """
    small = img.convert("RGB")
    small.thumbnail((400, 400), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    chroma = arr.max(axis=2) - arr.min(axis=2)

    p50 = float(np.percentile(lum, 50))
    p80 = float(np.percentile(lum, 80))
    white_bg_ratio = float(np.mean((lum >= 235.0) & (chroma <= 22.0)))
    h, w = lum.shape
    quads = [
        float(np.percentile(lum[: max(1, h // 2), : max(1, w // 2)], 80)),
        float(np.percentile(lum[: max(1, h // 2), w // 2 :], 80)),
        float(np.percentile(lum[h // 2 :, : max(1, w // 2)], 80)),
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


def classify_scan_input(
    img: Image.Image,
    source_path: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Classify an image into ``clean``, ``photo`` (paper legal document), or ``original``.

    Separates warm-lit paper legal documents (uniform bright-paper chroma, negligible
    non-red colorful area after white balance) from mailing/envelope/parcel/scene/ID
    photographs and colorful digital UI screenshots.
    """
    small = img.convert("RGB")
    small.thumbnail((480, 480), Image.Resampling.BILINEAR)
    arr_u8 = np.asarray(small, dtype=np.uint8)
    arr = arr_u8.astype(np.float32)
    h, w, _ = arr.shape
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    chroma = arr.max(axis=2) - arr.min(axis=2)

    p50 = float(np.percentile(lum, 50))
    p80 = float(np.percentile(lum, 80))
    white_bg_ratio = float(np.mean((lum >= 235.0) & (chroma <= 22.0)))
    quads = [
        float(np.percentile(lum[: max(1, h // 2), : max(1, w // 2)], 80)),
        float(np.percentile(lum[: max(1, h // 2), w // 2 :], 80)),
        float(np.percentile(lum[h // 2 :, : max(1, w // 2)], 80)),
        float(np.percentile(lum[h // 2 :, w // 2 :], 80)),
    ]
    quad_spread = max(quads) - min(quads)

    if h > 2 and w > 2:
        dx = np.abs(arr[:, 1:, :] - arr[:, :-1, :]).max(axis=2)
        dy = np.abs(arr[1:, :, :] - arr[:-1, :, :]).max(axis=2)
        flat_ratio = float(np.mean((dx[:-1, :] <= 1.0) & (dy[:, :-1] <= 1.0)))
    else:
        flat_ratio = 1.0
    pure_white_ratio = float(np.mean((lum >= 248.0) & (chroma <= 8.0)))

    cy0, cy1 = int(h * 0.15), max(int(h * 0.15) + 1, int(h * 0.85))
    cx0, cx1 = int(w * 0.15), max(int(w * 0.15) + 1, int(w * 0.85))
    center = arr[cy0:cy1, cx0:cx1]
    c_lum = lum[cy0:cy1, cx0:cx1]
    bg_mask = c_lum >= np.percentile(c_lum, 50)
    ref_rgb = np.median(center[bg_mask], axis=0)
    ref_lum = float(0.299 * ref_rgb[0] + 0.587 * ref_rgb[1] + 0.114 * ref_rgb[2])

    lab = _rgb_to_lab_cv_scale(arr_u8)
    c_lab = lab[cy0:cy1, cx0:cx1]
    ab_std = float(np.hypot(np.std(c_lab[bg_mask, 1]), np.std(c_lab[bg_mask, 2])))
    L_std = float(np.std(c_lab[bg_mask, 0]))

    wb_c = np.clip(center / np.maximum(ref_rgb, 30.0) * 240.0, 0.0, 255.0)
    wb_chroma = wb_c.max(axis=2) - wb_c.min(axis=2)
    wb_redness = wb_c[:, :, 0] - np.maximum(wb_c[:, :, 1], wb_c[:, :, 2])
    center_non_red_color = float(np.mean((wb_chroma >= 28.0) & (wb_redness <= 22.0)))

    c_gray = np.clip(c_lum, 0, 255).astype(np.uint8)
    bg_est = _morph_close_gray(c_gray, k=15).astype(np.float32)
    bg_grad = float(
        (np.abs(np.diff(bg_est, axis=1)).mean() if bg_est.shape[1] > 1 else 0.0)
        + (np.abs(np.diff(bg_est, axis=0)).mean() if bg_est.shape[0] > 1 else 0.0)
    )

    is_clean = white_bg_ratio >= 0.72 and p50 >= 235.0 and p80 >= 244.0 and quad_spread <= 14.0
    is_digital_screen = (
        (pure_white_ratio >= 0.42 and flat_ratio >= 0.45 and L_std <= 5.5 and ref_lum >= 242.0)
        or (white_bg_ratio >= 0.60 and flat_ratio >= 0.65 and ref_lum >= 242.0)
    )

    name_hint = ""
    if source_path is not None:
        stem = source_path.name
        if NON_DOC_NAME_RE.search(stem) and not DOC_NAME_RE.search(stem):
            name_hint = "non_doc_name"

    is_real_photo = (
        ab_std >= 4.8
        or center_non_red_color >= 0.06
        or L_std >= 14.0
        or bg_grad >= 1.45
        or ref_lum < 120.0
    )

    if is_clean:
        kind = "clean"
    elif is_digital_screen:
        kind = "original"
    elif name_hint == "non_doc_name":
        kind = "original"
    elif is_real_photo:
        kind = "original"
    else:
        kind = "photo"

    return kind, {
        "p50_lum": round(p50, 1),
        "p80_lum": round(p80, 1),
        "white_bg_ratio": round(white_bg_ratio, 3),
        "quad_spread": round(quad_spread, 1),
        "ab_std": round(ab_std, 2),
        "L_std": round(L_std, 2),
        "center_non_red_color": round(center_non_red_color, 3),
        "bg_grad": round(bg_grad, 2),
        "flat_ratio": round(flat_ratio, 3),
        "is_clean_scan": is_clean,
        "is_digital_screen": is_digital_screen,
        "name_hint": name_hint,
    }


def _theil_sen_line(u: np.ndarray, v: np.ndarray) -> tuple[float, float]:
    """Robust line fit v = m * u + c via pairwise median slope (Theil-Sen)."""
    n = len(u)
    if n < 2:
        return 0.0, float(np.median(v)) if n else 0.0
    du = u[:, None] - u[None, :]
    dv = v[:, None] - v[None, :]
    mask = np.triu(np.abs(du) >= 2.0, k=1)
    if not np.any(mask):
        return 0.0, float(np.median(v))
    slopes = dv[mask] / du[mask]
    m = float(np.median(slopes))
    c = float(np.median(v - m * u))
    return m, c


def _intersect_hv(m_h: float, c_h: float, m_v: float, c_v: float) -> tuple[float, float] | None:
    """Intersect horizontal line y = m_h*x + c_h and vertical line x = m_v*y + c_v."""
    denom = 1.0 - m_h * m_v
    if abs(denom) < 1e-6:
        return None
    x = (m_v * c_h + c_v) / denom
    y = m_h * x + c_h
    return x, y


def _detect_side_border(
    lab_oriented: np.ndarray,
    paper_a: float,
    paper_b: float,
    paper_ab_std: float,
    *,
    max_depth_frac: float = 0.22,
    n_slices: int = 24,
) -> tuple[bool, list[tuple[float, float]]]:
    """Detect frame-attached desk/kraft border along row 0 going inward on ``lab_oriented``.

    Uses 75th-percentile row luminance so black printed text strokes on white paper
    are never mistaken for dark desk borders, while genuine wooden/black desks and
    kraft folders exhibit a crisp physical luminance or chromatic step at the sheet edge.
    """
    H, W, _ = lab_oriented.shape
    max_d = max(12, int(round(H * max_depth_frac)))
    win_in = max(14, int(round(H * 0.035)))
    if max_d + win_in >= H - 4:
        return False, []

    u_start = int(W * 0.08)
    u_end = int(W * 0.92)
    edges = np.linspace(u_start, u_end, n_slices + 1, dtype=int)
    ab_chroma_thresh = max(8.5, 4.0 * paper_ab_std)
    ab_paper_thresh = max(7.2, 3.2 * paper_ab_std)

    detected: list[tuple[float, float]] = []
    for i in range(n_slices):
        x0, x1 = int(edges[i]), int(edges[i + 1])
        if x1 <= x0 + 1:
            continue
        strip = lab_oriented[: max_d + win_in, x0:x1, :]
        L_prof = np.percentile(strip[:, :, 0], 75, axis=1)
        a_prof = np.median(strip[:, :, 1], axis=1)
        b_prof = np.median(strip[:, :, 2], axis=1)
        dab_prof = np.hypot(a_prof - paper_a, b_prof - paper_b)

        outer_L0 = float(np.median(L_prof[: min(4, max_d)]))
        outer_dab0 = float(np.median(dab_prof[: min(4, max_d)]))
        in_ref_L = float(np.percentile(L_prof[max_d : max_d + win_in], 70))
        if outer_dab0 < ab_chroma_thresh and (in_ref_L - outer_L0) < 22.0 and outer_L0 >= 100.0:
            continue

        found_d: float | None = None
        for d in range(3, max_d):
            in_L = float(np.median(L_prof[d + 2 : d + 2 + win_in]))
            in_dab = float(np.median(dab_prof[d + 2 : d + 2 + win_in]))
            if in_L < 100.0 or in_dab > ab_paper_thresh:
                continue
            out_win_start = max(0, d - min(d, 10))
            out_L = float(np.median(L_prof[out_win_start:d]))
            out_dab = float(np.median(dab_prof[out_win_start:d]))
            band_non_paper = (
                (dab_prof[:d] >= ab_chroma_thresh)
                | ((in_L - L_prof[:d]) >= 24.0)
                | (L_prof[:d] < 95.0)
            )
            if float(np.mean(band_non_paper)) < 0.72:
                continue
            step_L = in_L - out_L
            step_dab = out_dab - in_dab
            if (
                (step_L >= 26.0 or step_dab >= 7.0)
                and (L_prof[d] >= in_L - 18.0)
                and (dab_prof[d] <= ab_paper_thresh + 1.5)
            ):
                found_d = float(d)
                break
        if found_d is not None:
            detected.append((0.5 * (x0 + x1), found_d))

    has_border = len(detected) >= max(5, int(round(n_slices * 0.35)))
    return has_border, detected


def _pillow_perspective_coeffs(dst_pts: np.ndarray, src_pts: np.ndarray) -> tuple[float, ...] | None:
    """Solve 8 perspective transform coefficients mapping output dst_pts -> input src_pts."""
    rows: list[list[float]] = []
    rhs: list[float] = []
    for (x, y), (X, Y) in zip(dst_pts, src_pts):
        x, y, X, Y = float(x), float(y), float(X), float(Y)
        rows.append([x, y, 1.0, 0.0, 0.0, 0.0, -X * x, -X * y])
        rhs.append(X)
        rows.append([0.0, 0.0, 0.0, x, y, 1.0, -Y * x, -Y * y])
        rhs.append(Y)
    try:
        sol = np.linalg.solve(np.asarray(rows, dtype=np.float64), np.asarray(rhs, dtype=np.float64))
    except np.linalg.LinAlgError:
        return None
    if not np.all(np.isfinite(sol)):
        return None
    return tuple(float(v) for v in sol)


def trim_and_rectify_paper(img: Image.Image) -> tuple[Image.Image, dict[str, Any]]:
    """Trim frame-attached desk/kraft borders & rectify perspective without clipping text."""
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    H, W, _ = arr.shape
    if H < 120 or W < 120:
        return img, {"rectified": False}
    scale = min(1.0, 640.0 / max(H, W))
    sw, sh = max(64, int(round(W * scale))), max(64, int(round(H * scale)))
    if cv2 is not None:
        small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)
    else:
        small = np.asarray(img.convert("RGB").resize((sw, sh), Image.Resampling.BILINEAR), dtype=np.uint8)

    lab = _rgb_to_lab_cv_scale(small)
    cy0, cy1, cx0, cx1 = int(sh * 0.20), int(sh * 0.80), int(sw * 0.20), int(sw * 0.80)
    c_lab = lab[cy0:cy1, cx0:cx1]
    p_mask = c_lab[:, :, 0] >= np.percentile(c_lab[:, :, 0], 45)
    paper_a = float(np.median(c_lab[p_mask, 1]))
    paper_b = float(np.median(c_lab[p_mask, 2]))
    paper_ab_std = max(1.8, float(np.hypot(np.std(c_lab[p_mask, 1]), np.std(c_lab[p_mask, 2]))))

    inset = max(4.0, min(sw, sh) * 0.010)

    has_top, pts_top = _detect_side_border(lab, paper_a, paper_b, paper_ab_std)
    has_bot, pts_bot_f = _detect_side_border(lab[::-1, :, :], paper_a, paper_b, paper_ab_std)
    has_left, pts_left = _detect_side_border(np.transpose(lab, (1, 0, 2)), paper_a, paper_b, paper_ab_std)
    has_right, pts_right_f = _detect_side_border(
        np.transpose(lab, (1, 0, 2))[::-1, :, :], paper_a, paper_b, paper_ab_std
    )

    if not (has_top or has_bot or has_left or has_right):
        return img, {"rectified": False}

    def _fit_edge(
        has_b: bool,
        pts: list[tuple[float, float]],
        flipped: bool,
        limit: float,
        sign: float,
    ) -> tuple[float, float, bool]:
        if not has_b:
            return 0.0, limit, False
        u = np.array([p[0] for p in pts], dtype=np.float32)
        d = np.array([p[1] for p in pts], dtype=np.float32)
        v = (limit - d) if flipped else d
        m, c = _theil_sen_line(u, v)
        if abs(math.degrees(math.atan(m))) > 10.0:
            m = 0.0
            c = float(np.median(v))
        c += sign * inset
        return m, c, True

    m_top, c_top, has_top = _fit_edge(has_top, pts_top, False, 0.0, +1.0)
    m_bot, c_bot, has_bot = _fit_edge(has_bot, pts_bot_f, True, float(sh - 1), -1.0)
    m_left, c_left, has_left = _fit_edge(has_left, pts_left, False, 0.0, +1.0)
    m_right, c_right, has_right = _fit_edge(has_right, pts_right_f, True, float(sw - 1), -1.0)

    tl = _intersect_hv(m_top, c_top, m_left, c_left)
    tr = _intersect_hv(m_top, c_top, m_right, c_right)
    br = _intersect_hv(m_bot, c_bot, m_right, c_right)
    bl = _intersect_hv(m_bot, c_bot, m_left, c_left)
    if any(p is None for p in (tl, tr, br, bl)):
        return img, {"rectified": False}

    quad_full = np.array([tl, tr, br, bl], dtype=np.float32) / scale
    w_top = float(np.linalg.norm(quad_full[1] - quad_full[0]))
    w_bot = float(np.linalg.norm(quad_full[2] - quad_full[3]))
    h_left = float(np.linalg.norm(quad_full[3] - quad_full[0]))
    h_right = float(np.linalg.norm(quad_full[2] - quad_full[1]))
    out_w = int(round(max(w_top, w_bot)))
    out_h = int(round(max(h_left, h_right)))
    if out_w < W * 0.65 or out_h < H * 0.65 or out_w > W * 1.12 or out_h > H * 1.12:
        return img, {"rectified": False, "reason": "bad_quad_size"}

    dst = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype=np.float32)
    if cv2 is not None:
        M = cv2.getPerspectiveTransform(quad_full, dst)
        warped = cv2.warpPerspective(arr, M, (out_w, out_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        out_img = Image.fromarray(warped, mode="RGB")
        method = "perspective"
    else:
        # Preserve the full detected paper quadrilateral via Pillow's projective transform
        # (with edge-replicated padding so corner sampling never introduces dark borders).
        pad = 4
        padded = np.pad(arr, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
        coeffs = _pillow_perspective_coeffs(dst, quad_full + float(pad))
        if coeffs is None:
            return img, {"rectified": False, "reason": "singular_quad"}
        out_img = Image.fromarray(padded, mode="RGB").transform(
            (out_w, out_h),
            Image.Transform.PERSPECTIVE,
            coeffs,
            resample=Image.Resampling.BICUBIC,
        )
        method = "pillow_perspective"

    return out_img, {
        "rectified": True,
        "method": method,
        "edges": {"top": has_top, "bot": has_bot, "left": has_left, "right": has_right},
        "crop_size": [out_img.width, out_img.height],
    }


def estimate_skew_angle(img: Image.Image, *, max_angle: float = 5.0) -> float:
    """Estimate small document skew angle in PIL ``rotate()`` sign convention (CCW positive).

    Uses morphological-closing local ink extraction so illumination gradients never hide
    text lines, and scores candidate angles directly with ``PIL.Image.rotate``.
    Returns 0.0 when confidence is low or skew is negligible (< 0.30 deg).
    """
    gray_pil = img.convert("L")
    w, h = gray_pil.size
    if w < 64 or h < 64:
        return 0.0
    scale = min(1.0, 640.0 / max(h, w))
    sw, sh = max(64, int(round(w * scale))), max(64, int(round(h * scale)))
    small = np.asarray(gray_pil.resize((sw, sh), Image.Resampling.BILINEAR), dtype=np.uint8)
    crop = small[int(sh * 0.08) : int(sh * 0.92), int(sw * 0.08) : int(sw * 0.92)]
    bg = _morph_close_gray(crop, k=17)
    ink = ((bg.astype(np.int16) - crop.astype(np.int16)) >= 22).astype(np.uint8) * 255
    density = float(np.mean(ink > 0))
    if density < 0.008 or density > 0.45:
        return 0.0

    ink_img = Image.fromarray(ink, mode="L")

    def _score(angle: float) -> float:
        rot = ink_img.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        proj = np.asarray(rot, dtype=np.float32).sum(axis=1)
        return float(np.var(proj))

    base_score = _score(0.0)
    best_angle = 0.0
    best_score = base_score
    for i in range(-10, 11):
        ang = i * (max_angle / 10.0)
        sc = _score(ang)
        if sc > best_score:
            best_score = sc
            best_angle = ang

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

    if abs(fine_best) < 0.30 or fine_score < base_score * 1.03:
        return 0.0
    return round(fine_best, 2)


def enhance_document_scan(img: Image.Image) -> Image.Image:
    """Flatbed-grade paper document enhancement preserving red seals, blue ink & color codes.

    - Halo-free morphological-closing illumination normalization removes yellow/grey casts
      and heavy hand/phone shadows without lifting ink strokes.
    - Color masks are evaluated ONLY after white-balancing so warm tungsten light never
      tints white paper pink.
    - Neutral pixels map via adaptive black point + smooth gamma onto pure white (#FFFFFF)
      with crisp, readable black Songti strokes (no harsh binarization).
    """
    rgb = img.convert("RGB")
    arr_u8 = np.asarray(rgb, dtype=np.uint8)
    arr = arr_u8.astype(np.float32)

    bg = _morph_close_rgb(arr_u8, radius=13)
    bg = np.maximum(bg, 45.0)
    norm = np.clip((arr / bg) * 255.0, 0.0, 255.0)

    nr, ng, nb = norm[:, :, 0], norm[:, :, 1], norm[:, :, 2]
    norm_lum = 0.299 * nr + 0.587 * ng + 0.114 * nb
    norm_chroma = norm.max(axis=2) - norm.min(axis=2)

    # Evaluate color masks strictly on white-balanced `norm` so warm tungsten lighting never tints paper pink
    norm_redness = nr - np.maximum(ng, nb)
    red_mask = (
        np.clip((norm_redness - 20.0) / 30.0, 0.0, 1.0)
        * np.clip((246.0 - norm_lum) / 18.0, 0.0, 1.0)
    )
    other_color_mask = (
        np.clip((norm_chroma - 26.0) / 34.0, 0.0, 1.0)
        * np.clip((240.0 - norm_lum) / 24.0, 0.0, 1.0)
    )
    color_mask = np.maximum(red_mask, other_color_mask)

    ink_candidates = norm_lum[(norm_lum < 185.0) & (color_mask < 0.25)]
    if ink_candidates.size >= 200:
        ink_p10 = float(np.percentile(ink_candidates, 10))
        black_pt = float(np.clip(ink_p10 * 0.70, 20.0, 88.0))
    else:
        black_pt = 40.0
    white_pt = 232.0
    t = np.clip((norm_lum - black_pt) / max(40.0, white_pt - black_pt), 0.0, 1.0)
    neutral_out = np.power(t, 1.38) * 255.0
    neutral_out = np.where(neutral_out >= 244.0, 255.0, neutral_out)
    neutral_rgb = np.stack([neutral_out, neutral_out, neutral_out], axis=2)

    col_t = np.clip((norm - 12.0) * (255.0 / (240.0 - 12.0)), 0.0, 255.0)
    red_vivid = col_t.copy()
    red_vivid[:, :, 0] = np.clip(red_vivid[:, :, 0] * 1.04, 0.0, 255.0)
    red_vivid[:, :, 1] = np.clip(red_vivid[:, :, 1] * 0.85, 0.0, 255.0)
    red_vivid[:, :, 2] = np.clip(red_vivid[:, :, 2] * 0.85, 0.0, 255.0)
    r_m = red_mask[:, :, None]
    color_rgb = col_t * (1.0 - r_m) + red_vivid * r_m

    c_m = color_mask[:, :, None]
    blended = np.clip(neutral_rgb * (1.0 - c_m) + color_rgb * c_m, 0, 255).astype(np.uint8)

    out = Image.fromarray(blended, mode="RGB")
    return out.filter(ImageFilter.UnsharpMask(radius=0.9, percent=50, threshold=5))


def enhance_photo_preserve_red_seal(img: Image.Image) -> Image.Image:
    """Backward-compatible alias for :func:`enhance_document_scan`."""
    return enhance_document_scan(img)


def _cap_long_edge(img: Image.Image, max_long_edge: int) -> Image.Image:
    if max_long_edge <= 0:
        return img
    w, h = img.size
    long_edge = max(w, h)
    if long_edge <= max_long_edge:
        return img
    scale = max_long_edge / float(long_edge)
    return img.resize(
        (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
        Image.Resampling.LANCZOS,
    )


def process_scan_image(
    path: Path,
    *,
    mode: str = "auto",
    deskew: bool = True,
    crop: bool = True,
    max_long_edge: int = 2400,
) -> tuple[Image.Image, dict[str, Any]]:
    """Load, EXIF-orient, classify, and process one document scan or evidence photo."""
    with Image.open(path) as raw:
        img = ImageOps.exif_transpose(raw).convert("RGB")

    detected_kind, metrics = classify_scan_input(img, source_path=path)
    is_clean = bool(metrics["is_clean_scan"])

    normalized_mode = "photo" if mode == "document" else mode
    if normalized_mode == "auto":
        applied_mode = detected_kind
    elif normalized_mode in {"clean", "photo", "original"}:
        applied_mode = normalized_mode
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    angle = 0.0
    crop_info: dict[str, Any] = {"rectified": False}

    if applied_mode == "original":
        # Preserve original photographic colors, contrast, and framing verbatim
        img = _cap_long_edge(img, max_long_edge)
    elif applied_mode == "clean":
        img = _cap_long_edge(img, max_long_edge)
        if deskew and not metrics.get("is_digital_screen"):
            angle = estimate_skew_angle(img)
            if abs(angle) >= 0.30:
                img = img.rotate(
                    angle,
                    resample=Image.Resampling.BICUBIC,
                    expand=True,
                    fillcolor=(255, 255, 255),
                )
                img = _cap_long_edge(img, max_long_edge)
    else:
        # Mobile paper-document photo: trim desk borders -> cap size -> whiten -> deskew
        if crop:
            img, crop_info = trim_and_rectify_paper(img)
        img = _cap_long_edge(img, max_long_edge)
        img = enhance_document_scan(img)
        if deskew:
            angle = estimate_skew_angle(img)
            if abs(angle) >= 0.30:
                img = img.rotate(
                    angle,
                    resample=Image.Resampling.BICUBIC,
                    expand=True,
                    fillcolor=(255, 255, 255),
                )
                img = _cap_long_edge(img, max_long_edge)
        if (crop_info.get("rectified") or abs(angle) >= 0.30) and min(img.size) >= 64:
            arr_u = np.asarray(img).copy()
            arr_u[:3, :] = 255
            arr_u[-3:, :] = 255
            arr_u[:, :3] = 255
            arr_u[:, -3:] = 255
            img = Image.fromarray(arr_u, mode="RGB")

    info = {
        "source": str(path),
        "detected_clean_scan": is_clean,
        "detected_kind": detected_kind,
        "applied_mode": applied_mode,
        "crop": crop_info,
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
    crop: bool = True,
    jpeg_quality: int = 92,
    margin_pt: float | None = None,
    max_long_edge: int = 2400,
) -> dict[str, Any]:
    """Convert one or more document scans or evidence photos into a crisp A4 PDF."""
    output.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page_infos: list[dict[str, Any]] = []

    for src in inputs:
        img, info = process_scan_image(
            src,
            mode=mode,
            deskew=deskew,
            crop=crop,
            max_long_edge=max_long_edge,
        )
        page_infos.append(info)

        landscape = img.width > img.height * 1.15
        pw = A4_HEIGHT_PT if landscape else A4_WIDTH_PT
        ph = A4_WIDTH_PT if landscape else A4_HEIGHT_PT
        page = doc.new_page(width=pw, height=ph)

        effective_margin = (
            float(margin_pt)
            if margin_pt is not None
            else (DEFAULT_ORIGINAL_MARGIN_PT if info["applied_mode"] == "original" else DEFAULT_SCAN_MARGIN_PT)
        )
        avail_w = max(100.0, pw - 2.0 * effective_margin)
        avail_h = max(100.0, ph - 2.0 * effective_margin)
        scale = min(avail_w / float(img.width), avail_h / float(img.height))
        draw_w = img.width * scale
        draw_h = img.height * scale
        x0 = (pw - draw_w) / 2.0
        y0 = (ph - draw_h) / 2.0

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(75, min(96, int(jpeg_quality))), subsampling=0, optimize=True)
        page.insert_image(fitz.Rect(x0, y0, x0 + draw_w, y0 + draw_h), stream=buf.getvalue())

    sources = [hashlib.sha256(src.read_bytes()).hexdigest() for src in inputs]
    subject = (
        "扫描增强副本"
        if any(p["applied_mode"] == "photo" for p in page_infos)
        else "原图整理副本"
    )
    doc.set_metadata({"subject": subject, "keywords": "evidence-copy " + " ".join(sources)})
    doc.save(str(output), garbage=4, deflate=True)
    n_pages = len(doc)
    doc.close()
    size_kb = round(output.stat().st_size / 1024.0, 1)
    return {
        "ok": True,
        "output": str(output),
        "is_copy": True,
        "source_hashes": sources,
        "pages": n_pages,
        "size_kb": size_kb,
        "jpeg_quality": jpeg_quality,
        "details": page_infos,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="High-fidelity legal document scan & evidence photo to A4 PDF processor"
    )
    ap.add_argument("--input", "-i", action="append", required=True, help="Input scan/photo path (repeatable)")
    ap.add_argument("--output", "-o", required=True, help="Output A4 PDF path")
    ap.add_argument(
        "--mode",
        choices=["auto", "clean", "photo", "document", "original"],
        default="auto",
        help="auto (default), original (keep mailing/physical/screenshot colors), document/photo (scan enhance), clean",
    )
    ap.add_argument("--no-deskew", action="store_true", help="Disable automatic small-angle deskew")
    ap.add_argument("--no-crop", action="store_true", help="Disable automatic desk/folder border trimming")
    ap.add_argument("--quality", type=int, default=92, help="JPEG quality (75-96, default 92, 4:4:4 subsampling)")
    ap.add_argument(
        "--margin",
        type=float,
        default=None,
        help="A4 page margin in points (default: 12pt for document scans, 22pt for original photos)",
    )
    ap.add_argument("--max-long-edge", type=int, default=2400, help="Max pixel long edge (default 2400)")
    args = ap.parse_args(argv)

    res = build_a4_pdf(
        [Path(p).expanduser() for p in args.input],
        Path(args.output).expanduser(),
        mode=args.mode,
        deskew=not args.no_deskew,
        crop=not args.no_crop,
        jpeg_quality=args.quality,
        margin_pt=args.margin,
        max_long_edge=args.max_long_edge,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
