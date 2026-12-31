#!/usr/bin/env python3
"""Unit tests for scripts/pdf_img_convert.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import pdf_img_convert as pic  # noqa: E402


def _make_sample_image(path: Path, size: tuple[int, int] = (600, 800), color: tuple[int, int, int] = (240, 245, 255)) -> Path:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    for y in range(20, size[1] - 20, 30):
        draw.rectangle([20, y, size[0] - 20, y + 10], fill=(30, 80, 160))
    draw.ellipse([size[0] - 130, size[1] - 130, size[0] - 40, size[1] - 40], outline=(210, 30, 30), width=5)
    img.save(path, format="PNG")
    return path


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, bool(cond), detail))
        tag = "PASS" if cond else "FAIL"
        print(f"[{tag}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        img1 = _make_sample_image(tmp / "page_1.png", (600, 800))
        img2 = _make_sample_image(tmp / "page_2.png", (800, 500), (250, 248, 240))

        # 1. img2pdf creates valid 2-page A4 PDF with landscape auto-orientation
        pdf_out = tmp / "combined.pdf"
        res_i2p = pic.images_to_pdf([img1, img2], output_pdf=pdf_out, page_size="a4", max_mb=2.0)
        check(
            "PIC-1 多图转A4 PDF支持横竖页自适应且受max-mb控体积",
            res_i2p["ok"] is True
            and res_i2p["page_count"] == 2
            and pdf_out.is_file()
            and res_i2p["size_bytes"] <= 2 * 1024 * 1024,
            f"pages={res_i2p['page_count']} bytes={res_i2p['size_bytes']}",
        )

        # 2. pdf2img exports JPG pages under strict per-image size cap
        out_dir = tmp / "jpg_out"
        res_p2i = pic.pdf_to_images(pdf_out, out_dir=out_dir, fmt="jpg", dpi=150, max_mb=0.15)
        all_under = all(f["size_bytes"] <= int(0.15 * 1024 * 1024) for f in res_p2i["files"])
        check(
            "PIC-2 PDF转JPG支持单张严格体积上限(0.15MB)自动降质/缩放",
            res_p2i["ok"] is True
            and res_p2i["page_count"] == 2
            and all_under
            and all(Path(f["path"]).is_file() for f in res_p2i["files"]),
            f"sizes={[f['size_bytes'] for f in res_p2i['files']]}",
        )

        # 3. pdf2img supports page range selection and PNG lossless export
        png_dir = tmp / "png_out"
        res_png = pic.pdf_to_images(pdf_out, out_dir=png_dir, fmt="png", dpi=120, pages="2")
        check(
            "PIC-3 PDF转PNG支持按页码范围导出(pages='2')",
            res_png["ok"] is True
            and res_png["page_count"] == 1
            and res_png["files"][0]["page"] == 2
            and res_png["files"][0]["path"].endswith(".png"),
            f"files={res_png['files']}",
        )

        # 4. CLI --json roundtrip works cleanly
        cli_pdf = tmp / "cli_out.pdf"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "pdf_img_convert.py"),
                "img2pdf",
                "--input-dir",
                str(out_dir),
                "--output",
                str(cli_pdf),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        check(
            "PIC-4 CLI命令行 --input-dir 自然排序与 --json 输出闭环",
            payload["ok"] is True and payload["page_count"] == 2 and cli_pdf.is_file(),
            f"out={payload['output']} bytes={payload['size_bytes']}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nPDF_IMG_CONVERT SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
