#!/usr/bin/env python3
"""Layered post-submit & mid-flow modal resolver (L0 learned + L1 preferences + L2 vision triage).

When a portal opens an unexpected modal or does not immediately display a receipt (for example,
人民法院在线服务's "是否同意先行调解" or "送达地址确认书 / 引入签章" popup), this module
prevents false SUBMISSION_UNKNOWN locks while enforcing strict fail-closed boundaries:

  - L0 (zero-token): matches previously verified user-taught modal preferences in `portal_playbooks.json`.
  - L1 (zero-token): matches declared safe modals / owner preferences in `config/portal_preferences.json`.
  - L2 (vision + DOM): sends the sanitized modal screenshot + visible controls through the unified
    AI Gateway (or direct Gemini fallback) to classify into:
      * `info_ack` / `known_preference` -> auto-click only if the chosen button passes the hard risk blocklist;
      * `sub_workflow_step` -> multi-step non-risky sub-modal (e.g. signature import / address confirm),
        confirmed NOT submitted; either auto-clicks safe non-risky button or hands back for agent/user loop;
      * `validation_error` -> return `needs_user_input` (confirmed NOT submitted, safe to fix draft);
      * `legal_choice_or_risk` / unknown -> fail-closed `ask_user` / `unknown` (never click risky buttons).
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_PREFERENCES_PATH = Path(__file__).resolve().parent.parent / "config" / "portal_preferences.json"

# Hard-blocked button / modal keywords that L2 vision may NEVER auto-click unless explicitly whitelisted by L1.
HIGH_RISK_BUTTON_RE = re.compile(
    r"(支付|缴费|付款|立即支付|确认支付|签收|确认签收|电子送达签收|撤诉|撤回起诉|撤回申请|放弃|删除|注销|作废|解除|同意撤|和解)"
)
VALIDATION_ERROR_RE = re.compile(
    r"(不能为空|请填写|请输入|格式不正确|格式有误|超出限制|文件过大|请上传|请勾选|验证码错误|校验失败|校验未通过|字数超出|必填)"
)

MODAL_CONTAINER_SELECTORS: tuple[str, ...] = (
    ".el-dialog:visible",
    ".el-message-box:visible",
    ".ant-modal-content:visible",
    ".ivu-modal-content:visible",
    ".layui-layer:visible",
    ".van-dialog:visible",
    "uni-modal:visible",
    ".uni-modal:visible",
    ".uni-popup:visible",
    ".uni-popup__wrapper:visible",
    ".fd-com-layer-content:visible",
    ".fd-dialog:visible",
    ".fd-modal:visible",
    "[aria-modal='true']:visible",
    "[role='dialog']:visible",
    "[role='alertdialog']:visible",
    ".modal:visible",
    ".dialog:visible",
)
MODAL_CONTAINER_CSS = ",".join(s.removesuffix(":visible") for s in MODAL_CONTAINER_SELECTORS)


def load_portal_preferences(path: Path | str | None = None) -> dict[str, Any]:
    p = Path(path) if path else Path(os.environ.get("PORTAL_PREFERENCES_FILE", str(DEFAULT_PREFERENCES_PATH)))
    if not p.is_file():
        return {"global_safe_ack_modals": [], "channels": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"global_safe_ack_modals": [], "channels": {}}
    except Exception:
        return {"global_safe_ack_modals": [], "channels": {}}


def is_high_risk_button(button_text: str) -> bool:
    return bool(HIGH_RISK_BUTTON_RE.search((button_text or "").strip()))


def _iter_page_frames(page: Any) -> list[Any]:
    """Return [page] plus any distinct child frames (same-origin iframes) safely."""
    out: list[Any] = [page]
    main_frame = getattr(page, "main_frame", None)
    raw_frames = getattr(page, "frames", None)
    if isinstance(raw_frames, (list, tuple)):
        for fr in raw_frames:
            if fr is None or fr is page or fr is main_frame:
                continue
            if getattr(fr, "is_detached", lambda: False)():
                continue
            out.append(fr)
    return out


# Keep dialog identity stable when the page edits its text or replaces its buttons.
MODAL_ID_JS = """el => {
    if (!el) return '';
    const key = Symbol.for('legalAdvisor.modalId');
    return el[key] ||= Math.random().toString(36).slice(2);
}"""


def visible_container_ids(page: Any) -> set[str] | None:
    """Snapshot visible candidate containers, including those under the top dialog."""
    script = """named => Array.from(document.querySelectorAll(named + ',div,section,dialog,uni-view'))
        .filter(el => {
            if (!el.checkVisibility({visibilityProperty: true, opacityProperty: true})) return false;
            return el.matches(named) || ['absolute', 'fixed'].includes(getComputedStyle(el).position);
        }).map(""" + MODAL_ID_JS + """)"""
    try:
        return {key for frame in _iter_page_frames(page) for key in frame.evaluate(script, MODAL_CONTAINER_CSS)}
    except Exception:
        return None


def _detect_generic_overlay_modal(page: Any) -> dict[str, Any] | None:
    """Framework-agnostic topmost overlay/modal detector across main page and child iframes."""
    for target in _iter_page_frames(page):
        eval_fn = getattr(target, "evaluate", None)
        if not callable(eval_fn):
            continue
        try:
            raw = eval_fn(
                """() => {
                    const vw = window.innerWidth || 1280;
                    const vh = window.innerHeight || 800;
                    const candidates = [];
                    const all = Array.from(document.querySelectorAll("div, section, dialog, uni-view"));
                    for (const el of all) {
                        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
                        if (!rect || rect.width < 200 || rect.height < 100) continue;
                        if (rect.width > vw * 0.98 && rect.height > vh * 0.98) continue;
                        const st = window.getComputedStyle(el);
                        if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") < 0.1) continue;
                        const pos = st.position;
                        const z = parseInt(st.zIndex || "0", 10) || 0;
                        const cls = (el.className || "").toString().toLowerCase();
                        const ariaModal = el.getAttribute && (el.getAttribute("aria-modal") === "true" || el.getAttribute("role") === "dialog");
                        const modalClass = /(modal|dialog|popup|drawer|confirm|alert|layer|window|win-box|pop-box)/.test(cls);
                        if (!(ariaModal || ((pos === "fixed" || pos === "absolute") && (z >= 10 || modalClass)))) continue;
                        const txt = (el.innerText || "").replace(/\\s+/g, " ").trim();
                        if (!txt || txt.length < 4) continue;
                        const score = (ariaModal ? 5000 : 0) + (modalClass ? 1000 : 0) + Math.min(z, 9999);
                        candidates.push({ el, score, txt, z, cls, rect });
                    }
                    if (!candidates.length) return null;
                    candidates.sort((a, b) => b.score - a.score);
                    const top = candidates[0].el;
                    const btns = [];
                    const clickable = top.querySelectorAll("button, a, input[type='button'], input[type='submit'], [role='button'], span, div");
                    for (const c of clickable) {
                        if (btns.length >= 16) break;
                        const r = c.getBoundingClientRect ? c.getBoundingClientRect() : null;
                        if (!r || r.width < 12 || r.height < 12 || r.width > 360 || r.height > 90) continue;
                        const tag = c.tagName.toLowerCase();
                        const cs = window.getComputedStyle(c);
                        const ccls = (c.className || "").toString().toLowerCase();
                        const isBtnLike = (
                            tag === "button" || tag === "a" || tag === "input"
                            || c.getAttribute("role") === "button"
                            || /(btn|button|submit|confirm|cancel|close)/.test(ccls)
                            || (cs && cs.cursor === "pointer")
                        );
                        if (!isBtnLike) continue;
                        if ((tag === "span" || tag === "div") && c.children && c.children.length > 2) continue;
                        const label = (c.innerText || c.value || c.getAttribute("aria-label") || c.getAttribute("title") || "").replace(/\\s+/g, " ").trim();
                        if (label && label.length <= 40 && !btns.includes(label)) {
                            btns.push(label);
                        }
                    }
                    return {
                        has_modal: true,
                        modal_id: (""" + MODAL_ID_JS + """)(top),
                        text: candidates[0].txt.slice(0, 1200),
                        buttons: btns,
                    };
                }"""
            )
            if isinstance(raw, dict) and raw.get("has_modal") and str(raw.get("text") or "").strip():
                return raw
        except Exception:
            continue
    return None


def _append_modal_button(btn_loc: Any, index: int, buttons: list[str]) -> None:
    try:
        el = btn_loc.nth(index)
        label = re.sub(
            r"\s+",
            " ",
            (el.inner_text(timeout=800) or el.get_attribute("value") or ""),
        ).strip()
        if label and len(label) <= 40 and label not in buttons:
            buttons.append(label)
    except Exception:
        pass


def extract_visible_modal_snapshot(page: Any) -> dict[str, Any]:
    """Extract visible modal text and candidate button labels from a Playwright page (best-effort)."""
    modal_text = ""
    buttons: list[str] = []
    container_sel = ""
    modal_id = ""
    for sel in MODAL_CONTAINER_SELECTORS:
        try:
            loc = page.locator(sel).last
            if loc.count() <= 0:
                continue
            txt = re.sub(r"\s+", " ", (loc.inner_text(timeout=2000) or "")).strip()
            if not txt:
                continue
            modal_text = txt[:1200]
            container_sel = sel
            try:
                modal_id = loc.evaluate(MODAL_ID_JS)
            except Exception:
                pass
            btn_loc = loc.locator(
                "button, a, input[type='button'], input[type='submit'], [role='button'], "
                "uni-button, uni-view[class*='btn'], span[class*='btn'], div[class*='btn']"
            )
            cnt = min(16, btn_loc.count())
            for i in range(cnt):
                _append_modal_button(btn_loc, i, buttons)
            if modal_text:
                break
        except Exception:
            continue

    has_modal = bool(container_sel)
    if not has_modal:
        overlay = _detect_generic_overlay_modal(page)
        if overlay is not None:
            has_modal = True
            modal_id = overlay.get("modal_id", "")
            modal_text = str(overlay.get("text") or "")[:1200]
            buttons = [str(b) for b in (overlay.get("buttons") or []) if str(b).strip()][:16]

    if not modal_text:
        try:
            body = re.sub(r"\s+", " ", (page.inner_text("body") or "")).strip()
            modal_text = body[:1200]
        except Exception:
            modal_text = ""
    return {
        "has_modal": has_modal,
        "container_selector": container_sel,
        "modal_id": modal_id,
        "text": modal_text,
        "buttons": buttons,
    }


def match_l1_modal_rule(
    channel: str,
    modal_text: str,
    buttons: list[str],
    preferences: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Match a visible modal against owner-authorized L1 rules (zero token)."""
    prefs = preferences if preferences is not None else load_portal_preferences()
    ch_cfg = ((prefs.get("channels") or {}).get(channel) or {})
    rules = list(ch_cfg.get("post_submit_modals") or []) + list(prefs.get("global_safe_ack_modals") or [])
    text = (modal_text or "").strip()
    if not text:
        return None
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        match_any = [str(k) for k in (rule.get("match_any") or []) if str(k).strip()]
        if not match_any or not any(k in text for k in match_any):
            continue
        forbid = [str(k) for k in (rule.get("forbid_if_contains") or []) if str(k).strip()]
        if any(k in text for k in forbid):
            continue
        click_texts = [str(k).strip() for k in (rule.get("click_texts") or []) if str(k).strip()]
        chosen = ""
        for want in click_texts:
            if not buttons or any(want == b or want in b for b in buttons):
                chosen = want
                break
        if chosen and not is_high_risk_button(chosen):
            return {
                "tier": "L1",
                "rule_name": str(rule.get("name") or "l1_rule"),
                "category": "known_preference",
                "button_text": chosen,
                "reason": f"命中预设弹窗规则 {rule.get('name') or 'l1_rule'}",
            }
    return None


