#!/usr/bin/env python3
"""Passive, read-only Playwright XHR/JSON packet observer for Muse web agents.

Complements DOM + Set-of-Mark visual perception by listening to the browser's
existing XHR/fetch JSON responses (`response` events) with zero extra network
requests and strict PII/secret redaction:
  1. Surfaces exact backend business codes/messages (e.g. validation errors,
     sub-workflow prompts like `isMakeSddzqrs`, auth-expiry codes) to
     `WebAgentRunner` and `portal_playbooks` even when toasts disappear or
     vision quota is rate-limited.
  2. Captures structured reply texts, document numbers, and list records for
     `MusePortalReader` and regional SPA adapters (`zhxf.sz.gov.cn`, etc.)
     where modern Vue/uni-app UIs omit classic HTML `<table>` markup.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import ai_page_helper as aph

_STATIC_EXT_RE = re.compile(
    r"\.(?:js|mjs|css|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|eot|map|mp4|mp3|wasm)(?:$|\?)",
    re.IGNORECASE,
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:token|secret|password|passwd|pwd|cookie|session|jwt|auth|ticket|otp|sms|verifycode|captcha|"
    r"idcard|zjhm|sfzh|certno|mobile|phone|sjhm|lxdh)",
    re.IGNORECASE,
)
_REPLY_SIGNAL_KEYWORDS: tuple[str, ...] = (
    "处理意见",
    "答复",
    "办结",
    "意见书",
    "受理",
    "不予受理",
    "告知书",
    "诉求",
    "信访",
    "reply",
    "opinion",
    "handle",
    "result",
    "content",
    "records",
    "rows",
)
_SUCCESS_CODES = {"0", "200", "0000", "00000", "000000", "ok", "success", "true", "1"}


def _short_endpoint(url: str) -> str:
    try:
        parsed = urlparse(url)
        path = parsed.path or "/"
        parts = [p for p in path.split("/") if p]
        short = "/" + "/".join(parts[-4:]) if len(parts) > 4 else path
        return short[:80]
    except Exception:
        return str(url or "")[:80]


def _redact_json_tree(obj: Any, *, depth: int = 0) -> Any:
    """Recursively strip sensitive auth/PII keys and bound size before AI prompt serialization."""
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(obj.items()):
            if idx >= 24:
                break
            ks = str(k or "")
            if _SENSITIVE_KEY_RE.search(ks):
                continue
            out[ks] = _redact_json_tree(v, depth=depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_json_tree(item, depth=depth + 1) for item in obj[:12]]
    if isinstance(obj, str):
        return aph.sanitize_text_for_ai(obj, max_chars=450)
    return obj


def _extract_list_container(data: Any) -> list[dict[str, Any]]:
    """Locate a list of record dicts inside common Chinese gov/court API envelopes."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("rows", "records", "list", "items", "resultList", "content", "pageList", "data"):
        val = data.get(key)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return [x for x in val if isinstance(x, dict)]
        if isinstance(val, dict):
            nested = _extract_list_container(val)
            if nested:
                return nested
    return []


def _extract_reported_total(data: Any) -> int:
    if not isinstance(data, dict):
        return 0
    for key in ("total", "totalCount", "recordsTotal", "totalElements", "rowCount"):
        val = data.get(key)
        if isinstance(val, int) and val >= 0:
            return val
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    inner = data.get("data")
    if isinstance(inner, dict):
        return _extract_reported_total(inner)
    return 0


