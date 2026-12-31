"""One local exhibit manifest for the pleading, its evidence list and PDF bundle."""
import hashlib
import unicodedata
from pathlib import Path
import re

import pleading_model as model
import trusted_files

CITE = re.compile(r"(?<!对方)(?<!被告)(?<!原告)证据(?:编号|第)?[：:]?(\d+)(?![\d年月日份项件张页])(?:号)?")
# "The defendant's exhibit 2" is not one of ours, however the sentence puts it.
OTHERS = re.compile(r"(?:对方|被告|原告|被申请人|被上诉人|第三人)[^，。；！？\n]{0,8}(?:(?:提交|提供|出示|举示|递交|举证|所举)[^，。；！？\n]{0,4}|的)$")
PAGE = re.compile(r"第?(\d+)(?:页?[-至到—–~～]第?(\d+))?页")
MARK = re.compile(r"\{\{证据(\d+)\}\}")
DESCRIPTION = re.compile(r"[《「](.*?)[》」]")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dates(value):
    return {model.iso(m) for m in model.DATE.finditer(model.compact(value))} - {""}


def source_pages(row, pdf):
    import proof_pages
    selected = row.get("source_pages")
    if selected is None:
        return list(range(1, len(pdf) + 1))
    if isinstance(selected, list):
        selected = ",".join(map(str, selected))
    return proof_pages.selection(str(selected), len(pdf))


class Contradiction(ValueError):
    """A citation or digest conflicts with a known attachment."""


def source_pdf(data):
    import pymupdf
    doc = pymupdf.open(stream=data)
    if doc.is_pdf:
        return doc
    with doc:
        return pymupdf.open(stream=doc.convert_to_pdf(), filetype="pdf")


def source_data(row, opener):
    with opener(Path(row["source"])) as stream:
        data = stream.read()
    if row.get("sha256") and sha(data) != row["sha256"]:
        raise Contradiction(f"证据{row['number']}的原文件已改变。")
    return data


def exhibit(row, base, start, opener):
    number = row.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("请核对证据编号。")
    path = (base / model.text(row.get("source"), "证据原文件")).absolute()
    data = source_data(dict(row, source=path), opener)
    with source_pdf(data) as pdf:
        pages = source_pages(row, pdf)
        texts = [pdf[p-1].get_text() for p in pages]
        days = [sorted(dates(t)) for t in texts]
        copy = (pdf.metadata.get("keywords") or "").startswith("evidence-copy")
    if not all(t.strip() for t in texts):
        model.note(f"证据{number}有页面读不到文字，请查看原图。")
    if not row.get("proves"):
        model.note(f"证据{number}还没写证明目的。")
    return dict(number=number, name=row.get("name") or path.stem,
                proves=row.get("proves") or "", source=str(path), sha256=sha(data),
                source_pages=pages, bundle_pages=list(range(start, start + len(pages))), dates=days,
                origin=row.get("origin") or "", kind="copy" if copy else row.get("kind", ""))


def exhibits(rows, base, opener=trusted_files.open_local):
    if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
        raise ValueError("请补上证据清单。")
    result, seen, start = [], set(), 1
    for raw in rows:
        row = exhibit(raw, base, start, opener)
        if row["number"] in seen:
            raise ValueError("证据编号有重复，请核对。")
        seen.add(row["number"])
        start += len(row["bundle_pages"])
        result.append(row)
    return result


def reference(row):
    pages = row["bundle_pages"]
    end = "" if len(pages) == 1 else f"至{pages[-1]}"
    return f"证据{row['number']}《{row['name']}》第{pages[0]}{end}页"


def listing(rows):
    result = []
    for row in rows:
        kind = {"original":"原件", "copy":"副本"}.get(row.get("kind"))
        origin = row.get("origin") and "来源为" + row["origin"]
        purpose = row.get("proves") and "证明" + row["proves"]
        result.append("，".join(filter(None, [reference(row), kind, origin, purpose])) + "。")
    return result


