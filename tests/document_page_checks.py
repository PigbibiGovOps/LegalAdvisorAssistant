import isolated_home  # noqa: F401
import hashlib
import json
import os
import sqlite3
from unittest.mock import Mock, patch

import pymupdf
from PIL import Image, ImageDraw

import case_search_index as index
import document_pages as pages
import enhance_scan_pdf
import intake_official_doc as official


def photos(folder, db, check):
    image = Image.new("RGB", (320, 420), "white")
    ImageDraw.Draw(image).text((30, 80), "SYNTHETIC NOTICE", fill="black")
    path = folder / "picture.jpg"
    image.save(path)
    image.save(folder / "original.png")
    pdf = folder / "scan.pdf"
    enhance_scan_pdf.build_a4_pdf([path], pdf, deskew=False)
    with pymupdf.open(pdf) as doc:
        check("Image-only PDF fixture has no text layer", not doc[0].get_text())
    words = "收到通知后请核对材料"
    ocr = Mock(return_value=([([], words, .97)], []))
    with patch.object(pages, "engine", return_value=ocr):
        result = index.update_index(folder, db)
        hits = index.search_index("核对材料", db_path=db)
        check("Three raster formats searchable by page content", result["complete"] and len(hits) == 3)
        for query in ("核对材料", "收到通知", "通知后"):
            answer = index.format_telegram_search_results(query, index.search_index(query, db_path=db), db)
            check("Search reports the words without internal paths or labels",
                  words in answer and "：" not in answer and "•" not in answer and str(folder) not in answer)
        check("Native image and PDF intake reuse OCR without repeating it",
              all(official.document_text([p]) == words for p in folder.iterdir()) and ocr.call_count == 3)
        side = pages.sidecar(hashlib.sha256(pdf.read_bytes()).hexdigest(), 1)
        info = json.loads(side.read_text())
        check("Private source-bound page and confidence", info["page"] == 1 and info["confidence"] == .97
              and info["text"] == words and side.stat().st_mode & 0o777 == 0o600)
        check("Identical sources skip recognition", index.update_index(folder, db)["indexed"] == 0)
        check("Legacy service restoration keeps its historical input", official.document_text([pdf], ocr=False) == "")


def coverage(folder, db, check):
    image = folder / "unclear.png"
    Image.new("RGB", (128, 128), "gray").save(image)
    with patch.object(pages, "recognize", side_effect=RuntimeError):
        result = index.update_index(folder, db)
        check("No OCR is incomplete, never a successful exhaustive search", not result["complete"]
              and not pages.index_status(db) and "没读全" in index.format_telegram_search_results("材料", [], db))
    with patch.object(pages, "recognize", return_value=[("样本待核", .31)]):
        result = index.update_index(folder, db)
        check("Failed page retried, uncertain text only a search lead",
              result["coverage"][str(image)]["uncertain"] == [1] and index.search_index("样本待核", db_path=db)
              and not official.document_text([image]))
    Image.new("RGB", (128, 128), "blue").save(image)
    with patch.object(pages, "recognize", return_value=[("新版材料", .98)]):
        index.update_index(folder, db)
        check("A different original cannot reuse old recognition",
              not index.search_index("样本待核", db_path=db) and official.document_text([image]) == "新版材料")


def clarity(folder, db, check):
    ordinary = [("示例县人民法院", .87), ("民事判决书", .70), ("判决如下", .78), ("可以在判决书送达之日起十五日内", .89), ("二〇二六年十二月", .79)]
    cases = [("Ordinary scores of a clear scan are enough", ordinary, True),
             ("A smudge without facts does not spoil the page", ordinary + [("※ノ", .3)], True),
             ("An unreadable line with a date does", ordinary + [("于1?月3日前", .4)], False),
             ("An unreadable line with a sum does", ordinary + [("支付9?00元", .5)], False),
             ("A mostly unreadable page is not used", [("认不出来的内容很多很多", .4), ("通知", .9)], False)]
    for n, (name, lines, usable) in enumerate(cases):
        image = folder / f"page{n}.png"
        Image.new("RGB", (128, 128 + n), "white").save(image)
        with patch.object(pages, "recognize", return_value=lines):
            check(name, bool(official.document_text([image])) == usable)
    empty = folder / "landscape.png"
    Image.new("RGB", (200, 90), "green").save(empty)
    with patch.object(pages, "recognize", return_value=[]) as ocr:
        first = index.update_index(folder, db)
        index.update_index(folder, db)
        check("A photo without writing is read once and leaves no warning", first["complete"] and ocr.call_count == 1
              and "没读全" not in index.format_telegram_search_results("材料", [], db))
    late = folder / "late.png"
    Image.new("RGB", (210, 90), "red").save(late)
    with patch.object(pages.time, "monotonic", side_effect=[0] + [9999] * 50), patch.object(pages, "recognize") as ocr:
        check("Recognition stops at its time limit", not index.update_index(folder, db)["complete"] and not ocr.called)
    with patch.object(pages, "recognize", return_value=[("后来读到的内容", .9)]):
        check("and goes on in the next run", index.update_index(folder, db)["complete"]
              and index.search_index("后来读到", db_path=db))


def long_pdf(folder, db, check):
    path = folder / "long.pdf"
    with pymupdf.open() as doc:
        for i in range(123):
            page = doc.new_page()
            page.insert_text((60, 50), ("x" * 60 + "\n") * 25 + f"pageword{i+1}end", fontsize=9)
        doc.save(path)
    with patch.object(pages, "recognize", side_effect=AssertionError) as ocr:
        result = index.update_index(folder, db, max_pdf_pages=8)
        check("Chunked indexing beyond both previous limits", result["coverage"][str(path)]["read"] == 123
              and not ocr.called and all(index.search_index(f"pageword{n}end", db_path=db) for n in (60, 61, 123)))
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM meta WHERE key='page_coverage'")
        conn.execute("UPDATE docs SET text='' WHERE path=?", (str(path),))
        conn.execute("DELETE FROM docs_fts WHERE path=?", (str(path),))
    check("Unchanged old index is upgraded", index.update_index(folder, db)["indexed"] > 0
          and index.search_index("pageword123end", db_path=db))
    check("Incremental cache retained", index.update_index(folder, db)["indexed"] == 0)


def run(root, check):
    folder = root / "documents"
    folder.mkdir()
    db = root / "search.db"
    with patch.dict(os.environ, LEGAL_CASES_DIR=str(folder)):
        photos(folder, db, check)
        coverage(folder, db, check)
        clarity(folder, db, check)
        long_pdf(folder, db, check)
