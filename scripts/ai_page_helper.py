#!/usr/bin/env python3
"""Layered AI web page helper (L0 learned selectors + L1 deterministic + L2 Gemini Vision/DOM).

Provides two fail-closed capabilities shared across portal adapters:
  1. Adaptive control location (`locate_control_with_ai`): tries learned selectors and
     deterministic selectors first (zero token); only when a portal redesign breaks L0/L1
     does it ask Gemini Vision/Flash to identify the target element from sanitized DOM
     metadata + optional screenshot, validates safety against high-risk button blocklists,
     and persists working self-healed selectors for future zero-token hits.
  2. Semantic submission outcome verification (`verify_submission_outcome_with_ai`):
     evaluates explicit error/success markers first (L1); only when neither matches
     does it ask Gemini to classify the post-submit page into `confirmed_submitted`,
     `confirmed_not_submitted`, or fail-closed `unknown`.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from io_utils import atomic_write_json, file_lock
from modal_resolver import is_high_risk_button

DEFAULT_LEARNED_SELECTORS_PATH = Path.home() / ".config/legal-advisor/learned_selectors.json"

# Redact Chinese 18-digit ID numbers and 11-digit mobile numbers before sending text to L2 AI.
# Avoid \b because Python treats Chinese characters as \w word characters.
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def sanitize_text_for_ai(text: str, *, max_chars: int = 1200) -> str:
    """Redact personal ID/mobile numbers and normalize whitespace before sending page text to L2 AI."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = _ID_CARD_RE.sub("[ID_REDACTED]", cleaned)
    cleaned = _MOBILE_RE.sub("[PHONE_REDACTED]", cleaned)
    return cleaned[:max_chars]


def _selectors_store_path(store_path: Path | str | None = None) -> Path:
    if store_path is not None:
        return Path(store_path)
    env_p = os.environ.get("LEGAL_LEARNED_SELECTORS_PATH", "").strip()
    return Path(env_p).expanduser() if env_p else DEFAULT_LEARNED_SELECTORS_PATH


def load_learned_selector(
    channel: str,
    field_key: str,
    *,
    store_path: Path | str | None = None,
) -> str:
    p = _selectors_store_path(store_path)
    if not p.is_file():
        return ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ""
        entry = ((data.get("channels") or {}).get(channel) or {}).get(field_key)
        if isinstance(entry, dict):
            return str(entry.get("selector") or "").strip()
        if isinstance(entry, str):
            return entry.strip()
    except Exception:
        return ""
    return ""


def save_learned_selector(
    channel: str,
    field_key: str,
    selector: str,
    *,
    note: str = "",
    store_path: Path | str | None = None,
) -> bool:
    sel = str(selector or "").strip()
    if not channel or not field_key or not sel:
        return False
    p = _selectors_store_path(store_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p):
        data: dict[str, Any] = {"channels": {}}
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {"channels": {}}
        channels = data.setdefault("channels", {})
        ch_map = channels.setdefault(channel, {})
        ch_map[field_key] = {
            "selector": sel,
            "note": sanitize_text_for_ai(note, max_chars=120),
            "updated_at": int(time.time()),
            "miss_count": 0,
        }
        atomic_write_json(p, data, mode=0o600)
    return True


def record_learned_selector_miss(
    channel: str,
    field_key: str,
    *,
    max_misses: int = 2,
    store_path: Path | str | None = None,
) -> bool:
    """Increment miss count for a learned L0 selector and auto-evict when stale.

    Returns True if the stale selector was evicted.
    """
    if not channel or not field_key:
        return False
    p = _selectors_store_path(store_path)
    if not p.is_file():
        return False
    evicted = False
    with file_lock(p):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        ch_map = (data.get("channels") or {}).get(channel)
        if not isinstance(ch_map, dict) or field_key not in ch_map:
            return False
        entry = ch_map[field_key]
        if isinstance(entry, str):
            entry = {"selector": entry, "miss_count": 0}
        if not isinstance(entry, dict):
            return False
        misses = int(entry.get("miss_count") or 0) + 1
        if misses >= max(1, int(max_misses)):
            del ch_map[field_key]
            evicted = True
        else:
            entry["miss_count"] = misses
            ch_map[field_key] = entry
        atomic_write_json(p, data, mode=0o600)
    return evicted


