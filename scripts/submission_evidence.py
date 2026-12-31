"""Identify fresh portal receipts in page text and write responses."""
from __future__ import annotations

import ast
from functools import wraps
import json
import re
import time
import urllib.parse
from typing import Any

import modal_resolver


# Match values attached to a receipt label, never an unlabelled number in page prose.
_RECEIPT_LABEL = r"(?:查询码|查询编号|受理编号|受理号|案件编号|信访编号|流水号|立案编号|回执编号|回执号|业务编号|申请编号)"
_CODE = r"[A-Za-z0-9][A-Za-z0-9_-]{4,}[A-Za-z0-9]"
_CODE_AFTER_LABEL = r"\s*(?:为|是)?\s*[:：#]?\s*(" + _CODE + r")(?![A-Za-z0-9_-])"
_LABELLED_CODE = re.compile(_RECEIPT_LABEL + _CODE_AFTER_LABEL)
_OPERATION = r"(?:提交|递交|申报|报送|上报|寄出|受理|登记|发送|反映|立案|收件|接收|收悉)"
_COMPLETION = re.compile(
    _OPERATION
    + r"(?:成功|完成)|已成功"
    + _OPERATION
    + r"|(?:申请|案件|诉求|举报|投诉|邮件|材料|事项|工单|信访件|上诉)(?:已经|已)(?:成功)?"
    + _OPERATION
    + r"|(?:请耐心)?等待法院审核|已提交法院待审核"
)


def receipt_code(value: str) -> str:
    value = str(value or "").strip()
    if value.upper().endswith("-SUBMITTED"):
        return ""
    return value if re.fullmatch(_CODE, value) and re.search(r"\d", value) else ""


def _example_or_prompt(prefix, before):
    context = re.split(r"[。！？；\n]", prefix.removeprefix(before))[-1]
    return bool(re.search(r"(?:示例|例如|样例|请输入|请填写|上次|历史)[^，。]{0,16}$", context))


def submission_text_evidence(body: str, before: str | None, keywords: tuple | list = ()) -> tuple[str, str]:
    """Return fresh evidence and its optional receipt number, compared against the full local text."""
    if before is None:
        return "", ""
    site_keywords = [k.strip().rstrip("：:").rstrip() for k in keywords if k.strip()]
    local_labels = [k for k in site_keywords if re.fullmatch(
        r"[\u4e00-\u9fff]*(?:编号|单号|流水号|回执码|查询码|回执号|受理号|查询号|业务号|申请号|案件号)", k)]
    pattern = _LABELLED_CODE
    if local_labels:
        pattern = re.compile("(?:" + _RECEIPT_LABEL + "|" + "|".join(map(re.escape, local_labels)) + ")" + _CODE_AFTER_LABEL)
    for match in pattern.finditer(body):
        code = receipt_code(match[1])
        if code and code not in before and not _example_or_prompt(body[:match.start()], before):
            return match[0], code
    phrases = [re.escape(k) for k in site_keywords if k and k not in local_labels and k not in {"成功", "完成"}
               and re.search(r"成功|完成|感谢您|(?:申请|案件|材料|邮件|信访件|诉求|工单)已", k)]
    completion = re.compile("|".join(sorted(phrases, key=len, reverse=True)) + "|" + _COMPLETION.pattern) if phrases else _COMPLETION
    return _fresh_completion(body, before, completion)


def _fresh_completion(body: str, before: str, completion: re.Pattern) -> tuple[str, str]:
    previous = set(_completion_phrases(before, completion))
    for phrase in _completion_phrases(body, completion):
        if phrase not in previous:
            return phrase, ""
    return "", ""


def _completion_phrases(text: str, completion: re.Pattern):
    for match in completion.finditer(text):
        prefix = re.split(r"[。！？；\n]", text[:match.start()])[-1]
        conditional = re.search(r"(?:如果|若|是否|示例|验证码|动态码|短信)[^，。]{0,12}$|(?:未|未能|没有)\s*$", prefix)
        suffix = text[match.end():].lstrip()
        if re.search(r"短信|验证码|动态码", match[0]) or suffix.startswith(("短信", "验证码", "动态码")):
            continue
        if not conditional and not suffix.startswith(("后", "时")):
            yield match[0]


