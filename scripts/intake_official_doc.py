#!/usr/bin/env python3
"""Unified intake for official documents (electronic attachments & mailed paper scans/photos).

Given one or more received files (e.g. WoMail official PDFs or Telegram photos of
EMS / registered-mail court rulings, reconsideration decisions, or red-seal replies):
  1. Archives copies cleanly under `<cases_root>/<case_folder>/官方来文/` without
     overwriting existing originals;
  2. Protects archived originals with `0444` on their open file descriptors;
  3. SHA-256 deduplicates and indexes via `evidence_index.index_paths()` and
     attaches evidence entries to `CaseStateStore`;
  4. Calculates the statutory remedy deadline from the ACTUAL `service_date`
     (签收日/送达日) via `legal_deadlines.py` and writes both the receipt event
     and open deadline into `CaseStateStore` for automatic proactive watch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import case_watch_updates as updates
import event_dates
import performance_duties
import court_feeds
import court_service
import case_state as cs  # noqa: E402
import trusted_files as files
import evidence_index as ei  # noqa: E402
import legal_deadlines as ld  # noqa: E402

DOC_TYPE_RULES: dict[str, str] = {
    "judgment": "判决书",
    "ruling": "裁定书",
    "reconsideration_decision": "行政复议决定书",
    "admin_act": "行政行为/红头答复",
    "petition_reply": "信访书面答复",
    "info_disclosure": "信息公开答复/受理",
    "supplement_notice": "补正通知书",
    "decision": "决定书",
    "payment_notice": "缴费通知书",
    "evidence_notice": "举证通知书",
    "defence_notice": "应诉通知书",
    "hearing_notice": "开庭传票",
    "other": "官方来文",
}

DELIVERY_LABELS: dict[str, str] = {
    "mail_ems": "EMS邮寄送达",
    "mail_registered": "挂号信邮寄送达",
    "mail_other": "纸质邮寄送达",
    "womail": "沃邮箱电子送达",
    "court_online": "人民法院在线服务电子送达",
    "platform": "平台站内送达",
}


def document_text(paths, *, ocr=True):
    """Read the entire archived copy. An image-only page may hide the dispositive part."""
    parts = []
    try:
        for path in paths:
            with files.open_local(path) as fp:
                import document_pages
                if Path(path).suffix.lower() in document_pages.PAGED:
                    parts.extend(document_pages.official(fp.read(), Path(path).suffix.lower(), ocr))
                elif Path(path).suffix.lower() in (".txt", ".md"):
                    parts.append(fp.read().decode("utf-8-sig"))
                else:
                    return ""
    except Exception:
        return ""
    if any(not part.strip() or "\ufffd" in part for part in parts):
        return ""
    return "".join(parts)


def _procedure(text):
    for pattern, name in (
        ("执行(?:异议|复议)?裁定|执异|执复|执恢|执[字号0-9]|执行通知|终结本次执行", "执行"),
        ("刑事附带民事|刑附民", "刑事附带"),
        ("行政复议(?:申请)?(?:决定|.*?通知|.*?告知)", "行政复议"),
        ("行政(?:第?[一二]审|再审)?(?:判决|裁定|决定)|行[初终再]", "行政"),
        ("民事(?:第?[一二]审|再审)?(?:判决|裁定|决定|调解)|民[初终再]", "民事"),
        ("仲裁", "仲裁"),
    ):
        if re.search(pattern, text[:200]):
            return name
    return ""


def _instance(text):
    header = re.split("。|原审|诉称|辩称|本院认为|审理查明|判决如下|裁定如下", text[:120])[0]
    if not re.search("审|[民行刑][初终再]", header):
        header = text[:120].split("本院认为")[0]
    for pattern, instance in (("[民行刑]再|再审(?:民事|行政|刑事)?[判裁]|再审程序|书[（(]?再审", "再审"),
                              ("[民行刑]终|第?二审", "二审"),
                              ("[民行刑]初|第?一审", "一审")):
        if re.search(pattern, header):
            return instance
    return "终审" if "终审" in text else ""


_FINAL = re.compile(r"本(?:判决|裁定|决定|裁决)(?:书)?(?:为|系|是)?(?:终审|终局|生效(?:判决|裁定|决定|裁决)|(?:一经|自)?送达(?:之日|后)?(?:起|即|起即)?(?:生效|发生法律效力))|"
                    r"一审终审|不得(?:再|提起|提出)?上诉|不(?:准|允许|可)上诉|不准提起上诉")
_EFFECT = re.compile(r"本(?:判决|裁定|决定|裁决)书?(?:一经|自)?送达(?:之日|后)?(?:起|即|起即)?(?:发生法律效力|生效)")
_ORDER = re.compile(r"判决如下|裁定如下|裁决如下|决定如下|判令如下")


def _effective(text, service):
    if _EFFECT.search(text):
        return service
    for match in ld.ABSOLUTE.finditer(text):
        if re.match("起?(?:生效|发生法律效力)", text[match.end():]):
            return ld.exact_date(match)
    return ""


def _final_info(text, proc, start):
    effective = _effective(text, start)
    interest = next((s for s in re.split("[。；]", text) if re.search("迟延履行|加倍支付", s)), "")
    info = dict(effective_date=effective, performance=[], late_interest=interest)
    if proc not in ("行政", "民事"):
        return info
    rule = ld.RULES["civil_retrial" if proc == "民事" else "admin_retrial"]
    info["retrial"] = dict(period="符合申请条件时通常自生效后六个月，特定事由自知道或应当知道时起算", basis=rule["basis"])
    if proc == "民事":
        info["enforcement"] = dict(period="有可执行内容时为二年，自履行期末日或最后一期届满日起算，未规定履行期的自生效日起算，注意中止和中断",
                                   basis=ld.RULES["execution_application"]["basis"])
        if performance_duties.has_order(text):
            info["interest_basis"] = "《民事诉讼法》第264条、法释〔2014〕8号第1至3条"
            info["late_interest"] = interest or "金钱给付逾期须加倍支付迟延履行期间的债务利息，其他义务逾期须付迟延履行金。"
    return info


def _appealable(text, proc):
    common = r"驳回[^。；]{0,32}起诉|管辖权?(?:所?提出的?|有)?异议"
    refusal = {"民事": "不予受理", "行政": "不予立案"}.get(proc, "不予受理|不予立案")
    return re.search(common + "|" + refusal, text.split("如不服")[0])


def _default(proc, ruling, start):
    if proc == "刑事附带":
        return dict(ld.custom_deadline(start, 10), label="刑事附带民事部分上诉期",
                    basis="《刑事诉讼法》第105、227、230条", duty="appeal")
    result = ld.deadline_for("ruling_appeal" if ruling else "civil_appeal", start)
    result.update(duty="appeal", basis="《行政诉讼法》第85条" if proc == "行政" else "《民事诉讼法》第171条")
    if not ruling:
        result["label"] = proc + "判决上诉期"
    return result


def _appeals(text, meta, start):
    proc = meta["procedure"]
    ruling = meta["document"] == "裁定"
    if proc in ("仲裁", "执行") or (ruling and not _appealable(_ORDER.split(text)[-1], proc)):
        return []
    remedy = meta["remedy"]
    if remedy:
        rows = ld.stated_duties(remedy, start, allowed=("appeal",), unresolved=meta["unresolved"]) if "上诉" in remedy else []
        if meta["unresolved"]:
            return []
        if len(rows) == 1:
            if proc == "刑事附带":
                rows[0]["basis"] = "文书明示，《刑事诉讼法》第105、227、230条"
            return rows
        if rows or re.search(r"\d|[一二三四五六七八九十]+[日天月]|生效", remedy):
            return []
    return _fallback(text, meta, start, ruling)


def _fallback(text, meta, start, ruling):
    proc = meta["procedure"]
    if not start or meta["instance"] != "一审" or proc not in ("行政", "民事", "刑事附带"):
        return []
    if re.search("涉外|境外|无住所|最高人民法院[民行刑]|特别程序|督促程序|小额诉讼", text):
        return []
    if ruling and proc == "刑事附带":
        return []
    return [_default(proc, ruling, start)]


def _remedy(text):
    parts = re.split("[。；]", text)
    return "。".join(s for s in parts if re.search(
        "如不服|若不服|如有异议|上诉状|提起上诉|申请复议|复议申请|提出.{0,6}异议|上诉期|内.{0,25}(?:上诉|复议)", s))


def _is_final(text, order, kind, instance):
    if kind in ("判决", "裁定"):
        if instance in ("二审", "终审") or "一审终审" in text or "小额诉讼程序审理" in text:
            return True
        if instance == "再审" and _procedure(text) == "民事" and re.search("本案(?:依法)?(?:按照?|适用)第?二审程序审理", text):
            return True
    return bool(_FINAL.search(order))


_RELIEF = re.compile(r"如不服|若不服|如有异议|不服的|可申请复[核查议]|有权.{0,20}(?:申请|起诉|上诉)|可(?:以)?[^。；]{0,50}(?:起诉|上诉|申请复[查核议]|申请行政复议|提起.{0,4}诉讼)")
_PENDING = re.compile(r"限期|期限(?:为|至|届满)|截止|截至|日内|天内|月内|年内|小时内|日以前|日前|日之前|工作日内")


_REQUEST_VERBS = r"提交|补交|提供|携带|到场|办理|上传|报送|(?:确认|核实).{0,6}事实"
_REQUEST = re.compile(
    rf"^(?:{_REQUEST_VERBS})|(?:(?<!申)请|务必|麻烦|需要|须|应当|限你|记得|别忘了|劳驾|尽快|"
    rf"[你您](?:们|方|单位)?(?:应|要|得|需|在|于|把|将|来|到|去)|[你您](?={_REQUEST_VERBS}))"
    rf"[^。；]{{0,80}}?(?:{_REQUEST_VERBS})")


def _request_parts(text):
    for sentence in re.split("[。；;！]", text):
        for part in re.split(r"[，,](?=(?:另|还|再|并|也|同时)?(?:请|(?=[^，,]{0,12}月.{1,3}[日号])))", sentence):
            if _REQUEST.search(part) and not ld.organ_instruction(part):
                yield part


def _accounted_for(part, duties):
    for row in duties:
        quote = row.get("quote", "")
        if quote and (part in quote or (quote in part and event_dates.trigger(quote))):
            return True
    return False


def _plain_issues(meta, text):
    for part in _request_parts(text):
        if re.search("无需|不必|无须|已经|已于|逾期不|不提交|不提供|不办理|曾经|曾要求", part):
            continue
        if _accounted_for(part, meta["duties"]):
            continue
        if any(u in part or part in u for u in meta["unresolved"]):
            continue
        if re.search("当事人应当.*提供证据", part) and any(d["duty"] == "evidence" for d in meta["duties"]):
            continue
        if meta["duties"] and not _PENDING.search(part) and not ld._WEEK.search(part):
            meta.setdefault("undated", []).append(part)
            continue
        meta["unresolved"].append(part)


def _payment_order(text, meta, start):
    if "支付令" not in text or "异议" not in text:
        return
    for part in re.split("[。；]", text):
        if not re.search("异议", part) or not re.search("提出|递交|提交", part) or re.search("逾期|未提出|不提出", part):
            continue
        period = ld.PERIOD.search(part)
        if not period or not ld._SERVICE.search(part[:period.start()]):
            continue
        result = ld.stated_date(period, start, part[:period.start()])
        if not result:
            meta["unresolved"].append(part)
            return []
        return [dict(result, duty="objection", label="提出书面异议", quote=part, time="",
                     alternative="也可以在同一期限内清偿债务。", basis="《民事诉讼法》第227条")]


def _owner_issues(text, start):
    """Keep unresolved owner instructions even if the second reader returns an empty list."""
    for part in re.split("[。；]", text):
        if ld.organ_instruction(part) or re.search("无需|无须|不必|已经|已于|未在|逾期未", part):
            continue
        period = _PENDING.search(part) or ld.PERIOD.search(ld.DATE.sub("", part))
        if _RELIEF.search(part) or ld._OWNER.search(part) and (period or _future(part, start)):
            yield part


def _future(text, start):
    today = str(start or dt.datetime.now(ld.TZ).date())
    year = ld.document_year(text, start)
    return any(ld.exact_date(m, year) >= today for m in ld.DATE.finditer(text))


def _ruling_duties(text, meta, start):
    remedy = "。".join(s for s in meta["remedy"].split("。") if "上诉" not in s and
                      (ld.PERIOD.search(s) or ld.ABSOLUTE.search(s)))
    if re.search("申请复议|复议申请|提出.{0,6}异议|向.{0,20}复议", remedy):
        rows = ld.stated_duties(remedy, start, allowed=("objection", "review"), unresolved=meta["unresolved"])
        if rows or meta["unresolved"]:
            return rows
    if meta["final"] or meta["procedure"] == "执行":
        return []
    return _appeals(text, meta, start)


def _pattern_duties(text, meta, start, case):
    if meta["document"] == "裁定":
        return _ruling_duties(text, meta, start)
    if meta["final"]:
        return []
    if meta["document"] == "判决":
        return _appeals(text, meta, start)
    objection = _payment_order(text, meta, start)
    if objection is not None:
        return objection
    return ld.stated_duties(text, start, unresolved=meta["unresolved"], case=case)


def _uncertain_appeal(meta, order):
    if meta["final"]:
        return False
    kind = meta["document"]
    return kind == "判决" or kind == "裁定" and _appealable(order, meta["procedure"])


def _assess(meta, text, order, start):
    kind = meta["document"]
    body = meta["remedy"] if kind in ("裁定", "判决") else order
    if meta["final"] and kind != "裁定":
        body = ""
    _plain_issues(meta, body)
    if not meta["duties"]:
        for part in _owner_issues(body, start):
            if not any(u in part for u in meta["unresolved"]):
                meta["unresolved"].append(part)
    return _needs_reader(meta, text, order, start)


def _needs_reader(meta, text, order, start):
    uncertain = _uncertain_appeal(meta, order)
    incomplete = bool(re.fullmatch(r".{0,12}(?:判决书|裁定书|缴费通知书|补正通知书|应诉通知书|举证通知书|传票)。?(?:请核对。?)?", text))
    meta["review"] = bool(meta["unreadable"] or meta["unresolved"] or
                          (not meta["duties"] and (uncertain or incomplete)))
    return meta["review"] or meta.get("undated") or (not meta["duties"] and _check_wording(text, start))


def _check_wording(text, start):
    without_dates = ld.DATE.sub("", text)
    return ld.PERIOD.search(without_dates) or _PENDING.search(without_dates) or _future(text, start) or "如不服" in text


def _context_info(meta, order, text, start):
    final, proc, kind = meta["final"], meta["procedure"], meta["document"]
    if final:
        meta.update(_final_info(order, proc or ("民事" if kind == "调解" else ""), start))
        if kind == "调解":
            meta.pop("retrial", None)
            if "enforcement" in meta:
                meta["enforcement"]["period"] = "以取得生效执行依据为前提，" + meta["enforcement"]["period"]
    if ld._ENCLOSED.search(text):
        meta["copy_enclosed"] = True


def _metadata(text, unreadable):
    proc, instance = _procedure(text), _instance(text)
    order = _ORDER.split(text)[-1]
    kind = ld._field(r"(判决|裁定|决定|裁决|通知|调解)书", text[:180]) or ld._field(r"本(判决|裁定|决定|裁决)", text)
    if kind == "判决" and not _ORDER.search(text) and re.match(r"(?:通知|请|你|您).{0,15}判决书?生效", text):
        kind = "通知"
    if re.match(r"(?:民事)?调解协议书?", text):
        kind = "调解"
    final = kind == "调解" or _is_final(text, order, kind, instance)
    meta = dict(procedure=proc, instance=instance, final=final, document=kind, unresolved=[],
                remedy=_remedy(order), unreadable=unreadable)
    if re.search(r"领取|签领", text) and not _ORDER.search(text) and not _FINAL.search(text):
        meta.update(document="通知", final=False)
    return meta, order


def analyse_document(raw, start, *, second_reader=True, case=None):
    from ai_inbox_triage import owner_text, read_official
    unreadable = not raw.strip()
    original, raw = raw, owner_text(raw, case)
    text = re.sub(r"(?<=\d)\s+(?=\d{1,2}[:：时点])", "T", raw)
    text = re.sub(r"\s+", "", text)
    meta, order = _metadata(text, unreadable)
    if not text and not unreadable:
        return dict(meta, duties=[], review=False, ignored=True)
    source, source_raw = text, raw
    if change := updates.cancellation(text, start):
        text = updates.remaining_schedule(text, change, start)
        order = text
        raw = text
    _context_info(meta, order, text, start)
    forward, requests = updates.split_hearing_requests(text)
    meta["duties"] = _pattern_duties(forward, meta, start, case)
    if change:
        updates.record_change(meta, change)
    updates._attached_schedule(meta, forward, start)
    updates.check_appointments(meta, source, start, source_raw)
    if requests:
        updates.hearing_requests(meta, requests, case)
        order = _ORDER.split(forward)[-1]
    order = performance_duties.apply(meta, text, order, start, case)
    for part in meta["unresolved"]:
        if event := event_dates.trigger(part):
            meta["missing_event"] = event
    if _assess(meta, forward, order, start) and text and not meta.get("missing_hearing"):
        meta["reader_pending"] = True
        if second_reader:
            read_official(meta, raw, start, original=original)
    if meta.get("side_question") and case is not None:
        meta["review"] = True
    return meta


def _safe_name(text: str, *, max_len: int = 48) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(text or "")).strip(" ._")
    return (cleaned or "官方来文")[:max_len]


def case_folder(cases_root: Path, case_rec: dict[str, Any]) -> Path:
    refs = case_rec.get("case_refs") or {}
    ledger_dir = str(refs.get("ledger_dir") or "").strip()
    if ledger_dir:
        if Path(ledger_dir).is_absolute() or ".." in Path(ledger_dir).parts:
            raise ValueError("台账案卷目录应为案卷库内的相对路径")
        return cases_root / ledger_dir
    cno_raw = str(refs.get("case_no") or "").strip()
    if cno_raw:
        safe_cno = _safe_name(cno_raw, max_len=64)
        for cat in ("行政诉讼", "民事诉讼", "刑事诉讼", "行政复议", "再审监督", "执行", "法律援助"):
            for cand_name in dict.fromkeys((cno_raw, safe_cno)):
                cand = cases_root / cat / cand_name
                if files.is_dir(cand):
                    return cand
    cno = str(cno_raw or case_rec.get("case_id") or "未命名案件")
    return cases_root / _safe_name(cno, max_len=64)


def _resolve_archive_dir(cases_root, case_rec, *, service_date: str, doc_label: str) -> Path:
    return case_folder(cases_root, case_rec) / "官方来文" / f"{service_date}_{_safe_name(doc_label, max_len=36)}"


def archive_file(source, directory, stem, index, multiple, *, checked=True):
    suffix = source.suffix.lower() or ".bin"
    if checked and suffix == ".pdf" and not court_feeds.check_pdf(source):
        raise ValueError("Invalid PDF")
    name = f"{stem}_{index:02d}{suffix}" if multiple else f"{stem}{suffix}"
    version = 1
    while True:
        dest = directory / name
        try:
            with files.open_local(source) as src, files.atomic_output(dest, replace=False) as dst:
                shutil.copyfileobj(src, dst)
                os.fchmod(dst.fileno(), 0o444)
            return dest
        except FileExistsError:
            version += 1
            name = f"{stem}_{index:02d}_v{version}{suffix}"


def intake_official_document(
    *,
    case_id: str,
    file_paths: list[Path],
    doc_type: str,
    service_date: str,
    delivery_channel: str = "mail_ems",
    doc_title: str = "",
    tracking_no: str = "",
    custom_days: int | None = None,
    custom_who: str = "owner",
    cases_root: Path | None = None,
    state_dir: Path | None = None,
    index_dir: Path | None = None,
    service: dict | None = None,
) -> dict[str, Any]:
    """Archive, protect (0444), SHA-256 index, and register deadline for an official document."""
    if doc_type not in DOC_TYPE_RULES:
        raise ValueError(f"未知 doc_type：{doc_type}（可选：{', '.join(sorted(DOC_TYPE_RULES))}）")
    if not file_paths:
        raise ValueError("至少需要提供 1 个文书或拍照文件")
    for fp in file_paths:
        if not files.is_file(fp):
            raise FileNotFoundError(f"文件不存在：{fp}")

    svc_day = ld.parse_date(service_date) if service is None or service_date else None
    svc_iso = svc_day.isoformat() if svc_day else ""

    store = cs.CaseStateStore(state_dir) if state_dir is not None else cs.CaseStateStore()
    rec = store.get(case_id)

    default_label = DOC_TYPE_RULES[doc_type]
    label = (doc_title or default_label).strip()
    root = cases_root or Path(
        os.environ.get("LEGAL_CASES_DIR")
        or os.environ.get("LEGAL_CASES_ROOT")
        or str(Path.home() / "LegalCases")
    ).expanduser()
    dst_dir = _resolve_archive_dir(root, rec, service_date=svc_iso or "送达日待确认", doc_label=label)
    if delivery_channel == "court_online":
        archived = [court_service.archive_pdf(src, dst_dir, _safe_name(label, max_len=32), rec) for src in file_paths]
    else:
        archived = [archive_file(src, dst_dir, _safe_name(label, max_len=32), idx, len(file_paths) > 1)
                    for idx, src in enumerate(file_paths, 1)]

    if service is None and delivery_channel == "court_online":
        service = _owner_confirmation(rec, archived, svc_iso)
    receipts = _receipts(file_paths, archived, delivery_channel, label, tracking_no, service, svc_iso)
    idx_result = _index_documents(store, case_id, archived, label, index_dir, receipts)
    if service is not None:
        registered = court_service.register(store, case_id, service, label, None, archived[0],
                                            custom_days=custom_days, custom_who=custom_who, paths=archived)
    else:
        registered = _register_receipt(store, case_id, label, delivery_channel, tracking_no, svc_iso,
                                       archived, custom_days, custom_who)
    return {
        "ok": True,
        "case_id": case_id,
        "doc_type": doc_type,
        "doc_label": label,
        "delivery_channel": delivery_channel,
        "service_date": svc_iso,
        "archive_dir": str(archived[0].parent),
        "archived_files": [str(p) for p in archived],
        "protected_count": len(archived),
        "index_added": idx_result.get("added", 0),
        **registered,
    }


def _receipts(file_paths, archived, delivery_channel, label, tracking_no, service, svc_iso):
    return {str(files.local_path(dst)): dict(
        original_name=src.name, source=delivery_channel, label=label, tracking_no=tracking_no,
        received_at=(service or {}).get("timestamp") or svc_iso or cs.now_iso(),
        service_date=svc_iso, service=service or {},
    ) for src, dst in zip(file_paths, archived, strict=True)}


def _index_documents(store, case_id, archived, label, index_dir, receipts):
    # SHA-256 deduplicate & index
    idx_base = index_dir or (store.base_dir / "证据索引")
    idx_result = ei.index_paths(archived, receipts=receipts, index_path=idx_base / f"{case_id}.json")
    for entry in idx_result.get("entries") or []:
        if str(entry.get("path") or "") in {str(files.local_path(p)) for p in archived}:
            store.add_evidence(
                case_id,
                evidence_id=str(entry["id"]),
                path=str(entry["path"]),
                sha256=str(entry["sha256"]),
                size=int(entry["size"]),
                kind=str(entry["kind"]),
                label=label, acquisitions=entry["acquisitions"],
            )

    return idx_result


def _owner_confirmation(case, archived, date):
    matches = [r for r in case.get("court_services", {}).values()
               if r.get("archived_file") in {str(p) for p in archived}]
    if len(matches) == 1:
        return dict(matches[0], date=date, timestamp=date, source="owner")
    return None


def _register_receipt(store, case_id, label, delivery_channel, tracking_no, svc_iso,
                      archived, custom_days, custom_who):
    delivery_lbl = DELIVERY_LABELS.get(delivery_channel, delivery_channel)
    track_note = f"（单号：{tracking_no.strip()}）" if tracking_no.strip() else ""
    store.add_event(
        case_id,
        event_type="official_doc_received",
        summary=f"签收/收到{label}（{delivery_lbl}{track_note}，送达日 {svc_iso}，归档 {len(archived)} 份）",
        source=delivery_channel,
    )

    digest = hashlib.sha256("".join(ei.sha256_file(p) for p in archived).encode()).hexdigest()
    service = dict(key=delivery_channel + ":" + digest, date=svc_iso, timestamp=svc_iso,
                   channel=delivery_channel, source="service_date")
    return court_service.register(store, case_id, service, label, None, archived[0], paths=archived,
                                  custom_days=custom_days, custom_who=custom_who)


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-archive, 0444-protect, index & calculate deadlines for official/mailed docs")
    ap.add_argument("--case-id", required=True)
    ap.add_argument("--doc-type", required=True, choices=sorted(DOC_TYPE_RULES))
    ap.add_argument("--service-date", required=True, help="Actual receipt/service date YYYY-MM-DD (签收日/送达日)")
    ap.add_argument("--delivery", default="mail_ems", choices=sorted(DELIVERY_LABELS))
    ap.add_argument("--title", default="")
    ap.add_argument("--tracking-no", default="")
    ap.add_argument("--who", choices=["owner", "organ"], default="owner", help="Custom period only")
    ap.add_argument("--days", type=int, default=0, help="Optional custom natural days when doc-type=other")
    ap.add_argument("--file", action="append", required=True, help="File path (repeatable for multi-page photos)")
    ap.add_argument("--cases-root", default="")
    ap.add_argument("--case-state-dir", default="")
    args = ap.parse_args()

    res = intake_official_document(
        case_id=args.case_id,
        file_paths=[Path(f).expanduser() for f in args.file],
        doc_type=args.doc_type,
        service_date=args.service_date,
        delivery_channel=args.delivery,
        doc_title=args.title,
        tracking_no=args.tracking_no,
        custom_days=args.days or None, custom_who=args.who,
        cases_root=Path(args.cases_root).expanduser() if args.cases_root else None,
        state_dir=Path(args.case_state_dir).expanduser() if args.case_state_dir else None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