def extract_interactive_elements(page: Any, *, limit: int = 40) -> list[dict[str, Any]]:
    """Extract sanitized metadata of visible interactive elements without reading input values."""
    try:
        raw = page.evaluate(
            """(maxItems) => {
                const sels = "input, textarea, select, button, a, [role='button'], [role='textbox'], [role='tab'], ul.tag-editor, span.u-btn, iframe";
                const nodes = Array.from(document.querySelectorAll(sels));
                const priority = [];
                const normal = [];
                for (const el of nodes) {
                    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
                    const visible = Boolean(el.offsetParent !== null || (rect && rect.width > 0 && rect.height > 0));
                    if (!visible) continue;
                    const type = (el.type || "").toLowerCase();
                    if (type === "hidden") continue;
                    const tag = el.tagName.toLowerCase();
                    const txt = (el.innerText || "").trim();
                    const isAuthAnchor = tag === "a" && txt.length > 0 && txt.length <= 28 && /(登录|认证|注册|验证|扫码|密码|短信)/.test(txt);
                    const isFormCtrl = tag === "input" || tag === "textarea" || tag === "select" || tag === "button";
                    if (isFormCtrl || isAuthAnchor) {
                        priority.push(el);
                    } else {
                        normal.push(el);
                    }
                }
                const ordered = priority.concat(normal);
                const out = [];
                for (const el of ordered) {
                    if (out.length >= maxItems) break;
                    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
                    const type = (el.type || "").toLowerCase();
                    const parentText = el.parentElement ? (el.parentElement.innerText || "").trim().slice(0, 60) : "";
                    const inFooter = Boolean(el.closest && el.closest("footer, #footer, .footer, .foot, .card-code, .copyright"));
                    out.push({
                        idx: out.length,
                        tag: el.tagName.toLowerCase(),
                        type: type,
                        name: (el.name || "").slice(0, 40),
                        id: (el.id || "").slice(0, 40),
                        cls: (el.className || "").toString().trim().slice(0, 80),
                        placeholder: (el.placeholder || "").slice(0, 60),
                        aria: (el.getAttribute("aria-label") || "").slice(0, 60),
                        text: (el.innerText || "").trim().slice(0, 60),
                        parent_text: parentText,
                        in_footer: inFooter,
                        rect: rect ? {
                            x: Math.round(rect.x || 0),
                            y: Math.round(rect.y || 0),
                            w: Math.round(rect.width || 0),
                            h: Math.round(rect.height || 0),
                        } : null
                    });
                }
                return out;
            }""",
            max(1, min(60, int(limit))),
        )
        if not isinstance(raw, list):
            return []
        sanitized: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            sanitized.append(
                {
                    "idx": int(item.get("idx", len(sanitized))),
                    "tag": str(item.get("tag") or ""),
                    "type": str(item.get("type") or ""),
                    "name": str(item.get("name") or ""),
                    "id": str(item.get("id") or ""),
                    "cls": str(item.get("cls") or ""),
                    "placeholder": sanitize_text_for_ai(str(item.get("placeholder") or ""), max_chars=60),
                    "aria": sanitize_text_for_ai(str(item.get("aria") or ""), max_chars=60),
                    "text": sanitize_text_for_ai(str(item.get("text") or ""), max_chars=60),
                    "parent_text": sanitize_text_for_ai(str(item.get("parent_text") or ""), max_chars=60),
                    "in_footer": bool(item.get("in_footer", False)),
                    "rect": item.get("rect") if isinstance(item.get("rect"), dict) else None,
                }
            )
        return sanitized
    except Exception:
        return []


def _call_gemini_json(
    prompt: str,
    *,
    screenshot_path: Path | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: int = 25,
) -> dict[str, Any] | None:
    if str(env.get("AI_PAGE_HELPER", "on")).strip().lower() in {"0", "false", "off", "no"}:
        return None

    import ai_service_client as _asc

    total_budget = max(10, min(180, int(timeout)))
    shared_deadline = time.monotonic() + float(total_budget)
    model = str(
        env.get("AI_PAGE_HELPER_MODEL")
        or env.get("MODAL_VISION_MODEL")
        or env.get("CAPTCHA_GEMINI_MODEL")
        or _asc.DEFAULT_GEMINI_VISION_MODEL
    ).strip()
    has_fallback = bool(
        _asc._resolve_gateway_url(env)
        or _asc._resolve_base_url(env)
        or str(env.get("GEMINI_API_KEY") or env.get("CAPTCHA_GEMINI_API_KEY") or "").strip()
    )
    agy_budget = _asc._agy_planner_budget(total_budget, has_fallback=has_fallback)

    # Prefer local sandboxed `agy` subscription for webpage planning; fall back to gateway only on failure.
    agy_res = _asc.call_agy_cli_json(
        prompt,
        image_path=screenshot_path,
        model=model,
        timeout_seconds=agy_budget,
        env=env,
        opener=opener,
        diag_tag="ai_page_helper",
    )
    if isinstance(agy_res, dict):
        return agy_res

    remaining = shared_deadline - time.monotonic()
    if remaining > 1.0:
        try:
            import captcha_solver as cs

            ai_res = cs.call_aiservice_json(
                prompt,
                {"type": "object", "additionalProperties": True},
                image_path=screenshot_path,
                complexity="standard",
                timeout_seconds=max(5, int(remaining)),
                env=env,
                opener=opener,
            )
            if isinstance(ai_res, dict):
                return ai_res
        except Exception:
            pass

    remaining = shared_deadline - time.monotonic()
    if remaining <= 1.0:
        return None
    return _asc.call_gemini_direct_json(
        prompt,
        image_path=screenshot_path,
        model=model,
        timeout_seconds=max(5, int(remaining)),
        env=env,
        opener=opener,
        diag_tag="ai_page_helper",
    )


