"""Normalize the legacy layouts and the optional short form before rendering."""
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
import argparse
import re
import sys
import unicodedata
import zipfile

REQUEST_KIND = re.compile(r"(?:诉状|申诉书|上诉书|起诉书|申请书?|管辖权异议)(?:[（(].*?[）)])?$")
DEFENCE = re.compile(r"答辩状$")
SECTIONS = {"parties": "当事人", "claims": "诉讼请求", "facts": "事实与理由", "evidence": "证据目录"}
PATTERNS = {
    "parties": r"当事人|原告|被告|申请人|上诉人|答辩人|第三人|自诉人|申诉人|起诉人|被诉人|原审|本人",
    "claims": r"请求|诉请|诉求|申请事项|申请内容|申请目的|上诉事项|所请|主张",
    "facts": r"事实|理由|经过|依据",
    "evidence": r"证据|证明材料",
}
REQUEST = re.compile(
    r"申请(?!人|书|材料|日期|理由|时)|请(?:求|予|贵|依法|判|准|将|裁|撤|责|审|支持)|望贵|诉请|诉求|恳请|提请|要求|应判|判令"
    r"|(?:^|[，。；：、]|[0-9]+[.)]|[）)])(?:依法)?(?:撤销|撤回|改判|驳回|返还|赔偿|退还|支付|移送|免交|准许|责令|解除|确认.{1,20}无效)"
)
ADDRESS = re.compile(r"^(?:此致|致|呈送|受文机关[:：]|收件人[:：])\s*\S+|^.{0,40}(?:法院|政府|委员会|局|厅|检察院|仲裁委|中心|机关)[：:]?$")
DATE = re.compile(r"(?<!\d)(\d{4})(?:年|[-/.])(\d{1,2})(?:月|[-/.])(\d{1,2})[日号]?(?!\d)")
COMMON = {"title", "type", "subtitle", "mode", "font_style", "filename_stem", "closing"}
NARRATIVE = {"meta_lines", "meta_indent", "lead_paragraphs", "blocks", "tables", "post_blocks"}
TABULAR = {"sections", "continuation"}


def note(message):
    print("提示：" + message, file=sys.stderr)


def compact(text):
    return re.sub(r"[\s\u200b-\u200f\u2060\ufeff\xad]+", "", text)


def iso(match):
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return ""


def strings(value):
    if isinstance(value, str) and compact(value):
        yield value
    elif isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from strings(item)


def fields(obj, allowed, extras):
    if not isinstance(obj, dict):
        raise ValueError("请按文书各栏填写内容。")
    for key in sorted(obj.keys() - allowed):
        values = list(strings(obj[key]))
        if values:
            extras.setdefault(key, []).extend(values)


def items(data, key):
    value = data.get(key) or []
    if not isinstance(value, list):
        raise ValueError(f"请把「{key}」的内容逐项列出。")
    return value


def text(value, label):
    if not isinstance(value, str) or not compact(value.replace("**", "")):
        raise ValueError(f"请补上{label}。")
    return value


def short_form(data):
    return not data.keys() & (NARRATIVE | TABULAR) and bool(data.keys() & (set(SECTIONS) | {"court", "signature", "date"}))


def structured(data):
    result = dict(data)
    result.setdefault("title", data.get("type"))
    result.setdefault("mode", "narrative")
    end = dict(data.get("closing") or {})
    for key in ("court", "signature", "date", "signature_image"):
        if key in data:
            dest = "recipient" if key == "court" else key
            if dest in end and end[dest] != data[key]:
                raise ValueError(f"「{key}」和落款里的内容不同，请核对。")
            end[dest] = result.pop(key)
    result["closing"] = end
    for key, name in SECTIONS.items():
        value = result.pop(key, None)
        if not value:
            continue
        body = [value] if isinstance(value, str) else value
        if result["mode"] == "tabular":
            result.setdefault("sections", []).append(dict(header=name, rows=[dict(span=2, lines=body)]))
        else:
            result.setdefault("blocks", []).append(dict(heading=name, paragraphs=body))
    return result


def blocks(data, key, extras):
    for block in items(data, key):
        fields(block, {"heading", "paragraphs", "align"}, extras)
        yield block.get("heading") or "", items(block, "paragraphs"), ""


def narrative(data, extras):
    yield "", items(data, "meta_lines"), "meta"
    yield "", items(data, "lead_paragraphs"), ""
    yield from blocks(data, "blocks", extras)
    for table in items(data, "tables"):
        fields(table, {"caption", "headers", "rows", "col_widths_pct"}, extras)
        headers = items(table, "headers")
        if not headers or len(headers) > len(table.get("col_widths_pct") or headers):
            raise ValueError("请核对表头和每列的宽度。")
        yield table.get("caption") or "", headers, "header"
        for row in items(table, "rows"):
            if not isinstance(row, list) or len(row) > len(headers):
                raise ValueError("表格有一行比表头多，请核对列数。")
            yield "", [str(cell) for cell in row], (table.get("caption") or "") + "".join(headers)
    yield from blocks(data, "post_blocks", extras)


