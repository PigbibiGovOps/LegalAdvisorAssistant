#!/usr/bin/env python3
"""Read-only public portal login DOM contract smoke probe.

Verifies that core government/service portal login pages still expose expected
DOM structures (inputs, lazy captcha container, SSO entry) without using any
credentials, submitting any forms, or bypassing any CAPTCHA.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ai_page_helper as aph  # noqa: E402
import portal_login as pl  # noqa: E402
import session_manager as sm  # noqa: E402
from adapters.consumer12315 import Consumer12315Adapter  # noqa: E402

SITE_CONTRACTS: dict[str, dict[str, Any]] = {
    "12315": {
        "url": "https://www.12315.cn/cuser/",
        "expected_states": ("login_form",),
        "required_selectors": ("account_input", "password_input", "captcha_input", "submit_btn"),
        "verify_12315_cimg": True,
    },
    "sipub_sz": {
        "url": "https://sipub.sz.gov.cn/hspms/",
        "expected_states": ("sso_redirect", "login_form"),
        "follow_sso": True,
        "after_sso_states": ("login_form",),
    },
    "gd_petition": {
        "url": "https://ts.gdwsxf.gd.gov.cn/web/index",
        "expected_states": ("sso_redirect", "login_form"),
    },
    "court_online": {
        "url": "https://zxfw.court.gov.cn/zxfw/#/pagesGrxx/pc/login/index",
        "expected_states": ("login_form", "sso_redirect"),
    },
    "12309": {
        "url": "https://www.12309.gov.cn/grzx/login",
        "expected_states": ("login_form", "sso_redirect"),
    },
}


def evaluate_site_contract(site_key: str, probe: dict[str, Any]) -> dict[str, Any]:
    """Deterministically validate a public DOM probe against its declared site contract."""
    contract = SITE_CONTRACTS.get(site_key)
    if not contract:
        return {"site": site_key, "ok": False, "errors": [f"unknown site contract: {site_key}"]}

    errors: list[str] = []
    if probe.get("error"):
        errors.append(f"navigation_error: {probe['error']}")
        return {"site": site_key, "ok": False, "errors": errors, "probe": probe}

    state = str(probe.get("state") or "")
    if state not in contract.get("expected_states", ()):
        errors.append(f"unexpected_state={state!r} expected={contract.get('expected_states')}")

    selectors = probe.get("selectors") if isinstance(probe.get("selectors"), dict) else {}
    for req_key in contract.get("required_selectors") or ():
        if not selectors.get(req_key):
            errors.append(f"missing_selector:{req_key}")

    if contract.get("verify_12315_cimg"):
        cimg_meta = probe.get("cimg_meta") if isinstance(probe.get("cimg_meta"), dict) else {}
        if not probe.get("cimg_found"):
            errors.append("lazy_cimg_not_found")
        elif cimg_meta.get("in_footer"):
            errors.append("cimg_matched_footer_badge")

    if contract.get("follow_sso") and state == "sso_redirect":
        hop2_state = str(probe.get("hop2_state") or "")
        if hop2_state not in contract.get("after_sso_states", ("login_form",)):
            errors.append(f"unexpected_hop2_state={hop2_state!r}")

    return {"site": site_key, "ok": not errors, "errors": errors, "probe": probe}


def run_live_smoke(sites: list[str]) -> list[dict[str, Any]]:
    """Run read-only public DOM contract checks in an isolated ephemeral Chromium profile."""
    from playwright.sync_api import sync_playwright

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store = tmp / "smoke_learned.json"
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(tmp / "prof"),
                executable_path=sm.resolve_chromium_bin(),
                headless=True,
                viewport={"width": 1366, "height": 900},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                for site_key in sites:
                    cfg = SITE_CONTRACTS.get(site_key)
                    if not cfg:
                        results.append(evaluate_site_contract(site_key, {}))
                        continue
                    page = ctx.new_page()
                    probe: dict[str, Any] = {"url": cfg["url"]}
                    try:
                        page.goto(cfg["url"], wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(2500)
                        recon = aph.inspect_login_page_with_ai(
                            page,
                            channel=f"smoke_{site_key}",
                            portal_url=page.url,
                            store_path=store,
                        )
                        probe.update(
                            {
                                "final_url": page.url,
                                "state": recon.get("state"),
                                "tier": recon.get("tier"),
                                "supported_modes": recon.get("supported_modes") or [],
                                "selectors": recon.get("selectors") or {},
                            }
                        )
                        if cfg.get("verify_12315_cimg"):
                            cap_inp = page.locator("#code:visible, input[placeholder*='验证码']:visible").first
                            loc = Consumer12315Adapter._locate_captcha_image(page, cap_inp) if cap_inp.count() > 0 else None
                            probe["cimg_found"] = loc is not None
                            probe["cimg_meta"] = aph._inspect_captcha_candidate_meta(loc) if loc is not None else {}
                        if cfg.get("follow_sso") and recon.get("state") == "sso_redirect":
                            sso_sel = str((recon.get("selectors") or {}).get("sso_entry") or "")
                            if sso_sel:
                                next_page = pl._click_sso_entry_and_follow(ctx, page, sso_sel)
                                recon2 = aph.inspect_login_page_with_ai(
                                    next_page,
                                    channel=f"smoke_{site_key}_hop2",
                                    portal_url=next_page.url,
                                    store_path=store,
                                )
                                probe["hop2_url"] = next_page.url
                                probe["hop2_state"] = recon2.get("state")
                                probe["hop2_modes"] = recon2.get("supported_modes") or []
                    except Exception as exc:
                        probe["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                    results.append(evaluate_site_contract(site_key, probe))
            finally:
                ctx.close()
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only public portal login DOM contract smoke check")
    ap.add_argument(
        "--sites",
        default="12315,sipub_sz,gd_petition",
        help=f"Comma-separated site keys (available: {', '.join(sorted(SITE_CONTRACTS))})",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = ap.parse_args(argv)
    sites = [s.strip() for s in args.sites.split(",") if s.strip()]
    report = run_live_smoke(sites)
    summary = {
        "ok": all(r.get("ok") for r in report),
        "passed": sum(1 for r in report if r.get("ok")),
        "total": len(report),
        "results": report,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
