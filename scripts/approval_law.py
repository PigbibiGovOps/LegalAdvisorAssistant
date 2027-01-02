"""Advisory citation checks on the pinned inputs of one approval."""
from contextvars import copy_context
from pathlib import Path
import re
import threading
import time

from approval_files import read_input
from approval_web_payload import execution_spec, preview_uploads
from gate_check import extract_text
from law_check import Checker, find_citations
from law_source import LawSource
from law_citations import unsupported_range

BUDGET = 40
_EXHIBIT_ATTACHMENT_RE = re.compile(
    r"(?:身份证明|身份证|户口|护照|营业执照|裁定书|判决书|决定书|答复书|告知书|通知书|受理书|送达回证|回执|凭证|发票|收据|照片|截图|录音|证据)"
)


def _bodies(channel, payload):
    keys = ("body", "body_text", "fact_content", "summary", "subject", "information_name", "doc_no", "description")
    values = [payload.get(k) for k in keys]
    values.extend((payload.get("field_values") or {}).values())
    spec = execution_spec(channel, payload)
    values.extend(step.get("value") for step in spec.get("steps") or [] if isinstance(step, dict))
    return dict.fromkeys(v for v in values if isinstance(v, str) and v)


def _documents(channel, payload):
    authored_raw = [*(payload.get("docs") or [])]
    if payload.get("body_file"):
        authored_raw.append(payload["body_file"])
    umap = payload.get("upload_map") if isinstance(payload.get("upload_map"), dict) else {}
    for slot_key in ("main_pleading", "pleading_files"):
        authored_raw.extend(umap.get(slot_key) or [])
    authored_names = {Path(str(p)).name for p in authored_raw if str(p).strip()}

    paths = [*authored_raw, *(payload.get("attachments") or [])]
    paths.extend(preview_uploads(channel, payload))
    for path in dict.fromkeys(paths):
        p_obj = Path(str(path))
        p_name = p_obj.name
        is_authored = p_name in authored_names
        if not is_authored and _EXHIBIT_ATTACHMENT_RE.search(p_obj.stem):
            continue
        if p_obj.suffix.lower() not in {".pdf", ".docx", ".md", ".txt"}:
            if is_authored:
                yield p_name, ""
            continue
        try:
            with read_input(path) as pinned:
                if p_obj.suffix.lower() == ".pdf":
                    import pymupdf
                    with pymupdf.open(stream=pinned.read(), filetype="pdf") as doc:
                        pages = [page.get_text() for page in doc]
                    if not any(page.strip() for page in pages):
                        if is_authored:
                            yield p_name, ""
                        continue
                    yield p_name, "\n".join(pages)
                else:
                    yield p_name, extract_text(Path(pinned.name))
        except Exception:
            yield p_name, ""


def _incomplete(document):
    return dict(document=document, citation="", result="unverified", reason="未能完整读取引用", source_error=True)


def _collect(name, text, pending, issues):
    found = list(find_citations(text))
    pending.extend((name, c) for c in found)
    if not text.strip() or unsupported_range(text) or (not found and re.search(r"第\S{1,18}[条款项]", text)):
        issues.append(_incomplete(name))


def _scan(channel, payload, deadline, pending, completed, issues):
    bodies = _bodies(channel, payload)
    for text in bodies:
        _collect("正文", text, pending, issues)
    for name, text in _documents(channel, payload):
        if text not in bodies:
            _collect(name, text, pending, issues)
        if time.monotonic() >= deadline:
            return
    if not pending:
        return
    checker = Checker(LawSource(deadline=deadline))
    for name, citation in pending:
        if time.monotonic() >= deadline:
            break
        completed.append(dict(checker.check(citation), document=name))
    # A slow successor lookup must never discard an established repeal.
    for i, result in enumerate(completed):
        if time.monotonic() >= deadline:
            break
        completed[i] = checker.add_replacement(result)


def _sentence(r):
    """One plain sentence for the owner, or nothing when there is nothing to decide."""
    name, reason = r["citation"], r["reason"]
    law = f"《{r['title']}》" if r.get("title") else re.match(r"《.*》|", name)[0]
    if r["result"] == "wrong":
        if reason == "不存在":
            return f"{name}在官方文本里查不到，提交前最好改一下。"
        if "quote" in r:
            return f"{name}的引文和官方原文对不上，提交前最好改一下。"
        now = f"，现在用的是《{r['current']['title']}》" if r.get("current") else ""
        return f"{law}{'已经废止了' if r.get('status') == '已废止' else '已经改过版'}{now}，这里还在引用，提交前最好改一下。"
    if r["result"] == "ok" or r.get("case_number") or r.get("source_error"):
        return ""
    if not r.get("status"):
        return f"{law}在官方法规库里我没查到原文，提交前请再核对一下。"
    if r["status"] == "现行有效":
        return f"{law}这里引的是{r.get('year', '旧')}年的版本，现行的是{(r.get('published') or '')[:4]}年公布的，看看是不是有意引旧版。"
    return f"{law}的效力我没能确认，提交前最好再看一眼。"


def _summary(details):
    wrong = [r for r in details if r["result"] == "wrong"]
    told = dict.fromkeys(filter(None, map(_sentence, wrong + [r for r in details if r["result"] != "wrong"])))
    first = next(iter(told), "")
    if len(told) > 1:
        first += "还有别的引用需要核对，我可以一起帮你看。"
    if any(r.get("source_error") for r in details):
        first += "有些法条我还没核对完，提交前请再确认一下。"
    return {"summary": first, "wrong": len(wrong), "details": details}


def agent_hint(record):
    """The agent repairs a wrong citation before the owner has to read about it."""
    review = record.get("law_check") or {}
    if review.get("wrong"):
        return {"law_hint": "引用的法条有误，先别发确认卡：按 details 改正文书，取消这张待批单，重新准备后再发。"}
    if any(r["result"] == "ok" and "请再核对" in (r.get("status") or "") for r in review.get("details", [])):
        return {"law_hint": "部门规章的原文对得上，但规章库更新慢，请到发布机关官网确认是否已被新规章替代。"}
    if any(r["result"] == "unverified" for r in review.get("details", [])):
        return {"law_hint": "有引用没能自动核对，请到发布机关官网或原裁判文书核实，不得说成已核对。"}
    return {}


def approval_check(channel, payload):
    """Keep partial findings even if an extractor or a network read outlasts the budget."""
    pending, completed, issues = [], [], []
    deadline = time.monotonic() + BUDGET

    def run():
        try:
            _scan(channel, payload, deadline, pending, completed, issues)
        except Exception:
            issues.append(_incomplete("正文或附件"))

    try:
        worker = threading.Thread(target=copy_context().run, args=(run,), daemon=True)
        worker.start()
        worker.join(max(0, deadline - time.monotonic()))
        details = completed.copy()
        for name, citation in pending[len(details):]:
            details.append({"document": name, "citation": citation.label,
                            "result": "unverified", "reason": "核验超时或查询失败", "source_error": True})
        details.extend(issues)
        if (worker.is_alive() or time.monotonic() >= deadline) and not any(d.get("source_error") for d in details):
            details.append(_incomplete("正文或附件"))
        return {"law_check": _summary(details)} if details else {}
    except Exception:
        return {"law_check": _summary([_incomplete("正文或附件")])}