def tabular(data, extras):
    for section in items(data, "sections"):
        fields(section, {"header", "rows"}, extras)
        heading = section["header"]
        yield heading, [], ""
        for row in items(section, "rows"):
            fields(row, {"span", "lines"} if row.get("span") == 2 else {"label", "span", "lines"}, extras)
            yield "" if row.get("span") == 2 else str(row.get("label", "")), items(row, "lines"), heading
    cont = data.get("continuation")
    if cont:
        fields(cont, {"title", "blocks"}, extras)
        yield cont.get("title", "事实与理由续页"), [], ""
        yield from blocks(cont, "blocks", extras)


def sections(data, extras):
    table = data.get("mode", "tabular") == "tabular"
    fields(data, COMMON | (TABULAR if table else NARRATIVE), extras)
    found = {key: [] for key in SECTIONS}
    parts = [data["title"], data.get("subtitle") or ""]
    content, headers = [], []
    for heading, body, context in (tabular if table else narrative)(data, extras):
        if not all(isinstance(x, str) for x in (heading, *body)):
            raise ValueError("请核对标题、段落和表格中的文字。")
        parts.extend([heading, *body])
        if context == "header":
            headers.extend(body)
            continue
        values = [v for v in body if compact(v.replace("**", ""))]
        content.extend(values)
        if context == "meta":
            found["parties"].extend(v for v in values if not ADDRESS.search(compact(v)))
        for key, pattern in PATTERNS.items():
            if re.search(pattern, compact(heading + context)):
                found[key].extend(values)
    return parts, found, content, headers


def identifies_party(value):
    return bool(re.search(r"(?:^|[。；，、])(?:我方|本公司|本单位|本人|我|(?:被)?(?:原告|被告|申请人|上诉人|答辩人|自诉人|申诉人|起诉人|当事人|第三人)[:：]?[^。；，、：:])", value))


def requirements(title, found, content, parts, ends):
    if not content:
        raise ValueError("请补上正文。")
    request = REQUEST_KIND.search(compact(title))
    if not request and not DEFENCE.search(compact(title)):
        return
    body = [compact(v.replace("**", "")) for v in content]
    missing = []
    if not found["parties"] and not any(identifies_party(v) for v in body):
        missing.append("当事人")
    if request and not found["claims"] and not any(REQUEST.search(v) for v in body):
        missing.append("请求事项")
    if not any(compact(end.get("recipient") or "") for end in ends) and not any(
            ADDRESS.search(compact(v)) for v in parts[1:]):
        missing.append("受理法院或机关")
    if missing:
        raise ValueError("请补上" + "、".join(missing) + "。")
    optional = [SECTIONS[k] for k in ("facts", "evidence") if not found[k]]
    if optional:
        note("没有单列" + "、".join(optional) + "，请按需要核对。")


def closing(raw, signed, extras):
    fields(raw, {"recipient", "signer_label", "signature_image", "signature", "date"}, extras)
    end = dict(raw)
    court = end.get("recipient")
    label = end.get("signer_label", "具状人：")
    name = end.get("signature") or ""
    if not signed and not compact(name).strip("_＿") and not re.search(r"[：:]\s*[^_＿\s]+", label):
        note("签名处已留空，请手签。")
        if not re.search(r"[_＿]", label + name):
            name = "________________"
    day = end.get("date") or ""
    if not compact(day).strip("_＿年月日"):
        note("落款日期已留空，签署时请填写。")
        day = day or "    年  月  日"
    match = DATE.fullmatch(compact(day))
    end.update(signer_label=label + name, date=day)
    tail = (["此致", court] if court else []) + [label + name, day]
    return end, tail, iso(match) if match else ""


@dataclass(frozen=True)
class Model:
    layout: dict
    sections: dict
    body: str
    day: str
    signed: bool
    parts: list
    headers: list


def validate_extras(extras, body):
    lost = [k for k, values in extras.items() if any(compact(v.replace("**", "")) not in body for v in values)]
    if lost:
        raise ValueError(f"这种版式会漏掉「{'、'.join(lost)}」里的文字，请调整版式或内容。")
    if extras:
        note("未单独排印「" + "、".join(extras) + "」，相同文字已在文中。")


