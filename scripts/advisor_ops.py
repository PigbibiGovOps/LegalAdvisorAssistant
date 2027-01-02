#!/usr/bin/env python3
"""Unified deterministic CLI for LegalAdvisorAssistant channel sessions & approval gates.

Subcommands:
  - check-session   --channel <womail|court_online|petition> [--region guangdong]
  - clear-session   --channel <womail|court_online|petition> [--region guangdong]
  - check-cases     --channel <court_online|petition> [--region guangdong] [--limit 20]
  - petition-detail --record-id <id> [--region guangdong]
  - search-recordings --query <kw> [--limit 10]
  - check-leads     [--limit 10]   (Read-only external compliance-leads repo real-name leads ONLY)
  - login           --channel <womail|court_online|petition|12315|gd_ysqgk|hotline12345|gdla_bar> [--region guangdong] [--ttl 300] [--notify-telegram]
  - web-login       --channel <site_key> --url <https://...> [--mode auto|password|sms|qr|takeover] [--ttl 300] [--notify-telegram] [--allow-web-takeover]
  - login-takeover  --channel <womail|court_online|petition|12315|gd_ysqgk|hotline12345|gdla_bar> [--region guangdong] [--ttl 300] [--notify-telegram]
  - prefill-takeover --spec-json <file> [--ttl 300] [--notify-telegram]
  - prepare-web        --channel <config channel> --payload-json <file> [--spec-json <file>] [--notify-telegram]
  - prefill-submit     --spec-json <file> --approval-id <apr_...> [--ttl 300] [--notify-telegram]
  - prefill-submit-sms (alias of prefill-submit)
  - prepare         --channel <womail|court_online|petition> --payload-json <file> [--region guangdong] [--live-prefill] [--notify-telegram]
  - commit          --approval-id <apr_...>
  - cancel          --approval-id <apr_...>
  - list-approvals  [--status PENDING]
  - check-inbox     (WoMail read-only IMAP bounce/reply check)
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import takeover_jobs as phone
import chat_login, ux_guards
from broker_notice import agent_artifacts, resolve_and_notify
from submission_evidence import checked_execution
import submission_audit
from approval_delivery import deliver_previews
from approval_files import execution_payload, file_scope, prepare_payload
from approval_web_payload import approved_web_plan, goal_fields
from trusted_files import send_file
import channel_login
from login_sites import profile as web_profile, site_name
from ops_output import auth_status, broker_view, print_result, public_error
from trusted_runtime import (
    child_env,
    install_public_url_guard,
    private_cwd,
    recording_command,
    validate_public_portal_url,
)
import approval_store as aps  # noqa: E402
import case_state as case_state_mod  # noqa: E402
import auth_challenge as ac  # noqa: E402
import autonomy_policy as autopol  # noqa: E402
import channel_adapters as ca  # noqa: E402
import deadline_watch as dw  # noqa: E402
import gate_check as gc  # noqa: E402
import lead_12315_router as l12315  # noqa: E402
from petition_relogin import read_with_relogin  # noqa: E402
import portal_playbooks as pp  # noqa: E402
import session_manager as sm  # noqa: E402
import tg_client as tg  # noqa: E402

def _handle_auto_sent_notification(
    res: dict[str, Any],
    payload: dict[str, Any],
    channel: str,
    *,
    notify_telegram: bool = False,
    notify_state_path: Path | None = None,
    send_text_fn: Any = None,
) -> dict[str, Any]:
    """Only failures, unverified submissions, or post-submit review mismatches require attention."""
    res.update(recorded_weekly_digest=False, notified_telegram=False)
    alert_msg = submission_audit.auto_sent_alert_text(res, payload)
    if submission_audit.review_mismatch_summary(res):
        res["review_alert"] = True
    if not alert_msg:
        return res
    if notify_telegram:
        if send_text_fn is not None:
            send_text_fn(alert_msg)
            res["notified_telegram"] = True
        else:
            tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
            tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
            if tg_token and tg_chat:
                tg.tg_send_text(tg_token, tg_chat, alert_msg)
                res["notified_telegram"] = True
    return res

def _model_view(value: Any, records: list[dict[str, Any]]) -> Any:
    """Build the model-facing view of an approval."""
    if os.getenv("ADVISOR_BROKERED") == "1":
        return broker_view(value)
    if isinstance(value, dict):
        return {k: v if k in {"approval_id", "batch_approval_ids", "payload_hash"} else _model_view(v, records)
                for k, v in value.items() if k not in {"confirm_code", "retired_codes"}}
    if isinstance(value, list):
        return [_model_view(v, records) for v in value]
    return aps.mask_codes(value, records, bare=False) if isinstance(value, str) else value


def _prepare_output(store: aps.ApprovalStore, result: dict[str, Any], *, notify: bool) -> dict[str, Any]:
    """Build model-facing summaries and deliver owner-only cards directly to Telegram."""
    aid = result.get("approval_id")
    if not aid:
        return result
    rec = store.get(aid)
    output = {k: v for k, v in result.items() if k not in {"confirm_code", "card_text", "batch_card_text"}}
    output["card_text"] = aps.format_telegram_card(rec, owner=False)
    if rec["status"] == "PENDING":
        defer_brokered_card = bool(notify and os.getenv("ADVISOR_BROKERED") == "1")
        if defer_brokered_card:
            store.mark_card_for_resend(aid)
        eff_notify = bool(notify and not defer_brokered_card)
        send_photo, send_text = _make_tg_notifiers(eff_notify)
        group = store.card_records(aid, freeze=eff_notify)
        if rec.get("batch_id"):
            output.update(batch_id=rec["batch_id"], batch_size=len(group),
                          batch_approval_ids=[r["approval_id"] for r in group])
            output["batch_card_text"] = aps.format_batch_telegram_card(group, owner=False)
        if send_text:
            def send_doc(path, caption):
                tg.tg_send_document(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], path, caption)
            deliver_previews(store, group, send_text, send_doc, send_photo)
        if eff_notify and (not send_text or send_text(aps.format_batch_telegram_card(group)) is False):
            store.mark_card_for_resend(aid)
            raise aps.ApprovalError("待批单已保留，Telegram 确认卡发送失败，请稍后重试")
    return _model_view(output, [rec, *store.list_records(status="PENDING")])


def _make_tg_notifiers(enabled: bool, *, login_only: bool = False):
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (enabled and tg_token and tg_chat):
        return None, None

    def _send_photo(path: Path, caption: str) -> None:
        if not path.is_file():
            return
        try:
            tg.tg_send_photo(tg_token, tg_chat, path, caption)
        except Exception as exc:
            print(f"[advisor_ops] Telegram photo error: {exc}", file=sys.stderr, flush=True)

    def _send_text(text: str, **kwargs) -> bool:
        try:
            tg.tg_send_text(tg_token, tg_chat, text, **kwargs)
            return True
        except Exception:
            print("[advisor_ops] Telegram text delivery failed", file=sys.stderr, flush=True)
            return False

    return chat_login.notifiers(_send_photo, _send_text, login_only=login_only)


def _clean_receipt_label(raw: Any) -> str:
    text = str(raw or "").strip()
    changed = True
    while changed and text:
        changed = False
        for prefix in (
            "receipt_keyword:",
            "url_changed:",
            "modal_confirmed:",
            "dom_text:",
            "submit_response:",
            "agent_verify:",
            "agent_l1:",
            "agent_vision:",
            "ai_vision:",
        ):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                changed = True
                break
    if text.startswith("portal_json:"):
        return ""
    return text


def _record_completion_and_close_deadlines(store: "aps.ApprovalStore", approval_id: str, result: dict[str, Any]) -> None:
    """After a confirmed submission, log a case event and close matching deadlines, next_actions, and followups."""
    try:
        rec = store.get(approval_id)
        payload = rec.get("payload") or {}
        state = case_state_mod.CaseStateStore()
        case_id = str(payload.get("case_id") or payload.get("case_state_id") or "").strip()
        case_no = str(payload.get("case_no") or payload.get("first_instance_case_no") or "").strip()
        summary = str(payload.get("summary") or payload.get("subject") or rec.get("summary") or "").strip()
        if not case_id and case_no:
            for meta in state.list():
                cid_cand = str(meta.get("case_id") or "")
                try:
                    cdata = state.get(cid_cand)
                except Exception:
                    continue
                if case_no in str((cdata.get("case_refs") or {}).get("case_no") or "") or case_no in str(cdata.get("title") or ""):
                    case_id = cid_cand
                    break
        if not case_id:
            return
        raw_receipt_no, review_suffix = submission_audit.event_review_details(rec, result)
        receipt_no = _clean_receipt_label(raw_receipt_no)
        keywords = [str(k).strip() for k in (payload.get("deadline_keywords") or []) if str(k).strip()]
        for probe_kw in ("上诉", "复议", "起诉", "举证", "答辩", "补正", "缴费", "异议", "再审"):
            if probe_kw in summary and probe_kw not in keywords:
                keywords.append(probe_kw)
        if not keywords and summary:
            keywords = [summary[:12]]
        note_txt = f"已提交（回执：{receipt_no or '见台账'}）"
        closed = state.close_deadlines_matching(case_id, keywords, note=note_txt)
        # Complete matching open next_actions on the case
        try:
            cdata = state.get(case_id)
            for idx_act, act_item in enumerate(cdata.get("next_actions") or []):
                if isinstance(act_item, dict) and act_item.get("status") != "done":
                    act_txt = str(act_item.get("action") or "")
                    if any(k and k in act_txt for k in keywords) or ("送达闭环" in act_txt and any(k in act_txt for k in ("上诉", "救济", "准备"))):
                        state.complete_action(case_id, idx_act)
        except Exception:
            pass
        # Close matching open followup_store obligations for this case_id
        try:
            import followup_store as _fstore
            import time as _time

            now_ts = int(_time.time())
            with _fstore.transaction() as fu_data:
                for fu_item in fu_data.get("items") or []:
                    if fu_item.get("case_id") == case_id and fu_item.get("status") in _fstore.OPEN:
                        fu_blob = f"{fu_item.get('goal', '')} {fu_item.get('next_step', '')} {fu_item.get('question', '')}"
                        if any(k and k in fu_blob for k in keywords) or "送达闭环" in fu_blob:
                            _fstore.change(fu_data, "done", int(fu_item["number"]), now_ts, result=note_txt, told=True)
        except Exception:
            pass
        state.add_event(
            case_id,
            event_type="submission_completed",
            summary=(
                f"提交完成：{receipt_no or '已取得回执'}{review_suffix}"
                + (f"；自动关闭期限：{'、'.join(closed)}" if closed else "")
            )[:500],
            source="advisor_ops",
        )
    except Exception:
        return


def _mark_ready(channel, code):
    if code == 0:
        try:
            import telegram_agy_bridge
            telegram_agy_bridge.mark_post_login_ready(channel)
        except Exception:
            pass
    return code


@dw.trace.trace_adapter
def _run_smart_login(
    channel: str,
    adapter: Any,
    *,
    ttl: int,
    notify_telegram: bool,
    allow_web_takeover: bool = False,
    allow_human_fallback: bool = True,
) -> int:
    send_photo, send_text = _make_tg_notifiers(notify_telegram, login_only=True)
    res = channel_login.login(
        adapter,
        ttl_seconds=ttl,
        allow_web_takeover=allow_web_takeover,
        allow_human_fallback=allow_human_fallback,
        notify_photo_fn=send_photo,
        notify_text_fn=send_text,
    )
    print_result(auth_status(res))
    return _mark_ready(channel, 0 if res.get("status") == "AUTH_OK" else 2)


def _search_recording_archive(query: str, *, limit: int = 10) -> dict[str, Any]:
    """Read-only search against a local recordings evidence catalog or CLI."""
    kw = query.strip()
    if not kw:
        return {"ok": False, "error": "缺少检索关键词 --query", "results": []}

    # 1. Try direct local SQLite FTS5 catalog if present
    candidate_dbs = [
        Path(os.environ.get("RECORDING_CATALOG_DB", "")).expanduser() if os.environ.get("RECORDING_CATALOG_DB") else None,
        Path.home() / "RecordingsArchive" / "_index" / "catalog.sqlite",
        Path.home() / ".local" / "share" / "recording-archive" / "catalog.sqlite",
    ]
    for db_path in candidate_dbs:
        if db_path and db_path.is_file():
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                rows_out: list[dict[str, Any]] = []
                if "recordings" in tables:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(recordings)").fetchall()}
                    text_cols = [c for c in ("title", "summary", "transcript", "keywords", "participants", "category") if c in cols]
                    if text_cols:
                        where = " OR ".join(f"COALESCE({c}, '') LIKE ?" for c in text_cols)
                        params = [f"%{kw}%"] * len(text_cols) + [max(1, min(30, limit))]
                        sel_cols = [c for c in ("record_id", "recorded_at", "title", "category", "summary", "archive_path") if c in cols]
                        sql = f"SELECT {', '.join(sel_cols)} FROM recordings WHERE {where} ORDER BY rowid DESC LIMIT ?"
                        for row in conn.execute(sql, params).fetchall():
                            rows_out.append({k: str(row[k] or "")[:180] for k in sel_cols})
                conn.close()
                return {"ok": True, "source": str(db_path), "count": len(rows_out), "results": rows_out}
            except Exception as exc:
                return {"ok": False, "source": str(db_path), "error": f"SQLite 只读查询失败: {exc}", "results": []}

    # 2. Fallback to optional recording-archive CLI via RECORDING_ARCHIVE_DIR env var
    rec_env = os.environ.get("RECORDING_ARCHIVE_DIR", "").strip()
    rec_dir = Path(rec_env).expanduser() if rec_env else (Path.home() / "RecordingsArchive")
    if rec_dir.is_dir():
        uv_bin = Path.home() / ".local/bin/uv"
        cmd = recording_command(uv_bin, rec_dir, kw, limit)
        try:
            proc = subprocess.run(cmd, cwd=private_cwd(), env=child_env(), capture_output=True, text=True, timeout=25)
            if proc.returncode == 0:
                return {"ok": True, "source": "录音库", "raw_output": proc.stdout.strip()[:3000]}
            return {
                "ok": False,
                "source": "录音库",
                "error": (proc.stderr or proc.stdout or "recording-archive search 返回非零").strip()[:400],
                "results": [],
            }
        except Exception as exc:
            return {"ok": False, "source": "录音库", "error": str(exc), "results": []}

    return {
        "ok": False,
        "error": "未找到本地录音索引库（catalog.sqlite）或 ~/RecordingsArchive；请确认录音归档索引已同步。",
        "results": [],
    }


def _check_travel_compliance_leads(*, limit: int = 10) -> dict[str, Any]:
    """Read-only fetch of open strong leads via local synced JSON or short-lived GitHub App token."""
    import gh_auth_cli as ghc

    repo = os.environ.get("TRAVEL_LEADS_REPO", "").strip()
    lim = max(1, min(30, limit))
    local_res = ghc.load_local_leads(limit=lim)
    if local_res is not None:
        raw, src_path = local_res
        leads = [
            {
                "number": item.get("number"),
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "created_at": str(item.get("createdAt") or item.get("created_at") or ""),
                "labels": [
                    str(lb.get("name") or "") if isinstance(lb, dict) else str(lb)
                    for lb in (item.get("labels") or [])
                ],
            }
            for item in raw
        ]
        return {"ok": True, "repo": repo, "source": f"local_json:{src_path}", "count": len(leads), "leads": leads}
    try:
        proc = ghc.run_gh_command(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                str(lim),
                "--json",
                "number,title,url,createdAt,labels",
            ],
            timeout=20,
        )
        if proc.returncode != 0:
            err = ghc.format_gh_auth_hint(proc.stderr or proc.stdout)
            return {"ok": False, "repo": repo, "error": err, "leads": []}
        raw = json.loads(proc.stdout or "[]")
        leads = [
            {
                "number": item.get("number"),
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "created_at": str(item.get("createdAt") or ""),
                "labels": [str(lb.get("name") or "") for lb in (item.get("labels") or []) if isinstance(lb, dict)],
            }
            for item in raw
            if isinstance(item, dict)
        ]
        return {"ok": True, "repo": repo, "count": len(leads), "leads": leads}
    except Exception as exc:
        return {"ok": False, "repo": repo, "error": str(exc), "leads": []}


def show_session(res):
    print_result(auth_status(res))
    return 0 if res.get("status") == "AUTH_OK" else 2


def session_parser(sub):
    channels = ["womail", "court_online", "petition", "hotline12345", "12315", "gd_ysqgk", "gdla_bar"]
    for name, help_text in (("check-session", "Probe persistent login state"), ("clear-session", "Clear saved login state")):
        parser = sub.add_parser(name, help=help_text)
        parser.add_argument("--channel", required=True, choices=channels)
        parser.add_argument("--region", default="")
        parser.add_argument("--level", default="")

def _run_store_cmd(args: argparse.Namespace, store: aps.ApprovalStore) -> int | None:
    if args.cmd == "cancel":
        rec = store.cancel(args.approval_id, reason=args.reason)
        print(json.dumps({"ok": True, "approval_id": rec["approval_id"], "status": rec["status"]}, ensure_ascii=False))
        return 0
    if args.cmd == "resolve-unknown":
        rec = resolve_and_notify(store, args)
        print(json.dumps({"ok": True, "approval_id": rec["approval_id"], "status": rec["status"]}, ensure_ascii=False))
        return 0
    if args.cmd == "list-approvals":
        recs = store.list_records(status=args.status or None, limit=(args.limit if args.limit > 0 else None))
        slim = [
            {"approval_id": r["approval_id"], "batch_id": str(r.get("batch_id") or ""),
             "channel": r["channel"], "target_label": r["target_label"],
             "summary": r["summary"], "status": r["status"]}
            for r in recs
        ]
        print(json.dumps(_model_view(slim, store.list_records(status="PENDING")), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "verify-submission":
        res = submission_audit.run_verify_submission(store, args)
        print_result(res)
        return 0 if res.get("ok") else 2
    if args.cmd == "check-inbox":
        print_result(ca.WoMailAdapter(approval_store=store).check_inbox_updates(
            lookback_count=max(1, min(50, int(args.limit))), include_sent=bool(args.include_sent),
        ))
        return 0
    return None


@file_scope
def main() -> int:
    maybe_delegate("advisor_ops")
    if sys.argv[1:] in (["login-trace"], ["--login-trace"]):
        return dw.trace.show("login")
    ap = argparse.ArgumentParser(description="Legal Advisor deterministic operations CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    session_parser(sub)
    p_cc = sub.add_parser("check-cases", help="Read-only fetch of live court filings/cases/deliveries, petitions, or 12315 complaints")
    p_cc.add_argument("--channel", required=True, choices=["court_online", "petition", "12315", "gd_ysqgk"])
    p_cc.add_argument("--region", default="")
    p_cc.add_argument("--level", default="")
    p_cc.add_argument("--limit", type=int, default=100)
    p_cc.add_argument("--within-days", type=int, default=180, help="For petition: window in days (default 180 = 6 months, 0 = all)")
    p_cc.add_argument("--active-only", action="store_true", help="For court_online: return only unclosed/unarchived cases and active filings")

    p_cd = sub.add_parser("court-drafts", help="List or safely clean duplicate unsubmitted ('待提交') drafts in CourtOnline")
    p_cd.add_argument("--action", required=True, choices=["list", "cleanup"])
    p_cd.add_argument("--court", default="", help="Optional court name substring filter")
    p_cd.add_argument("--cause", default="", help="Optional cause-of-action substring filter")
    p_cd.add_argument("--keep", type=int, default=1, help="Minimum number of newest/most-complete drafts to keep (>= 1)")
    p_cd.add_argument("--dry-run", action="store_true", help="Preview drafts to delete without clicking delete")
    p_cd.add_argument("--notify-telegram", action="store_true", help="Send post-cleanup list screenshot to Telegram")

    p_scd = sub.add_parser(
        "sign-court-delivery",
        help="Proxy-sign pending court electronic deliveries with mandatory 0444 archiving, statutory deadline calculation, and follow-up obligation",
    )
    p_scd.add_argument("--delivery-id", default="", help="Optional delivery sdbh filter")
    p_scd.add_argument("--case-no", default="", help="Optional case number filter")
    p_scd.add_argument("--delivery-url", default="", help="Optional official .court.gov.cn/.gov.cn 12368 SMS delivery URL")
    p_scd.add_argument("--notify-telegram", action="store_true", help="Deliver archived PDFs and summary directly to Telegram")

    p_pd = sub.add_parser("petition-detail", help="Read-only fetch of handling timeline & official reply notice for a Guangdong petition")
    p_pd.add_argument("--record-id", required=True)
    p_pd.add_argument("--region", default="guangdong")

    p_sr = sub.add_parser("search-recordings", help="Read-only search against local recordings evidence catalog")
    p_sr.add_argument("--query", required=True)
    p_sr.add_argument("--limit", type=int, default=10)

    p_cl_leads = sub.add_parser("check-leads", help="Read-only fetch of open real-name leads from external compliance-leads repo ONLY")
    p_cl_leads.add_argument("--limit", type=int, default=10)

    p_pl12315 = sub.add_parser("prepare-lead-12315", help="Validate SAMR jurisdiction for a external compliance-leads repo lead and create a 12315 report approval card")
    p_pl12315.add_argument("--issue", required=True, type=int, help="Issue number in external compliance-leads repo")
    p_pl12315.add_argument("--repo", default=l12315.DEFAULT_TRAVEL_REPO)
    p_pl12315.add_argument("--notify-telegram", action="store_true")

    p_lg = sub.add_parser("login", help="Smart Muse login: protected password + auto CAPTCHA reading / silent SMS / QR fallback")
    p_lg.add_argument("--channel", required=True, choices=["womail", "court_online", "petition", "12315", "gd_ysqgk", "hotline12345", "gdla_bar"])
    p_lg.add_argument("--region", default="", help="Optional regional petition portal (e.g. guangdong, guangzhou, sichuan, national)")
    p_lg.add_argument("--level", default="")
    p_lg.add_argument("--ttl", type=int, default=300)
    p_lg.add_argument("--notify-telegram", action="store_true")
    p_lg.add_argument("--background", action="store_true", help="Silent autonomous login without interactive Telegram takeover")

    p_wl = sub.add_parser("web-login", help="Muse-style adaptive login for any unseen web portal URL (L0/L1/L2 recon + Telegram relay/takeover)")
    p_wl.add_argument("--channel", required=True, help="Session channel key (e.g. sz_medicare, custom_gov)")
    p_wl.add_argument("--url", required=True, help="Target portal or login page URL")
    p_wl.add_argument("--display-name", default="", help="Human-readable portal name")
    p_wl.add_argument("--user-env", action="append", default=[], help="Optional protected env var name(s) for account")
    p_wl.add_argument("--pwd-env", action="append", default=[], help="Optional protected env var name(s) for password")
    p_wl.add_argument("--phone-env", action="append", default=[], help="Optional protected env var name(s) for phone")
    p_wl.add_argument("--mode", default="auto", choices=["auto", "password", "sms", "qr", "takeover"])
    p_wl.add_argument("--ttl", type=int, default=300)
    p_wl.add_argument("--notify-telegram", action="store_true")
    p_wl.add_argument("--background", action="store_true")
    p_wl.add_argument("--allow-web-takeover", action="store_true", help="Allow ephemeral Plan 1A live takeover fallback")

    p_lt = sub.add_parser("login-takeover", help="Offer phone help after automatic login and QR")
    p_lt.add_argument("--channel", required=True, choices=["womail", "court_online", "petition", "12315", "gd_ysqgk", "hotline12345", "gdla_bar"])
    p_lt.add_argument("--region", default="")
    p_lt.add_argument("--level", default="")
    p_lt.add_argument("--ttl", type=int, default=300, help="Auto-shutdown TTL in seconds (60-600)")
    p_lt.add_argument("--notify-telegram", action="store_true", help="Offer help in Telegram")

    p_pr = sub.add_parser("prepare", help="Run hard gates and create a PENDING pre-submit approval card")
    p_pr.add_argument("--channel", required=True, choices=["womail", "court_online", "petition", "hotline12345", "12315", "gdla_bar", "gd_ysqgk"])
    p_pr.add_argument("--region", default="")
    p_pr.add_argument("--level", default="")
    p_pr.add_argument("--payload-json", required=True, help="JSON file describing target, summary, docs & attachments")
    p_pr.add_argument("--batch-id", default="", help="Optional batch identifier so multiple items for the same matter share one 4-digit confirm_code")
    p_pr.add_argument("--live-prefill", action="store_true", help="Fill real portal form (stopping BEFORE submit) and attach preview screenshot")
    p_pr.add_argument("--notify-telegram", action="store_true", help="Push preview screenshot & interactive approval card directly to Telegram")

    p_cp = sub.add_parser("check-portal", help="Resolve the petition portal configured for a region/level")
    p_cp.add_argument("--region", default="")
    p_cp.add_argument("--level", default="")
    p_cp.add_argument("--target-organ", default="")

    p_pw = sub.add_parser(
        "prepare-web",
        help="Create an approval card for any configured web channel (e.g. 12309, new portals) and optionally bind a prefill spec",
    )
    p_pw.add_argument("--channel", required=True, help="Channel id from config/channels.json (e.g. 12309)")
    p_pw.add_argument("--payload-json", required=True, help="JSON payload (target, summary, docs, attachments, ...)")
    p_pw.add_argument("--batch-id", default="", help="Optional batch identifier so multiple items for the same matter share one 4-digit confirm_code")
    p_pw.add_argument("--spec-json", default="", help="Optional prefill spec JSON bound to this approval")
    p_pw.add_argument("--ttl", type=int, default=aps.CARD_SECONDS)
    p_pw.add_argument("--notify-telegram", action="store_true")

    p_plf = sub.add_parser(
        "plan-web-form",
        help="Inspect any unseen web form via L0/L2 semantic planner and emit a safe prefill_spec (auto_submit=False)",
    )
    p_plf.add_argument("--channel", required=True, help="Channel key for profile cookies & L0 template cache")
    p_plf.add_argument("--url", required=True, help="Target web form URL")
    p_plf.add_argument("--fields-json", required=True, help="JSON dict of semantic field keys -> values to fill")
    p_plf.add_argument("--intent", default="", help="Short description of the form intent")
    p_plf.add_argument("--out-spec", default="", help="Optional path to write the generated prefill_spec JSON")

    p_wa = sub.add_parser(
        "web-agent",
        help="Run the universal visual/DOM closed-loop WebAgentRunner on any portal (stops before submit unless verified --approval-id is provided)",
    )
    p_wa.add_argument("--channel", required=True, help="Channel key for persistent browser profile & playbook memory")
    p_wa.add_argument("--url", required=True, help="Target portal URL")
    p_wa.add_argument("--goal", required=True, help="High-level task goal for the visual web agent")
    p_wa.add_argument("--fields-json", default="", help="Optional JSON dict of semantic field_key -> value (kept local, never sent raw to LLM)")
    p_wa.add_argument("--uploads-json", default="", help="Optional JSON dict of upload_slot_key -> [file_paths]")
    p_wa.add_argument("--approval-id", default="", help="Verified ApprovalStore ID required to allow final submit")
    p_wa.add_argument("--max-steps", type=int, default=40)
    p_wa.add_argument("--replay", action="store_true", help="Try L0 distilled trajectory replay before L2 visual loop")
    p_wa.add_argument("--notify-telegram", action="store_true", help="Enable live Telegram pause-resume for unfamiliar modals")

    p_pt = sub.add_parser(
        "prefill-takeover",
        help="Prefill a web form + upload attachments, auto-read its image CAPTCHA, then hand over via a Telegram button only for slider/face/QR and the final submit",
    )
    p_pt.add_argument("--spec-json", required=True, help="Declarative JSON spec (portal_url, channel, display_name, steps, receipt_keywords)")
    p_pt.add_argument("--ttl", type=int, default=300)
    p_pt.add_argument("--notify-telegram", action="store_true")

    p_ps = sub.add_parser(
        "prefill-submit",
        aliases=["prefill-submit-sms"],
        help="After ApprovalStore verification, prefill a form, auto-read the image CAPTCHA (Telegram relay on failure), fill SMS OTP, submit & capture receipt; only slider/face/QR falls back to a live takeover",
    )
    p_ps.add_argument("--spec-json", required=True, help="Declarative JSON spec with captcha / submit / sms_submit blocks")
    p_ps.add_argument("--approval-id", required=True, help="Approved ApprovalStore record ID")
    p_ps.add_argument("--ttl", type=int, default=300)
    p_ps.add_argument("--notify-telegram", action="store_true")

    p_cm = sub.add_parser("commit", help="Execute verified commit for an APPROVED record")
    p_cm.add_argument("--approval-id", required=True)

    p_cn = sub.add_parser("cancel", help="Cancel a pending approval record")
    p_cn.add_argument("--approval-id", required=True)
    p_cn.add_argument("--reason", default="", help="Optional cancellation reason")

    p_ru = sub.add_parser("resolve-unknown", help="Reconcile a SUBMISSION_UNKNOWN record after verification")
    p_ru.add_argument("--approval-id", required=True)
    p_ru.add_argument("--outcome", required=True, choices=["submitted", "not_submitted"])
    p_ru.add_argument("--note", default="")
    p_ru.add_argument("--receipt-no", default="")

    p_ls = sub.add_parser("list-approvals", help="List approval records")
    p_ls.add_argument("--status", default="")
    p_ls.add_argument("--limit", type=int, default=0)
    submission_audit.add_verify_parser(sub)

    p_ci = sub.add_parser("check-inbox", help="Read-only WoMail IMAP scan for bounces, official replies, and optional Sent verification")
    p_ci.add_argument("--limit", type=int, default=15, help="Max recent messages to inspect")
    p_ci.add_argument("--include-sent", action="store_true", help="Also list recent Sent folder messages via IMAP")

    p_pr = sub.add_parser("portal-read", help="Universal Muse read-only portal query & official reply extractor")
    p_pr.add_argument("--url", required=True, help="Official HTTPS portal URL")
    p_pr.add_argument("--channel", default="", help="Optional profile override")
    p_pr.add_argument("--goal", default="", help="Read-only extraction goal")
    p_pr.add_argument("--organ", default="", help="Target answering organ hint")
    p_pr.add_argument("--query-code", default="", help="Optional receipt / query code")
    p_pr.add_argument("--date-hint", default="", help="Optional YYYY-MM-DD submission date hint")
    p_pr.add_argument("--max-steps", type=int, default=12)
    p_pr.add_argument("--notify-telegram", action="store_true")

    args = ap.parse_args()
    store = aps.ApprovalStore()

    try:
        if args.cmd in ("check-session", "clear-session"):
            adapter = ca.get_adapter(args.channel, approval_store=store, region=args.region, level=args.level)
            if args.cmd == "check-session":
                return show_session(adapter.check_session())
            key = getattr(adapter, "session_key", adapter.channel_id)
            res = adapter.sessions.clear_session(key)
            print_result(res)
            return 0

        if args.cmd == "check-cases":
            adapter = ca.get_adapter(args.channel, approval_store=store, region=args.region, level=args.level)
            lim = max(1, min(200, int(args.limit)))
            if isinstance(adapter, ca.CourtOnlineAdapter):
                res = adapter.fetch_cases(limit=lim, active_only=bool(getattr(args, "active_only", False)))
                if res.get("ok"):
                    try:
                        import case_state as cs
                        dw.court_result_note(adapter, res)
                        res["case_state_sync"] = dw.sync_unclosed_court_cases_to_case_state(res, cs.CaseStateStore())
                    except Exception:
                        pass
            elif isinstance(adapter, ca.Consumer12315Adapter):
                res = adapter.fetch_cases(limit=lim)
                if not res.get("ok") and res.get("status") == "AUTH_REQUIRED" and channel_login.can_renew("12315"):
                    try:
                        relogin = adapter.authenticate_with_password(allow_human_fallback=False)
                        if relogin.get("status") == "AUTH_OK":
                            res = adapter.fetch_cases(limit=lim)
                    except Exception as exc:
                        print(f"[advisor_ops] 12315 silent relogin failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            elif isinstance(adapter, ca.GdYsqgkAdapter):
                res = adapter.fetch_applications(limit=lim)
                if res.get("status") == "AUTH_REQUIRED" and channel_login.login(adapter, allow_human_fallback=False).get("ok"):
                    res = adapter.fetch_applications(limit=lim)
            else:
                assert isinstance(adapter, ca.PetitionAdapter)
                within_days = max(0, int(getattr(args, "within_days", 180)))
                res = read_with_relogin(
                    adapter, lambda: adapter.fetch_petitions(limit=lim, within_days=within_days), "petition"
                )
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "petition-detail":
            adapter = ca.get_adapter("petition", approval_store=store, region=args.region)
            assert isinstance(adapter, ca.PetitionAdapter)
            res = read_with_relogin(adapter, lambda: adapter.fetch_petition_detail(args.record_id), "petition-detail")
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "search-recordings":
            res = _search_recording_archive(args.query, limit=args.limit)
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "check-leads":
            res = _check_travel_compliance_leads(limit=args.limit)
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "prepare-lead-12315":
            brokered = os.getenv("ADVISOR_BROKERED") == "1"
            eff_repo = l12315.DEFAULT_TRAVEL_REPO if brokered else args.repo
            issue = l12315.fetch_travel_issue(args.issue, repo=eff_repo)
            payload = l12315.build_12315_report_payload(issue, source_repo=eff_repo)
            if brokered:
                payload.pop("action_class", None)
            adapter = ca.get_adapter("12315", approval_store=store)
            res = adapter.prepare(payload)
            res["samr_jurisdiction"] = payload.get("samr_jurisdiction")
            res["source_repo"] = eff_repo
            res["source_issue_number"] = args.issue
            if (
                not brokered
                and res.get("approval_id")
                and str(payload.get("action_class") or "") in autopol.ALL_ALLOWED_B_ACTIONS
            ):
                auto = autopol.maybe_auto_commit(
                    str(res["approval_id"]),
                    store,
                    lambda aid: adapter.commit(aid),
                )
                res["autonomy"] = auto
                if auto.get("attempted"):
                    res["auto_sent"] = True
                    res["status"] = auto.get("status") or "AUTO_SEND_FAILED"
                    res["ok"] = bool(auto.get("ok"))
                    result = auto.get("result") or {}
                    res["receipt"] = result.get("receipt") or result
            if res.get("auto_sent"):
                _handle_auto_sent_notification(
                    res,
                    payload,
                    "12315",
                    notify_telegram=bool(getattr(args, "notify_telegram", False)),
                )
            out = _prepare_output(store, res, notify=args.notify_telegram)
            print_result(out)
            return 1 if res.get("auto_sent") and not res.get("ok") else 0

        if args.cmd == "court-drafts":
            adapter = ca.CourtOnlineAdapter(approval_store=store)
            if args.action == "list":
                res = adapter.list_drafts(court_filter=args.court, cause_filter=args.cause)
            else:
                if os.getenv("ADVISOR_BROKERED") == "1" and not args.dry_run:
                    raise ca.AdapterError("隔离模式下清理法院立案草稿仅允许 --dry-run 预览，正式删除请由主机侧确认执行")
                shot_dir = Path(os.environ.get("ADVISOR_OUTBOUND_DIR", str(Path.cwd() / "outbound"))).expanduser()
                res = adapter.cleanup_duplicate_drafts(
                    court_filter=args.court,
                    cause_filter=args.cause,
                    keep=args.keep,
                    dry_run=bool(args.dry_run),
                    screenshot_dir=shot_dir,
                )
                if getattr(args, "notify_telegram", False) and res.get("ok"):
                    send_photo, send_text = _make_tg_notifiers(True)
                    shot_p = Path(str(res.get("screenshot") or "")) if res.get("screenshot") else None
                    if shot_p and shot_p.is_file() and send_photo:
                        send_photo(
                            shot_p,
                            f"人民法院在线服务「我的立案」草稿清理结果：已删除 {res.get('deleted_count', 0)} 份冗余待提交草稿，剩余 {res.get('remaining_drafts', 0)} 份。",
                        )
                    elif send_text:
                        send_text(
                            f"人民法院在线服务草稿清理完成：已删除 {res.get('deleted_count', 0)} 份冗余待提交草稿，剩余 {res.get('remaining_drafts', 0)} 份。"
                        )
            print_result(res, review_screenshot=args.action == "cleanup" and res.get("ok"))
            return 0 if res.get("ok") else 2

        if args.cmd == "sign-court-delivery":
            adapter = ca.CourtOnlineAdapter(approval_store=store)
            if args.delivery_url:
                adapter.validate_official_court_delivery_url(args.delivery_url)
            res = adapter.sign_and_intake_deliveries(
                delivery_id=args.delivery_id,
                case_no=args.case_no,
                delivery_url=args.delivery_url,
                create_followup=True,
                followup_source="bot",
                notify_telegram=bool(args.notify_telegram),
                send_files_telegram=bool(args.notify_telegram),
            )
            try:
                import court_service as _cs
                _cs.record_signed_deliveries_seen(res.get("items") or [])
            except Exception:
                pass
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "login":
            adapter = ca.get_adapter(args.channel, approval_store=store, region=args.region, level=args.level)
            auto_silent, eff_notify = ux_guards.autonomous_login_flags(args)
            return _run_smart_login(args.channel, adapter, ttl=args.ttl, notify_telegram=eff_notify,
                                    allow_web_takeover=eff_notify, allow_human_fallback=not auto_silent)

        if args.cmd == "web-login":
            validate_public_portal_url(args.url)
            import portal_login as pl
            auto_silent, eff_notify = ux_guards.autonomous_login_flags(args)
            send_photo, send_text = _make_tg_notifiers(eff_notify, login_only=True)
            res = pl.smart_login_url(
                args.channel,
                args.url,
                display_name=args.display_name or args.channel,
                user_env=args.user_env,
                pwd_env=args.pwd_env,
                phone_env=args.phone_env,
                mode=args.mode,
                timeout=args.ttl,
                allow_human_fallback=not auto_silent,
                env=dict(os.environ, ADVISOR_AUTONOMOUS_MODE="1") if auto_silent else None,
                allow_web_takeover=bool((args.allow_web_takeover or eff_notify) and not auto_silent),
                notify_photo_fn=send_photo,
                notify_text_fn=send_text,
            )
            if res.get("ok"):
                try:
                    import telegram_agy_bridge as _bridge

                    _bridge.mark_post_login_ready(args.channel.strip().lower(), url=args.url.strip(), profile=res["channel"])
                except Exception:
                    pass
            print_result(auth_status(res))
            return 0 if res.get("ok") else 2

        if args.cmd == "login-takeover":
            adapter = ca.get_adapter(args.channel, approval_store=store, region=args.region, level=args.level)
            auto_silent, eff_notify = ux_guards.autonomous_login_flags(args, ignore_bg=True)
            return _run_smart_login(args.channel, adapter, ttl=args.ttl, notify_telegram=eff_notify,
                                    allow_web_takeover=(args.channel != "court_online") and not auto_silent,
                                    allow_human_fallback=not auto_silent)

        if args.cmd == "prefill-takeover":
            spec = json.loads(Path(execution_payload({"prefill_spec_json": args.spec_json})["prefill_spec_json"]).read_bytes())
            send_photo, send_text = _make_tg_notifiers(args.notify_telegram)
            if send_text is None:
                print_result({"ok": False, "error": "请先开启 Telegram 通知，我会把表单发给你核对。"})
                return 2
            display_name = str(spec.get("display_name") or site_name(spec["portal_url"])).strip()

            res = sm.run_prefill_takeover(
                session_mgr=sm.SessionManager(),
                spec=spec,
                on_ready_fn=phone.Delivery(display_name, send_text, send_photo),
                notify_text_fn=send_text, notify_photo_fn=send_photo, challenge_store=ac.AuthChallengeStore(),
                ttl_seconds=args.ttl,
            )
            if res.get("ok") and res.get("receipt_screenshot") and send_photo:
                send_photo(Path(res["receipt_screenshot"]), f"这是{display_name}的提交回执。")
            elif not res.get("ok"):
                send_text(res.get("note") or f"还没看到{display_name}的提交回执，请先核对办理结果。")
            print_result(auth_status(res))
            return 0 if res.get("ok") else 2

        if args.cmd in {"prefill-submit", "prefill-submit-sms"}:
            send_photo, send_text = _make_tg_notifiers(args.notify_telegram)
            rec = approved_web_plan(store.verify_ready_for_commit(args.approval_id), "file")
            bound_spec = str((rec.get("payload") or {}).get("prefill_spec_json") or "").strip()
            req_spec_path = str(Path(args.spec_json).expanduser().resolve())
            if bound_spec and str(Path(bound_spec).expanduser().resolve()) != req_spec_path:
                raise aps.ApprovalError("硬审批闸门拦截：--spec-json 与审批单绑定的预填文件不一致，拒绝执行")
            limit = max(1, min(5, int(os.environ.get("MAX_SAME_PAYLOAD_ATTEMPTS", "2"))))
            prior = store.count_same_payload_attempts(rec["channel"], hours=24, exclude=args.approval_id)
            if prior >= limit:
                msg = (
                    f"已拦截重复提交：同一渠道 24 小时内已有 {prior} 次已提交/未确认记录（上限 {limit}）。"
                    "请先在平台进度页用查询码或电话核实是否已入库，再决定是否调高上限重试。"
                )
                if send_text:
                    send_text("⚠️ " + msg)
                print(json.dumps({"ok": False, "status": "DUPLICATE_BLOCKED", "prior_attempts": prior, "note": msg}, ensure_ascii=False))
                return 3
            if not bound_spec:
                raise aps.ApprovalError("待批单未绑定提交步骤文件，请重新准备。")
            spec = json.loads(Path(execution_payload(rec["payload"])["prefill_spec_json"]).read_text(encoding="utf-8"))
            if send_text is None:
                print_result({"ok": False, "error": "请先开启 Telegram 通知，我会把表单发给你核对。"})
                return 2
            display_name = str(spec.get("display_name") or site_name(spec["portal_url"])).strip()
            store.claim_for_commit(args.approval_id)

            def _still_claimed():
                current = store.verify_ready_for_commit(args.approval_id, allow_committing=True)
                if current["status"] != "COMMITTING" or current.get("claiming_pid") != os.getpid():
                    raise aps.ApprovalError("这次提交已结束，请先核对办理结果。")

            try:
                res = sm.run_prefill_auto_submit(
                    session_mgr=sm.SessionManager(),
                    spec=dict(spec, petition_receipt_required=rec["channel"] == "petition"),
                    approval_verified=True,
                    on_takeover_ready_fn=phone.Delivery(display_name, send_text, send_photo, recheck=_still_claimed),
                    notify_text_fn=send_text, notify_photo_fn=send_photo,
                    challenge_store=ac.AuthChallengeStore(),
                    ttl_seconds=args.ttl,
                )
            except ValueError as exc:
                store.release_commit_claim(args.approval_id, reason=str(exc))
                raise
            except Exception as exc:
                store.mark_unknown(
                    args.approval_id,
                    f"自动提交过程中发生未预期异常，已按防重红线锁定待核实：{type(exc).__name__}: {exc}",
                )
                raise
            res = checked_execution(rec, res, spec)
            if res.get("ok"):
                submission_audit.attach_post_submit_review(rec, res)
                store.mark_submitted(args.approval_id, res)
                _record_completion_and_close_deadlines(store, args.approval_id, res)
            elif res.get("status") == "NEEDS_USER_INPUT":
                store.mark_needs_input(
                    args.approval_id,
                    str(res.get("note") or "提交前校验未通过或弹出待确认选项（确认尚未提交）"),
                    receipt=res,
                )
            else:
                store.mark_unknown(
                    args.approval_id, str(res.get("note") or res.get("status") or "未识别明确回执关键词"), receipt=res,
                )
            if not res.get("ok"):
                verdict = res.get("submit_response") or {}
                diag = pp.diagnose_commit_failure(
                    str(spec.get("channel") or "generic_web"),
                    {
                        "status": res.get("status"),
                        "detail": str(res.get("note") or ""),
                        "receipt": {
                            "modal_text": str(verdict.get("msg") or res.get("note") or "")[:200],
                            "receipt_screenshot": str(res.get("receipt_screenshot") or ""),
                            "portal_url": str(spec.get("portal_url") or ""),
                            "not_submitted": res.get("status") == "NEEDS_USER_INPUT",
                        },
                    },
                )
                if diag.get("should_learn", True):
                    try:
                        pp.record_portal_learning(
                            str(spec.get("channel") or "generic_web"),
                            portal_url=str(spec.get("portal_url") or ""),
                            symptom=str(diag.get("symptom") or "提交未取得回执"),
                            required_action=str(diag.get("required_action") or "先核实是否受理，勿立即重提"),
                            confirmed_not_submitted=bool(diag.get("confirmed_not_submitted")),
                            entry_id=f"{spec.get('channel') or 'generic_web'}:prefill_submit_failure",
                        )
                    except Exception:
                        pass
            if res.get("ok"):
                if send_photo and res.get("receipt_screenshot"):
                    send_photo(Path(res["receipt_screenshot"]), f"这是{display_name}的提交回执。")
                else:
                    send_text(f"{display_name}已收到表单，我会接着跟进。")
            else:
                diag_msg = (f"{display_name}的表单还没提交，请先核对验证码和选项。"
                            if res.get("status") == "NEEDS_USER_INPUT" else
                            f"还没看到{display_name}的提交回执，请先核对办理结果，避免重复提交。")
                send_text(diag_msg)
            print_result(auth_status(res))
            return 0 if res.get("ok") else 2

        if args.cmd == "check-portal":
            res = ca.resolve_petition_portal(region=args.region, level=args.level, target_organ=args.target_organ)
            print_result(res)
            return 0

        if args.cmd == "web-agent":
            import web_agent_runner as war

            field_values: dict[str, str] = {}
            if args.fields_json:
                raw_fv = json.loads(Path(args.fields_json).read_text(encoding="utf-8"))
                if isinstance(raw_fv, dict):
                    field_values = {str(k): str(v) for k, v in raw_fv.items()}
            upload_map: dict[str, list[str]] = {}
            if args.uploads_json:
                raw_up = json.loads(Path(args.uploads_json).read_text(encoding="utf-8"))
                if isinstance(raw_up, dict):
                    upload_map = {str(k): [str(p) for p in v] for k, v in raw_up.items() if isinstance(v, list)}

            eff_channel = str(args.channel or "").strip()
            eff_url = str(args.url or "").strip()
            eff_goal = str(args.goal or "").strip()
            allow_final = False
            approval_id = str(args.approval_id or "").strip()
            if approval_id:
                rec = approved_web_plan(store.verify_ready_for_commit(approval_id), "goal")
                rec_channel = str(rec.get("channel") or "").strip()
                rec_payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                rec_url = str(rec_payload.get("portal_url") or "").strip()
                rec_goal = str(rec_payload["agent_goal"]).strip()
                rec_fields = {
                    str(k): str(v)
                    for k, v in goal_fields(rec_channel, rec_payload).items()
                }
                rec_uploads = {
                    str(k): [str(Path(p).expanduser().resolve()) for p in v]
                    for k, v in (rec_payload.get("upload_map") or {}).items()
                    if isinstance(v, list)
                }
                if eff_channel and rec_channel and eff_channel != rec_channel:
                    raise aps.ApprovalError(
                        f"硬审批闸门拦截：--channel ({eff_channel}) 与审批单渠道 ({rec_channel}) 不一致，拒绝执行"
                    )
                if eff_url and eff_url != rec_url:
                    raise aps.ApprovalError(
                        f"硬审批闸门拦截：--url ({eff_url}) 与审批单绑定网址 ({rec_url}) 不一致，拒绝执行"
                    )
                if rec_payload.get("agent_goal") and eff_goal and eff_goal != str(rec_payload.get("agent_goal")).strip():
                    raise aps.ApprovalError("硬审批闸门拦截：--goal 与审批单绑定的 agent_goal 不一致，拒绝执行")
                if field_values and rec_fields and field_values != rec_fields:
                    raise aps.ApprovalError("硬审批闸门拦截：--fields-json 与审批单绑定的 field_values 不一致，拒绝执行")
                if upload_map and rec_uploads:
                    cli_uploads = {
                        str(k): [str(Path(p).expanduser().resolve()) for p in v]
                        for k, v in upload_map.items()
                    }
                    if cli_uploads != rec_uploads:
                        raise aps.ApprovalError("硬审批闸门拦截：--uploads-json 与审批单绑定的 upload_map 不一致，拒绝执行")
                # Always bind execution strictly to the verified approval record's payload
                eff_channel = rec_channel or eff_channel
                eff_url = rec_url or eff_url
                eff_goal = rec_goal or eff_goal
                if rec_fields:
                    field_values = rec_fields
                elif field_values:
                    raise aps.ApprovalError("硬审批闸门拦截：审批单未绑定 field_values，拒绝注入未经审批的表单内容")
                if rec_uploads:
                    upload_map = rec_payload["upload_map"]
                elif upload_map:
                    raise aps.ApprovalError("硬审批闸门拦截：审批单未绑定 upload_map，拒绝上传未经审批的文件")
                store.claim_for_commit(approval_id)
                allow_final = True

            validate_public_portal_url(eff_url)
            eff_notify = ux_guards.autonomous_notify(args.notify_telegram)
            send_photo, send_text = _make_tg_notifiers(eff_notify, login_only=True)
            sess = sm.SessionManager()
            eff_channel = web_profile(eff_url, eff_channel)
            runner = war.WebAgentRunner(
                session_mgr=sess, channel=eff_channel,
                artifact_dir=agent_artifacts(sess.artifacts_dir),
                challenge_store=ac.AuthChallengeStore() if eff_notify else None,
                notify_photo_fn=send_photo,
                notify_text_fn=send_text,
            )
            try:
                case_key = str(
                    (rec.get("case_id") if approval_id and isinstance(rec, dict) else "")
                    or field_values.get("原审案号")
                    or field_values.get("案号")
                    or approval_id
                    or ""
                ).strip()
                with sess.open_task_context(
                    eff_channel,
                    headless=True,
                    viewport={"width": 1366, "height": 900},
                    user_agent=sm.DESKTOP_USER_AGENT,
                    args=sm.DESKTOP_CHROMIUM_ARGS,
                    restore_state=True,
                    case_key=case_key,
                    allow_concurrent=not allow_final,
                ) as (ctx, page, _landing):
                    install_public_url_guard(ctx)
                    page.set_default_timeout(30000)
                    page.goto(eff_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    res = runner.run(
                        page,
                        goal=eff_goal,
                        portal_url=eff_url,
                        field_values=field_values,
                        upload_map=execution_payload({"upload_map": upload_map})["upload_map"],
                        allow_final_submit=allow_final,
                        approval_id=approval_id,
                        max_steps=max(1, min(40, int(args.max_steps))),
                        replay_distilled=bool(args.replay),
                    )
            except Exception as exc:
                if approval_id:
                    store.mark_unknown(approval_id, f"web-agent 执行异常：{type(exc).__name__}: {exc}")
                raise

            if approval_id:
                res = checked_execution(rec, res)
                if res.get("ok") and res.get("confirmed"):
                    submission_audit.attach_post_submit_review(rec, res)
                    store.mark_submitted(approval_id, res)
                    _record_completion_and_close_deadlines(store, approval_id, res)
                elif res.get("status") == "NEEDS_USER_INPUT" and bool(res.get("not_submitted")):
                    store.mark_needs_input(approval_id, str(res.get("note") or "需人工补齐或确认"), receipt=res)
                else:
                    store.mark_unknown(approval_id, str(res.get("note") or "web-agent 未确认提交回执"), receipt=res)
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "plan-web-form":
            validate_public_portal_url(args.url)
            import ai_page_helper as aph
            from playwright.sync_api import sync_playwright

            field_values = json.loads(Path(args.fields_json).read_text(encoding="utf-8"))
            if not isinstance(field_values, dict) or not field_values:
                print(json.dumps({"ok": False, "error": "fields-json 必须是非空 JSON 对象"}, ensure_ascii=False))
                return 2
            sess = sm.SessionManager()
            args.channel = web_profile(args.url, args.channel)
            with sess.profile_lock(args.channel) as prof, sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(
                    user_data_dir=str(prof),
                    executable_path=sm.resolve_chromium_bin(),
                    user_agent=sm.DESKTOP_USER_AGENT,
                    args=sm.DESKTOP_CHROMIUM_ARGS,
                    headless=True,
                    viewport={"width": 1440, "height": 1000},
                )
                try:
                    install_public_url_guard(ctx)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    sess.restore_browser(ctx, args.channel)
                    page.goto(args.url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    shot = sess.artifact_path(args.channel, "plan_form")
                    try:
                        page.screenshot(path=str(shot), full_page=True)
                    except Exception:
                        shot = None
                    res = aph.plan_semantic_prefill_spec(
                        page,
                        channel=args.channel,
                        portal_url=args.url,
                        field_values={str(k): str(v) for k, v in field_values.items()},
                        intent_summary=args.intent,
                        screenshot_path=shot,
                    )
                finally:
                    ctx.close()
            if res.get("ok") and args.out_spec:
                out_p = Path(args.out_spec).expanduser()
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(json.dumps(res["spec"], ensure_ascii=False, indent=2), encoding="utf-8")
                res["out_spec"] = str(out_p)
            print_result(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "prepare-web":
            payload = json.loads(Path(args.payload_json).read_text(encoding="utf-8"))
            if getattr(args, "batch_id", "").strip():
                payload["batch_id"] = args.batch_id.strip()
            channel = args.channel.strip()
            if args.spec_json:
                payload["prefill_spec_json"] = str(Path(args.spec_json).expanduser().absolute())
            payload = prepare_payload(payload)
            ca.WebPortalAdapter.validate_submission(payload)
            cfg = gc.load_channel_config()
            channels = (cfg.get("channels") if isinstance(cfg, dict) else {}) or {}
            if channel not in channels and channel != "generic_web":
                print(json.dumps({"ok": False, "error": f"未知渠道：{channel}"}, ensure_ascii=False))
                return 2
            checked = execution_payload(payload, preparing=True)
            gate_channel = channel if channel in channels else "petition"
            from adapters.base import gate_inputs_context
            with gate_inputs_context(channel, checked) as (docs, attachments):
                passed, errors, warnings = gc.evaluate_gates(
                    channel=gate_channel,
                    docs=docs,
                    attachments=attachments,
                    recipients=list(payload.get("to") or []),
                    silent_litigation=bool(payload.get("silent_litigation", False)),
                    forbid_phones=list(payload.get("forbid_phones") or []),
                    require_written_clause=bool(payload.get("require_written_clause", False)),
                    identity_mode=str(payload.get("identity_mode") or "real_name"),
                )
            gate = {"passed": passed, "errors": errors, "warnings": warnings}
            if not passed:
                print(json.dumps({"ok": False, "gate": gate}, ensure_ascii=False, indent=2))
                return 2
            target = str(payload.get("target_organ") or payload.get("target") or channel)
            summary = str(payload.get("summary") or payload.get("subject") or "").strip() or target
            rec = store.create(
                channel=channel,
                target_label=target,
                summary=summary,
                payload=payload,
                gate_report=gate,
                preview_screenshot=str(payload.get("preview_screenshot") or "") or None,
                ttl_seconds=max(120, min(aps.CARD_SECONDS, int(args.ttl))),
                batch_id=str(payload.get("batch_id") or ""),
            )
            out_obj = _prepare_output(store, rec, notify=args.notify_telegram)
            print_result(out_obj)
            return 0

        if args.cmd == "prepare":
            brokered = os.getenv("ADVISOR_BROKERED") == "1"
            payload = json.loads(Path(args.payload_json).read_text(encoding="utf-8"))
            if getattr(args, "batch_id", "").strip():
                payload["batch_id"] = args.batch_id.strip()
            if getattr(args, "live_prefill", False):
                payload["live_prefill"] = True
            pol_now = autopol.load_policy()
            tier2_case_allowed = (
                args.channel in ("womail", "gd_ysqgk")
                and str(payload.get("action_class") or "") in autopol.TIER2_CASE_FOLLOWUP_ACTIONS
                and bool(pol_now.get("allow_brokered_tier2", False))
                and autopol._active_real_name_case(payload) is not None
            )
            if not tier2_case_allowed and (brokered or args.channel in ("womail", "petition")):
                payload.pop("action_class", None)
            adapter = ca.get_adapter(args.channel, approval_store=store, region=args.region, level=args.level)
            res = adapter.prepare(payload)
            if (
                (not brokered or tier2_case_allowed)
                and res.get("approval_id")
                and str(payload.get("action_class") or "") in autopol.ALL_ALLOWED_B_ACTIONS
            ):
                auto = autopol.maybe_auto_commit(
                    str(res["approval_id"]),
                    store,
                    lambda aid: adapter.commit(aid),
                    policy=pol_now,
                )
                res["autonomy"] = auto
                if auto.get("attempted"):
                    res["auto_sent"] = True
                    res["silent_autonomy"] = True
                    res["status"] = auto.get("status") or "AUTO_SEND_FAILED"
                    res["ok"] = bool(auto.get("ok"))
                    result = auto.get("result") or {}
                    res["receipt"] = result.get("receipt") or result
                    if res["ok"]:
                        _record_completion_and_close_deadlines(store, str(res["approval_id"]), result)
            if res.get("auto_sent"):
                _handle_auto_sent_notification(
                    res,
                    payload,
                    args.channel,
                    notify_telegram=bool(getattr(args, "notify_telegram", False)),
                )
            out = _prepare_output(store, res, notify=args.notify_telegram)
            print_result(out)
            return 1 if res.get("auto_sent") and not res.get("ok") else 0

        if args.cmd == "commit":
            rec = store.get(args.approval_id)
            rec_region = str((rec.get("payload") or {}).get("portal_key") or (rec.get("payload") or {}).get("region") or "")
            res = ca.get_adapter(rec["channel"], approval_store=store, region=rec_region).commit(args.approval_id)
            if res.get("ok"):
                _record_completion_and_close_deadlines(store, args.approval_id, res)
            print_result(res)
            return 0 if res.get("ok") else 1

        if (store_rc := _run_store_cmd(args, store)) is not None:
            return store_rc

        if args.cmd == "portal-read":
            validate_public_portal_url(args.url)
            import muse_portal_reader as mpr

            prof = str(args.channel or "").strip() or web_profile(args.url)
            hints = [x for x in (args.organ.strip(), args.date_hint.strip(), args.query_code.strip()) if x]
            eff_goal = str(args.goal or "").strip() or (
                f"在平台只读进入个人诉求/信访/申请记录列表，定位（{' / '.join(hints) or '最新已答复记录'}）详情并完整提取答复正文；严禁点击评价或提交。"
            )
            reader = mpr.MusePortalReader(
                profile_key=prof,
                session_mgr=sm.SessionManager(),
            )
            res = reader.fetch_and_extract(
                portal_url=args.url.strip(),
                goal=eff_goal,
                query_fields={"query_code": args.query_code.strip(), "keyword": args.organ.strip()},
                max_steps=max(2, min(25, int(args.max_steps))),
            )
            if ux_guards.autonomous_notify(args.notify_telegram) and res.get("ok") and res.get("downloaded_files"):
                tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
                if tg_tok and tg_cid:
                    for fp in list(res["downloaded_files"])[:3]:
                        f_obj = Path(fp)
                        if f_obj.is_file():
                            try:
                                tg.tg_send_document(tg_tok, tg_cid, f_obj, f"平台答复附件：{f_obj.name}")
                            except Exception:
                                pass
            print_result(res)
            return 0 if res.get("ok") else 2
    except (aps.ApprovalError, ac.AuthChallengeError, ca.AdapterError, RuntimeError, ValueError) as exc:
        print_result({"ok": False, "error": public_error(args.cmd, exc)})
        return 1
    return 0


if __name__ == "__main__":
    from turn_guard import run_local
    sys.exit(run_local(main, "advisor_ops", sys.argv[1:]))
