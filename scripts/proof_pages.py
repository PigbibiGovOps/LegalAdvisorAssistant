"""Validate one-based page selections and compare saved pages with their sources."""
import hashlib
import re

import pymupdf as fitz


def selection(value, count):
    pages = []
    for part in value.split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", part)
        if not match:
            raise ValueError("请用页码或页码范围选择材料。")
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= count:
            raise ValueError(f"页码 {part} 不对，请在第1到第{count}页之间从小到大选择。")
        pages.extend(range(first, last + 1))
    if len(set(pages)) != len(pages):
        raise ValueError("选中的页码有重复，请核对。")
    return pages


def fingerprint(page):
    pix = page.get_pixmap()
    return (tuple(page.rect), page.get_text(), hashlib.sha256(pix.samples_mv).digest())


def verify(doc, expected):
    if len(doc) != len(expected):
        raise ValueError("合订本的总页数和选页不符。")
    for i, page in enumerate(doc):
        if fingerprint(page) != expected[i]:
            raise ValueError(f"合订本第{i + 1}页与选中的材料不符。")


def save_copy(doc, output, expected):
    from trusted_files import atomic_output
    doc.set_metadata({"subject": "证据副本", "keywords": "evidence-copy"})
    data = doc.tobytes(garbage=4, deflate=True)
    with fitz.open(stream=data, filetype="pdf") as saved:
        verify(saved, expected)
    with atomic_output(output) as stream:
        stream.write(data)