def verified_receipt(quote: str, body: str, before: str | None) -> tuple[str, str]:
    if not quote or before is None or quote not in body or quote in before:
        return "", ""
    evidence, code = submission_text_evidence(body, before)
    if evidence and evidence in quote:
        return evidence, code
    match = re.search(r"(?:已(?:经)?(?:正式)?(?:收妥|收悉|收到了|收到|接件|立案办理)|已进入受理流程)", quote)
    subject = re.search(r"材料|申请|事项|案件|诉求|举报|投诉|信访|工单|邮件", quote)
    return (quote, "") if subject and match and match[0] not in before else ("", "")


def page_body(page: Any) -> str | None:
    try:
        texts = [page.inner_text("body")]
        for frame in modal_resolver._iter_page_frames(page)[1:]:
            if frame.evaluate("() => { try { return !!top.document } catch { return false } }"):
                texts.append(frame.inner_text("body"))
        return "\n".join(texts)
    except Exception:
        return None


def _submit_endpoint_kind(url: str) -> str:
    # Require a final operation in the endpoint name. A query parameter, host, or parent
    # directory named "submit" cannot turn a status lookup into a submission.
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parts.path).rstrip("/")
    operations = [value for key, value in urllib.parse.parse_qsl(parts.query)
                  if key.lower() in {"op", "operation", "action", "method", "cmd"}]
    if re.search(r"upload|captcha|login|query|search|lookup|status|history|list|draft|preview|verify|validate|sms|otp|attachment",
                 " ".join([path, *operations]), re.I):
        return "excluded"
    endpoint = re.sub(r"\.(?:do|action|aspx?|ashx|jsp|php|json)$", "", path.rsplit("/", 1)[-1], flags=re.I)
    if re.fullmatch(
        r"(?:final|save[_-]?and[_-]?)?submit(?:[-_]?(?:application|case|form|petition|report|complaint|mail|filing|request|appeal|layy))?"
        r"|(?:send|dispatch|file)[-_]?(?:mail|petition|report|case|complaint)"
        r"|(?:application|case|form|petition|report|complaint|mail|filing|request|appeal|layy)[-_]?submit"
        r"|tj(?:layy|la|sq)",
        endpoint,
        re.I,
    ):
        return "submit"
    return "unknown"


def _response_object(body: str) -> dict | None:
    try:
        parsed = json.loads(body)
    except ValueError:
        # Some legacy portals return single-quoted object literals.
        try:
            parsed = ast.literal_eval(body)
        except (SyntaxError, ValueError):
            return None
    return parsed if isinstance(parsed, dict) else None


def _response_status(parsed: dict) -> str | None:
    status = str(parsed.get("status", ""))
    if "success" in parsed and isinstance(parsed["success"], bool):
        success = "1" if parsed["success"] else "0"
        if status in {"0", "1"} and status != success:
            return None
        status = success
    if not status and parsed.get("code") in (200, "200"):
        err_code = str(parsed.get("errorCode") or "").strip()
        msg_txt = str(parsed.get("message") or parsed.get("msg") or "").strip()
        if err_code == "RMFY100000" or ("成功" in msg_txt and "失败" not in msg_txt):
            status = "1"
    return status


def _unknown_success(parsed: dict, evidence: str, status: str) -> bool:
    return bool(evidence and status in {"", "1"} and
                ("success" not in parsed or parsed["success"] is True))


