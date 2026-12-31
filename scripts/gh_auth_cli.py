#!/usr/bin/env python3
"""Credential-less GitHub CLI and local synced-leads helper.

Prefers local synced JSON feeds (zero GitHub credentials) and an optional short-lived
GitHub App token helper (`<helper> gh <role> ...`) over raw `gh`, avoiding
long-lived personal PATs or interactive `gh auth login` on headless hosts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any


def resolve_local_leads_file() -> Path | None:
    """Return an existing local synced travel-leads JSON path when configured or synced via Drive."""
    explicit = os.environ.get("TRAVEL_LEADS_JSON", "").strip()
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    cases_root = Path(os.environ.get("LEGAL_CASES_ROOT", str(Path.home() / "LegalCases"))).expanduser()
    candidates.extend(
        [
            cases_root / os.environ.get("TRAVEL_LEADS_LOCAL_DIR", "ComplianceLeads") / "open_leads.json",
            cases_root / "线索" / "travel_leads.json",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def load_local_leads(*, limit: int = 15) -> tuple[list[dict[str, Any]], str] | None:
    """Load open travel leads from a local synced JSON file without calling GitHub API."""
    path = resolve_local_leads_file()
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        seq = raw.get("leads") if isinstance(raw.get("leads"), list) else raw.get("issues")
        items = [x for x in (seq or []) if isinstance(x, dict)]
    else:
        return None
    return items[: max(1, int(limit))], str(path)


def _resolve_token_helper_bin(helper_bin: str | None = None) -> str | None:
    cand = (helper_bin or os.environ.get("GH_TOKEN_HELPER_BIN") or "").strip()
    if cand and Path(cand).expanduser().is_file():
        return str(Path(cand).expanduser())
    if cand:
        found = shutil.which(cand)
        if found:
            return found
    return None


def _parse_simple_shell_kv(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from a token-helper config file without executing shell code."""
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
                v = v[1:-1]
            if re.match(r"^[A-Z0-9_]+$", k):
                out[k] = v
    except OSError:
        return {}
    return out


def has_token_helper_configured(role: str, *, config_path: Path | None = None) -> bool:
    """Return True when the token-helper config defines both APP_ID and a readable KEY path for role."""
    norm_role = re.sub(r"[^A-Za-z0-9]+", "_", str(role or "").strip()).upper()
    if not norm_role:
        return False
    cfg_raw = str(config_path) if config_path is not None else os.environ.get("GH_TOKEN_HELPER_CONFIG", "").strip()
    if not cfg_raw:
        return False
    cfg = Path(cfg_raw).expanduser()
    if not cfg.is_file():
        return False
    kv = _parse_simple_shell_kv(cfg)
    app_id = kv.get(f"GH_TOKEN_HELPER_{norm_role}_APP_ID", "").strip()
    key_raw = kv.get(f"GH_TOKEN_HELPER_{norm_role}_KEY", "").strip()
    if not app_id or not key_raw:
        return False
    key_path = Path(key_raw).expanduser()
    return key_path.is_file() and os.access(key_path, os.R_OK)


def build_gh_cmd(
    gh_args: list[str],
    *,
    role: str | None = None,
    helper_bin: str | None = None,
    config_path: Path | None = None,
) -> list[str]:
    """Prefer `<helper> gh <role> ...` short-lived App token when configured, else fall back to `gh`."""
    eff_role = (role or os.environ.get("GH_TOKEN_HELPER_ROLE") or "builder").strip()
    bin_path = _resolve_token_helper_bin(helper_bin)
    if bin_path and has_token_helper_configured(eff_role, config_path=config_path):
        return [bin_path, "gh", eff_role, *gh_args]
    return ["gh", *gh_args]


def format_gh_auth_hint(raw_error: str) -> str:
    """Replace generic `gh auth login` prompts with credential-less App-token/local-feed guidance."""
    txt = str(raw_error or "").strip()
    if "gh auth login" in txt or "GH_TOKEN" in txt:
        return (
            "当前主机采用无凭据工作站模式，尚未配置 GitHub App 短期令牌助手或本地同步线索 JSON"
            "（请配置 GH_TOKEN_HELPER_* 或在本地同步 TRAVEL_LEADS_JSON，勿使用个人 PAT）。"
        )
    return txt[:300]


def run_gh_command(
    gh_args: list[str],
    *,
    timeout: int = 20,
    role: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a GitHub CLI command using a short-lived App token helper when available."""
    cmd = build_gh_cmd(gh_args, role=role)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
