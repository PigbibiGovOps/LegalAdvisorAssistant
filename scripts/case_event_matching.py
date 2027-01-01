"""Match incoming watch events to recorded events, case identifiers, or title tokens."""
import re
import unicodedata

_ZH_STOPWORDS = {
    "关于",
    "通知",
    "答复",
    "回复",
    "处理",
    "意见",
    "结果",
    "情况",
    "事项",
    "投诉",
    "举报",
    "信访",
    "案件",
    "申请",
    "进展",
    "已办结",
    "请查收",
    "书面",
    "正式",
    "单位",
    "机关",
    "部门",
    "平台",
    "系统",
    "监督",
    "反映",
    "查询",
    "办理",
    "中心",
    "政府",
    "人民政府",
    "广州",
    "广州市",
    "广东",
    "广东省",
}

_CASE_NO_RE = re.compile(
    r"(?:[（(]\d{4}[）)][\u4e00-\u9fff]{1,4}\d{0,4}[\u4e00-\u9fff]{1,6}\d{1,6}号?"
    r"|[\u4e00-\u9fff]{2,12}[〔\[]\d{4}[〕\]]\d{1,6}号)"
)
_QUERY_CODE_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:WT|GD|XF|YSQ|12315|12345)[A-Za-z0-9_-]{6,26}(?![A-Za-z0-9_-]|[./][A-Za-z0-9])", re.I)
_REFERENCE_KEYS = {
    "case_no", "case_number", "case_id", "case_ref", "query_code", "petition_no", "petition_code",
    "review_no", "filing_id", "filing_no", "record_id", "receipt_no", "complaint_no", "report_no",
    "ticket_no", "docket_no", "reference", "apply_no", "ysqgk_no", "disclosure_no", "application_no",
}


def _norm_docket(val: str) -> str:
    return (
        unicodedata.normalize("NFKC", val or "")
        .strip()
        .upper()
        .replace("（", "(")
        .replace("）", ")")
        .replace("〔", "[")
        .replace("〕", "]")
    )


def _extract_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        if seg not in _ZH_STOPWORDS:
            tokens.add(seg)
            if len(seg) >= 4:
                for i in range(0, len(seg) - 1):
                    sub = seg[i : i + 2]
                    if sub not in _ZH_STOPWORDS:
                        tokens.add(sub)
    for m in _CASE_NO_RE.findall(text or ""):
        tokens.add(_norm_docket(m))
    for m in _QUERY_CODE_RE.findall(text or ""):
        tokens.add(m.upper())
    return tokens


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().upper()


def _exact_references(cases, ref_clean, blob_upper):
    exact = []
    blob_dockets = {_norm_docket(m) for m in _CASE_NO_RE.findall(blob_upper) if m.endswith("号")}
    has_distinct_query_code = bool(ref_clean and _QUERY_CODE_RE.fullmatch(ref_clean))
    for full in cases:
        matched = False
        for key, value in (full.get("case_refs") or {}).items():
            if key.lower() not in _REFERENCE_KEYS:
                continue
            ref = _normalize(str(value or ""))
            left = r"[\w-]" if re.match(r"[\u4e00-\u9fff]", ref) else "[A-Z0-9_./-]"
            pattern = rf"(?<!{left}){re.escape(ref)}(?![A-Z0-9_-]|[./][A-Z0-9]|之[一二三四五六七八九十0-9])"
            if ref and (ref == ref_clean or (len(ref) >= 6 and re.search(pattern, blob_upper))):
                exact.append(full["case_id"])
                matched = True
                break
        if not matched and blob_dockets and not has_distinct_query_code:
            title_dockets = {_norm_docket(m) for m in _CASE_NO_RE.findall(str(full.get("title") or "")) if m.endswith("号")}
            if blob_dockets & title_dockets:
                exact.append(full["case_id"])
    return exact


def _fuzzy_match(cases, blob_tokens):
    # Pass 2: Case title & parties token overlap
    best_id: str | None = None
    best_score = 0
    for full in cases:
        if str(full.get("stage") or "").lower() == "closed":
            continue
        title = str(full.get("title") or "")
        parties_txt = " ".join(str(v) for v in (full.get("parties") or {}).values())
        case_tokens = _extract_tokens(f"{title} {parties_txt}")
        if not case_tokens:
            continue
        overlap = blob_tokens & case_tokens
        if not overlap:
            continue
        score = sum(len(tok) for tok in overlap)
        long_hits = [tok for tok in overlap if len(tok) >= 4]
        if (len(overlap) >= 2 and score >= 6) or long_hits:
            if score > best_score:
                best_score = score
                best_id = full["case_id"]

    return (best_id, "fuzzy") if best_id else (None, None)


def match_case(cases: list[dict], case_ref: str, text_blob: str, event_key: str) -> tuple[str | None, str | None]:
    ref_clean = _normalize(case_ref or "")
    blob_upper = _normalize(text_blob or "")
    blob_tokens = _extract_tokens(blob_upper)
    if event_key:
        recorded = [
            case["case_id"] for case in cases
            if any(e.get("event_key") == event_key for e in case.get("events", []))
        ]
        if recorded:
            return (recorded[0], "exact") if len(recorded) == 1 else (None, None)
    exact = _exact_references(cases, ref_clean, blob_upper)
    if len(exact) == 1:
        return exact[0], "exact"
    if exact:
        return None, None
    return _fuzzy_match(cases, blob_tokens)
