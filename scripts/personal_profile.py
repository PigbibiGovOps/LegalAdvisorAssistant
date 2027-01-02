#!/usr/bin/env python3
"""Personal adaptation & customization overlay loader for LegalAdvisorAssistant.

Allows users (and private deployment repos) to customize persona rules, agent runners,
regional portals, channels, and workflow preferences WITHOUT forking or editing core
repository files.

Overlay lookup order:
  1. Explicit `profile_dir` argument
  2. `LEGAL_ADVISOR_PROFILE_DIR` or `LEGAL_ADVISOR_CUSTOM_DIR` env var
  3. `${ADVISOR_CONFIG_DIR:-${LEGAL_ADVISOR_CONFIG_DIR:-~/.config/legal-advisor}}/custom`
  4. `<workspace>/custom` (only when step 3 does not exist)

Safety invariants enforced in code (cannot be weakened by personal overlays):
  - Tier-1 forbidden actions/keywords and ApprovalStore 4-digit confirmation cannot be disabled.
  - `portal_logins.local.json` origins must use `https://` and non-wildcard public domains.
  - `profile.json` and `*.local.json` must never store plaintext secrets/tokens (use `*_env`).
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import ipaddress
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from io_utils import atomic_write_json

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PROFILE: dict[str, Any] = {
    "schema_version": 1,
    "identity": {
        "display_name": "",
        "locale": "zh-CN",
        "timezone": "Asia/Shanghai",
    },
    "jurisdiction": {
        "country": "CN",
        "region_tags": [],
        "default_petition_region": "",
        "default_12345_region": "",
    },
    "paths": {
        "cases_dir": "~/LegalCases",
        "templates_dir": "",
        "recordings_dir": "",
    },
    "agent_runner": {
        "type": "auto",
        "model": "",
        "mode": "",
        "planner_runner": {
            "type": "auto",
            "model": "",
        },
        "openai_compat": {
            "base_url": "",
            "api_key_env": "OPENAI_API_KEY",
            "model": "gpt-4.1-mini",
            "allow_insecure_localhost": False,
        },
    },
    "channels": {
        "enabled": ["email", "court_online", "petition", "12315", "web_portal"],
        "email_adapter": "womail",
        "watch_flags": [],
    },
    "schedule": {
        "quiet_hours": {
            "start": "22:00",
            "end": "08:30",
        },
        "daily_watch_times": ["09:00", "17:30"],
    },
    "autonomy_preset": "conservative",
}

_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:token|secret|password|pwd|api_key|apikey|auth_code|cookie|private_key|refresh_token)(?:$|_)",
    re.I,
)
_ALLOWED_ENV_REF_SUFFIX = "_env"
_DISALLOWED_AUTONOMY_KEYS = (
    "bypass_approval_store",
    "disable_approval_store",
    "allow_tier1_auto",
    "skip_tier1_confirmation",
)
_OVERLAY_MD_FILES = (
    ("SOUL.local.md", "个人沟通风格补充（SOUL.local.md）"),
    ("AGENTS.local.md", "个人办案规则补充（AGENTS.local.md）"),
    ("TOOLS.local.md", "个人工具与路径约定（TOOLS.local.md）"),
)
_BASE_MD_FILES = (
    ("SOUL.md", "核心角色设定（SOUL.md）"),
    ("AGENTS.md", "核心工作规约（AGENTS.md）"),
    ("TOOLS.md", "工具与命令速查（TOOLS.md）"),
)
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def config_dir(env: Mapping[str, str] = os.environ) -> Path:
    raw = str(env.get("ADVISOR_CONFIG_DIR") or env.get("LEGAL_ADVISOR_CONFIG_DIR") or "").strip()
    return Path(raw).expanduser() if raw else (Path.home() / ".config/legal-advisor")


def resolve_profile_dir(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> Path:
    if profile_dir is not None and str(profile_dir).strip():
        return Path(profile_dir).expanduser()
    env_dir = str(env.get("LEGAL_ADVISOR_PROFILE_DIR") or env.get("LEGAL_ADVISOR_CUSTOM_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    default_dir = config_dir(env) / "custom"
    if default_dir.is_dir():
        return default_dir
    if workspace is not None:
        ws_custom = Path(workspace).expanduser() / "custom"
        if ws_custom.is_dir():
            return ws_custom
    return default_dir


def deep_merge(base: Any, overlay: Any) -> Any:
    """Recursively merge overlay onto base without mutating inputs.

    Supports list directives `{"__append__": [...]}` and `{"__prepend__": [...]}`
    when the base value is a list.
    """
    if isinstance(base, dict) and isinstance(overlay, dict):
        merged = copy.deepcopy(base)
        for key, val in overlay.items():
            if key in merged:
                merged[key] = deep_merge(merged[key], val)
            else:
                merged[key] = copy.deepcopy(val)
        return merged
    if isinstance(base, list) and isinstance(overlay, dict):
        if set(overlay.keys()) <= {"__append__", "__prepend__"} and overlay:
            out = copy.deepcopy(base)
            pre = overlay.get("__prepend__")
            if isinstance(pre, list):
                prefix = [copy.deepcopy(item) for item in pre if item not in out]
                out = prefix + out
            app = overlay.get("__append__")
            if isinstance(app, list):
                for item in app:
                    if item not in out:
                        out.append(copy.deepcopy(item))
            return out
    return copy.deepcopy(overlay)


_FORBIDDEN_ORIGIN_HOSTS = {"localhost", "metadata", "metadata.google.internal", "instance-data"}
_FORBIDDEN_ORIGIN_SUFFIXES = (".localhost", ".local", ".internal", ".ts.net", ".home.arpa")


def _is_forbidden_literal_ip(host: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        not ip_obj.is_global
        or ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    )


def _is_valid_https_origin_rule(entry: Any) -> bool:
    raw = str(entry or "").strip()
    if not raw.startswith("https://"):
        return False
    check_url = raw.replace("https://*.", "https://sub.", 1) if raw.startswith("https://*.") else raw
    parsed = urllib.parse.urlsplit(check_url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host or "*" in host:
        return False
    if host in _FORBIDDEN_ORIGIN_HOSTS or any(host.endswith(suf) for suf in _FORBIDDEN_ORIGIN_SUFFIXES):
        return False
    if _is_forbidden_literal_ip(host):
        return False
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    # Reject bare top-level wildcard like https://*.com or https://*.cn
    if raw.startswith("https://*."):
        parent = raw[len("https://*.") :].strip().lower().rstrip(".")
        if parent.count(".") < 1 or parent in {"com.cn", "gov.cn", "org.cn", "net.cn", "edu.cn"}:
            return False
    return True


def _parse_iso_date(value: Any) -> dt.date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_hhmm_tuple(value: Any) -> tuple[int, int] | None:
    m = _HHMM_RE.match(str(value or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _normalize_policy_list(value: Any, *, lower: bool = False) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        txt = str(item or "").strip()
        if not txt:
            continue
        norm = txt.lower().lstrip(".") if lower else txt
        if norm not in seen:
            seen.add(norm)
            out.append(txt.lower() if lower else txt)
    return out


def _domain_within_base(candidate: str, base_domains: list[str]) -> bool:
    cand = candidate.strip().lower().lstrip(".")
    if not cand:
        return False
    for base in base_domains:
        b = base.strip().lower().lstrip(".")
        if b and (cand == b or cand.endswith("." + b)):
            return True
    return False


def enforce_safety_invariants(
    config_name: str,
    merged: dict[str, Any],
    base: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce non-overridable safety invariants on merged personal configs."""
    out = copy.deepcopy(merged) if isinstance(merged, dict) else {}
    stem = Path(config_name).stem.removesuffix(".example").removesuffix(".local").lower()
    base_dict = dict(base) if isinstance(base, Mapping) else {}

    if stem == "autonomy":
        for bad_key in _DISALLOWED_AUTONOMY_KEYS:
            out.pop(bad_key, None)
        if base_dict.get("require_approval_store") is True:
            out["require_approval_store"] = True
        for lock_list_key in ("hard_blocked_actions", "tier1_forbidden_keywords"):
            base_vals = base_dict.get(lock_list_key)
            if isinstance(base_vals, list):
                cur_vals = out.get(lock_list_key)
                combined = list(base_vals)
                if isinstance(cur_vals, list):
                    for item in cur_vals:
                        if item not in combined:
                            combined.append(item)
                out[lock_list_key] = combined

        # Overlays may only tighten (never widen) authorized autonomy bounds from base policy.
        for opt_in_bool in (
            "enabled",
            "allow_attachments",
            "allow_cc_bcc",
            "allow_case_verified_mailboxes", "allow_route_discovered_gov_mailboxes",
            "allow_brokered_tier2",
        ):
            if opt_in_bool in base_dict or opt_in_bool in out:
                base_allowed = bool(base_dict.get(opt_in_bool, False))
                out[opt_in_bool] = bool(out.get(opt_in_bool, False)) and base_allowed

        if "require_prior_recipient" in base_dict or "require_prior_recipient" in out:
            if bool(base_dict.get("require_prior_recipient", True)):
                out["require_prior_recipient"] = True

        if "max_per_day" in base_dict or "max_per_day" in out:
            base_raw = base_dict.get("max_per_day", 0)
            try:
                base_limit = 0 if isinstance(base_raw, bool) else max(0, int(base_raw))
            except (TypeError, ValueError):
                base_limit = 0
            cur_raw = out.get("max_per_day", base_limit)
            try:
                cur_limit = base_limit if isinstance(cur_raw, bool) else int(cur_raw)
            except (TypeError, ValueError):
                cur_limit = base_limit
            out["max_per_day"] = max(0, min(cur_limit, base_limit))

        if "trial_until" in base_dict or "trial_until" in out:
            base_date = _parse_iso_date(base_dict.get("trial_until"))
            if base_date is None:
                out["trial_until"] = ""
            else:
                raw_cur = str(out.get("trial_until") or "").strip()
                if not raw_cur:
                    out["trial_until"] = ""
                else:
                    cur_date = _parse_iso_date(raw_cur)
                    if cur_date is None or cur_date > base_date:
                        out["trial_until"] = base_date.isoformat()
                    else:
                        out["trial_until"] = cur_date.isoformat()

        if "petition_evening_after" in base_dict or "petition_evening_after" in out:
            base_hm = _parse_hhmm_tuple(base_dict.get("petition_evening_after")) or (20, 30)
            floor_hm = max((20, 30), base_hm)
            cur_hm = _parse_hhmm_tuple(out.get("petition_evening_after"))
            eff_hm = floor_hm if (cur_hm is None or cur_hm < floor_hm) else cur_hm
            out["petition_evening_after"] = f"{eff_hm[0]:02d}:{eff_hm[1]:02d}"

        for exact_list_key, is_lower in (
            ("channels", False),
            ("actions", False),
            ("verified_prior_recipients", True),
        ):
            if exact_list_key in base_dict or exact_list_key in out:
                base_allowed = _normalize_policy_list(base_dict.get(exact_list_key), lower=is_lower)
                base_set = set(base_allowed)
                cur_items = _normalize_policy_list(out.get(exact_list_key), lower=is_lower)
                out[exact_list_key] = [item for item in cur_items if item in base_set]

        if "allowed_recipient_domains" in base_dict or "allowed_recipient_domains" in out:
            base_domains = _normalize_policy_list(base_dict.get("allowed_recipient_domains"), lower=True)
            cur_domains = _normalize_policy_list(out.get("allowed_recipient_domains"), lower=True)
            out["allowed_recipient_domains"] = [
                dom for dom in cur_domains if _domain_within_base(dom, base_domains)
            ]

        if "templates" in out:
            if "templates" in base_dict:
                out["templates"] = copy.deepcopy(base_dict["templates"])
            else:
                out.pop("templates", None)

    elif stem == "portal_logins":
        base_sites = base_dict.get("credential_sites") if isinstance(base_dict.get("credential_sites"), dict) else {}
        sites = out.get("credential_sites")
        if isinstance(sites, dict):
            cleaned_sites: dict[str, Any] = {}
            for site_key, rule in sites.items():
                if not isinstance(rule, dict):
                    continue
                cleaned_rule = copy.deepcopy(rule)
                for field in ("origins", "fill_origins"):
                    if field in cleaned_rule and isinstance(cleaned_rule[field], list):
                        valid = [item for item in cleaned_rule[field] if _is_valid_https_origin_rule(item)]
                        if not valid and site_key in base_sites and isinstance(base_sites[site_key], dict):
                            valid = list(base_sites[site_key].get(field) or [])
                        cleaned_rule[field] = valid
                if cleaned_rule.get("origins"):
                    cleaned_sites[site_key] = cleaned_rule
            out["credential_sites"] = cleaned_sites

    elif stem == "channels":
        # Never let overlay remove approval requirement on judicial/court/12309 channels
        base_chs = base_dict.get("channels") if isinstance(base_dict.get("channels"), dict) else {}
        chs = out.get("channels")
        if isinstance(chs, dict):
            for protected_ch in ("court_online", "judicial", "12309", "12388", "12389"):
                if protected_ch in chs and isinstance(chs[protected_ch], dict):
                    if isinstance(base_chs.get(protected_ch), dict) and base_chs[protected_ch].get("requires_approval") is True:
                        chs[protected_ch]["requires_approval"] = True

    return out


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _overlay_candidates(config_name: str, pdir: Path) -> list[Path]:
    stem = Path(config_name).stem.removesuffix(".example").removesuffix(".local")
    cands = [pdir / f"{stem}.local.json"]
    if stem in {"profile", "agent_runner"}:
        cands.insert(0, pdir / f"{stem}.json")
    return cands