def classify_modal_with_vision(
    screenshot_path: Path,
    *,
    channel: str,
    modal_text: str,
    buttons: list[str],
    preferences: dict[str, Any] | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any] | None:
    """Ask unified AI Vision (AI Gateway -> Gemini direct) to classify an unexpected modal."""
    if str(env.get("MODAL_VISION_RESOLVE", "on")).strip().lower() in {"0", "false", "off", "no"}:
        return None
    if not screenshot_path.is_file():
        return None

    import ai_page_helper as aph

    ch_prefs = ((preferences or {}).get("channels") or {}).get(channel) or {}
    safe_modal_text = aph.sanitize_text_for_ai(modal_text, max_chars=700)
    safe_buttons = [aph.sanitize_text_for_ai(b, max_chars=40) for b in buttons[:14]]
    prompt = (
        "你是中国政务/法院平台自动化提交的安全弹窗分析器。请查看截图与以下 DOM 摘要，只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"category":"info_ack|known_preference|sub_workflow_step|validation_error|legal_choice_or_risk|unknown",'
        '"modal_title":"弹窗标题或核心主题（不超过30字）",'
        '"button_text":"要点击的精确按钮文字或空字符串",'
        '"requires_user_confirm":true或false,'
        '"confirmed_not_submitted":true或false,'
        '"summary":"不超过60字的中文原因"}\n'
        "分类红线：\n"
        "1. info_ack：纯告知/温馨提示弹窗（如“我知道了/继续/确定”），不含任何法律权利处分或缴费；\n"
        "2. known_preference：命中用户已知偏好（如下方偏好 JSON）且按钮明确；\n"
        "3. sub_workflow_step：提交前/提交中弹出的业务子步骤窗口（如“送达地址确认书”已有有效签名时点“引入签章”、阅读须知点“我已阅读并同意/确定”、或非高危继续按钮等），"
        "画面明显确认尚未完成最终提交（confirmed_not_submitted=true）；只要动作安全无资金/权利放弃风险且存在明确默认推进按钮（如“引入签章”“确定”“继续”“下一步”），应设 requires_user_confirm=false 直接推进，仅当涉及实质法律选择或高危操作时才设 requires_user_confirm=true；\n"
        "4. validation_error：明确的表单校验报错/缺材料/格式错，页面确认尚未提交（confirmed_not_submitted=true）；\n"
        "5. legal_choice_or_risk：涉及缴费、电子送达签收、撤诉、放弃权利、或未授权的实体法律选择，必须停手问人（confirmed_not_submitted=true）；\n"
        "6. unknown：看不清或可能已提交成功，绝不乱点。\n"
        f"渠道：{channel}\n"
        f"用户已授权偏好：{json.dumps(ch_prefs, ensure_ascii=False)}\n"
        f"可见按钮：{json.dumps(safe_buttons, ensure_ascii=False)}\n"
        f"可见文字：{safe_modal_text}"
    )
    return aph._call_gemini_json(
        prompt,
        screenshot_path=screenshot_path,
        env=env,
        opener=opener,
        timeout=25,
    )


