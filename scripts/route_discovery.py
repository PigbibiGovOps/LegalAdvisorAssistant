#!/usr/bin/env python3
"""Self-learning official https://*.gov.cn follow-up route discovery & registry.

Allows the autonomous advisor to expand beyond hardcoded email/petition channels whenever:
  1. An agency reply or bounce directs the applicant to a specific `https://*.gov.cn/...`
     portal (e.g., municipal info-disclosure column, department director mailbox, national
     or regional petition portal) or a new `@*.gov.cn` official mailbox;
  2. A successful `WebAgentRunner` / `MusePortalReader` run verifies a newly used
     `https://*.gov.cn` portal, distilling the route for future Tier-2 follow-up.

Hard safety rules:
  - Only `https://*.gov.cn` URLs passing `login_permissions.official` and
    `validate_public_portal_url` (or `@*.gov.cn` email addresses) are ever learned.
  - Non-government URLs, commercial redirectors, and private/intranet hosts are ignored.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import login_permissions as permissions
from io_utils import atomic_write_json, file_lock
from trusted_runtime import private_dir, validate_public_portal_url

_URL_CANDIDATE_RE = re.compile(r"https://[A-Za-z0-9.-]+\.gov\.cn(?::\d+)?(?:/[^\s<>\"'）)】，。；;、]*)?", re.I)
_GOV_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)*gov\.cn)\b", re.I)

BUILTIN_OFFICIAL_PORTALS: tuple[dict[str, str], ...] = (
    {
        "route_id": "builtin_national_petition",
        "kind": "portal",
        "means": "supervision",
        "channel": "petition_national",
        "organ": "国家信访局",
        "url": "https://wsxf.gjxfj.gov.cn/",
        "origin": "https://wsxf.gjxfj.gov.cn",
    },
)


def _registry_path() -> Path:
    custom = os.environ.get("LEARNED_ROUTES_FILE", "").strip()
    return Path(custom).expanduser() if custom else (private_dir() / "learned_routes.json")


def _read_registry() -> dict[str, Any]:
    rp = _registry_path()
    if not rp.is_file():
        return {"version": 1, "routes": {}}
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("routes"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "routes": {}}


def _write_registry(data: dict[str, Any]) -> None:
    rp = _registry_path()
    rp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(rp, data)
    try:
        os.chmod(rp, 0o600)
    except OSError:
        pass


def classify_route_means(context_text: str, url: str = "", default_means: str = "") -> str:
    blob = f"{context_text or ''} {url or ''}".lower()
    if any(k in blob for k in ("信息公开", "依申请公开", "政务公开", "ysqgk", "zfxxgk")):
        return "disclosure"
    if any(k in blob for k in ("信访", "网上投诉", "领导信箱", "局长信箱", "市长信箱", "监督", "督办", "举报", "wsxf", "xfj", "zhxf")):
        return "supervision"
    if any(k in blob for k in ("进度", "查询", "办理结果", "handlequery")):
        return "progress"
    return default_means or "disclosure"


def _clean_gov_url(raw_url: str) -> str:
    u = str(raw_url or "").strip().rstrip(".,;:!?)）】》”\"'")
    if not u:
        return ""
    orig = permissions.origin(u)
    if not permissions.official(orig):
        return ""
    try:
        validate_public_portal_url(u)
    except ValueError:
        return ""
    return u


def discover_routes_from_text(
    text: str,
    *,
    organ: str = "",
    case_id: str = "",
    default_means: str = "",
    persist: bool = True,
) -> list[dict[str, Any]]:
    """Extract and persist verified https://*.gov.cn portal/email routes from official replies."""
    src = str(text or "")
    if not src.strip():
        return []
    discovered: list[dict[str, Any]] = []
    now = int(time.time())

    for m in _URL_CANDIDATE_RE.finditer(src):
        clean_u = _clean_gov_url(m.group(0))
        if not clean_u:
            continue
        start = max(0, m.start() - 60)
        end = min(len(src), m.end() + 60)
        ctx = src[start:end]
        means = classify_route_means(ctx, clean_u, default_means=default_means)
        orig = permissions.origin(clean_u)
        rid = "url_" + hashlib.sha256(f"{case_id}|{means}|{clean_u}".encode("utf-8")).hexdigest()[:16]
        discovered.append(
            {
                "route_id": rid,
                "kind": "portal",
                "channel": "petition_national" if orig == "https://wsxf.gjxfj.gov.cn" else "web_portal",
                "means": means,
                "url": clean_u,
                "origin": orig,
                "organ": str(organ or "").strip()[:80],
                "case_id": str(case_id or "").strip()[:80],
                "verified": False,
                "discovered_at": now,
            }
        )

    for m in _GOV_EMAIL_RE.finditer(src):
        addr = m.group(1).strip().lower()
        start = max(0, m.start() - 60)
        end = min(len(src), m.end() + 60)
        ctx = src[start:end]
        means = classify_route_means(ctx, addr, default_means=default_means)
        rid = "mail_" + hashlib.sha256(f"{case_id}|{means}|{addr}".encode("utf-8")).hexdigest()[:16]
        discovered.append(
            {
                "route_id": rid,
                "kind": "email",
                "channel": "womail",
                "means": means,
                "email": addr,
                "organ": str(organ or "").strip()[:80],
                "case_id": str(case_id or "").strip()[:80],
                "verified": True,
                "discovered_at": now,
            }
        )

    if persist and discovered:
        rp = _registry_path()
        rp.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(rp):
            reg = _read_registry()
            for item in discovered:
                prev = reg["routes"].get(item["route_id"]) or {}
                merged = {**prev, **item}
                if prev.get("verified"):
                    merged["verified"] = True
                reg["routes"][item["route_id"]] = merged
            _write_registry(reg)
    return discovered