def checked(data, signature=None, *, signed=False):
    if isinstance(data, Model):
        return data
    if not isinstance(data, dict):
        raise ValueError("请填写文书类型和正文。")
    if short_form(data):
        data = structured(data)
    title = text(data.get("title"), "文书类型和标题")
    extras = {}
    parts, found, content, headers = sections(data, extras)
    if signature and not Path(signature).is_file():
        raise ValueError("找不到签名图片。")
    raw = data.get("closing")
    blocks = raw if isinstance(raw, list) else [raw] if raw is not None else []
    signed = bool(blocks and (signed or signature))
    ends, day = [], ""
    for block in blocks:
        end, tail, day = closing(block, signed and not ends, extras)
        ends.append(end)
        parts.extend(tail)
    body = compact("".join(parts).replace("**", ""))
    validate_extras(extras, body)
    kind = data.get("type")
    requirements(kind if isinstance(kind, str) and REQUEST_KIND.search(kind) else title, found, content, parts, ends)
    return Model(dict(data, closing=ends), found, body, day, signed, parts, headers)


class Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.parts = []
        self.image = ""

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.inside = True
        if tag == "img":
            self.image = dict(attrs).get("src", "")

    def handle_data(self, data):
        if self.inside:
            self.parts.append(data)


def normalized(value):
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"(?<=\w)[‐-][ \t]*\r?\n\s*(?=\w)", "", value)
    return compact(re.sub(r"[•●▪◦◆‣‧﹅﹆*＿_]|[\u0307\u0323]", "", value))


def sentences(parts):
    for part in parts:
        for sentence in re.split(r"(?<=[。？！!?；;])|(?<=\.)\s+|[\r\n]+", part):
            raw = sentence.strip()
            key = normalized(raw)
            # Automatic list labels may be added or omitted by the renderer.
            key = re.sub(r"^(?:\([一二三四五六七八九十\d]+\)|[一二三四五六七八九十\d]+[、)]|\d+\.(?!\d))", "", key)
            if key:
                yield key, raw


def compare(model, actual, signed):
    rendered = normalized(actual)
    if not rendered or rendered.count("\ufffd") > max(1, len(rendered) // 10):
        note("无法读回成稿的完整文字，请查看成稿。")
        return
    expected = list(sentences(model.parts))
    missing = []
    # Reserve the longest units first so short table labels cannot consume a
    # claim. Keep boundaries when removing matches, and count duplicates.
    for index, (key, raw) in sorted(enumerate(expected), key=lambda x: -len(x[1][0])):
        if key not in rendered:
            missing.append((index, raw))
        else:
            rendered = rendered.replace(key, "\0", 1)
    if missing:
        raise ValueError(f"成稿缺少「{min(missing)[1]}」，请核对版式。")
    for header in model.headers:
        rendered = rendered.replace(normalized(header), "")
    rendered = re.sub(r"第\d+页|(?:\([一二三四五六七八九十\d]+\)|[一二三四五六七八九十\d]+[.)、])(?=\0)", "", rendered)
    remainder = re.sub(r"[\W_]", "", rendered)
    if len(remainder) > 40:
        raise ValueError("成稿多出一大段原稿里没有的文字，请核对。")
    if model.signed and signed is False:
        raise ValueError("成稿缺少签名图片，请核对。")


def check_html(model, html):
    parser = Body()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        note("无法读回打印稿，请查看成稿。")
        return
    compare(model, "".join(parser.parts), bool(parser.image))


def check_word(model, path, signature=None):
    try:
        from gate_check import extract_docx_text
        with zipfile.ZipFile(path) as zf:
            images = [n for n in zf.namelist() if n.startswith("word/media/")]
            signed = any(zf.read(n) == signature.read_bytes() for n in images) if signature else bool(images)
        actual = extract_docx_text(path)
    except Exception:
        note("无法读回 Word 文书，请查看成稿。")
        return
    compare(model, actual, signed)


def pdf_body(doc):
    parts = []
    for page in doc:
        for block in page.get_text("blocks"):
            footer = block[1] > page.rect.height - 72 or block[3] < 52
            if footer and re.fullmatch(r"[-—]?第?\d+页?(?:[/共]\d+页?)?[-—]?", compact(block[4])):
                continue
            parts.append(block[4])
    return "\n".join(parts)


def check_pdf(model, path):
    try:
        import pymupdf
        with pymupdf.open(path) as doc:
            actual = pdf_body(doc)
            signed = any(p.get_image_info() for p in doc)
    except Exception:
        note("无法读回 PDF 文书，请查看成稿。")
        return
    compare(model, actual, signed)


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("请指定输入文件和输出目录，并检查命令参数。")


def run_cli(main):
    import contextlib
    import io
    notes = io.StringIO()
    try:
        with contextlib.redirect_stderr(notes):
            result = main()
    except Exception as exc:
        message = "文书生成失败，请核对输入文件、版式和输出目录。"
        if isinstance(exc, (ValueError, RuntimeError, FileNotFoundError)) and re.match("[一-龥《「]", str(exc)):
            message = str(exc)
        raise SystemExit(" ".join(message.splitlines())) from None
    summary = " ".join(dict.fromkeys(notes.getvalue().splitlines()))
    print((result + " " + summary).strip())