def render_refs(value, refs):
    if isinstance(value, str):
        def replace(match):
            if match[1] not in refs:
                raise ValueError(f"清单里没有证据{match[1]}。")
            return refs[match[1]]
        return MARK.sub(replace, value)
    if isinstance(value, list):
        return [render_refs(v, refs) for v in value]
    if isinstance(value, dict):
        return {k:render_refs(v, refs) for k,v in value.items()}
    return value


def prepare(spec, base):
    if not isinstance(spec, dict):
        raise ValueError("请填写文书类型和正文。")
    if not spec.get("manifest"):
        data = {k:v for k,v in spec.items() if k != "manifest"}
        numbers = {n for v in model.strings(data) for n in MARK.findall(v)}
        if numbers:
            model.note("未附清单，请核对文中的证据编号。")
            data = render_refs(data, {n:"证据" + n for n in numbers})
        return data, None
    data = dict(spec)
    rows = exhibits(data.pop("manifest"), base)
    refs = {str(r["number"]):reference(r) for r in rows}
    data = render_refs(data, refs)
    evidence = listing(rows)
    if model.short_form(data):
        prior = data.get("evidence") or []
        data["evidence"] = ([prior] if isinstance(prior, str) else prior) + evidence
    elif data.get("mode", "tabular") != "tabular":
        data.setdefault("post_blocks", []).append(dict(heading="证据目录", paragraphs=evidence))
    else:
        data.setdefault("sections", []).append(dict(header="证据目录", rows=[dict(span=2, lines=evidence)]))
    return data, {"exhibits": rows, "document": data}


def check_citation(detail, row):
    # Numbers in the same sentence may be dates, quantities or pages of
    # another document. Only bind pages directly following this reference.
    detail = DESCRIPTION.sub("", detail, count=1) if DESCRIPTION.match(detail) else detail
    detail = detail.lstrip("，,：:（(")
    pages = row.get("bundle_pages", [])
    if not pages:
        return
    for part in re.split("[、,，]", detail):
        match = PAGE.match(part)
        if not match:
            break
        a, b = int(match[1]), int(match[2] or match[1])
        if a > b or b > len(pages) and b not in pages:
            raise Contradiction(f"证据{row['number']}的{match[0]}超出了所附页码范围。")
        if match.end() != len(part):
            break


def reconcile(text, rows):
    if not rows:
        return
    indexed = {r["number"]:r for r in rows}
    text = model.compact(unicodedata.normalize("NFKC", text)).replace("**", "")
    text = re.sub(r"(?<![A-Za-z])[Pp]\.?(\d+(?:[-–]\d+)?)页?", r"第\1页", text)
    text = re.sub(r"(?<=\d)、(?=\d+页)", "页、", text)
    for citation in CITE.finditer(text):
        if OTHERS.search(text[:citation.start()]):
            continue
        number = int(citation[1])
        if number not in indexed:
            raise Contradiction(f"所附材料中没有证据{number}。")
        check_citation(text[citation.end():], indexed[number])


def review(checked, rows):
    for part in checked.parts:
        reconcile(part, rows)
    facts = [v for line in checked.sections["facts"] for v in re.split("[。！？；\n]", line)
             if v.strip() and not CITE.search(model.compact(v))]
    return "、".join(f"“{s.strip()}”" for s in dict.fromkeys(facts))


def build_bundle(package, checked, bundle):
    import proof_pages
    import pymupdf
    rows = package["exhibits"]
    review(checked, rows)
    if any(Path(row["source"]).resolve() == bundle.resolve() for row in rows):
        raise ValueError("合订本不能覆盖证据原文件。")
    expected = []
    with pymupdf.open() as merged:
        for row in rows:
            with source_pdf(source_data(row, trusted_files.open_local)) as doc:
                for p in row["source_pages"]:
                    expected.append(proof_pages.fingerprint(doc[p-1]))
                    merged.insert_pdf(doc, from_page=p-1, to_page=p-1)
        proof_pages.save_copy(merged, bundle, expected)
    package.update(bundle=bundle.name, bundle_sha256=sha(bundle.read_bytes()), signing_date=checked.day)


def finish(package, checked, outputs):
    package.update(outputs={path.name:sha(path.read_bytes()) for path in outputs}, signed=checked.signed)
    trusted_files.write_json(outputs[0].with_suffix(".manifest.json"), package)
