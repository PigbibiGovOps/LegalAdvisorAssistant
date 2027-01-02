"""Match incoming watch events to recorded events, case identifiers, or title tokens."""
import re
import sqlite3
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
_WORK_ORDER_RE = re.compile(r"(?<!\d)(\d{15,24})(?!\d)")
_ID_CARD_LIKE_RE = re.compile(r"^[1-8]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]?$")
_EMAIL_ADDR_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_GENERIC_EMAIL_DOMAINS = frozenset({
    "wo.cn", "qq.com", "163.com", "126.com", "yeah.net", "sina.com",
    "gmail.com", "outlook.com", "hotmail.com", "icloud.com", "foxmail.com",
})
_BRACKET_SUBJECT_RE = re.compile(r"【([^】]{4,40})】")
_ROUTING_STRIP_RE = re.compile(r"^(?:请转|转交|转送|请求|要求|关于|反映|投诉|举报|申请|依法|向)")
_GENERIC_ORGAN_PREFIX_RE = re.compile(
    r"^(?:广东省|广州市|深圳市|北京市|上海市|四川省|成都市|广东|广州|深圳|北京|上海|四川|成都)?"
    r"(?:公安厅|公安局|人民政府|信访局|市场监督管理局|市监局|司法局|司法厅)?"
)
_SPECIFIC_UNIT_RE = re.compile(
    r"[\u4e00-\u9fff]{2,8}(?:总队|支队|大队|督察|纪委|监委|检察院|律协|法援|复议|再审|督办|仲裁)"
)
_GENERIC_PHRASES = frozenset({
    "人民政府", "信访局", "公安局", "公安厅", "司法局", "司法厅", "市场监督管理局", "网上信访", "投诉平台",
})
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


def _active_case_dir_map(cases: list[dict], available_dirs: list[str]) -> dict[str, str]:
    """Map unambiguous case_dir strings in case_search.db to active case_ids."""
    dir_to_cids: dict[str, set[str]] = {}
    docket_to_cids: dict[str, set[str]] = {}
    for full in cases:
        if str(full.get("stage") or "").lower() == "closed":
            continue
        cid = str(full.get("case_id") or "").strip()
        if not cid:
            continue
        refs = full.get("case_refs") or {}
        ledger_dir = str(refs.get("ledger_dir") or "").strip().replace("\\", "/").strip("/")
        if "/" in ledger_dir:
            norm_dir = "/".join(ledger_dir.split("/")[:2])
            dir_to_cids.setdefault(norm_dir, set()).add(cid)
        for ev_path in full.get("evidence") or []:
            raw_p = str(ev_path or "").replace("\\", "/")
            if "LegalCases/" in raw_p:
                rel = raw_p.split("LegalCases/", 1)[1].strip("/")
                parts = rel.split("/")
                if len(parts) >= 2:
                    dir_to_cids.setdefault(f"{parts[0]}/{parts[1]}", set()).add(cid)
        docket_sources = [str(full.get("title") or "")] + [str(v or "") for v in refs.values()]
        for src in docket_sources:
            for d in _CASE_NO_RE.findall(src):
                if d.endswith("号"):
                    docket_to_cids.setdefault(_norm_docket(d), set()).add(cid)

    for cdir in available_dirs:
        if "/" not in cdir:
            continue
        seg = cdir.split("/", 1)[1]
        for d in _CASE_NO_RE.findall(seg):
            if d.endswith("号"):
                cids = docket_to_cids.get(_norm_docket(d))
                if cids and len(cids) == 1:
                    dir_to_cids.setdefault(cdir, set()).update(cids)

    return {cdir: next(iter(cids)) for cdir, cids in dir_to_cids.items() if len(cids) == 1}


def _extract_archive_identifiers(ref_clean: str, text_blob: str) -> list[str]:
    """Extract high-entropy case identifiers (long work orders, query codes, official emails) from event text."""
    raw = f"{ref_clean} {text_blob or ''}"
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in seen:
            seen.add(v)
            found.append(v)

    for m in _WORK_ORDER_RE.finditer(raw):
        token = m.group(1)
        if _ID_CARD_LIKE_RE.fullmatch(token):
            continue
        prefix = raw[max(0, m.start() - 10) : m.start()]
        if any(k in prefix for k in ("身份证", "证件号", "信用代码", "银行卡")):
            continue
        _add(token)
    for m in _QUERY_CODE_RE.findall(raw):
        _add(m.upper())
    for m in _EMAIL_ADDR_RE.finditer(raw):
        domain = m.group(1).lower()
        if domain not in _GENERIC_EMAIL_DOMAINS:
            _add(m.group(0).lower())
    return found


