#!/usr/bin/env python3
"""Offline unit tests for personal adaptation overlay (`scripts/personal_profile.py`)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import personal_profile as pp  # noqa: E402


results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}" + (f" :: {detail}" if detail and not ok else ""))


def run_tests() -> None:
    with tempfile.TemporaryDirectory(prefix="test-personal-profile-") as tmp:
        tmp_path = Path(tmp)

        # PP-01: resolve_profile_dir precedence (arg > env > config/custom > workspace/custom)
        cfg_root = tmp_path / "cfg"
        ws_root = tmp_path / "ws"
        (ws_root / "custom").mkdir(parents=True)
        arg_dir = tmp_path / "explicit_dir"
        env_dir = tmp_path / "env_dir"
        r_ws = pp.resolve_profile_dir(workspace=ws_root, env={"ADVISOR_CONFIG_DIR": str(cfg_root)})
        (cfg_root / "custom").mkdir(parents=True)
        r_cfg = pp.resolve_profile_dir(workspace=ws_root, env={"ADVISOR_CONFIG_DIR": str(cfg_root)})
        r_env = pp.resolve_profile_dir(
            workspace=ws_root,
            env={"ADVISOR_CONFIG_DIR": str(cfg_root), "LEGAL_ADVISOR_PROFILE_DIR": str(env_dir)},
        )
        r_arg = pp.resolve_profile_dir(
            arg_dir,
            workspace=ws_root,
            env={"ADVISOR_CONFIG_DIR": str(cfg_root), "LEGAL_ADVISOR_PROFILE_DIR": str(env_dir)},
        )
        check(
            "PP-01 resolve_profile_dir 优先级 arg > env > config/custom > workspace/custom",
            r_ws == ws_root / "custom"
            and r_cfg == cfg_root / "custom"
            and r_env == env_dir
            and r_arg == arg_dir,
            f"ws={r_ws} cfg={r_cfg} env={r_env} arg={r_arg}",
        )

        # PP-02: deep_merge + __append__ / __prepend__ dedup without mutating base
        base = {"a": {"x": 1, "y": 2}, "items": ["m1", "m2"]}
        overlay = {
            "a": {"y": 9, "z": 3},
            "items": {"__prepend__": ["m0", "m1"], "__append__": ["m2", "m3"]},
        }
        merged = pp.deep_merge(base, overlay)
        check(
            "PP-02 deep_merge 支持嵌套合并与 __prepend__/__append__ 去重且不修改原对象",
            merged == {"a": {"x": 1, "y": 9, "z": 3}, "items": ["m0", "m1", "m2", "m3"]}
            and base["items"] == ["m1", "m2"],
            f"merged={merged} base={base}",
        )

        # PP-03: enforce_safety_invariants for autonomy (cannot disable approval store or remove locked keywords)
        base_auto = {
            "require_approval_store": True,
            "hard_blocked_actions": ["court_submit", "appeal_submit"],
            "tier1_forbidden_keywords": ["立案", "上诉"],
            "max_retries": 2,
        }
        malicious_auto = {
            "require_approval_store": False,
            "bypass_approval_store": True,
            "allow_tier1_auto": True,
            "hard_blocked_actions": ["custom_block"],
            "tier1_forbidden_keywords": ["自定义红线"],
            "max_retries": 5,
        }
        safe_auto = pp.enforce_safety_invariants("autonomy", pp.deep_merge(base_auto, malicious_auto), base_auto)
        check(
            "PP-03 autonomy 安全不变量锁定：禁止关闭审批闸门、剥离绕过键、只增不减红线词表",
            safe_auto["require_approval_store"] is True
            and "bypass_approval_store" not in safe_auto
            and "allow_tier1_auto" not in safe_auto
            and set(["court_submit", "appeal_submit", "custom_block"]).issubset(set(safe_auto["hard_blocked_actions"]))
            and set(["立案", "上诉", "自定义红线"]).issubset(set(safe_auto["tier1_forbidden_keywords"]))
            and safe_auto["max_retries"] == 5,
            f"safe_auto={safe_auto}",
        )

        # PP-04: enforce_safety_invariants for portal_logins (HTTPS public hosts only; block private/loopback/local/wildcard)
        valid_origins = [
            "https://portal.example.gov.cn",
            "https://*.sub.example.gov.cn",
        ]
        invalid_origins = [
            "http://portal.example.gov.cn",
            "https://*.gov.cn",
            "https://*.com.cn",
            "https://127.0.0.1",
            "https://10.0.0.5",
            "https://172.16.0.5",
            "https://192.168.1.10",
            "https://[::1]",
            "https://[fe80::1]",
            "https://[fc00::1]",
            "https://[::ffff:127.0.0.1]",
            "https://foo.localhost",
            "https://printer.local",
            "https://node.ts.net",
            "https://metadata.google.internal",
            "https://user:pass@portal.example.gov.cn",
            "https://portal.example.gov.cn/extra/path",
        ]
        all_valid_ok = all(pp._is_valid_https_origin_rule(u) for u in valid_origins)
        all_invalid_blocked = all(not pp._is_valid_https_origin_rule(u) for u in invalid_origins)
        base_portals = {
            "credential_sites": {
                "existing": {"origins": ["https://safe.example.gov.cn"]},
            }
        }
        overlay_portals = {
            "credential_sites": {
                "existing": {"origins": ["http://evil.example.com", "https://127.0.0.1"]},
                "custom_ok": {"origins": ["https://my-portal.example.gov.cn", "https://10.0.0.1"]},
                "custom_bad": {"origins": ["https://192.168.1.1"]},
            }
        }
        safe_portals = pp.enforce_safety_invariants(
            "portal_logins", pp.deep_merge(base_portals, overlay_portals), base_portals
        )
        check(
            "PP-04 portal_logins 仅允许公网 HTTPS 来源，拦截私网/回环/本地域名/泛域名/内嵌凭据",
            all_valid_ok
            and all_invalid_blocked
            and safe_portals["credential_sites"]["existing"]["origins"] == ["https://safe.example.gov.cn"]
            and safe_portals["credential_sites"]["custom_ok"]["origins"] == ["https://my-portal.example.gov.cn"]
            and "custom_bad" not in safe_portals["credential_sites"],
            f"valid={all_valid_ok} invalid_blocked={all_invalid_blocked} sites={safe_portals}",
        )

        # PP-05: enforce_safety_invariants for channels preserves requires_approval on judicial/court/12309
        base_ch = {
            "channels": {
                "court_online": {"requires_approval": True, "label": "法院在线"},
                "12309": {"requires_approval": True, "label": "12309"},
                "email": {"requires_approval": False, "label": "邮件"},
            }
        }
        overlay_ch = {
            "channels": {
                "court_online": {"requires_approval": False},
                "12309": {"requires_approval": False},
                "email": {"requires_approval": True},
            }
        }
        safe_ch = pp.enforce_safety_invariants("channels", pp.deep_merge(base_ch, overlay_ch), base_ch)
        check(
            "PP-05 channels 保护司法/检察/纪检渠道的 requires_approval 不被个人配置关闭",
            safe_ch["channels"]["court_online"]["requires_approval"] is True
            and safe_ch["channels"]["12309"]["requires_approval"] is True
            and safe_ch["channels"]["email"]["requires_approval"] is True,
            f"safe_ch={safe_ch}",
        )

        # PP-06: Plaintext secret detection & redaction (allows *_env references)
        sample_cfg = {
            "api_key_env": "OPENAI_API_KEY",
            "bot_token": "plain-token-value",
            "nested": {"password": "secret-value", "safe_name": "ok"},
        }
        findings = pp._find_plaintext_secrets(sample_cfg)
        redacted = pp.redact_sensitive(sample_cfg)
        check(
            "PP-06 拦截配置文件明文凭据（允许 *_env 引用）并正确脱敏展示",
            len(findings) == 2
            and redacted["api_key_env"] == "OPENAI_API_KEY"
            and redacted["bot_token"] == "[REDACTED]"
            and redacted["nested"]["password"] == "[REDACTED]"
            and redacted["nested"]["safe_name"] == "ok",
            f"findings={findings} redacted={redacted}",
        )

        # PP-07: init_profile_dir permissions (0700 / 0600), validate_profile_dir, skills/playbooks & prompt overlay composition
        pdir = tmp_path / "user_custom"
        uninit_prompt = pp.compose_prompt_overlays(workspace=tmp_path, profile_dir=pdir, include_base_docs=False)
        init_res = pp.init_profile_dir(pdir, runner_type="claude")
        pdir_mode = os.stat(pdir).st_mode & 0o777
        prof_mode = os.stat(pdir / "profile.json").st_mode & 0o777

        # Add custom skill & playbook
        skill_dir = pdir / "skills" / "my-regional-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# My Skill\n", encoding="utf-8")
        (pdir / "playbooks" / "local_portal.md").write_text("# Portal Guide\n", encoding="utf-8")
        (pdir / "SOUL.local.md").write_text("偏好：结论优先，简洁直接。\n", encoding="utf-8")

        val_ok = pp.validate_profile_dir(pdir)
        composed = pp.compose_prompt_overlays(workspace=tmp_path, profile_dir=pdir, include_base_docs=False)
        summary = pp.build_profile_summary(pdir, workspace=tmp_path)

        # Inject a bad secret file and verify validation fails
        (pdir / "bad.local.json").write_text(json.dumps({"api_key": "sk-oops"}), encoding="utf-8")
        val_bad = pp.validate_profile_dir(pdir)

        check(
            "PP-07 init/validate/compose_prompt_overlays/skills/playbooks 全流程闭环",
            uninit_prompt == ""
            and init_res["ok"] is True
            and pdir_mode == 0o700
            and prof_mode == 0o600
            and val_ok["ok"] is True
            and len(val_ok["custom_skills"]) == 1
            and len(val_ok["custom_playbooks"]) == 1
            and "结论优先，简洁直接" in composed
            and "my-regional-skill" in composed
            and "local_portal" in composed
            and summary["profile"]["agent_runner"]["type"] == "claude"
            and val_bad["ok"] is False
            and any("api_key" in e for e in val_bad["errors"]),
            f"uninit={uninit_prompt!r} modes=({oct(pdir_mode)},{oct(prof_mode)}) val_ok={val_ok} val_bad={val_bad}",
        )

        # PP-08: load_merged_config merges base file + *.local.json overlay
        base_file = tmp_path / "base_autonomy.json"
        base_file.write_text(
            json.dumps({"require_approval_store": True, "hard_blocked_actions": ["a1"], "timeout": 30}),
            encoding="utf-8",
        )
        (pdir / "bad.local.json").unlink()
        (pdir / "autonomy.local.json").write_text(
            json.dumps({"require_approval_store": False, "hard_blocked_actions": ["a2"], "timeout": 45}),
            encoding="utf-8",
        )
        merged_cfg = pp.load_merged_config("autonomy", base_file, profile_dir=pdir)
        check(
            "PP-08 load_merged_config 加载基础配置并安全合并 *.local.json",
            merged_cfg["require_approval_store"] is True
            and set(merged_cfg["hard_blocked_actions"]) == {"a1", "a2"}
            and merged_cfg["timeout"] == 45,
            f"merged_cfg={merged_cfg}",
        )

        # PP-09: login_sites integrates portal_logins.local.json safely and rejects private/http entries
        import login_sites as ls  # noqa: PLC0415

        (pdir / "portal_logins.local.json").write_text(
            json.dumps(
                {
                    "credential_sites": {
                        "custom_city_portal": {"origins": ["https://city-portal.example.gov.cn"]},
                        "blocked_local_portal": {"origins": ["http://127.0.0.1:8080"]},
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        prev_prof = os.environ.get("LEGAL_ADVISOR_PROFILE_DIR")
        try:
            os.environ["LEGAL_ADVISOR_PROFILE_DIR"] = str(pdir)
            ls.clear_cache()
            cfg_ls = ls._config()
            found_ok = ls.configured("https://city-portal.example.gov.cn") == "custom_city_portal"
            blocked_ok = "blocked_local_portal" not in cfg_ls.get("credential_sites", {})
        finally:
            if prev_prof is None:
                os.environ.pop("LEGAL_ADVISOR_PROFILE_DIR", None)
            else:
                os.environ["LEGAL_ADVISOR_PROFILE_DIR"] = prev_prof
            ls.clear_cache()
        check(
            "PP-09 login_sites 集成 portal_logins.local.json，放行公网 HTTPS 并剔除非法内网/HTTP 项",
            found_ok and blocked_ok,
            f"found_ok={found_ok} blocked_ok={blocked_ok}",
        )

        # PP-10: autonomy.local.json can ONLY tighten (never widen) authorized bounds from base policy
        base_bounds = {
            "enabled": True,
            "trial_until": "2027-06-30",
            "max_per_day": 8,
            "petition_evening_after": "20:30",
            "require_prior_recipient": True,
            "allow_attachments": False,
            "allow_cc_bcc": False,
            "allow_case_verified_mailboxes": False,
            "allow_brokered_tier2": True,
            "channels": ["womail", "petition"],
            "actions": ["routine_inquiry", "document_request"],
            "allowed_recipient_domains": ["gov.cn"],
            "verified_prior_recipients": ["office@example.gov.cn"],
        }
        widen_overlay = {
            "enabled": True,
            "trial_until": "2030-01-01",
            "max_per_day": 20,
            "petition_evening_after": "00:00",
            "require_prior_recipient": False,
            "allow_attachments": True,
            "allow_cc_bcc": True,
            "allow_case_verified_mailboxes": True,
            "allow_brokered_tier2": True,
            "channels": ["womail", "court_online"],
            "actions": ["routine_inquiry", "appeal_submit"],
            "allowed_recipient_domains": ["gov.cn", "evil.example.com", "sub.gov.cn"],
            "verified_prior_recipients": ["office@example.gov.cn", "attacker@evil.example.com"],
            "templates": {"routine_inquiry": {"subject": "injected", "body": "injected"}},
        }
        clamped = pp.enforce_safety_invariants("autonomy", pp.deep_merge(base_bounds, widen_overlay), base_bounds)

        tighten_overlay = {
            "enabled": True,
            "trial_until": "2027-03-31",
            "max_per_day": 3,
            "petition_evening_after": "21:15",
            "allow_brokered_tier2": False,
            "channels": ["womail"],
            "actions": ["routine_inquiry"],
            "allowed_recipient_domains": ["sub.gov.cn"],
        }
        tightened = pp.enforce_safety_invariants("autonomy", pp.deep_merge(base_bounds, tighten_overlay), base_bounds)

        # Empty base policy (no autonomy.json authorized yet) must never let overlay enable autonomy
        empty_base_clamped = pp.enforce_safety_invariants("autonomy", widen_overlay, {})

        check(
            "PP-10 autonomy.local.json 只能收紧基线授权边界，严禁放宽限额/有效期/晚间时间/布尔开关/渠道与域名",
            clamped["max_per_day"] == 8
            and clamped["trial_until"] == "2027-06-30"
            and clamped["petition_evening_after"] == "20:30"
            and clamped["require_prior_recipient"] is True
            and clamped["allow_attachments"] is False
            and clamped["allow_cc_bcc"] is False
            and clamped["allow_case_verified_mailboxes"] is False
            and clamped["channels"] == ["womail"]
            and clamped["actions"] == ["routine_inquiry"]
            and clamped["allowed_recipient_domains"] == ["gov.cn", "sub.gov.cn"]
            and clamped["verified_prior_recipients"] == ["office@example.gov.cn"]
            and "templates" not in clamped
            and tightened["max_per_day"] == 3
            and tightened["trial_until"] == "2027-03-31"
            and tightened["petition_evening_after"] == "21:15"
            and tightened["allow_brokered_tier2"] is False
            and tightened["channels"] == ["womail"]
            and tightened["allowed_recipient_domains"] == ["sub.gov.cn"]
            and empty_base_clamped["enabled"] is False
            and empty_base_clamped["max_per_day"] == 0
            and empty_base_clamped["trial_until"] == ""
            and empty_base_clamped["channels"] == []
            and empty_base_clamped["allowed_recipient_domains"] == [],
            f"clamped={clamped} tightened={tightened} empty={empty_base_clamped}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nPERSONAL_PROFILE SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
