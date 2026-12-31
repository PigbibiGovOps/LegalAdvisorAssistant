"""Classify final controls and confirmations after an approved click."""
from __future__ import annotations

import re

# Final submission / external dispatch controls requiring a verified ApprovalStore token.
YELLOW_FINAL_SUBMIT_RE = re.compile(
    r"提交|递交|申报|报送|上报|寄出|发送|submit|\bsend\b", re.I
)
EXPLICIT_DISPATCH_RE = re.compile(
    r"(?:(?:确认|确定|立即|正式|最终)(?:提交|递交|申报|报送|上报|寄出|发送)"
    r"|(?:提交|递交|申报|报送|上报|寄出|发送|submit|send)$)", re.I
)
NON_FINAL_LABEL_RE = re.compile(
    r"(?:查看|查询)?提交(?:记录|历史|指南|(?:材料)?(?:清单|说明|须知))|查看已提交(?:的?申请)?"
    r"|我要申报|网上申报|在线提交|申报入口|暂存|保存草稿|(?:重新)?(?:获取|发送)(?:短信|手机)?(?:验证码|动态码)"
)
AMBIGUOUS_CONFIRM_RE = re.compile(r"^(?:确定|确认|完成|办理|是|OK)$", re.I)

SUBMIT_NOTICE_RE = re.compile(
    r"(?:(?:是否|即将|将要|一旦).{0,12}|(?:确认|确定)(?:要|现在|立即)?)(?:提交|递交|申报|报送|上报|寄出|发送)"
    r"|(?:提交|递交|申报|报送|上报|寄出|发送)(?:后|.{0,12}(?:吗|么|[？?]))"
)


def _owner_confirms_click(instruction: str, label: str) -> bool:
    reply = instruction.strip().strip("。！!")
    return reply in {"同意", "继续", "确定", "确认", "是"} or bool(label and re.fullmatch(
        r"(?:请)?(?:继续)?(?:点击|点|选择)?[「“]?" + re.escape(label) + r"[」”]?(?:继续)?", reply
    ))


def looks_like_submit(target, action, label_candidates, context, unresolved, is_type_submit):
    tick = target.get("type") in {"checkbox", "radio"}
    navigation = target.get("navigation", False)
    if unresolved or is_type_submit:
        return True
    if tick:
        return False
    if any(EXPLICIT_DISPATCH_RE.match(c) for c in label_candidates):
        return True
    return not navigation and (
        action.get("is_final_submit")
        or any(not NON_FINAL_LABEL_RE.fullmatch(c) and YELLOW_FINAL_SUBMIT_RE.search(c) for c in label_candidates)
        or (any(AMBIGUOUS_CONFIRM_RE.fullmatch(c) for c in label_candidates)
            and SUBMIT_NOTICE_RE.search(context))
    )


def is_submit_confirmation(label):
    return AMBIGUOUS_CONFIRM_RE.fullmatch(label) or re.fullmatch(r"(?:确认|确定)?(?:提交|递交|申报|报送|上报|寄出|发送)", label)


def repeat_click_decision(click_window, target, context, looks_final, unresolved, explicit_user_instruction):
    label = str(target.get("text") or "")
    if click_window.requests is not None and label and not unresolved:
        if (click_window.question_modal and not click_window.confirmation_used
                and target.get("modal_id") == click_window.question_modal
                and SUBMIT_NOTICE_RE.search(context) and looks_final
                and is_submit_confirmation(label)):
            return {"decision": "allow_final_submit", "tier": "YELLOW_APPROVED",
                    "confirmation": True, "reason": "提交后出现确认窗口，按审批继续确认一次。"}
        if _owner_confirms_click(explicit_user_instruction, label):
            return {"decision": "allow_final_submit", "tier": "YELLOW_APPROVED",
                    "reason": f"按您刚才的指示点击「{label}」。"}
        return {"decision": "pause_ask_user", "tier": "YELLOW", "retry_label": label,
                "reason": f"上一次点击后还未核实提交结果。是否继续点击「{label}」一次？"}
    return None


def needs_modal_instruction(policy, window, obs):
    return (policy.final_submit_clicked and window.requests is not None and obs["has_modal"]
            and (not window.question_modal or window.question_modal != obs["modal_id"] or window.confirmation_used))


def instructed_modal_button(obs, reply):
    return next((b for b in obs.get("modal_buttons", []) if b in reply and _owner_confirms_click(reply, b)), "")