def _response_verdict(item: dict, keywords: tuple | list, before: str | None) -> dict:
    http_status = item.get("http_status")
    if http_status is not None and not (200 <= int(http_status) < 300):
        return {}
    if item.get("failure"):
        return {}
    kind = _submit_endpoint_kind(str(item.get("url") or ""))
    if kind == "excluded":
        return {}
    body = str(item.get("body") or "")
    parsed = _response_object(body)
    if parsed is None:
        return {}
    status = _response_status(parsed)
    if status is None:
        return {}
    message = parsed.get("msg") or parsed.get("msgInfo") or parsed.get("message") or ""
    message = message if isinstance(message, str) else ""
    evidence, code = submission_text_evidence(message, before, keywords)
    if kind == "unknown":
        if not _unknown_success(parsed, evidence, status):
            return {}
        status = "1"
    if status in {"1", "0"}:
        verdict = {"status": status, "msg": message[:200]}
        if status == "1" and code:
            verdict.update(receipt_no=code, evidence=evidence)
        return verdict
    return {}


def classify_submit_response(responses: list[dict[str, str]], keywords: tuple | list = (), before: str | None = "") -> dict[str, str]:
    """A post-click response needs a known submit operation or evidence in its own message."""
    rejected = {}
    for item in responses:
        verdict = _response_verdict(item, keywords, before)
        if verdict.get("status") == "1":
            return verdict
        if verdict:
            rejected = verdict
    return rejected


def watch_submit_responses(page: Any, responses: list[dict], *, ignore_pages: set | None = None) -> None:
    def capture(response: Any) -> None:
        try:
            if ignore_pages and response.frame.page in ignore_pages:
                return
            method = response.request.method.upper()
            if method not in {"POST", "PUT", "PATCH", "DELETE"} or _submit_endpoint_kind(response.url) == "excluded":
                return
            status_code = int(response.status)
            if not (200 <= status_code < 300 or status_code >= 400):
                return
            received = time.time()
            started = response.request.timing["startTime"] / 1000
            try:
                body = response.text()
            except Exception:
                body = ""
            if len(body) <= 65536:
                responses.append(
                    {
                        "url": response.url,
                        "method": method,
                        "http_status": status_code,
                        "body": body if status_code < 400 else body[:2000],
                        "started": started,
                        "received": received,
                    }
                )
        except Exception:
            pass

    def capture_failed(request: Any) -> None:
        try:
            if ignore_pages and request.frame.page in ignore_pages:
                return
            method = request.method.upper()
            if method not in {"POST", "PUT", "PATCH", "DELETE"} or _submit_endpoint_kind(request.url) == "excluded":
                return
            received = time.time()
            timing = getattr(request, "timing", None)
            started = (timing["startTime"] / 1000) if isinstance(timing, dict) and timing.get("startTime") else received
            responses.append(
                {
                    "url": request.url,
                    "method": method,
                    "http_status": 0,
                    "failure": str(getattr(request, "failure", "") or "requestfailed")[:160],
                    "body": "",
                    "started": started,
                    "received": received,
                }
            )
        except Exception:
            pass

    page.on("response", capture)
    try:
        page.on("requestfailed", capture_failed)
    except Exception:
        pass


def summarize_submit_responses(responses: list[dict[str, Any]]) -> str:
    """Build a concise, sanitized diagnostic summary of post-click write network outcomes."""
    if not responses:
        return "点提交后未捕获到后台写请求响应（可能前端校验拦截或接口静默无响应）"
    parts: list[str] = []
    for item in responses[-3:]:
        raw_url = str(item.get("url") or "")
        path = urllib.parse.urlsplit(raw_url).path or raw_url[:60]
        method = str(item.get("method") or "POST").upper()
        failure = str(item.get("failure") or "").strip()
        if failure:
            parts.append(f"{method} {path} -> 请求失败({failure[:80]})")
            continue
        status_code = item.get("http_status")
        status_tag = f"HTTP {status_code}" if status_code is not None else "HTTP 2xx"
        msg = ""
        parsed = _response_object(str(item.get("body") or ""))
        if isinstance(parsed, dict):
            raw_msg = parsed.get("msg") or parsed.get("msgInfo") or parsed.get("message") or ""
            if isinstance(raw_msg, str):
                msg = re.sub(r"\s+", " ", raw_msg).strip()[:60]
        parts.append(f"{method} {path} -> {status_tag}" + (f"（{msg}）" if msg else ""))
    return "；".join(parts)[:240]