def _extract_disambiguating_phrases(text_blob: str) -> list[str]:
    """Extract specific sub-organ or topic phrases to narrow shared work-order hits across active cases."""
    phrases: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        cleaned = str(p or "").strip()
        if len(cleaned) >= 4 and cleaned not in _ZH_STOPWORDS and cleaned not in _GENERIC_PHRASES and cleaned not in seen:
            seen.add(cleaned)
            phrases.append(cleaned)

    for m in _BRACKET_SUBJECT_RE.findall(text_blob or ""):
        body = _ROUTING_STRIP_RE.sub("", m.strip()).strip()
        tail = _GENERIC_ORGAN_PREFIX_RE.sub("", body).strip()
        _add(tail)
        if len(tail) >= 6:
            _add(tail[:4])
            _add(tail[-4:])
        _add(body)
    for m in _SPECIFIC_UNIT_RE.findall(text_blob or ""):
        _add(m)
        tail = _GENERIC_ORGAN_PREFIX_RE.sub("", m).strip()
        _add(tail)
    return phrases


def _identifier_boundary_re(ident: str) -> re.Pattern[str]:
    """Require complete token boundaries so shorter identifiers never match longer prefixes in archive text."""
    if ident.isdigit():
        return re.compile(rf"(?<!\d){re.escape(ident)}(?!\d)")
    if "@" in ident:
        return re.compile(rf"(?<![A-Za-z0-9._%+-]){re.escape(ident)}(?![A-Za-z0-9.-])", re.I)
    return re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(ident)}(?![A-Za-z0-9_-]|[./][A-Za-z0-9])", re.I)


def _archive_db_exact_match(cases: list[dict], ref_clean: str, text_blob: str) -> str | None:
    """Resolve an event to a single active case when case_search.db proves unique archive linkage."""
    identifiers = _extract_archive_identifiers(ref_clean, text_blob)
    if not identifiers:
        return None
    try:
        import case_search_index
        db_path = case_search_index.default_db_path()
    except Exception:
        return None
    if not db_path.is_file():
        return None

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
    except Exception:
        return None

    try:
        available_dirs = [r[0] for r in conn.execute("SELECT DISTINCT case_dir FROM docs WHERE case_dir != ''") if r and r[0]]
        dir_to_cid = _active_case_dir_map(cases, available_dirs)
        if not dir_to_cid:
            return None
        active_dirs = list(dir_to_cid.keys())
        placeholders = ",".join("?" for _ in active_dirs)
        phrases = _extract_disambiguating_phrases(text_blob)
        resolved_cids: set[str] = set()
        for ident in identifiers:
            boundary_re = _identifier_boundary_re(ident)
            rows = conn.execute(
                f"SELECT case_dir, text FROM docs WHERE case_dir IN ({placeholders}) AND instr(text, ?) > 0",
                (*active_dirs, ident),
            ).fetchall()
            matched_docs = [
                (r[0], r[1] or "")
                for r in rows
                if r and r[0] in dir_to_cid and boundary_re.search(r[1] or "")
            ]
            hit_dirs = list(dict.fromkeys(cdir for cdir, _ in matched_docs))
            hit_cids = {dir_to_cid[d] for d in hit_dirs}
            if len(hit_cids) == 1:
                resolved_cids.update(hit_cids)
                continue
            if len(hit_cids) > 1 and phrases:
                hit_ph = ",".join("?" for _ in hit_dirs)
                narrowed: set[str] = set()
                for phrase in phrases:
                    # Prefer same-document intersection using boundary-verified identifier matches.
                    p_cids = {dir_to_cid[cdir] for cdir, doc_txt in matched_docs if phrase in doc_txt}
                    if not p_cids:
                        p_rows = conn.execute(
                            f"SELECT DISTINCT case_dir FROM docs WHERE case_dir IN ({hit_ph}) AND instr(text, ?) > 0",
                            (*hit_dirs, phrase),
                        ).fetchall()
                        p_cids = {dir_to_cid[r[0]] for r in p_rows if r and r[0] in dir_to_cid}
                    if len(p_cids) == 1:
                        narrowed.update(p_cids)
                if len(narrowed) == 1:
                    resolved_cids.update(narrowed)
        return next(iter(resolved_cids)) if len(resolved_cids) == 1 else None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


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
    archive_cid = _archive_db_exact_match(cases, ref_clean, text_blob or "")
    if archive_cid:
        return archive_cid, "exact"
    return _fuzzy_match(cases, blob_tokens)