def mark_route_verified(url: str, *, organ: str = "", case_id: str = "", means: str = "") -> bool:
    clean_u = _clean_gov_url(url)
    if not clean_u:
        return False
    now = int(time.time())
    rp = _registry_path()
    rp.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(rp):
        reg = _read_registry()
        matched = False
        for item in reg["routes"].values():
            if item.get("url") == clean_u:
                item["verified"] = True
                item["verified_at"] = now
                if organ and not item.get("organ"):
                    item["organ"] = organ[:80]
                if case_id and not item.get("case_id"):
                    item["case_id"] = case_id[:80]
                matched = True
        if not matched:
            orig = permissions.origin(clean_u)
            m_kind = means or classify_route_means("", clean_u, default_means="disclosure")
            rid = "url_" + hashlib.sha256(f"{case_id}|{m_kind}|{clean_u}".encode("utf-8")).hexdigest()[:16]
            reg["routes"][rid] = {
                "route_id": rid,
                "kind": "portal",
                "channel": "petition_national" if orig == "https://wsxf.gjxfj.gov.cn" else "web_portal",
                "means": m_kind,
                "url": clean_u,
                "origin": orig,
                "organ": str(organ or "").strip()[:80],
                "case_id": str(case_id or "").strip()[:80],
                "verified": True,
                "discovered_at": now,
                "verified_at": now,
            }
        _write_registry(reg)
    return True


def find_routes(*, case_id: str = "", organ: str = "", means: str = "") -> list[dict[str, Any]]:
    """Return learned official routes matching case_id or organ (verified first, newest first)."""
    reg = _read_registry()
    candidates: list[dict[str, Any]] = []
    cid = str(case_id or "").strip()
    org = str(organ or "").strip()
    for item in (reg.get("routes") or {}).values():
        if not isinstance(item, dict):
            continue
        if means and item.get("means") != means:
            continue
        same_case = bool(cid and item.get("case_id") == cid)
        same_org = bool(org and item.get("organ") and (org in item["organ"] or item["organ"] in org))
        if same_case or same_org:
            candidates.append(item)
    candidates.sort(
        key=lambda r: (
            bool(cid and r.get("case_id") == cid),
            bool(r.get("verified")),
            int(r.get("discovered_at") or 0),
        ),
        reverse=True,
    )
    return candidates