def responses_since(responses: list, offset: int, clicked_at: float) -> list:
    return [r for r in responses[offset:] if r.get("started", clicked_at) >= clicked_at
            and r.get("received", clicked_at) >= clicked_at]


def explicit_receipt(result):
    return receipt_code(result.get("receipt_no") or result.get("reference") or result.get("query_code"))


def execution_receipt(result):
    legacy = str(result.get("completed_by") or "")
    fallback = legacy.removeprefix("receipt_keyword:") if legacy.startswith("receipt_keyword:") else ""
    return explicit_receipt(result) or receipt_code(fallback)


def confirmed_execution(result, spec=None, *, channel=""):
    if not result.get("ok") or result.get("not_submitted"):
        return False
    status = result.get("status")
    if status == "SUBMITTED_VIA_SMS" and not (spec or {}).get("sms_submit"):
        return False
    if channel.startswith("petition"):
        return bool(explicit_receipt(result))
    if execution_receipt(result):
        return True
    proof = str(result.get("completed_by") or "")
    if proof in {"portal_json:status=1", "agent_l1:portal_json:status=1", "agent_verify:portal_json:status=1"}:
        return True
    prefix, _, quote = proof.partition(":")
    if prefix not in {"receipt_keyword", "agent_l1", "agent_verify", "agent_vision", "ai_vision"}:
        return False
    keywords = (spec or {}).get("receipt_keywords") or ()
    return bool(submission_text_evidence(quote, "", keywords)[0] or verified_receipt(quote, quote, "")[0])


def checked_execution(record, result, spec=None):
    if (result.get("ok") or result.get("confirmed")) and not confirmed_execution(result, spec, channel=record["channel"]):
        return dict(result, ok=False, status="SUBMISSION_UNKNOWN", confirmed=False)
    return result


def handover_result(marker, before, keywords):
    marker, code = submission_text_evidence(marker, before, keywords)
    return {"ok": bool(marker), "status": "HANDOVER_COMPLETED" if marker else "SUBMISSION_UNKNOWN",
            "receipt_no": code, "completed_by": f"receipt_keyword:{marker}" if marker else "user_finish_button"}


def ai_success(channel, body, markers, quote=None):
    evidence, code = submission_text_evidence(body, "", markers)
    if channel.startswith("petition") and not code:
        return ""
    if quote is None:
        return evidence if any(marker and marker in evidence for marker in markers) else ""
    if not quote or quote not in body:
        return ""
    if (evidence and evidence in quote) or (code and not channel.startswith("petition")):
        return quote
    return verified_receipt(quote, body, "")[0]


def mail_evidence(text, before, markers):
    return bool(_fresh_completion(text, before, re.compile("|".join(map(re.escape, markers))))[0])


def mail_verdict(verdict, text, before):
    quote = verdict.get("evidence") or ""
    if verdict.get("verdict") != "confirmed_submitted" or not quote or quote not in text or quote in before:
        return False
    return bool(re.search(r"(?:邮件|投递请求)(?:已|已经)(?:成功)?(?:发送|受理|送达)", quote)
                and verified_receipt(quote, text, before)[0])


def adapter_receipt(receipt, submit_fn):
    """Adapters validate live evidence internally. External submit hooks must supply a receipt."""
    return bool(receipt and receipt.get("confirmed") and not receipt.get("not_submitted")
                and (submit_fn is None or execution_receipt(receipt) or receipt_code(receipt.get("case_no"))))


def petition_portal(channel, url):
    host = urllib.parse.urlsplit(url or "").hostname or ""
    return str(channel).startswith("petition") or host.endswith((".gdwsxf.gd.gov.cn", ".gjxfj.gov.cn"))


def require_petition_receipt(fn):
    """A manual finish button, semantic verdict or generic success page cannot close a petition."""
    @wraps(fn)
    def run(*, spec, **kwargs):
        result = fn(spec=spec, **kwargs)
        if spec.get("petition_receipt_required") or petition_portal(spec.get("channel"), spec.get("portal_url")):
            return checked_execution({"channel": "petition"}, result, spec)
        return result
    return run