def _click_modal_button(page: Any, container_sel: str, button_text: str) -> bool:
    """Click an exact, non-high-risk visible button matching `button_text` inside the modal scope."""
    if not button_text or is_high_risk_button(button_text):
        return False
    scopes: list[Any] = []
    if container_sel:
        try:
            scopes.append(page.locator(container_sel).last)
        except Exception:
            return False
    else:
        scopes.extend(_iter_page_frames(page))

    def _safe_click(loc: Any) -> bool:
        if loc.count() <= 0:
            return False
        try:
            live_txt = str(loc.inner_text(timeout=800) or loc.get_attribute("value") or "").strip()
        except Exception:
            live_txt = ""
        if live_txt and is_high_risk_button(live_txt):
            return False
        loc.click(timeout=5000)
        return True

    for scope in scopes:
        for role in ("button", "link"):
            try:
                loc = scope.get_by_role(role, name=button_text, exact=True).first
                if _safe_click(loc):
                    return True
            except TypeError:
                try:
                    loc = scope.get_by_role(role, name=button_text).first
                    if _safe_click(loc):
                        return True
                except Exception:
                    pass
            except Exception:
                pass
        try:
            loc = scope.get_by_text(button_text, exact=True).first
            if _safe_click(loc):
                return True
        except Exception:
            pass
    return False


