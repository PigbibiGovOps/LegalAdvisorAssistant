"""Helpers for read-only Tier-2 court dossier reading payloads."""
from __future__ import annotations

from typing import Any, Callable


def is_dossier_tier2(payload: dict[str, Any]) -> bool:
    """Return True when payload targets read-only Tier-2 dossier reading."""
    return str(payload.get("action_class") or "").strip() == "dossier_reading_request"


def auto_upload_map(payload: dict[str, Any]) -> dict[str, list[str]]:
    """Build default court upload_map from docs and attachments lists."""
    docs_l = [str(p) for p in (payload.get("docs") or []) if str(p).strip()]
    atts_l = [str(p) for p in (payload.get("attachments") or []) if str(p).strip()]
    umap: dict[str, list[str]] = {}
    if docs_l:
        umap["main_pleading"] = docs_l
    if atts_l:
        umap["supporting_materials"] = atts_l
    return umap


def apply_court_defaults(
    payload: dict[str, Any],
    goal_fn: Callable[[dict[str, Any], str, str], str],
    court_name: str,
    case_summary: str,
    *,
    skip_for_dossier: bool,
) -> dict[str, Any]:
    """Attach default agent_goal and upload_map unless kept clean for Tier-2 dossier approval."""
    out = dict(payload)
    if skip_for_dossier and is_dossier_tier2(out):
        return out
    if not out.get("prefill_spec_json") and not str(out.get("agent_goal") or "").strip():
        out["agent_goal"] = goal_fn(out, court_name, case_summary)
    if not out.get("upload_map"):
        umap = auto_upload_map(out)
        if umap:
            out["upload_map"] = umap
    return out


def resolve_upload_map(payload: dict[str, Any]) -> dict[str, list[str]]:
    """Extract normalized upload_map, synthesizing dossier uploads at execution time."""
    raw = payload.get("upload_map") or {}
    upload_map = {k: [str(p) for p in v] for k, v in raw.items() if isinstance(v, list)}
    if not upload_map and is_dossier_tier2(payload):
        return auto_upload_map(payload)
    return upload_map


def resolve_commit_goal(
    payload: dict[str, Any],
    goal_fn: Callable[[dict[str, Any], str, str], str],
    error_cls: type[Exception],
) -> str:
    """Resolve commit-time agent_goal, synthesizing it for Tier-2 dossier requests."""
    agent_goal = str(payload.get("agent_goal") or "").strip()
    if not agent_goal and is_dossier_tier2(payload):
        court_name = str(payload.get("court_name") or payload.get("target_organ") or "").strip()
        case_summary = str(payload.get("summary") or "").strip()
        agent_goal = goal_fn(payload, court_name, case_summary)
    if not agent_goal:
        raise error_cls(
            "实时网页表单提交需要 prefill_spec_json 或 agent_goal；"
            "请先用 advisor_ops.py prefill-web 蒸馏或传入明确 agent_goal 后再提交。"
        )
    return agent_goal
