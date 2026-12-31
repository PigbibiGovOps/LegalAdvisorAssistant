"""Private, content-addressed extraction shared by search and official intake."""
from functools import lru_cache
import hashlib
import io
import json
import math
import re
import time

import trusted_files as files
from trusted_runtime import private_dir

IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
PAGED = IMAGES | {".pdf"}
MIN_CONFIDENCE = .72
UNCLEAR = .55
_FACT = re.compile(r"[\d年月日元号]|[一二三四五六七八九十]{2,}")


@lru_cache(maxsize=1)
def engine():
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        from rapidocr import RapidOCR
    return RapidOCR()


def recognize(data):
    result = engine()(data)
    if isinstance(result, tuple):
        return [(str(r[1]), float(r[2])) for r in result[0] or ()]
    if result.txts is None:
        return []
    return [(t, float(s)) for t, s in zip(result.txts, result.scores, strict=True)]


def sidecar(digest, number):
    return private_dir() / "document-pages" / digest / f"{number}.json"


def judge(lines):
    """Clear scans score about 0.8 a line, so one weak line must not discard a page.
    A line nobody can read is left out, and the page is only unusable when that line could hold a date or a sum."""
    clear = [(t, s) for t, s in lines if s >= UNCLEAR]
    dim = [t for t, s in lines if s < UNCLEAR]
    size = sum(len(t) for t, _ in lines) or 1
    mean = sum(len(t) * s for t, s in clear) / (sum(len(t) for t, _ in clear) or 1)
    usable = mean >= MIN_CONFIDENCE and sum(map(len, dim)) <= .15 * size and not any(_FACT.search(t) for t in dim)
    return dict(text="\n".join(t for t, _ in clear), confidence=round(mean, 3), usable=bool(clear) and usable,
                lead="\n".join(t for t, _ in lines), done=True)


def saved_page(path, digest, number):
    try:
        saved = json.loads(files.read_text(path))
        if saved["page"] == number and saved["digest"] == digest and saved["done"]:
            return saved
    except (OSError, ValueError, KeyError, TypeError):
        pass


def read_page(digest, number, total, native, raster, until=None):
    """A page without any writing is done as well. Only a failed or postponed page is tried again."""
    path = sidecar(digest, number)
    if saved := saved_page(path, digest, number):
        return saved
    page = dict(page=number, pages=total, digest=digest, text=native, confidence=1.0, usable=True, done=True, method="text")
    if not native.strip() or "\ufffd" in native:
        page.update(method="ocr", text="", confidence=0.0, usable=False, done=False)
        if until and time.monotonic() > until:
            return page
        try:
            page.update(judge([(t, s) for t, s in recognize(raster()) if t.strip() and math.isfinite(s) and 0 <= s <= 1]))
        except Exception:
            return page
    try:
        files.write_json(path, page)
    except OSError:
        pass
    return page


def render(page):
    import pymupdf
    scale = min(3, 2400 / max(page.rect.width, page.rect.height))
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).tobytes("png")


def photo(image):
    from PIL import ImageOps
    copy = ImageOps.exif_transpose(image).convert("RGB")
    copy.thumbnail((2400, 2400))
    buffer = io.BytesIO()
    copy.save(buffer, "PNG")
    return buffer.getvalue()


def native_text(page):
    import pymupdf
    text = page.get_text()
    if len(text.strip()) < 32 and page.get_images():
        area = page.rect.get_area()
        if any(pymupdf.Rect(image["bbox"]).get_area() > .6 * area for image in page.get_image_info()):
            return ""
    return text


def batches(data, ext, step=60, until=None):
    digest = hashlib.sha256(data).hexdigest()
    step = max(1, step)
    if ext == ".pdf":
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            for start in range(0, len(doc), step):
                rows = []
                for i in range(start, min(start + step, len(doc))):
                    page = doc[i]
                    rows.append(read_page(digest, i + 1, len(doc), native_text(page), lambda: render(page), until))
                yield rows
    else:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            count = getattr(image, "n_frames", 1)
            for i in range(count):
                image.seek(i)
                yield [read_page(digest, i + 1, count, "", lambda: photo(image), until)]


def extract(data, ext, step, report, until=None):
    parts = []
    report.update(pages=0, read=0, uncertain=[])
    try:
        for batch in batches(data, ext, step, until):
            for row in batch:
                report["pages"] = row["pages"]
                report["read"] += row["done"]
                words = row.get("lead", row["text"]).strip()
                if words:
                    parts.append(words)
                if words and not row["usable"]:
                    report["uncertain"].append(row["page"])
    except Exception:
        report["error"] = True
    report["complete"] = bool(report["pages"] and report["pages"] == report["read"] and not report.get("error"))
    return "\n".join(parts)


def official(data, ext, ocr):
    if not ocr:
        if ext != ".pdf":
            return [""]
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return [page.get_text() for page in doc]
    return [row["text"] if row["usable"] else ""
            for batch in batches(data, ext) for row in batch] or [""]


def index_status(db):
    import sqlite3
    if not db.is_file():
        return False
    try:
        with sqlite3.connect(str(db)) as conn:
            result = conn.execute("SELECT value FROM meta WHERE key='page_coverage'").fetchone()
        return bool(result and all(r["complete"] for r in json.loads(result[0]).values()))
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        return False
