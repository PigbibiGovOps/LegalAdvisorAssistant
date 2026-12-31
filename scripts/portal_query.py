#!/usr/bin/env python3
"""Deterministic portal 查询页 runner with auto-solved image CAPTCHA.

Scope: the owner's own query codes on the owner's own portal pages. The cropped CAPTCHA is
read by `captcha_solver` (Gemini/local OCR); when that fails the runner stops and reports,
so the Telegram human relay can take over. It never guesses a slider/face check and never
submits anything other than the portal's own 查询 button.
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import captcha_solver as cs  # noqa: E402
import session_manager as sm  # noqa: E402

PRESETS: dict[str, dict[str, Any]] = {
    "chengdu_xinfang": {
        "warmup_url": "https://xinfang.chengdu.gov.cn/xinfang/c152353/wsxf.shtml",
        "query_url": "https://xinfang.chengdu.gov.cn/xinfang/c142248/complainsearch.shtml",
        "code_selector": "#txtcode",
        "captcha_selector": "canvas#idCodeCanvas",
        "captcha_input": "#txtverify",
        "captcha_digits": 4,
        "submit_selector": "input[value='查询']",
        "result_selector": "#cx_det_box tr",
        "detail_link_selector": "#cx_det_box tr a",
        "result_code_marker": "caseQueryCode=",
        "refresh_js": "idCodeCanvas.draw()",
        "detail_base": "https://xinfang.chengdu.gov.cn",
    },
}


def _run_preset(preset: str, codes: list[str], *, max_attempts: int = 4) -> list[dict[str, Any]]:
    cfg = PRESETS[preset]
    from playwright.sync_api import sync_playwright

    mgr = sm.SessionManager()
    policy = cs.CaptchaPolicy.load()
    spec = cs.CaptchaSpec(
        label=f"{preset} 查询验证码",
        kind="alnum",
        min_length=int(cfg.get("captcha_digits") or 4),
        max_length=int(cfg.get("captcha_digits") or 4),
        charset="0123456789",
    )
    results: list[dict[str, Any]] = []
    with mgr.profile_lock(f"query_{preset}") as locked_prof, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(locked_prof),
            executable_path=sm.resolve_chromium_bin(),
            headless=True,
            user_agent=sm.DESKTOP_USER_AGENT,
            args=sm.DESKTOP_CHROMIUM_ARGS,
            viewport={"width": 1366, "height": 1000},
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(cfg["warmup_url"], wait_until="load", timeout=30000)
            page.wait_for_timeout(800)
            page.goto(cfg["query_url"], wait_until="load", timeout=30000)
            page.wait_for_timeout(2500)
            for code in codes:
                entry: dict[str, Any] = {"code": code, "ok": False, "attempts": 0}
                link = ""
                for attempt in range(1, max_attempts + 1):
                    entry["attempts"] = attempt
                    try:
                        page.evaluate("() => { const b=document.querySelector('#cx_det_box'); if(b) b.innerHTML=''; }")
                    except Exception:
                        pass
                    shot = mgr.artifact_path("portal_query", f"{code}_{attempt}")
                    try:
                        page.locator(cfg["captcha_selector"]).first.screenshot(path=str(shot))
                    except Exception:
                        entry["error"] = "验证码截图失败"
                        break
                    solved = cs.solve_captcha(shot, spec, policy=policy)
                    if solved is None:
                        entry["error"] = "验证码自动识读失败"
                        try:
                            page.evaluate(f"() => {{ try {{ {cfg['refresh_js']}; }} catch(e) {{}} }}")
                        except Exception:
                            pass
                        page.wait_for_timeout(500)
                        continue
                    page.fill(cfg["code_selector"], code)
                    page.fill(cfg["captcha_input"], solved.code)
                    page.locator(cfg["submit_selector"]).first.click(timeout=8000)
                    for _ in range(12):
                        page.wait_for_timeout(500)
                        try:
                            link = page.evaluate(
                                f"() => {{ const a=document.querySelector(\"{cfg['detail_link_selector']}\"); return a?a.getAttribute('href'):''; }}"
                            )
                        except Exception:
                            link = ""
                        if link and code in link:
                            break
                    if link and code in link:
                        entry["ok"] = True
                        entry["row"] = page.locator(cfg["result_selector"]).first.inner_text().strip()
                        entry["detail_url"] = (cfg.get("detail_base") or "") + link
                        try:
                            detail = ctx.new_page()
                            detail.goto(entry["detail_url"], wait_until="load", timeout=30000)
                            detail.wait_for_timeout(1500)
                            entry["detail_text"] = (detail.inner_text("body") or "")[:1500]
                            detail.close()
                        except Exception as exc:
                            entry["detail_error"] = type(exc).__name__
                        break
                    try:
                        page.evaluate(f"() => {{ try {{ {cfg['refresh_js']}; }} catch(e) {{}} }}")
                    except Exception:
                        pass
                    page.wait_for_timeout(500)
                results.append(entry)
                time.sleep(0.5)
        finally:
            ctx.close()
    return results


def main(argv: list[str] | None = None) -> int:
    maybe_delegate("portal_query", argv)
    ap = argparse.ArgumentParser(description="Query a portal with auto-solved image CAPTCHA")
    ap.add_argument("--preset", required=True, choices=sorted(PRESETS))
    ap.add_argument("--codes", required=True, help="Comma separated query codes")
    ap.add_argument("--max-attempts", type=int, default=4)
    ap.add_argument("--json", action="store_true", help="Print JSON only")
    args = ap.parse_args(argv)
    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    if not codes:
        ap.error("--codes is empty")
    results = _run_preset(args.preset, codes, max_attempts=max(1, min(8, args.max_attempts)))
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
    else:
        for item in results:
            print(json.dumps(item, ensure_ascii=False))
    return 0 if all(item.get("ok") for item in results) else 2


if __name__ == "__main__":
    sys.exit(main())