def _pick_first_str(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        val = row.get(k)
        if val is not None and str(val).strip() and not isinstance(val, (dict, list)):
            return str(val).strip()
    return ""


class PortalPacketObserver:
    """Attach passively to a Playwright BrowserContext or Page to summarize JSON API packets."""

    def __init__(self, target: Any | None = None, *, max_packets: int = 24) -> None:
        self.max_packets = max(6, int(max_packets))
        self.packets: list[dict[str, Any]] = []
        self._attached_targets: set[int] = set()
        if target is not None:
            self.attach(target)

    def attach(self, target: Any) -> "PortalPacketObserver":
        """Attach listener idempotently to BrowserContext (preferred) or Page."""
        if target is None:
            return self
        ctx = getattr(target, "context", None)
        listen_obj = ctx if (ctx is not None and callable(getattr(ctx, "on", None))) else target
        obj_id = id(listen_obj)
        if obj_id in self._attached_targets:
            return self
        on_fn = getattr(listen_obj, "on", None)
        if callable(on_fn):
            try:
                on_fn("response", self._on_response)
                self._attached_targets.add(obj_id)
            except Exception:
                pass
        return self

    def _on_response(self, resp: Any) -> None:
        try:
            url = str(getattr(resp, "url", "") or "")
            if not url or url.startswith(("data:", "blob:", "chrome-extension:")):
                return
            if _STATIC_EXT_RE.search(url):
                return
            req = getattr(resp, "request", None)
            rtype = str(getattr(req, "resource_type", "") or "").lower()
            if rtype and rtype not in {"xhr", "fetch", "document"}:
                return
            method = str(getattr(req, "method", "GET") or "GET").upper()
            status = int(getattr(resp, "status", 0) or 0)
            headers = getattr(resp, "headers", None) or {}
            ct = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()
            cl_raw = headers.get("content-length") or headers.get("Content-Length")
            if cl_raw and str(cl_raw).isdigit() and int(cl_raw) > 262144:
                return
            data: Any = None
            if "json" in ct:
                data = resp.json()
            elif rtype in {"xhr", "fetch"}:
                txt = (resp.text() or "").strip()
                if len(txt) <= 262144 and txt.startswith(("{", "[")):
                    data = json.loads(txt)
            if not isinstance(data, (dict, list)):
                return
            self.ingest_json_packet(url=url, method=method, status=status, data=data)
        except Exception:
            return

    def ingest_json_packet(self, *, url: str, method: str, status: int, data: Any) -> None:
        """Normalize and store one JSON response packet (also directly testable offline)."""
        endpoint = _short_endpoint(url)
        code = ""
        msg = ""
        is_business_error = status >= 400
        if isinstance(data, dict):
            for ck in ("code", "errcode", "errCode", "status", "ret", "returnCode", "resultCode"):
                if ck in data and not isinstance(data[ck], (dict, list)) and data[ck] is not None:
                    code = str(data[ck]).strip()
                    break
            for mk in ("msg", "message", "errMsg", "error", "errorMsg", "tip", "reason", "desc"):
                val = data.get(mk)
                if isinstance(val, str) and val.strip():
                    msg = aph.sanitize_text_for_ai(val.strip(), max_chars=180)
                    break
            if data.get("success") is False or data.get("ok") is False:
                is_business_error = True
            elif code and code.lower() not in _SUCCESS_CODES:
                is_business_error = True
            # Sub-workflow flag pattern such as `isMakeSddzqrs` returning data=0 with prompt msg
            if msg and ("请立即" in msg or "不能为空" in msg or "未发送" in msg or "未登录" in msg or "失败" in msg):
                is_business_error = True

        rows = _extract_list_container(data)
        reported_total = max(len(rows), _extract_reported_total(data)) if rows else 0
        redacted = _redact_json_tree(data)
        serialized = json.dumps(redacted, ensure_ascii=False)
        pkt = {
            "method": method,
            "status": status,
            "endpoint": endpoint,
            "code": code[:32],
            "msg": msg,
            "is_error_or_prompt": is_business_error,
            "row_count": len(rows),
            "reported_total": reported_total,
            "rows": list(rows),
            "sanitized_json": serialized[:2400],
        }
        self.packets.append(pkt)
        if len(self.packets) > self.max_packets:
            del self.packets[: len(self.packets) - self.max_packets]

    def recent_planner_hints(self, *, limit: int = 6) -> list[str]:
        """Return compact, PII-scrubbed XHR summaries for LLM DOM/Vision step planning."""
        hints: list[str] = []
        for pkt in self.packets[-max(1, int(limit)) :]:
            parts = [f"{pkt['method']} {pkt['endpoint']} (HTTP {pkt['status']})"]
            if pkt["code"]:
                parts.append(f"code={pkt['code']}")
            if pkt["msg"]:
                parts.append(f"msg={pkt['msg'][:110]}")
            if pkt["row_count"]:
                parts.append(f"rows={pkt['row_count']}")
            hints.append(" | ".join(parts))
        return hints

    def latest_error_or_prompt(self) -> str:
        """Return the latest actionable backend error/sub-workflow prompt message, if any."""
        GenericOk = {"ok", "success", "成功", "操作成功", "查询成功", "请求成功"}
        for pkt in reversed(self.packets):
            msg = str(pkt.get("msg") or "").strip()
            if not msg or msg.lower() in GenericOk or msg in GenericOk:
                continue
            if pkt.get("is_error_or_prompt"):
                return msg
        return ""

    def reply_snippets(self, *, limit: int = 4) -> list[str]:
        """Return rich sanitized JSON packets containing reply/opinion/case list data."""
        matched: list[str] = []
        for pkt in self.packets:
            raw_s = str(pkt.get("sanitized_json") or "")
            if len(raw_s) < 40:
                continue
            if pkt.get("row_count", 0) > 0 or any(kw in raw_s for kw in _REPLY_SIGNAL_KEYWORDS):
                entry = f"[{pkt['endpoint']}] {raw_s[:1400]}"
                if entry not in matched:
                    matched.append(entry)
        return matched[-max(1, int(limit)) :]

    def extract_petition_rows(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Extract normalized petition/complaint list items from XHR JSON packets when DOM lacks <table>."""
        items, _ = self._collect_petition_rows(limit=limit)
        return items

    def has_more_petition_rows(self, returned_count: int) -> bool:
        """Return True if captured XHR envelopes contain or report more petition rows than `returned_count`."""
        all_items, max_reported_total = self._collect_petition_rows(limit=None)
        return len(all_items) > returned_count or max_reported_total > returned_count

    def _collect_petition_rows(self, *, limit: int | None = 50) -> tuple[list[dict[str, Any]], int]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        max_reported_total = 0
        for pkt in reversed(self.packets):
            pkt_has_petition_row = False
            for row in pkt.get("rows") or []:
                if not isinstance(row, dict):
                    continue
                pno = _pick_first_str(
                    row,
                    (
                        "xfjbh",
                        "petitionNo",
                        "petition_no",
                        "letterNo",
                        "caseNo",
                        "code",
                        "queryCode",
                        "bh",
                        "acceptCode",
                        "orderNo",
                    ),
                )
                rid = _pick_first_str(row, ("recordid", "recordId", "id", "petitionId", "letterId", "uuid"))
                summary = _pick_first_str(
                    row,
                    (
                        "title",
                        "subject",
                        "tsnr",
                        "content",
                        "matter",
                        "appealContent",
                        "petitionContent",
                        "gk",
                        "summary",
                    ),
                )
                organ = _pick_first_str(
                    row,
                    (
                        "bfyrhdw",
                        "handleOrgName",
                        "orgName",
                        "deptName",
                        "targetOrgan",
                        "dutyDeptName",
                        "acceptOrgName",
                        "unitName",
                    ),
                )
                status = _pick_first_str(
                    row,
                    ("statusName", "blztDisplay", "handleStatusName", "stateName", "blzt", "status", "handleStatus"),
                )
                sub_at = _pick_first_str(
                    row,
                    ("xfrqDisplay", "createTime", "submitTime", "petitionDate", "applyTime", "xfrq", "registerTime"),
                )
                reply = _pick_first_str(
                    row,
                    ("replyContent", "handleOpinion", "bljg", "opinion", "dealResult", "answerContent"),
                )
                if not (pno or summary or organ):
                    continue
                pkt_has_petition_row = True
                dedup_key = pno or rid or f"{organ}:{sub_at}:{summary[:30]}"
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                clean_line = next((ln.strip() for ln in summary.splitlines() if ln.strip()), summary)
                entry: dict[str, Any] = {
                    "record_id": rid,
                    "petition_no": pno,
                    "status": status,
                    "target_organ": organ,
                    "submitted_at": sub_at[:19],
                    "summary": aph.sanitize_text_for_ai(clean_line, max_chars=110),
                }
                if reply:
                    entry["reply_preview"] = aph.sanitize_text_for_ai(reply, max_chars=300)
                items.append(entry)
                if limit is not None and len(items) >= limit:
                    if pkt_has_petition_row:
                        max_reported_total = max(max_reported_total, int(pkt.get("reported_total") or 0))
                    return items, max_reported_total
            if pkt_has_petition_row:
                max_reported_total = max(max_reported_total, int(pkt.get("reported_total") or 0))
        return items, max_reported_total