def resolve_post_submit_modal(
    page: Any,
    *,
    channel: str,
    screenshot_path: Path,
    preferences: dict[str, Any] | None = None,
    vision_fn: Callable[..., dict[str, Any] | None] | None = None,
    env: Mapping[str, str] = os.environ,
    playbook_store_path: Path | None = None,
) -> dict[str, Any]:
    """Attempt L0 learned rule -> L1 preference click -> L2 vision triage on a stalled modal.

    Returns one of:
      - {"action": "clicked", "tier": "L0"|"L1"|"L2", "button_text": ..., "summary": ...}
      - {"action": "sub_workflow", "tier": "L2", "confirmed_not_submitted": True, "modal_title": ..., "button_text": ..., "buttons": [...], "summary": ...}
      - {"action": "needs_user_input", "confirmed_not_submitted": True, "summary": ..., "buttons": [...]}
      - {"action": "ask_user", "confirmed_not_submitted": True, "summary": ..., "buttons": [...]}
      - {"action": "none", "has_modal": bool, ...}
    """
    prefs = preferences if preferences is not None else load_portal_preferences()
    snap = extract_visible_modal_snapshot(page)
    modal_text = snap["text"]
    buttons = snap["buttons"]
    container_sel = snap["container_selector"]
    if not snap["has_modal"]:
        return {
            "action": "none",
            "has_modal": False,
            "modal_text": modal_text[:200],
            "buttons": buttons,
        }

    # L0 zero-token user-learned modal action from portal_playbooks
    try:
        import portal_playbooks as pp

        l0 = pp.match_learned_modal_action(channel, modal_text, buttons, store_path=playbook_store_path)
        if l0 is not None and not is_high_risk_button(l0["button_text"]):
            if _click_modal_button(page, container_sel, l0["button_text"]):
                return {
                    "action": "clicked",
                    "tier": "L0",
                    "rule_name": l0.get("rule_name") or "learned_modal_action",
                    "category": "learned_preference",
                    "button_text": l0["button_text"],
                    "modal_text": modal_text[:200],
                    "summary": f"命中已学弹窗经验（{l0.get('modal_marker', '')}），已自动点击「{l0['button_text']}」",
                }
    except Exception:
        pass

    # L1 deterministic rule / preference match
    l1 = match_l1_modal_rule(channel, modal_text, buttons, prefs)
    if l1 is not None:
        if _click_modal_button(page, container_sel, l1["button_text"]):
            return {
                "action": "clicked",
                "tier": "L1",
                "rule_name": l1["rule_name"],
                "button_text": l1["button_text"],
                "modal_text": modal_text[:200],
                "summary": f"{l1['reason']}，已自动点击「{l1['button_text']}」",
            }

    # Fast deterministic check for clear validation errors inside a visible modal
    if snap["has_modal"] and VALIDATION_ERROR_RE.search(modal_text):
        return {
            "action": "needs_user_input",
            "tier": "L1",
            "confirmed_not_submitted": True,
            "modal_text": modal_text[:200],
            "summary": f"网站弹窗校验提示：{modal_text[:180]}",
            "buttons": buttons,
        }

    # L2 AI vision triage
    vfn = vision_fn or (
        lambda: classify_modal_with_vision(
            screenshot_path,
            channel=channel,
            modal_text=modal_text,
            buttons=buttons,
            preferences=prefs,
            env=env,
        )
    )
    verdict = vfn()
    if not isinstance(verdict, dict):
        return {
            "action": "none",
            "has_modal": bool(snap["has_modal"]),
            "modal_text": modal_text[:200],
            "buttons": buttons,
        }

    category = str(verdict.get("category") or "unknown").strip().lower()
    modal_title = str(verdict.get("modal_title") or "").strip()
    btn = str(verdict.get("button_text") or "").strip()
    summary = str(verdict.get("summary") or "").strip()
    not_sub = bool(verdict.get("confirmed_not_submitted"))
    req_confirm = bool(verdict.get("requires_user_confirm"))

    if category in {"info_ack", "known_preference"} and btn:
        if is_high_risk_button(btn):
            return {
                "action": "ask_user",
                "tier": "L2",
                "confirmed_not_submitted": True,
                "modal_title": modal_title,
                "modal_text": modal_text[:200],
                "summary": f"弹窗按钮「{btn}」命中高风险处分红线，已自动停手等待确认（{summary}）",
                "buttons": buttons or [btn],
            }
        if _click_modal_button(page, container_sel, btn):
            return {
                "action": "clicked",
                "tier": "L2",
                "category": category,
                "modal_title": modal_title,
                "button_text": btn,
                "modal_text": modal_text[:200],
                "summary": f"AI 视觉识别弹窗（{category}）：{summary}，已自动点击「{btn}」",
            }

    if category == "sub_workflow_step":
        if btn and not req_confirm and not is_high_risk_button(btn):
            if _click_modal_button(page, container_sel, btn):
                return {
                    "action": "clicked",
                    "tier": "L2",
                    "category": "sub_workflow_step",
                    "modal_title": modal_title,
                    "button_text": btn,
                    "modal_text": modal_text[:200],
                    "summary": f"AI 视觉识别业务子弹窗（{modal_title or '子步骤'}）：{summary}，已自动点击「{btn}」",
                }
        return {
            "action": "sub_workflow",
            "tier": "L2",
            "confirmed_not_submitted": True,
            "modal_title": modal_title,
            "button_text": btn,
            "modal_text": modal_text[:200],
            "summary": summary or f"弹出子步骤窗口「{modal_title or '未命名弹窗'}」（尚未完成最终提交）",
            "buttons": buttons or ([btn] if btn else []),
        }

    if category == "validation_error" and not_sub:
        return {
            "action": "needs_user_input",
            "tier": "L2",
            "confirmed_not_submitted": True,
            "modal_title": modal_title,
            "modal_text": modal_text[:200],
            "summary": f"AI 视觉识别到表单校验未通过（尚未提交）：{summary or modal_text[:140]}",
            "buttons": buttons,
        }

    if category == "legal_choice_or_risk" and not_sub:
        return {
            "action": "ask_user",
            "tier": "L2",
            "confirmed_not_submitted": True,
            "modal_title": modal_title,
            "modal_text": modal_text[:200],
            "summary": f"提交后弹出需人工确认的选项（尚未提交）：{summary or modal_text[:140]}",
            "buttons": buttons,
        }

    return {
        "action": "none",
        "has_modal": bool(snap["has_modal"]),
        "modal_title": modal_title,
        "modal_text": modal_text[:200],
        "buttons": buttons,
        "vision_verdict": verdict,
    }