def load_merged_config(
    config_name: str,
    base_path: Path | str | None = None,
    *,
    profile_dir: Path | str | None = None,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Load base JSON config and deep-merge any personal `*.local.json` overlay safely."""
    base = _read_json_dict(Path(base_path).expanduser()) if base_path else {}
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    merged = copy.deepcopy(base)
    if pdir.is_dir():
        for cand in _overlay_candidates(config_name, pdir):
            if cand.is_file():
                overlay = _read_json_dict(cand)
                if overlay:
                    merged = deep_merge(merged, overlay)
    return enforce_safety_invariants(config_name, merged, base)


def load_profile(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    merged = copy.deepcopy(DEFAULT_PROFILE)
    if pdir.is_dir():
        for cand in (pdir / "profile.json", pdir / "profile.local.json"):
            if cand.is_file():
                overlay = _read_json_dict(cand)
                if overlay:
                    merged = deep_merge(merged, overlay)
        # Allow standalone agent_runner.local.json to refine profile["agent_runner"]
        for cand in (pdir / "agent_runner.json", pdir / "agent_runner.local.json"):
            if cand.is_file():
                ar = _read_json_dict(cand)
                if ar:
                    merged["agent_runner"] = deep_merge(merged.get("agent_runner") or {}, ar)
    return merged


def get_timezone(
    profile: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
) -> str:
    env_tz = str(env.get("LEGAL_TZ") or "").strip()
    if env_tz:
        return env_tz
    prof = profile if isinstance(profile, Mapping) else load_profile(env=env)
    ident = prof.get("identity") if isinstance(prof.get("identity"), Mapping) else {}
    return str(ident.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"


def get_quiet_hours(
    profile: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
) -> tuple[str, str]:
    prof = profile if isinstance(profile, Mapping) else load_profile(env=env)
    sched = prof.get("schedule") if isinstance(prof.get("schedule"), Mapping) else {}
    qh = sched.get("quiet_hours") if isinstance(sched.get("quiet_hours"), Mapping) else {}
    start = str(qh.get("start") or "22:00").strip()
    end = str(qh.get("end") or "08:30").strip()
    if not _HHMM_RE.match(start):
        start = "22:00"
    if not _HHMM_RE.match(end):
        end = "08:30"
    return start, end


def get_cases_dir(
    profile: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
) -> Path:
    env_dir = str(env.get("LEGAL_CASES_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    prof = profile if isinstance(profile, Mapping) else load_profile(env=env)
    paths = prof.get("paths") if isinstance(prof.get("paths"), Mapping) else {}
    raw = str(paths.get("cases_dir") or "~/LegalCases").strip() or "~/LegalCases"
    return Path(raw).expanduser()


def discover_custom_skills(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> list[dict[str, str]]:
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    skills_root = pdir / "skills"
    if not skills_root.is_dir():
        return []
    found: list[dict[str, str]] = []
    for skill_md in sorted(skills_root.rglob("SKILL.md")):
        if skill_md.is_file():
            found.append(
                {
                    "name": skill_md.parent.name,
                    "path": str(skill_md),
                }
            )
    return found


def discover_custom_playbooks(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> list[dict[str, str]]:
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    pb_root = pdir / "playbooks"
    if not pb_root.is_dir():
        return []
    found: list[dict[str, str]] = []
    for md in sorted(pb_root.glob("*.md")):
        if md.is_file():
            found.append(
                {
                    "name": md.stem,
                    "path": str(md),
                }
            )
    return found


def _has_any_custom_overlay(pdir: Path) -> bool:
    if not pdir.is_dir():
        return False
    for name in (
        "profile.json",
        "profile.local.json",
        "SOUL.local.md",
        "AGENTS.local.md",
        "TOOLS.local.md",
    ):
        if (pdir / name).is_file():
            return True
    return bool(list((pdir / "skills").rglob("SKILL.md")) if (pdir / "skills").is_dir() else []) or bool(
        list((pdir / "playbooks").glob("*.md")) if (pdir / "playbooks").is_dir() else []
    )


def compose_prompt_overlays(
    workspace: Path | str | None = None,
    *,
    profile_dir: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
    include_base_docs: bool = False,
    max_file_chars: int = 8000,
) -> str:
    """Compose layered prompt instructions from base advisor docs and personal overlay files.

    When `include_base_docs=False` (default for CLI agents that already read workspace files)
    and no personal overlay exists, returns an empty string so baseline prompts stay unchanged.
    """
    ws = Path(workspace).expanduser() if workspace is not None else REPO_ROOT
    pdir = resolve_profile_dir(profile_dir, workspace=ws, env=env)
    sections: list[str] = []

    if include_base_docs:
        for fname, title in _BASE_MD_FILES:
            for cand in (ws / "advisor" / fname, ws / fname):
                if cand.is_file():
                    body = cand.read_text(encoding="utf-8", errors="replace").strip()
                    if body:
                        sections.append(f"## {title}\n{body[:max_file_chars]}")
                    break

    if not _has_any_custom_overlay(pdir):
        return "\n\n".join(sections).strip()

    prof = load_profile(pdir, workspace=ws, env=env)
    meta_lines: list[str] = []
    ident = prof.get("identity") if isinstance(prof.get("identity"), Mapping) else {}
    juris = prof.get("jurisdiction") if isinstance(prof.get("jurisdiction"), Mapping) else {}
    sched = prof.get("schedule") if isinstance(prof.get("schedule"), Mapping) else {}
    if ident.get("locale"):
        meta_lines.append(f"- 语言/区域：{ident.get('locale')}（时区：{get_timezone(prof, env=env)}）")
    if juris.get("region_tags"):
        tags = "、".join(str(t) for t in juris["region_tags"] if str(t).strip())
        if tags:
            meta_lines.append(f"- 常用地区/管辖标签：{tags}")
    if juris.get("default_petition_region"):
        meta_lines.append(f"- 默认信访地区：{juris['default_petition_region']}")
    if juris.get("default_12345_region"):
        meta_lines.append(f"- 默认 12345 地区：{juris['default_12345_region']}")
    if isinstance(sched.get("quiet_hours"), Mapping):
        qh_s, qh_e = get_quiet_hours(prof, env=env)
        meta_lines.append(f"- 免打扰时段：{qh_s}–{qh_e}")

    local_blocks: list[str] = []
    if meta_lines:
        local_blocks.append("### 个人配置摘要\n" + "\n".join(meta_lines))

    for fname, title in _OVERLAY_MD_FILES:
        fpath = pdir / fname
        if fpath.is_file():
            body = fpath.read_text(encoding="utf-8", errors="replace").strip()
            if body:
                local_blocks.append(f"### {title}\n{body[:max_file_chars]}")

    skills = discover_custom_skills(pdir, workspace=ws, env=env)
    if skills:
        local_blocks.append(
            "### 个人扩展技能\n" + "\n".join(f"- `{s['name']}`: {s['path']}" for s in skills[:20])
        )
    playbooks = discover_custom_playbooks(pdir, workspace=ws, env=env)
    if playbooks:
        local_blocks.append(
            "### 个人站点手册\n" + "\n".join(f"- `{p['name']}`: {p['path']}" for p in playbooks[:20])
        )

    if local_blocks:
        sections.append(
            "[Personal Profile & Local Rules — 以下为本机个人定制覆盖层，不得削弱安全闸门与四位确认码硬规则]\n\n"
            + "\n\n".join(local_blocks)
        )

    return "\n\n".join(sections).strip()


def _find_plaintext_secrets(obj: Any, prefix: str = "") -> list[str]:
    findings: list[str] = []
    if isinstance(obj, Mapping):
        for raw_key, val in obj.items():
            key = str(raw_key)
            path = f"{prefix}.{key}" if prefix else key
            low = key.lower()
            if not low.endswith(_ALLOWED_ENV_REF_SUFFIX) and _SECRET_KEY_RE.search(low):
                if isinstance(val, str) and val.strip():
                    findings.append(f"禁止在配置文件中写入明文敏感字段：{path}（请改用 *_env 引用环境变量名）")
                elif val not in (None, "", False, [], {}):
                    findings.append(f"禁止在配置文件中写入敏感字段：{path}")
            findings.extend(_find_plaintext_secrets(val, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            findings.extend(_find_plaintext_secrets(item, f"{prefix}[{idx}]"))
    return findings


def redact_sensitive(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for raw_key, val in obj.items():
            key = str(raw_key)
            low = key.lower()
            if not low.endswith(_ALLOWED_ENV_REF_SUFFIX) and _SECRET_KEY_RE.search(low) and val not in (None, "", False):
                out[key] = "[REDACTED]"
            else:
                out[key] = redact_sensitive(val)
        return out
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


def validate_profile_dir(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    errors: list[str] = []
    warnings: list[str] = []
    files_found: list[str] = []

    if not pdir.is_dir():
        warnings.append(f"个人定制目录尚未初始化：{pdir}（可运行 --init 创建）")
        return {
            "ok": True,
            "profile_dir": str(pdir),
            "initialized": False,
            "files_found": files_found,
            "errors": errors,
            "warnings": warnings,
        }

    for jf in sorted(pdir.glob("*.json")):
        files_found.append(jf.name)
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{jf.name} 不是合法 JSON：{exc}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{jf.name} 顶层必须是 JSON 对象")
            continue
        errors.extend(f"{jf.name}: {msg}" for msg in _find_plaintext_secrets(data))

        stem = jf.stem.removesuffix(".local").lower()
        if stem == "autonomy":
            for bad_key in _DISALLOWED_AUTONOMY_KEYS:
                if data.get(bad_key):
                    errors.append(f"{jf.name}: 禁止通过个人配置放宽安全红线字段 {bad_key}")
            if data.get("require_approval_store") is False:
                errors.append(f"{jf.name}: 禁止关闭 require_approval_store")
        elif stem == "portal_logins":
            sites = data.get("credential_sites")
            if isinstance(sites, dict):
                for sk, rule in sites.items():
                    if not isinstance(rule, dict):
                        continue
                    for field in ("origins", "fill_origins"):
                        for entry in rule.get(field) or []:
                            if not _is_valid_https_origin_rule(entry):
                                errors.append(f"{jf.name}: credential_sites.{sk}.{field} 含非法或非 HTTPS 来源 {entry!r}")

    for fname, _ in _OVERLAY_MD_FILES:
        if (pdir / fname).is_file():
            files_found.append(fname)

    return {
        "ok": not errors,
        "profile_dir": str(pdir),
        "initialized": True,
        "files_found": files_found,
        "custom_skills": discover_custom_skills(pdir, workspace=workspace, env=env),
        "custom_playbooks": discover_custom_playbooks(pdir, workspace=workspace, env=env),
        "errors": errors,
        "warnings": warnings,
    }


def init_profile_dir(
    target_dir: Path | str | None = None,
    *,
    runner_type: str = "auto",
    force: bool = False,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    pdir = resolve_profile_dir(target_dir, env=env)
    pdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(pdir, 0o700)
    except OSError:
        pass

    created: list[str] = []
    skipped: list[str] = []

    profile_path = pdir / "profile.json"
    if force or not profile_path.exists():
        template = copy.deepcopy(DEFAULT_PROFILE)
        example_path = REPO_ROOT / "config" / "profile.example.json"
        if example_path.is_file():
            loaded = _read_json_dict(example_path)
            if loaded:
                template = deep_merge(template, loaded)
        template["agent_runner"]["type"] = str(runner_type or "auto").strip() or "auto"
        atomic_write_json(profile_path, template, mode=0o600)
        created.append(str(profile_path))
    else:
        skipped.append(str(profile_path))

    starter_docs = {
        "SOUL.local.md": (
            "# 个人沟通风格补充（仅本机生效，不会污染开源主仓库）\n\n"
            "- 在此处填写你偏好的称呼、回复篇幅、语言风格或提醒语气。\n"
        ),
        "AGENTS.local.md": (
            "# 个人办案规则补充（仅本机生效，不得覆盖提交前四位码确认红线）\n\n"
            "- 在此处填写你的常用管辖地区、常用文书习惯、优先渠道或免打扰约定。\n"
        ),
    }
    for fname, content in starter_docs.items():
        fpath = pdir / fname
        if force or not fpath.exists():
            fpath.write_text(content, encoding="utf-8")
            try:
                os.chmod(fpath, 0o600)
            except OSError:
                pass
            created.append(str(fpath))
        else:
            skipped.append(str(fpath))

    for sub in ("skills", "playbooks"):
        sub_dir = pdir / sub
        sub_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    return {
        "ok": True,
        "profile_dir": str(pdir),
        "created": created,
        "skipped": skipped,
    }


def build_profile_summary(
    profile_dir: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    pdir = resolve_profile_dir(profile_dir, workspace=workspace, env=env)
    prof = load_profile(pdir, workspace=workspace, env=env)
    val = validate_profile_dir(pdir, workspace=workspace, env=env)
    return {
        "profile_dir": str(pdir),
        "initialized": val["initialized"],
        "valid": val["ok"],
        "errors": val["errors"],
        "warnings": val["warnings"],
        "files_found": val["files_found"],
        "custom_skills": discover_custom_skills(pdir, workspace=workspace, env=env),
        "custom_playbooks": discover_custom_playbooks(pdir, workspace=workspace, env=env),
        "effective_timezone": get_timezone(prof, env=env),
        "effective_quiet_hours": list(get_quiet_hours(prof, env=env)),
        "effective_cases_dir": str(get_cases_dir(prof, env=env)),
        "profile": redact_sensitive(prof),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Initialize, inspect, or validate personal adaptation overlay")
    ap.add_argument("--init", action="store_true", help="Initialize personal overlay directory with safe templates")
    ap.add_argument("--show-profile", action="store_true", help="Show effective merged profile (redacted)")
    ap.add_argument("--validate", action="store_true", help="Validate personal overlay files and safety invariants")
    ap.add_argument("--dir", default="", help="Override personal overlay directory path")
    ap.add_argument("--workspace", default="", help="Optional workspace path")
    ap.add_argument("--runner", default="auto", help="Default agent runner type when using --init")
    ap.add_argument("--force", action="store_true", help="Overwrite existing starter files when using --init")
    args = ap.parse_args(argv)

    pdir = args.dir.strip() or None
    ws = args.workspace.strip() or None

    if args.init:
        res = init_profile_dir(pdir, runner_type=args.runner, force=args.force)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.validate:
        res = validate_profile_dir(pdir, workspace=ws)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    res = build_profile_summary(pdir, workspace=ws)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