def _build_selector_from_element(el: dict[str, Any]) -> str:
    tag = str(el.get("tag") or "").strip()
    el_id = str(el.get("id") or "").strip()
    el_name = str(el.get("name") or "").strip()
    el_cls = str(el.get("cls") or "").strip()
    el_ph = str(el.get("placeholder") or "").strip()
    if el_id and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", el_id):
        return f"#{el_id}"
    if tag and el_name and re.fullmatch(r"[A-Za-z0-9_.-]+", el_name):
        return f"{tag}[name='{el_name}']:visible"
    if tag and el_cls:
        stable_tokens = [tok for tok in el_cls.split() if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{2,}", tok)][:2]
        if stable_tokens:
            return f"{tag}.{'.'.join(stable_tokens)}:visible"
    if tag and el_ph and "'" not in el_ph:
        return f"{tag}[placeholder*='{el_ph[:20]}']:visible"
    return ""


def _selector_is_usable(page: Any, selector: str) -> bool:
    if not selector:
        return False
    try:
        return page.locator(selector).count() > 0
    except Exception:
        return False


def _selector_target_risk_text(page: Any, selector: str) -> str:
    """Inspect visible text/attributes of the actual element matched by selector."""
    try:
        loc = page.locator(selector)
        target = getattr(loc, "first", loc)
        chunks: list[str] = []
        inner_fn = getattr(target, "inner_text", None)
        if callable(inner_fn):
            try:
                txt = inner_fn(timeout=800)
                if txt:
                    chunks.append(str(txt))
            except TypeError:
                txt = inner_fn()
                if txt:
                    chunks.append(str(txt))
            except Exception:
                pass
        attr_fn = getattr(target, "get_attribute", None)
        if callable(attr_fn):
            for attr in ("aria-label", "value", "title"):
                try:
                    val = attr_fn(attr)
                    if val:
                        chunks.append(str(val))
                except Exception:
                    pass
        return " ".join(chunks).strip()
    except Exception:
        return ""


_NON_SIGN_HIGH_RISK_RE = re.compile(
    r"(支付|缴费|付款|撤诉|撤回起诉|撤回申请|放弃|删除|注销|作废|和解|人脸识别|实人核验|刷脸)"
)


def _blocked_by_risk_policy(probe: str, *, allow_high_risk: bool, allow_sign_only: bool) -> bool:
    if allow_high_risk:
        return False
    if allow_sign_only:
        return bool(_NON_SIGN_HIGH_RISK_RE.search(probe))
    return is_high_risk_button(probe)


def locate_control_with_ai(
    page: Any,
    *,
    channel: str,
    field_key: str,
    description: str,
    fallback_selectors: tuple[str, ...] | list[str] = (),
    screenshot_path: Path | None = None,
    allow_high_risk: bool = False,
    allow_sign_only: bool = False,
    store_path: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Locate a web control using L0 learned selector -> L1 deterministic -> L2 AI self-healing."""
    learned = load_learned_selector(channel, field_key, store_path=store_path)
    if learned:
        if _selector_is_usable(page, learned):
            live_l0 = "" if allow_high_risk else _selector_target_risk_text(page, learned)
            if live_l0 and _blocked_by_risk_policy(
                live_l0, allow_high_risk=allow_high_risk, allow_sign_only=allow_sign_only
            ):
                record_learned_selector_miss(channel, field_key, store_path=store_path)
            else:
                return {"ok": True, "tier": "L0", "selector": learned, "reason": "命中历史自愈选择器"}
        else:
            record_learned_selector_miss(channel, field_key, store_path=store_path)

    for sel in fallback_selectors:
        if _selector_is_usable(page, sel):
            return {"ok": True, "tier": "L1", "selector": sel, "reason": "命中确定性选择器"}

    elements = [] if env.get("AI_PAGE_HELPER") == "off" else extract_interactive_elements(page, limit=40)
    if not elements:
        return {"ok": False, "tier": "NONE", "selector": "", "reason": "页面未提取到可见交互控件"}

    risk_rule = (
        "安全红线：绝不能选择支付、缴费、删除、撤诉、放弃权利、注销等高危按钮；如果不确定则返回 found=false。\n"
        if allow_sign_only
        else "安全红线：绝不能选择支付、缴费、签收、删除、撤诉、注销等高危按钮；如果不确定则返回 found=false。\n"
    )
    prompt = (
        "你是网页自动化控件定位器。当前预设 CSS 选择器均失效，请根据目标控件描述与页面可见控件清单，"
        "找出最匹配的一个控件，只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"found":true或false,"idx":整数或-1,"selector":"稳定CSS选择器或空字符串","reason":"不超过40字中文说明"}\n'
        + risk_rule
        + f"渠道：{channel}\n"
        f"目标字段键：{field_key}\n"
        f"目标控件描述：{description}\n"
        f"可见交互控件列表：{json.dumps(elements, ensure_ascii=False)}"
    )
    ai_res = _call_gemini_json(prompt, screenshot_path=screenshot_path, env=env, opener=opener)
    if not ai_res or not ai_res.get("found"):
        return {
            "ok": False,
            "tier": "L2_MISS",
            "selector": "",
            "reason": str((ai_res or {}).get("reason") or "AI 未能确认匹配控件"),
        }

    chosen_el: dict[str, Any] | None = None
    try:
        idx = int(ai_res.get("idx", -1))
        for el in elements:
            if el["idx"] == idx:
                chosen_el = el
                break
    except (TypeError, ValueError):
        chosen_el = None

    if chosen_el is not None and not allow_high_risk:
        risk_probe = f"{chosen_el.get('text', '')} {chosen_el.get('aria', '')}"
        if _blocked_by_risk_policy(risk_probe, allow_high_risk=allow_high_risk, allow_sign_only=allow_sign_only):
            return {
                "ok": False,
                "tier": "L2_BLOCKED",
                "selector": "",
                "reason": f"安全红线拦截高危控件：{risk_probe.strip()[:40]}",
            }

    candidate_selectors: list[str] = []
    ai_sel = str(ai_res.get("selector") or "").strip()
    if ai_sel:
        candidate_selectors.append(ai_sel)
    if chosen_el is not None:
        derived = _build_selector_from_element(chosen_el)
        if derived not in ("", *candidate_selectors):
            candidate_selectors.append(derived)

    for cand in candidate_selectors:
        if _selector_is_usable(page, cand):
            if not allow_high_risk:
                live_probe = _selector_target_risk_text(page, cand)
                if live_probe and _blocked_by_risk_policy(
                    live_probe, allow_high_risk=allow_high_risk, allow_sign_only=allow_sign_only
                ):
                    return {
                        "ok": False,
                        "tier": "L2_BLOCKED",
                        "selector": "",
                        "reason": f"安全红线拦截高危目标控件：{live_probe[:40]}",
                    }
            save_learned_selector(
                channel,
                field_key,
                cand,
                note=str(ai_res.get("reason") or description),
                store_path=store_path,
            )
            return {
                "ok": True,
                "tier": "L2",
                "selector": cand,
                "reason": str(ai_res.get("reason") or "AI 自愈定位成功并已沉淀选择器"),
            }

    return {
        "ok": False,
        "tier": "L2_UNVERIFIED",
        "selector": "",
        "reason": "AI 建议的选择器未在当前页面验证命中，按 fail-closed 中止",
    }


def smart_locate(
    page: Any,
    *,
    channel: str,
    field_key: str,
    description: str,
    selectors: tuple[str, ...] | list[str] = (),
    allow_high_risk: bool = False,
    screenshot_path: Path | None = None,
    store_path: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[Any | None, dict[str, Any]]:
    """Unified L0 -> L1 -> L2 control locator returning `(locator, info)`."""
    res = locate_control_with_ai(
        page,
        channel=channel,
        field_key=field_key,
        description=description,
        fallback_selectors=selectors,
        screenshot_path=screenshot_path,
        allow_high_risk=allow_high_risk,
        store_path=store_path,
        env=env,
        opener=opener,
    )
    if res.get("ok") and res.get("selector"):
        try:
            return page.locator(str(res["selector"])).first, res
        except Exception:
            return None, {**res, "ok": False, "reason": "locator_creation_failed"}
    return None, res


def verify_submission_outcome_with_ai(
    page_text: str,
    *,
    channel: str,
    action_desc: str,
    screenshot_path: Path | None = None,
    success_markers: tuple[str, ...] | list[str] = (),
    error_markers: tuple[str, ...] | list[str] = (),
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Verify post-submit page outcome using L1 deterministic markers with L2 AI semantic fallback.

    Always fails closed (`verdict="unknown"`) when evidence is ambiguous or L2 is unavailable.
    """
    raw = str(page_text or "")
    for err_kw in error_markers:
        if err_kw and err_kw in raw:
            return {
                "verdict": "confirmed_not_submitted",
                "tier": "L1",
                "evidence": err_kw,
                "reason": f"命中明确失败提示：{err_kw}",
            }
    from submission_evidence import ai_success
    evidence = ai_success(channel, raw, success_markers)
    if evidence:
        return {"verdict": "confirmed_submitted", "tier": "L1", "evidence": evidence, "reason": evidence}

    sanitized_text = sanitize_text_for_ai(raw, max_chars=1200)
    prompt = (
        "你是政务/法院/邮箱提交结果核验器。预设固定关键词未命中，请根据当前页面文本（及截图）"
        "判断本次提交的实际状态，只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"verdict":"confirmed_submitted|confirmed_not_submitted|unknown",'
        '"evidence":"页面上支撑判断的原句（不超过50字）",'
        '"reason":"不超过60字的中文结论"}\n'
        "判定红线（防重发第一）：\n"
        "1. confirmed_submitted：必须看到明确的“提交成功/邮件已发送/受理编号/查询码”等主内容区确认信息；"
        "绝不能把左侧导航栏的“已发送”“我的申请”文件夹名称当成发送成功；\n"
        "2. confirmed_not_submitted：必须看到明确的校验报错、未登录跳转、发送失败或弹窗阻止提交；\n"
        "3. unknown：凡有丝毫不确定、仍在加载或无明确回执，必须返回 unknown。\n"
        f"渠道：{channel}\n"
        f"本次操作：{action_desc}\n"
        f"页面文本摘要：{sanitized_text}"
    )
    ai_res = _call_gemini_json(prompt, screenshot_path=screenshot_path, env=env, opener=opener)
    if not ai_res:
        return {
            "verdict": "unknown",
            "tier": "L2_UNAVAILABLE",
            "evidence": "",
            "reason": "未命中固定回执词且 AI 核验不可用，按防重红线返回 unknown",
        }
    verdict = str(ai_res.get("verdict") or "unknown").strip()
    if verdict == "confirmed_submitted" and not ai_success(channel, raw, success_markers, ai_res.get("evidence") or ""):
        verdict = "unknown"
    if verdict not in {"confirmed_submitted", "confirmed_not_submitted", "unknown"}:
        verdict = "unknown"
    return {
        "verdict": verdict,
        "tier": "L2",
        "evidence": sanitize_text_for_ai(str(ai_res.get("evidence") or ""), max_chars=80),
        "reason": sanitize_text_for_ai(str(ai_res.get("reason") or ""), max_chars=100),
    }


def plan_semantic_prefill_spec(
    page: Any,
    *,
    channel: str,
    portal_url: str,
    field_values: Mapping[str, str],
    intent_summary: str = "",
    screenshot_path: Path | None = None,
    template_store_path: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Build a declarative prefill_spec via L0 template cache or L2 semantic form planning.

    Safety boundary:
      - Never includes high-risk / submit / payment / delete selectors.
      - Generated specs only fill form fields and MUST pass ApprovalStore + gate_check
        before any controlled submission.
    """
    tpath = (
        Path(template_store_path).expanduser()
        if template_store_path is not None
        else Path.home() / ".config/legal-advisor/learned_form_specs.json"
    )
    import form_job
    cache_key = f"{channel}::{portal_url.split('?')[0]}"
    elements = form_job.semantic_fields(page)
    cached_mapping: dict[str, str] = {}
    if tpath.is_file():
        try:
            raw = json.loads(tpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get(cache_key), dict):
                cached_mapping = {
                    str(k): str(v) for k, v in raw[cache_key].items() if k and v
                }
        except Exception:
            cached_mapping = {}

    if cached_mapping and all(
        k in cached_mapping and form_job.semantic_ok(page, elements, cached_mapping[k], field_values[k])
        for k in field_values
    ):
        fields = [
            {"selector": cached_mapping[k], "value": str(v), "field_key": k}
            for k, v in field_values.items()
        ]
        return {
            "ok": True,
            "tier": "L0",
            "spec": form_job.semantic_spec(page, channel, portal_url, fields),
        }

    if not elements:
        return {"ok": False, "tier": "NONE", "reason": "页面未提取到可见表单控件", "spec": {}}

    prompt = (
        "你是政务表单语义规划器。请根据待填语义字段键和当前页面可见控件清单，为每个字段匹配清单中的控件编号，"
        "只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"mappings":{"字段键":控件编号}}\n'
        "安全红线：只映射输入框/文本域/下拉框，绝不能映射提交/发送/缴费/签收/删除/撤诉按钮。\n"
        f"渠道：{channel}\n"
        f"意图：{sanitize_text_for_ai(intent_summary, max_chars=80)}\n"
        f"待填字段键：{json.dumps(list(field_values.keys()), ensure_ascii=False)}\n"
        f"可见控件列表：{json.dumps(elements, ensure_ascii=False)}"
    )
    ai_res = _call_gemini_json(prompt, screenshot_path=screenshot_path, env=env, opener=opener)
    raw_map = (ai_res or {}).get("mappings") if isinstance(ai_res, dict) else None
    if not isinstance(raw_map, dict) or not raw_map:
        return {"ok": False, "tier": "L2_MISS", "reason": "AI 未能生成有效表单字段映射", "spec": {}}

    verified_map: dict[str, str] = {}
    fields_out: list[dict[str, str]] = []
    for key, val in field_values.items():
        sel = form_job.semantic_selector(elements, raw_map.get(key))
        if not form_job.semantic_ok(page, elements, sel, val):
            continue
        verified_map[key] = sel
        fields_out.append({"selector": sel, "value": str(val), "field_key": key})

    if not fields_out:
        return {"ok": False, "tier": "L2_BLOCKED", "reason": "映射选择器均不可用或被安全红线拦截", "spec": {}}

    tpath.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(tpath):
        store_data: dict[str, Any] = {}
        if tpath.is_file():
            try:
                loaded = json.loads(tpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    store_data = loaded
            except Exception:
                store_data = {}
        store_data[cache_key] = verified_map
        atomic_write_json(tpath, store_data, mode=0o600)

    return {
        "ok": True,
        "tier": "L2",
        "spec": form_job.semantic_spec(page, channel, portal_url, fields_out),
    }


_NON_CAPTCHA_IMAGE_MARKERS: tuple[str, ...] = (
    "logo",
    "icon",
    "avatar",
    "banner",
    "qrcode",
    "qr-code",
    "qr_code",
    "conac",
    "bszs",
    "jiucuo",
    "party",
    "dzjg",
    "gov-badge",
    "weibo",
    "weixin",
    "wechat",
    "alipay",
    "footer",
    "党政机关",
    "找错",
    "纠错",
    "公众号",
    "扫一扫",
)

_EXPLICIT_CAPTCHA_IMAGE_SELECTORS: tuple[str, ...] = (
    "#cimg:visible",
    "a.code img:visible",
    ".code img:visible",
    ".captcha-body img:visible",
    ".captcha img:visible",
    "img[src*='/password/image' i]:visible",
    "img[src*='captcha' i]:visible",
    "img[src*='verify' i]:visible",
    "img[src*='yzm' i]:visible",
    "img[src*='validcode' i]:visible",
    "img[src*='checkcode' i]:visible",
    "img[id*='captcha' i]:visible",
    "img[id*='verify' i]:visible",
    "img[id*='yzm' i]:visible",
    "img[alt*='验证']:visible",
    "canvas[id*='code' i]:visible",
    "canvas[id*='captcha' i]:visible",
    "canvas[id*='verify' i]:visible",
)


def _safe_bounding_box(loc: Any) -> dict[str, float] | None:
    try:
        box = loc.bounding_box()
    except Exception:
        return None
    if not isinstance(box, dict):
        return None
    w = float(box.get("width") or 0)
    h = float(box.get("height") or 0)
    if w <= 0 or h <= 0:
        return None
    return {
        "x": float(box.get("x") or 0),
        "y": float(box.get("y") or 0),
        "width": w,
        "height": h,
    }


def _inspect_captcha_candidate_meta(loc: Any) -> dict[str, Any]:
    """Read lightweight non-sensitive DOM metadata of a candidate captcha image/canvas."""
    try:
        meta = loc.evaluate(
            """(el) => {
                const src = (el.getAttribute && el.getAttribute('src')) || '';
                const alt = (el.getAttribute && el.getAttribute('alt')) || '';
                const title = (el.getAttribute && el.getAttribute('title')) || '';
                const id = el.id || '';
                const cls = (el.className || '').toString();
                const inFooter = Boolean(el.closest && el.closest('footer, #footer, .footer, .foot, .card-code, .copyright, header, nav'));
                const parentCls = el.parentElement ? ((el.parentElement.className || '').toString() + ' ' + (el.parentElement.id || '')) : '';
                return {
                    tag: (el.tagName || '').toLowerCase(),
                    src: src.slice(0, 120),
                    alt: alt.slice(0, 60),
                    title: title.slice(0, 60),
                    id: id.slice(0, 60),
                    cls: cls.slice(0, 80),
                    parent_cls: parentCls.slice(0, 80),
                    in_footer: inFooter,
                    complete: el.tagName === 'IMG' ? Boolean(el.complete && (el.naturalWidth || 0) > 0) : true,
                };
            }"""
        )
        if isinstance(meta, dict):
            return meta
    except Exception:
        pass
    return {}


def _is_rejected_captcha_meta(meta: Mapping[str, Any]) -> bool:
    if bool(meta.get("in_footer")):
        return True
    if meta.get("complete") is False:
        return True
    probe = " ".join(
        str(meta.get(k) or "") for k in ("src", "alt", "title", "id", "cls", "parent_cls")
    ).lower()
    if any(tok in probe for tok in _NON_CAPTCHA_IMAGE_MARKERS):
        return True
    return False


def find_nearby_captcha_image(
    page: Any,
    input_locator: Any = None,
    *,
    extra_selectors: tuple[str, ...] | list[str] = (),
    trigger_focus: bool = True,
    wait_ms: int = 500,
) -> Any | None:
    """Locate the real graphic captcha image/canvas while rejecting footer badges & icons.

    Handles portals (such as 12315.cn) that lazy-load `<img id="cimg">` only after the
    captcha input receives focus, and filters out footer `data:image/` badges (e.g. gov
    emblems) using DOM context, aspect ratio, and spatial proximity to the captcha input.
    """
    if input_locator is not None and trigger_focus:
        try:
            focus_fn = getattr(input_locator, "focus", None)
            if callable(focus_fn):
                focus_fn(timeout=1500)
            else:
                input_locator.click(timeout=1500)
        except Exception:
            try:
                input_locator.click(timeout=1500)
            except Exception:
                pass
        try:
            page.wait_for_timeout(max(150, int(wait_ms)))
        except Exception:
            pass

    input_box = _safe_bounding_box(input_locator) if input_locator is not None else None
    input_cy = (input_box["y"] + input_box["height"] / 2.0) if input_box else None
    input_rx = (input_box["x"] + input_box["width"]) if input_box else None

    # Pass 1: explicit captcha selectors (extra_selectors first, then common portal patterns)
    ordered_explicit = list(dict.fromkeys([s for s in extra_selectors if s] + list(_EXPLICIT_CAPTCHA_IMAGE_SELECTORS)))
    for sel in ordered_explicit:
        try:
            locs = page.locator(sel)
            cnt = locs.count()
        except Exception:
            continue
        if cnt <= 0:
            continue
        for idx in range(min(cnt, 6)):
            cand = locs.nth(idx)
            meta = _inspect_captcha_candidate_meta(cand)
            if meta and _is_rejected_captcha_meta(meta):
                continue
            box = _safe_bounding_box(cand)
            if box is not None:
                if box["width"] < 35 or box["height"] < 16 or box["width"] > 380 or box["height"] > 150:
                    continue
                if input_cy is not None and sel not in extra_selectors:
                    cand_cy = box["y"] + box["height"] / 2.0
                    if abs(cand_cy - input_cy) > 260:
                        continue
            return cand

    # Pass 2: spatial proximity fallback for anonymous data:image / canvas captchas
    best_cand: Any = None
    best_score: float = float("inf")
    for sel in ("img[src^='data:image/']:visible", "canvas:visible", "img:visible", "[style*='background-image']:visible"):
        try:
            locs = page.locator(sel)
            cnt = locs.count()
        except Exception:
            continue
        for idx in range(min(cnt, 20)):
            cand = locs.nth(idx)
            meta = _inspect_captcha_candidate_meta(cand)
            if meta and _is_rejected_captcha_meta(meta):
                continue
            box = _safe_bounding_box(cand)
            if box is None:
                continue
            w, h = box["width"], box["height"]
            if w < 50 or h < 18 or w > 320 or h > 110:
                continue
            aspect = w / max(h, 1.0)
            # Reject square icons / badges (e.g. 61x65 gov emblem) and tall graphics
            if aspect < 1.25:
                continue
            if input_cy is not None and input_rx is not None:
                cand_cx = box["x"] + w / 2.0
                cand_cy = box["y"] + h / 2.0
                dy = abs(cand_cy - input_cy)
                dx = abs(cand_cx - input_rx)
                # Must sit near the captcha input row (never down in the page footer)
                if dy > 140 or dx > 420:
                    continue
                score = dy * 3.0 + dx
            else:
                if box["y"] > 720 or aspect < 1.45:
                    continue
                score = box["y"]
            if score < best_score:
                best_score = score
                best_cand = cand
    return best_cand


_LOGIN_SUCCESS_TEXT_MARKERS: tuple[str, ...] = (
    "退出登录",
    "安全退出",
    "个人中心",
    "我的办件",
    "我的投诉",
    "我的举报",
    "我的信访",
    "我的立案",
)
_LOGIN_HUMAN_TAKEOVER_MARKERS: tuple[str, ...] = (
    "人脸识别",
    "刷脸验证",
    "实人认证",
    "请使用手机扫一扫",
    "拖动滑块",
    "滑动验证",
    "点选",
)


def _match_first_selector(page: Any, selectors: tuple[str, ...] | list[str]) -> str:
    for sel in selectors:
        if sel and _selector_is_usable(page, sel):
            return sel
    return ""


_DECORATIVE_QR_MARKERS: tuple[str, ...] = (
    "footer",
    "公众号",
    "关注",
    "下载",
    "app",
    "微博",
    "小程序",
    "客户端",
    "contact",
    "card-code",
)


def _has_visible_login_qr(page: Any) -> bool:
    """Return True only when a non-footer, login-sized QR widget is visible above the fold."""
    qr_sels = (
        "img[src*='qr' i]:visible",
        "img[alt*='登录二维码']:visible",
        "canvas#qrcode:visible",
        ".qrcode:visible",
        "#qrcode:visible",
    )
    for sel in qr_sels:
        try:
            locs = page.locator(sel)
            cnt = locs.count()
        except Exception:
            continue
        for idx in range(min(cnt, 6)):
            cand = locs.nth(idx)
            meta = _inspect_captcha_candidate_meta(cand)
            if meta:
                if bool(meta.get("in_footer")):
                    continue
                probe = " ".join(str(meta.get(k) or "") for k in ("src", "alt", "title", "id", "cls", "parent_cls")).lower()
                if any(tok in probe for tok in _DECORATIVE_QR_MARKERS):
                    continue
            box = _safe_bounding_box(cand)
            if box is not None:
                if box["width"] < 120 or box["height"] < 120 or box["y"] > 720:
                    continue
            return True
    return False


def login_text(*labels):
    """Match a complete visible label. CSS unescapes the regex before JS sees it."""
    space = r"\\s*"
    choices = "|".join(space.join(label) for label in labels)
    return f":text-matches('^{space}({choices}){space}$'):visible"


LOGIN_BUTTON = ":is(button,a,span,div)" + login_text("登录", "立即登录")
SMS_BUTTON = ":is(button,a,span,div)" + login_text("获取验证码", "发送验证码", "重新发送验证码",
                                                 "获取短信验证码", "发送短信验证码", "重新发送短信验证码")


def inspect_login_page_with_ai(
    page: Any,
    *,
    channel: str,
    portal_url: str = "",
    screenshot_path: Path | None = None,
    store_path: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Adaptive login page classifier for unseen portals.
      - L0: previously learned per-channel login selectors (verified live on page).
      - L1: deterministic semantic/structural heuristics (zero token).
      - L2: sanitized DOM + optional screenshot classification via AI Gateway/Gemini
            when an unseen portal uses non-standard markup; validated selectors are persisted
            for zero-token reuse on subsequent visits.
    """
    cur_url = str(getattr(page, "url", "") or portal_url or "").lower()
    body_text = ""
    try:
        body_text = str(page.inner_text("body") or "")
    except Exception:
        body_text = ""

    # 1. Resolve controls from L0 cache + L1 deterministic patterns
    l1_candidates: dict[str, tuple[str, ...]] = {
        "account_input": (
            "input[name='userCode']:visible",
            "input[placeholder*='用户名']:visible",
            "input[placeholder*='账号']:visible",
            "input[placeholder*='证件']:visible",
            "input[placeholder*='手机']:visible",
            "input[name*='user' i]:visible",
            "input[name*='account' i]:visible",
            "input[id*='user' i]:visible",
        ),
        "password_input": (
            "input[name='passwd']:visible",
            "input[type='password']:visible",
            "input[placeholder*='密码']:visible",
        ),
        "phone_input": (
            "input[placeholder*='手机']:visible",
            "input[name*='phone' i]:visible",
            "input[name*='mobile' i]:visible",
            "input[id*='phone' i]:visible",
            "input[type='tel']:visible",
        ),
        "captcha_input": (
            "#code:visible",
            "input[placeholder*='图形验证码']:visible",
            "input[placeholder='验证码']:visible",
            "input[placeholder*='验证码']:not([placeholder*='短信']):visible",
            "input[name*='captcha' i]:visible",
            "input[name*='verify' i]:visible",
        ),
        "sms_input": (
            "input[placeholder*='短信验证码']:visible",
            "input[placeholder*='动态码']:visible",
            "input[name*='sms' i]:visible",
            "input[name*='otp' i]:visible",
        ),
        "sms_send_btn": (
            SMS_BUTTON,
            "button:has-text('获取验证码'):visible",
            "button:has-text('发送验证码'):visible",
            "button:has-text('获取短信验证码'):visible",
            "a:has-text('获取验证码'):visible",
        ),
        "submit_btn": (
            "#loginSubmit:visible, " + LOGIN_BUTTON,
            "button[type='submit']:visible",
            "button:has-text('登录'):visible",
            "a.btn:has-text('登录'):visible",
        ),
        "password_tab": (
            ":is(span,div,button,a,li,[role=tab])" + login_text("账号登录", "密码登录", "账号密码登录", "账密登录"),
            ":is(a,button,li,[role=tab]):has-text('密码登录'):visible",
            "li:has-text('账密登录'):visible",
        ),
        "sms_tab": (
            ":is(span,div,button,a,li,[role=tab])" + login_text("短信登录", "验证码登录", "手机登录"),
            ":is(a,button,li,[role=tab]):has-text('短信登录'):visible",
            "a:has-text('验证码登录'):visible",
            "li:has-text('手机登录'):visible",
        ),
        "qr_tab": (
            ":is(span,div,button,a,li,[role=tab])" + login_text("扫码登录", "二维码登录", "粤省事扫码"),
            ":is(a,button,li,[role=tab]):has-text('扫码登录'):visible",
            "a:has-text('二维码登录'):visible",
            "li:has-text('粤省事扫码'):visible",
        ),
        "sso_entry": (
            "a:has-text('统一身份认证'):visible",
            "button:has-text('统一身份认证'):visible",
            "a:has-text('政务服务网登录'):visible",
            "a:has-text('个人登录'):visible",
            "button:has-text('个人登录'):visible",
            "a:has-text('登录账号'):visible",
            "a:has-text('立即登录'):visible",
            "a:has-text('去登录'):visible",
            "button:has-text('去登录'):visible",
            "a:text-is('登录'):visible",
            "button:text-is('登录'):visible",
            LOGIN_BUTTON,
        ),
    }

    selectors: dict[str, str] = {}
    used_l0 = False
    for key, fallbacks in l1_candidates.items():
        learned = load_learned_selector(channel, f"login_{key}", store_path=store_path)
        if learned and _selector_is_usable(page, learned):
            selectors[key] = learned
            used_l0 = True
            continue
        if learned:
            record_learned_selector_miss(channel, f"login_{key}", store_path=store_path)
        hit = _match_first_selector(page, fallbacks)
        if hit:
            selectors[key] = hit

    has_pwd_form = bool(selectors.get("password_input"))
    has_sms_form = bool(selectors.get("phone_input") and selectors.keys() & {"sms_input", "sms_send_btn"})
    has_qr_hint = bool(selectors.get("qr_tab")) or _has_visible_login_qr(page)
    on_login_url = any(tok in cur_url for tok in ("/login", "signin", "sso", "oauth", "auth", "/cuser"))
    has_logged_in_marker = any(m in body_text for m in _LOGIN_SUCCESS_TEXT_MARKERS)

    if has_logged_in_marker and not any((selectors.get("sso_entry"), has_pwd_form, has_sms_form, on_login_url)):
        return {
            "ok": True,
            "tier": "L0" if used_l0 else "L1",
            "state": "already_logged_in",
            "supported_modes": [],
            "selectors": selectors,
            "reason": "页面已出现登录态标识且无可见登录表单",
        }

    # Prefer SSO redirect on portal landing pages that have an explicit login/SSO entry
    # and no live password/SMS form yet (avoid misclassifying announcements or footer QR codes).
    if selectors.get("sso_entry") and not has_pwd_form and not has_sms_form and not selectors.keys() & {"qr_tab", "sms_tab", "password_tab"}:
        return {
            "ok": True,
            "tier": "L0" if used_l0 else "L1",
            "state": "sso_redirect",
            "supported_modes": [],
            "selectors": selectors,
            "reason": "识别到登录/统一身份认证跳转入口",
        }

    supported_modes: list[str] = []
    if has_pwd_form or selectors.get("password_tab"):
        supported_modes.append("password")
    if has_sms_form or selectors.get("sms_tab"):
        supported_modes.append("sms")
    if has_qr_hint:
        supported_modes.append("qr")

    if supported_modes:
        return {
            "ok": True,
            "tier": "L0" if used_l0 else "L1",
            "state": "login_form",
            "supported_modes": supported_modes,
            "selectors": selectors,
            "reason": f"识别到可用登录方式：{', '.join(supported_modes)}",
        }

    if any(m in body_text for m in _LOGIN_HUMAN_TAKEOVER_MARKERS):
        return {
            "ok": True,
            "tier": "L1",
            "state": "human_takeover",
            "supported_modes": [],
            "selectors": selectors,
            "reason": "页面需要人脸/滑块或人工核验，建议转一次性接管",
        }

    if env.get("AI_PAGE_HELPER") == "off":
        return {"ok": False, "state": "unknown", "selectors": selectors}
    elements = extract_interactive_elements(page, limit=45)
    prompt = (
        "你是政务/服务网站登录页语义侦察器。请结合当前页面可见控件列表、页面摘要（及截图），"
        "判断页面处于何种登录阶段，并给出对应的稳定 CSS 选择器。只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"state":"already_logged_in|login_form|sso_redirect|human_takeover|unknown",'
        '"supported_modes":["password","sms","qr"],'
        '"selectors":{"account_input":"","password_input":"","phone_input":"","captcha_input":"",'
        '"sms_input":"","sms_send_btn":"","submit_btn":"","password_tab":"","sms_tab":"","qr_tab":"","sso_entry":""},'
        '"reason":"不超过50字中文说明"}\n'
        "安全红线：绝不选择页脚图标、支付/缴费/签收/删除/注销/撤诉等高危按钮；不确定则留空或返回 unknown。\n"
        f"渠道：{channel}\n"
        f"当前网址：{sanitize_text_for_ai(cur_url, max_chars=180)}\n"
        f"页面正文摘要：{sanitize_text_for_ai(body_text, max_chars=600)}\n"
        f"可见交互控件：{json.dumps(elements, ensure_ascii=False)}"
    )
    ai_res = _call_gemini_json(prompt, screenshot_path=screenshot_path, env=env, opener=opener)
    if not isinstance(ai_res, dict):
        return {
            "ok": False,
            "tier": "L2_UNAVAILABLE",
            "state": "unknown",
            "supported_modes": [],
            "selectors": selectors,
            "reason": "未识别到标准登录表单且 L2 视觉/DOM 侦察不可用",
        }

    state = str(ai_res.get("state") or "unknown").strip()
    if state not in {"already_logged_in", "login_form", "sso_redirect", "human_takeover", "unknown"}:
        state = "unknown"

    raw_sels = ai_res.get("selectors") if isinstance(ai_res.get("selectors"), dict) else {}
    allowed_keys = set(l1_candidates.keys()) | {"captcha_image"}
    for key in allowed_keys:
        cand = str(raw_sels.get(key) or "").strip()
        if not cand or not _selector_is_usable(page, cand):
            continue
        live_probe = _selector_target_risk_text(page, cand)
        if live_probe and is_high_risk_button(live_probe):
            continue
        selectors[key] = cand
        save_learned_selector(channel, f"login_{key}", cand, note=f"L2 login recon ({key})", store_path=store_path)

    modes_out = [
        str(m).strip().lower()
        for m in (ai_res.get("supported_modes") or [])
        if str(m).strip().lower() in {"password", "sms", "qr"}
    ]
    if not modes_out and state == "login_form":
        if selectors.get("password_input") or selectors.get("password_tab"):
            modes_out.append("password")
        if selectors.get("phone_input") or selectors.get("sms_tab"):
            modes_out.append("sms")
        if selectors.get("qr_tab"):
            modes_out.append("qr")

    return {
        "ok": state != "unknown",
        "tier": "L2",
        "state": state,
        "supported_modes": modes_out,
        "selectors": selectors,
        "reason": sanitize_text_for_ai(str(ai_res.get("reason") or "L2 登录页语义识别完成"), max_chars=80),
    }
