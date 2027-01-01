#!/usr/bin/env python3
"""CourtOnline (人民法院在线服务) adapter: persistent session, live case/filing/delivery fetch, and gated submit."""
from __future__ import annotations

import court_feeds as feeds
import court_news
import court_service
import datetime as dt
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_COURT_TZ = ZoneInfo(os.environ.get("LEGAL_TZ", "Asia/Shanghai"))


def _parse_court_datetime(raw: str, tz: ZoneInfo = _COURT_TZ) -> tuple[dt.datetime | None, bool]:
    """Parse a court timestamp string into (tz-aware datetime, has_time_component)."""
    txt = str(raw or "").strip()
    if not txt:
        return None, False
    m_full = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?", txt)
    if m_full:
        y, mo, d, hh, mm, ss = (int(x or 0) for x in m_full.groups())
        try:
            return dt.datetime(y, mo, d, hh, mm, ss, tzinfo=tz), True
        except ValueError:
            return None, False
    m_date = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", txt)
    if m_date:
        y, mo, d = (int(x) for x in m_date.groups())
        try:
            return dt.datetime(y, mo, d, 23, 59, 59, tzinfo=tz), False
        except ValueError:
            return None, False
    return None, False


def _is_past_hearing(hearing_raw: str, now_dt: dt.datetime) -> bool:
    """Return True when a court hearing timestamp is strictly in the past."""
    parsed, has_time = _parse_court_datetime(hearing_raw, tz=now_dt.tzinfo or _COURT_TZ)
    if parsed is None:
        return False
    if has_time:
        return parsed < now_dt
    return parsed.date() < now_dt.date()


from submission_evidence import adapter_receipt, checked_execution, confirmed_execution, execution_receipt
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
import private_trace as trace
import approval_store as aps
import session_manager as sm
import sms_relay as sr
from approval_web_payload import COURT_PORTAL_URL
from .base import (
    DEFAULT_UA,
    AdapterError,
    BaseChannelAdapter,
    PreSubmissionError,
    append_receipt_to_ledger,
)


COURT_FILING_STATUS_MAP: dict[str, str] = {
    "11800007-1": "待审核",
    "11800007-2": "审核通过",
    "11800007-3": "审核不通过",
    "11800007-4": "已立案",
    "11800007-5": "已撤回",
    "11800007-6": "待补充材料",
    "11800007-100": "待提交",
}

DRAFT_STATUS_CODES: frozenset[str] = frozenset({"11800007-100"})
DRAFT_STATUS_LABELS: frozenset[str] = frozenset({"待提交"})


def is_unsubmitted_draft(item: dict[str, Any]) -> bool:
    """Return True strictly for unsubmitted court filing drafts (never submitted/active filings)."""
    st = str(item.get("status") or "").strip()
    code = str(item.get("status_code") or "").strip()
    return st in DRAFT_STATUS_LABELS or code in DRAFT_STATUS_CODES


def _read_draft_cards(cards):
    if not cards or any(not card.get("status") or (is_unsubmitted_draft(card) and
            not (card.get("court") and card.get("cause"))) for card in cards):
        trace.unreadable("court_online", field="status")
        raise AdapterError("没能核对立案草稿，已停止清理。")
    return cards


def select_duplicate_drafts(
    drafts: list[dict[str, Any]],
    *,
    court_filter: str = "",
    cause_filter: str = "",
    keep: int = 1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition unsubmitted drafts into (to_keep, to_delete), always preserving the most complete/newest draft(s)."""
    keep_n = max(1, int(keep))
    c_filt = str(court_filter or "").strip()
    a_filt = str(cause_filter or "").strip()

    matched: list[tuple[int, dict[str, Any]]] = []
    for idx, item in enumerate(drafts):
        if not is_unsubmitted_draft(item):
            continue
        court = str(item.get("court") or "").strip()
        cause = str(item.get("cause") or "").strip()
        if c_filt and c_filt not in court:
            continue
        if a_filt and a_filt not in cause:
            continue
        matched.append((idx, item))

    if len(matched) <= keep_n:
        return [it for _, it in matched], []

    def _keep_rank(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, str, int]:
        orig_idx, it = pair
        title = str(it.get("title") or "").strip()
        has_title = 1 if (title and title != "名称暂无") else 0
        has_cause = 1 if str(it.get("cause") or "").strip() else 0
        ts = str(it.get("updated_at") or it.get("submitted_at") or "").strip()
        # Higher rank is preferred to keep; earlier list item (smaller orig_idx) wins ties as portal sorts newest first
        return (has_title, has_cause, ts, -orig_idx)

    groups: dict[tuple[str, str, str, str], list[tuple[int, dict[str, Any]]]] = {}
    primary_key_by_court: dict[str, tuple[str, str, str, str]] = {}
    blank_by_court: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for pair in matched:
        _, it = pair
        court = str(it.get("court") or "").strip()
        cause = str(it.get("cause") or "").strip()
        raw_title = str(it.get("title") or "").strip()
        norm_title = "" if raw_title in {"", "名称暂无"} else raw_title
        parties = str(it.get("parties") or "").strip()
        key = (court, cause, norm_title, parties)
        if not cause and not norm_title and not parties:
            blank_by_court.setdefault(court, []).append(pair)
        else:
            primary_key_by_court.setdefault(court, key)
            groups.setdefault(key, []).append(pair)
    for court, blanks in blank_by_court.items():
        target_key = primary_key_by_court.get(court, (court, "", "", ""))
        groups.setdefault(target_key, []).extend(blanks)

    to_keep: list[dict[str, Any]] = []
    to_delete: list[dict[str, Any]] = []
    for grp in groups.values():
        ranked = sorted(grp, key=_keep_rank, reverse=True)
        to_keep.extend(it for _, it in ranked[:keep_n])
        to_delete.extend(it for _, it in ranked[keep_n:])
    return to_keep, to_delete

COURT_CLOSED_MARKERS: tuple[str, ...] = (
    "已结案",
    "已归档",
    "结案",
    "归档",
    "已撤诉",
    "已撤回",
    "终结",
    "已审结",
)


def is_court_case_closed(case_status: str = "", closed_date: str = "") -> bool:
    """Return True when a court case is definitively closed or archived."""
    if str(closed_date or "").strip():
        return True
    st = str(case_status or "").strip()
    return not re.search("未(?:结案|归档|审结)", st) and any(marker in st for marker in COURT_CLOSED_MARKERS)


def _case_state(row):
    fields = ("cajztTranslateText", "ajztTranslateText", "cajzt", "ajzt", "czt")
    status = next((str(row[key]).strip() for key in fields if row.get(key)), "")
    date = str(row.get("cjarq") or row.get("jarq") or "").strip()
    return status, date, is_court_case_closed(status, date)


class CourtOnlineAdapter(BaseChannelAdapter):
    """人民法院在线服务 (`zxfw.court.gov.cn`) persistent-profile, live case-check & pre-submit adapter."""

    channel_id = "court_online"
    display_name = "人民法院在线服务"
    portal_url = COURT_PORTAL_URL
    login_url = "https://zxfw.court.gov.cn/zxfw/#/pagesGrxx/pc/login/index"
    requires_call_brief = False

    def _is_logged_in_page(self, page: Any) -> bool:
        url = str(getattr(page, "url", "") or "").lower()
        # Reject explicit login/auth routes and visible login prompts first.
        if any(token in url for token in ("login", "signin", "passport", "auth")):
            return False
        if (
            page.locator("text=扫码登录").count() > 0
            or page.locator("text=密码登录").count() > 0
            or page.locator("text=请输入登录密码").count() > 0
            or page.locator("text=请登录").count() > 0
            or page.locator("text=立即登录").count() > 0
        ):
            return False
        if page.locator("text=退出登录").count() > 0:
            return True
        # Modern zxfw.court.gov.cn replaces the logout label with a power icon and renders the
        # role badge as a non-text graphic; trust an active SPA auth token alongside the
        # authenticated portal shell (and confirm server-side in check_session / login).
        has_spa_token = False
        evaluate_fn = getattr(page, "evaluate", None)
        if callable(evaluate_fn):
            try:
                has_spa_token = bool(
                    evaluate_fn(
                        "() => Boolean("
                        "(localStorage.getItem('zxfwtoken') || '').trim() || "
                        "((localStorage.getItem('userId') || '').trim() && (localStorage.getItem('loginData') || '').trim())"
                        ")"
                    )
                )
            except Exception:
                has_spa_token = False
        if has_spa_token:
            has_shell = (
                page.locator(".fd-header-operate").count() > 0
                or page.locator("text=用户须知").count() > 0
                or page.locator("text=我的立案").count() > 0
            )
            if has_shell:
                return True
        has_role_badge = (
            page.locator("text=当事人").count() > 0
            or page.locator("text=律师").count() > 0
            or page.locator("text=代理人").count() > 0
        )
        return has_role_badge and page.locator("text=用户须知").count() > 0

    def login_takeover(
        self,
        *,
        ttl_seconds: int = 300,
        on_ready_fn=None,
        on_qr_fn=None,
        allow_web_takeover: bool = False,
    ) -> dict[str, Any]:
        """QR login for court_online opens login_url directly and never falls back to a 1A web link."""
        return sm.run_playwright_takeover(
            session_mgr=self.sessions,
            channel=self.channel_id,
            portal_url=self.login_url,
            is_logged_in_fn=self._is_logged_in_page,
            before_capture_fn=self._prepare_login_page,
            on_ready_fn=on_ready_fn,
            on_qr_fn=on_qr_fn,
            ttl_seconds=ttl_seconds,
            allow_web_takeover=allow_web_takeover,
        )

    @staticmethod
    def summarize_court_updates(
        snapshot: dict[str, Any],
        prev_snapshot: dict[str, Any] | None = None,
        *,
        now: dt.datetime | None = None,
    ) -> list[dict[str, str]]:
        """Identify actionable court filing/case/delivery alerts without noisy false positives."""
        now_dt = now if now is not None else dt.datetime.now(_COURT_TZ)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=_COURT_TZ)
        alerts: list[dict[str, str]] = []
        prev_filings = {feeds.row_key("filings", x): str(x.get("status") or "") for x in ((prev_snapshot or {}).get("filings") or [])}
        prev_cases = {str(x.get("case_no") or ""): x for x in ((prev_snapshot or {}).get("cases") or [])}
        prev_deliveries = {feeds.row_key("deliveries", x): x for x in (prev_snapshot or {}).get("deliveries", [])}
        prev_notices = {feeds.row_key("notices", x): x for x in (prev_snapshot or {}).get("notices", [])}

        for f in snapshot.get("filings") or []:
            fid = feeds.row_key("filings", f)
            st = str(f.get("status") or "")
            court = str(f.get("court") or "法院")
            title = str(f.get("title") or f.get("cause") or "网上立案")
            opinion = str(f.get("review_opinion") or "").strip()
            needs_action = any(k in st for k in ("补正", "补充材料", "退回", "不通过", "不予", "驳回")) or bool(f.get("can_resubmit"))
            changed = (prev_snapshot is not None) and court_news.changed(f, st, prev_filings, fid, now_dt)
            initial_fresh = (prev_snapshot is None) and needs_action and not court_news.old(f, now_dt)
            if initial_fresh or changed:
                tag = "立案需补正/关注" if needs_action else "立案进度变更"
                plain = f"{court}的《{title}》{court_news.filing_progress(st)}。"
                alerts.append({"tag": tag, "plain": plain, "summary": plain + feeds.lists.opinion(opinion), "detail": opinion})

        for c in snapshot.get("cases") or []:
            cno = str(c.get("case_no") or "")
            court = str(c.get("court") or "法院")
            title = str(c.get("title") or "")
            hearing = str(c.get("hearing_time") or "").strip()
            c_status = str(c.get("case_status") or "").strip()
            closed_flag = bool(c.get("is_closed")) or is_court_case_closed(c_status, str(c.get("closed_date") or ""))
            prev_c = prev_cases.get(cno) if cno else None
            is_new = (prev_snapshot is not None) and bool(cno) and (prev_c is None) and not closed_flag and not court_news.old(c, now_dt)
            if is_new:
                alerts.append({"tag": "新分案号", "summary": f"{court}已经给{title or '这件案子'}分配了案号。"})
            elif (
                not closed_flag
                and hearing
                and not _is_past_hearing(hearing, now_dt)
                and (prev_snapshot is None or (prev_c is not None and str(prev_c.get("hearing_time") or "").strip() != hearing))
            ):
                alerts.append({"tag": "开庭排期", "summary": f"{title or '这件案子'}定于 {hearing} 在{court}开庭。"})
            elif prev_c is not None and c_status and str(prev_c.get("case_status") or "").strip() != c_status:
                alerts.append({"tag": "案件状态变更", "summary": f"{court}的{title or '这件案子'}{feeds.progress(c_status)}。"})

        for d in snapshot.get("deliveries") or []:
            if d.get("proxy_signed_closed_loop"):
                continue
            key = feeds.row_key("deliveries", d)
            qst = feeds.sign_status(d)
            unsigned = feeds.unsigned_status(qst)
            is_new = (prev_snapshot is not None or d.get("download_failed")) and key not in prev_deliveries
            if feeds.announce_delivery(d, is_new, unsigned, prev_deliveries.get(key, {}), qst):
                tag = "待签收电子送达" if unsigned else "新电子送达文书"
                action = "还需要你签收" if unsigned else "已发出，请查收"
                deadline_note = f"，查阅截止 {d.get('read_deadline')}" if d.get("read_deadline") else ""
                alerts.append(
                    {
                        "tag": tag,
                        "summary": f"{d.get('court') or '法院'}的《{d.get('doc_name') or '文书'}》{action}{deadline_note}。",
                    }
                )

        for n in snapshot.get("notices") or []:
            nid = feeds.row_key("notices", n)
            unread = bool(n.get("unread"))
            is_new = (prev_snapshot is not None) and (nid not in prev_notices)
            if is_new or (unread and not prev_notices.get(nid, {}).get("unread")):
                title = str(n.get("title") or n.get("content") or "法院站内通知").strip()
                court = str(n.get("court") or "法院").strip()
                summary = f"{court}发来了通知，请看看《{title[:90]}》。"
                alerts.append({"tag": "法院站内通知", "summary": summary})
        return alerts

    @trace.reading("list")
    def fetch_cases(
        self,
        *,
        limit: int = 100,
        active_only: bool = False,
        download_signed_dir: Path | None = None,
        auto_relogin: bool = True,
        archives=None,
    ) -> dict[str, Any]:
        """Read-only fetch of 我的立案, 我的案件, 文书送达, and 消息通知 using the persistent profile.

        Automatically re-authenticates once via configured password+CAPTCHA if the 2-hour
        server token has expired, outside profile_lock so locks never nest.
        """
        extra = {"archives": archives} if archives else {}
        res = self._fetch_cases_once(
            limit=limit, **extra,
            active_only=active_only,
            download_signed_dir=download_signed_dir,
        )
        if (
            not res.get("ok")
            and res.get("status") == "AUTH_REQUIRED"
            and auto_relogin
            and channel_login.can_renew(self.channel_id)
        ):
            auth_res = self._ensure_live_auth_for_ops()
            if auth_res.get("status") == "AUTH_OK":
                retry = self._fetch_cases_once(
                    limit=limit, **extra,
                    active_only=active_only,
                    download_signed_dir=download_signed_dir,
                )
                res = feeds.after_relogin(res, retry)
        return res

    def _fetch_cases_once(
        self,
        *,
        limit: int = 100,
        active_only: bool = False,
        download_signed_dir: Path | None = None,
        archives=None,
    ) -> dict[str, Any]:
        """Single read-only pass fetching filings, cases, deliveries, and notices."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询人民法院在线服务案件") from exc

        chrome_bin = sm.resolve_chromium_bin()
        profile = self.sessions.profile_dir(self.channel_id)
        collector = feeds.CourtFeeds()
        filings_raw, cases_raw, deliveries_raw, notices_raw = collector.rows.values()

        with self.sessions.profile_lock(self.channel_id) as locked_profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(locked_profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self.sessions.restore_browser(ctx, self.channel_id)

                auth_headers_seen: dict[str, str] = {}

                def _capture_auth(resp: Any) -> None:
                    try:
                        if "zxfw.court.gov.cn/yzw/" in str(resp.url or ""):
                            hdrs = resp.request.headers or {}
                            if hdrs.get("authorization"):
                                auth_headers_seen["authorization"] = str(hdrs["authorization"])
                    except Exception:
                        pass

                ctx.on("response", collector.observe)
                ctx.on("response", _capture_auth)
                resp = page.goto(self.portal_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3500)
                if not self._is_logged_in_page(page):
                    if login_feedback.page_site_down(page, resp):
                        return {
                            "ok": False,
                            "status": "SITE_DOWN",
                            "reason": "site_down",
                            "channel": self.channel_id,
                            "detail": "人民法院在线服务网站暂时打不开，稍后自动重试",
                            "filings": [],
                            "cases": [],
                            "deliveries": [],
                            "notices": [],
                        }
                    self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_REQUIRED",
                        auth_method="session_expired",
                        note="人民法院在线服务会话已失效，需重新登录",
                    )
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": "人民法院在线服务会话已失效，请重新登录。",
                        "filings": [],
                        "cases": [],
                        "deliveries": [],
                    }

                collector.visit(page, self._is_logged_in_page)
                if not collector.readable() and not collector.auth_rejected:
                    return {"ok": False, "status": "INCOMPLETE", "channel": self.channel_id, **collector.coverage()}

                def _resolve_signed_wsurl(row: dict[str, Any]) -> str:
                    sdbh_val = str(row.get("sdbh") or row.get("id") or "").strip()
                    if not sdbh_val or not auth_headers_seen.get("authorization"):
                        return ""
                    resp = ctx.request.post(
                        "https://zxfw.court.gov.cn/yzw/yzw-zxfw-sdfw/api/v1/sdfw/getWsListBySdbhNew",
                        headers={
                            "Authorization": auth_headers_seen["authorization"],
                            "Content-Type": "application/json",
                            "Referer": "https://zxfw.court.gov.cn/zxfw/",
                        },
                        data={"sdbh": sdbh_val, "sdsin": "", "mm": ""},
                        timeout=10000,
                    )
                    if not resp.ok:
                        return ""
                    body = resp.json()
                    items = (body.get("data") or []) if isinstance(body, dict) and body.get("code") == 200 else []
                    for entry in items:
                        if isinstance(entry, dict) and str(entry.get("wjlj") or "").startswith("https://"):
                            if str(entry.get("c_wjgs") or "pdf").lower() == "pdf":
                                return str(entry["wjlj"]).split("#", 1)[0]
                    return ""

                downloaded_map, failed_files, expired = feeds.downloads(
                    ctx.request,
                    None if collector.auth_rejected else download_signed_dir,
                    deliveries_raw[:limit],
                    archives,
                    resolve_url=_resolve_signed_wsurl,
                )
                expired = expired or collector.auth_rejected
                self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED" if expired else "AUTH_OK",
                    auth_method="session_expired" if expired else "persistent_profile",
                    note="请重新登录法院平台。" if expired else "法院平台已登录。",
                )
            finally:
                ctx.close()

        # Deduplicate & normalize strictly without ID numbers or phone numbers
        seen_f: set[str] = set()
        filings: list[dict[str, Any]] = []
        for it in filings_raw:
            fid = str(it.get("id") or "")
            if fid and fid in seen_f:
                continue
            if fid:
                seen_f.add(fid)
            raw_status = str(it.get("czt") or it.get("zt") or "").strip()
            status_label = COURT_FILING_STATUS_MAP.get(raw_status, raw_status)
            filing_active = status_label not in {"已撤回"} and not is_court_case_closed(status_label)
            filings.append(
                {
                    "id": fid,
                    "court": str(it.get("fymc") or ""),
                    "case_type": str(it.get("cajlx") or it.get("ajlx") or ""),
                    "title": str(it.get("ajmc") or ""),
                    "cause": str(it.get("laay") or ""),
                    "status": status_label,
                    "status_code": str(it.get("zt") or ""),
                    "review_opinion": str(it.get("shyj") or "").strip(),
                    "can_resubmit": status_label in {"待补充材料", "审核不通过"},
                    "is_active": filing_active,
                    "submitted_at": str(it.get("tjsj") or it.get("createTime") or ""),
                    "updated_at": str(it.get("updateTime") or ""),
                }
            )
            if len(filings) >= limit:
                break

        seen_c: set[str] = set()
        cases: list[dict[str, Any]] = []
        for it in sorted(cases_raw, key=lambda row: _case_state(row)[2]):
            cno = str(it.get("cah") or it.get("cbh") or "")
            if cno and cno in seen_c:
                continue
            if cno:
                seen_c.add(cno)
            c_status, closed_dt, closed_flag = _case_state(it)
            cases.append(
                {
                    "case_no": cno,
                    "court": str(it.get("cfydmTranslateText") or ""),
                    "title": str(it.get("cajm") or ""),
                    "chamber": str(it.get("ccbsptTranslateText") or ""),
                    "case_status": c_status,
                    "filed_date": str(it.get("clarq") or ""),
                    "closed_date": closed_dt,
                    "is_closed": closed_flag,
                    "is_active": not closed_flag,
                    "hearing_time": str(it.get("cktsj") or ""),
                    "updated_at": str(it.get("czhgxsj") or ""),
                    "orig_case_no": str(it.get("cysah") or ""),
                }
            )
            if len(cases) >= limit:
                break

        seen_d: set[str] = set()
        deliveries: list[dict[str, Any]] = []
        for it in deliveries_raw:
            dk = feeds.delivery_key(it)
            if dk in seen_d:
                continue
            seen_d.add(dk)
            raw_qst = str(it.get("qdzt") or it.get("sdzt") or "")
            qst = feeds.status_label(raw_qst)
            unsigned = feeds.unsigned_status(raw_qst)
            deliveries.append(
                {
                    "delivery_id": str(it.get("sdbh") or it.get("id") or ""),
                    "qdbh": str(it.get("qdbh") or ""),
                    "fybh": str(it.get("fybh") or ""),
                    "tzfs": str(it.get("tzfs") or ""),
                    "ajzybh": str(it.get("ajzybh") or ""),
                    "doc_name": str(it.get("wsmc") or ""),
                    "court": str(it.get("fymc") or ""),
                    "case_no": str(it.get("ah") or ""),
                    "delivery_status": feeds.status_label(str(it.get("sdzt") or "")),
                    "sign_status": qst,
                    "is_signed": (not unsigned) and feeds.signed(raw_qst),
                    "sent_at": str(it.get("fssj") or ""),
                    **court_service.timestamps(it),
                    "read_deadline": str(it.get("cyjzsj") or ""),
                    "file_url": str(it.get("wsurl") or it.get("wjdz") or it.get("downloadUrl") or ""),
                    "local_file": downloaded_map.get(dk, ""),
                    "download_failed": dk in failed_files,
                }
            )
            if len(deliveries) >= limit:
                break

        seen_n: set[str] = set()
        notices: list[dict[str, Any]] = []
        for it in notices_raw:
            nid = feeds.notice_id(it)
            if nid in seen_n:
                continue
            seen_n.add(nid)
            read_flag = it.get("sfyd") if "sfyd" in it else it.get("isRead")
            unread = str(read_flag).strip().lower() in {"0", "false", "未读", "n"} if read_flag is not None else False
            notices.append(
                {
                    "id": nid,
                    "title": str(it.get("bt") or it.get("xxbt") or it.get("title") or "").strip(),
                    "content": str(it.get("xxnr") or it.get("content") or it.get("nr") or "").strip()[:180],
                    "court": str(it.get("fymc") or "").strip(),
                    "case_no": str(it.get("ah") or it.get("cah") or "").strip(),
                    "sent_at": str(it.get("fssj") or it.get("cjsj") or it.get("createTime") or "").strip(),
                    "unread": unread,
                }
            )
            if len(notices) >= limit:
                break

        active_cases = [c for c in cases if c.get("is_active", True)]
        active_filings = [f for f in filings if f.get("is_active", True)]
        out_cases = active_cases if active_only else cases
        out_filings = active_filings if active_only else filings

        return {
            "ok": not expired,
            "status": "AUTH_REQUIRED" if expired else "AUTH_OK",
            "channel": self.channel_id,
            **collector.coverage(),
            "fetched_at": int(time.time()),
            "counts": {
                "filings": len(out_filings),
                "active_filings": len(active_filings),
                "cases": len(out_cases),
                "active_cases": len(active_cases),
                "deliveries": len(deliveries),
                "notices": len(notices),
            },
            "filings": out_filings,
            "cases": out_cases,
            "active_cases": active_cases,
            "active_filings": active_filings,
            "deliveries": deliveries,
            "notices": notices,
        }

    def _ensure_live_auth_for_ops(self) -> dict[str, Any]:
        """Verify live session; silently re-authenticate via configured password+CAPTCHA when expired."""
        return self.authenticate_with_password_and_telegram_captcha(allow_human_fallback=False)

    def list_drafts(
        self,
        *,
        court_filter: str = "",
        cause_filter: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        """Read-only listing of unsubmitted ('待提交') court filing drafts from the authenticated session."""
        res = self.fetch_cases(limit=limit, active_only=False)
        if "filings" in (res.get("incomplete") or []) or "filings" in res.get("skipped_rows", []):
            return trace.unreadable(self.channel_id)
        if not res.get("ok"):
            return res

        c_filt = str(court_filter or "").strip()
        a_filt = str(cause_filter or "").strip()
        drafts = []
        for f in res.get("filings") or []:
            if not is_unsubmitted_draft(f):
                continue
            if c_filt and c_filt not in str(f.get("court") or ""):
                continue
            if a_filt and a_filt not in str(f.get("cause") or ""):
                continue
            drafts.append(f)

        return {
            "ok": True,
            "status": "AUTH_OK",
            "channel": self.channel_id,
            "total_drafts": len(drafts),
            "court_filter": c_filt,
            "cause_filter": a_filt,
            "drafts": drafts,
        }

    @trace.reading("list")
    def cleanup_duplicate_drafts(
        self,
        *,
        court_filter: str = "",
        cause_filter: str = "",
        keep: int = 1,
        dry_run: bool = False,
        screenshot_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Safely delete redundant unsubmitted ('待提交') court drafts via the authenticated persistent profile.

        Safety invariants:
        - Never touches any card whose live DOM status badge is not strictly '待提交'.
        - Always preserves at least max(1, keep) most-complete/newest matching draft(s).
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法清理法院在线服务草稿") from exc

        keep_n = max(1, int(keep))
        chrome_bin = sm.resolve_chromium_bin()

        def _extract_dom_cards(pg: Any) -> list[dict[str, Any]]:
            return pg.evaluate(
                """() => {
                    const cards = Array.from(document.querySelectorAll('.fd-case-item'));
                    return cards.map((card, domIndex) => {
                        const txt = (sel) => {
                            const el = card.querySelector(sel);
                            return el ? (el.innerText || '').trim() : '';
                        };
                        const labels = Array.from(card.querySelectorAll('.fd-field-lable'));
                        const values = Array.from(card.querySelectorAll('.fd-field-value'));
                        const fields = {};
                        let parties = '';
                        for (let i = 0; i < Math.min(labels.length, values.length); i++) {
                            const k = (labels[i].innerText || '').trim();
                            const v = (values[i].innerText || '').trim();
                            if (k && (k.includes('参与人') || k.includes('当事人'))) {
                                parties = v;
                            } else if (k) {
                                fields[k] = v;
                            }
                        }
                        const btns = Array.from(card.querySelectorAll('.fd-option-btn')).map(b => (b.innerText || '').trim());
                        return {
                            dom_index: domIndex,
                            status: txt('.fd-header-status'),
                            title: txt('.fd-header-ajmc'),
                            case_type: txt('.fd-header-ajlx'),
                            court: fields['法院'] || fields['立案法院'] || '',
                            cause: fields['案由'] || '',
                            parties: parties,
                            submitted_at: fields['申请日期'] || fields['申请时间'] || '',
                            updated_at: fields['申请日期'] || fields['申请时间'] || '',
                            has_delete: btns.includes('删除'),
                        };
                    });
                }"""
            )

        # Ensure live auth before entering persistent context
        auth_meta = self._ensure_live_auth_for_ops()
        if auth_meta.get("status") != "AUTH_OK":
            return {
                "ok": False,
                "status": "AUTH_REQUIRED",
                "channel": self.channel_id,
                "detail": str(auth_meta.get("note") or "人民法院在线服务会话未就绪，请先完成登录。"),
                "deleted_count": 0,
            }

        deleted_records: list[dict[str, Any]] = []
        shot_path = ""
        with self.sessions.profile_lock(self.channel_id) as locked_profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(locked_profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self.sessions.restore_browser(ctx, self.channel_id)
                page.goto(self.portal_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3000)
                if not self._is_logged_in_page(page):
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": "人民法院在线服务登录态已失效，请重新登录后再清理草稿。",
                        "deleted_count": 0,
                    }

                my_filing = page.locator("text=我的立案 >> visible=true").first
                if my_filing.count() > 0:
                    my_filing.click()
                    page.wait_for_timeout(3500)

                all_cards = _read_draft_cards(_extract_dom_cards(page))
                deletable_cards = [c for c in all_cards if is_unsubmitted_draft(c) and c.get("has_delete")]
                to_keep, to_delete = select_duplicate_drafts(
                    deletable_cards,
                    court_filter=court_filter,
                    cause_filter=cause_filter,
                    keep=keep_n,
                )

                if not dry_run and to_delete:
                    # Delete in descending DOM index order so earlier indices remain stable
                    targets = sorted(to_delete, key=lambda x: int(x.get("dom_index", -1)), reverse=True)
                    for target in targets:
                        dom_idx = int(target.get("dom_index", -1))
                        cards_loc = page.locator(".fd-case-item")
                        if dom_idx < 0 or dom_idx >= cards_loc.count():
                            continue
                        card_loc = cards_loc.nth(dom_idx)
                        # Re-verify live DOM badge right before clicking delete
                        live_status = (card_loc.locator(".fd-header-status").first.inner_text() or "").strip()
                        if live_status not in DRAFT_STATUS_LABELS:
                            continue
                        del_btn = card_loc.locator(".fd-option-btn", has_text="删除").first
                        if del_btn.count() == 0:
                            continue
                        before_cnt = cards_loc.count()
                        del_btn.click()
                        page.wait_for_timeout(800)

                        # Confirm inside Uni-App modal dialog
                        confirmed = False
                        for confirm_sel in (
                            ".uni-modal__btn_primary >> visible=true",
                            ".uni-modal .uni-modal__btn:has-text('确定') >> visible=true",
                            ".uni-modal .uni-modal__btn:has-text('确认') >> visible=true",
                            "button:has-text('确定') >> visible=true",
                            "button:has-text('确认') >> visible=true",
                            "text=确定 >> visible=true",
                        ):
                            cbtn = page.locator(confirm_sel).last
                            if cbtn.count() > 0:
                                cbtn.click()
                                confirmed = True
                                break
                        if not confirmed:
                            break
                        page.wait_for_timeout(1600)
                        if cards_loc.count() < before_cnt:
                            deleted_records.append(target)

                remaining_cards = _extract_dom_cards(page)
                remaining_drafts = [c for c in remaining_cards if is_unsubmitted_draft(c)]

                if screenshot_dir is not None:
                    screenshot_dir.mkdir(parents=True, exist_ok=True)
                    sp = screenshot_dir / f"court_drafts_{int(time.time())}.png"
                    page.screenshot(path=str(sp), full_page=False)
                    shot_path = str(sp)
            finally:
                ctx.close()

        return {
            "ok": True,
            "status": "AUTH_OK",
            "channel": self.channel_id,
            "dry_run": dry_run,
            "court_filter": str(court_filter or "").strip(),
            "cause_filter": str(cause_filter or "").strip(),
            "keep": keep_n,
            "before_drafts": len(deletable_cards),
            "planned_delete_count": len(to_delete),
            "deleted_count": len(deleted_records),
            "remaining_drafts": len(remaining_drafts),
            "kept": to_keep,
            "deleted": deleted_records if not dry_run else to_delete,
            "screenshot": shot_path,
        }

    @staticmethod
    def infer_delivery_doc_type(doc_name: str) -> str:
        """Map a court electronic delivery document title to intake_official_doc doc_type."""
        return court_service.document_type(doc_name)

    @staticmethod
    def extract_court_doc_summary(file_path: Path, *, max_chars: int = 220) -> str:
        """Read and sanitize a concise dispositive summary from a downloaded court PDF/text document."""
        text = ""
        suffix = file_path.suffix.lower()
        if suffix == ".pdf":
            try:
                import pymupdf as fitz

                with fitz.open(str(file_path)) as doc:
                    chunks = [doc[i].get_text("text") for i in range(min(len(doc), 15))]
                text = "\n".join(chunks)
            except Exception:
                text = ""
        elif suffix in {".txt", ".md"}:
            try:
                text = file_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                text = ""
        return court_service.extract_dispositive_excerpt(text, max_chars=max_chars)

    def intake_signed_delivery_file(
        self,
        *,
        case_id: str,
        delivery: dict[str, Any],
        file_path: Path,
        file_paths: list[Path] | None = None,
        cases_root: Path | None = None,
        state_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Archive an ALREADY-SIGNED court electronic delivery file, extract a sanitized summary, and compute deadlines.

        Hard legal boundary: refuses to intake unsigned deliveries so automation never
        imputes a service date before signing succeeds on the court portal.
        """
        qst = str(delivery.get("sign_status") or delivery.get("delivery_status") or "")
        unsigned = feeds.unsigned_status(qst)
        if unsigned or not delivery.get("is_signed", feeds.signed(qst)):
            raise AdapterError("待签收电子送达文书禁止在未完成签收前提前起算期限，请走受控代签收闭环或确认已签收")

        import intake_official_doc as iod

        all_paths = [Path(p) for p in (file_paths or [file_path])]
        doc_name = str(delivery.get("doc_name") or "法院电子送达文书").strip()
        doc_type = self.infer_delivery_doc_type(doc_name)
        service = court_service.details(delivery)
        # Multi-file deliveries that include non-PDF attachments use generic 0444 archiving
        use_channel = "court_online" if all(p.suffix.lower() == ".pdf" for p in all_paths) else "platform"
        res = iod.intake_official_document(
            case_id=case_id,
            file_paths=all_paths,
            doc_type=doc_type,
            service_date=service["date"],
            service=service,
            delivery_channel=use_channel,
            doc_title=doc_name,
            cases_root=cases_root,
            state_dir=state_dir,
        )
        res["delivery_channel"] = "court_online"
        full_txt = iod.document_text([Path(p) for p in res.get("archived_files", [])], ocr=True)
        res["text_summary"] = self.extract_court_doc_summary(all_paths[0]) or court_service.extract_dispositive_excerpt(full_txt)
        res["dispositive_excerpt"] = court_service.extract_dispositive_excerpt(full_txt)
        return res

    @staticmethod
    def validate_official_court_delivery_url(url: str) -> str:
        """Accept strictly public HTTPS URLs on official .court.gov.cn or .gov.cn domains."""
        from urllib.parse import urlsplit
        from trusted_runtime import validate_public_portal_url

        clean = str(url or "").strip()
        validate_public_portal_url(clean)
        host = (urlsplit(clean).hostname or "").lower().rstrip(".")
        if not (host == "court.gov.cn" or host.endswith(".court.gov.cn") or host.endswith(".gov.cn")):
            raise AdapterError(f"法院电子送达链接仅限官方 .court.gov.cn / .gov.cn 域名，已拒绝：{host or '未知域名'}")
        return clean

    @staticmethod
    def _resolve_owner_last4_tokens(sms_hint: str = "") -> dict[str, list[str]]:
        """Read last-4 phone and ID digits strictly locally for 12368 SMS identity verification (never logged)."""
        phones: list[str] = []
        ids: list[str] = []

        def _collect(raw: str) -> None:
            for m_id in re.findall(r"\b\d{13}(\d{3}[\dXx])\b", raw):
                val = m_id.upper()
                if val not in ids:
                    ids.append(val)
            for m_ph in re.findall(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?(\d{4})(?!\d)", raw):
                if m_ph not in phones:
                    phones.append(m_ph)

        if sms_hint:
            _collect(sms_hint)

        for env_key in ("COURT_ONLINE_USER", "GD_SSO_PHONE", "GD_SSO_USER", "WOMAIL_USER"):
            val = os.environ.get(env_key, "")
            if val:
                _collect(val)

        home = Path.home()
        ws = Path(os.environ.get("ADVISOR_WORKSPACE", str(home / "legal-advisor"))).expanduser()
        cand_files: list[Path] = []
        if os.environ.get("LEGAL_PROFILE_DIR"):
            cand_files.append(Path(os.environ["LEGAL_PROFILE_DIR"]).expanduser() / "当事人常用信息.md")
        cand_files.append(ws / "private_profile" / "当事人常用信息.md")
        if os.environ.get("LEGAL_TEMPLATE_DIR"):
            cand_files.append(Path(os.environ["LEGAL_TEMPLATE_DIR"]).expanduser() / "当事人常用信息.md")
        cand_files.append(home / "LegalCases" / "通用模板" / "当事人常用信息.md")
        cand_files.append(home / "Dropbox" / "通用模板" / "当事人常用信息.md")
        for fp in cand_files:
            if fp.is_file():
                try:
                    _collect(fp.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
        return {"sjhm": phones, "zjhm": ids}

    @staticmethod
    def _extract_zip_delivery_files(zip_bytes: bytes, stage_dir: Path, sdbh: str) -> list[Path]:
        """Safely unpack court batch ZIP (`downloadAllSdws`) with zip-slip & size bounds."""
        import io as _io
        import zipfile
        import trusted_files as tfiles

        if not zip_bytes or len(zip_bytes) < 22 or not zip_bytes.startswith(b"PK"):
            return []
        staged: list[Path] = []
        total_unpacked = 0
        max_bytes = 100 * 1024 * 1024
        stage_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(_io.BytesIO(zip_bytes)) as zf:
            for idx, info in enumerate(zf.infolist(), 1):
                if info.is_dir():
                    continue
                if info.file_size <= 0 or (total_unpacked + info.file_size) > max_bytes:
                    raise ValueError("压缩包文件体积异常")
                raw_name = Path(info.filename).name
                ext = Path(raw_name).suffix.lower() or ".pdf"
                if ext not in {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png", ".ofd"}:
                    continue
                data = zf.read(info)
                total_unpacked += len(data)
                if ext == ".pdf" and not feeds.valid_pdf(data):
                    raise ValueError(f"压缩包内 PDF 损坏：{raw_name}")
                stem = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", Path(raw_name).stem).strip(" ._")[:36] or f"文书_{idx}"
                dest = stage_dir / f"{stem}_{sdbh[:10]}_{idx:02d}{ext}"
                with tfiles.atomic_output(dest) as out:
                    out.write(data)
                staged.append(dest)
        return staged

    def _stage_delivery_files_from_entries(
        self,
        request: Any,
        entries: list[dict[str, Any]],
        stage_dir: Path,
        sdbh: str,
        auth_headers: dict[str, str] | None = None,
    ) -> list[Path]:
        """Download and verify all served files for a signed `sdbh`, falling back to batch ZIP if needed."""
        import trusted_files as tfiles

        stage_dir.mkdir(parents=True, exist_ok=True)
        staged: list[Path] = []
        errors: list[str] = []
        for idx, entry in enumerate(entries or [], 1):
            if not isinstance(entry, dict):
                continue
            raw_url = str(entry.get("wjlj") or entry.get("url") or "").split("#", 1)[0].strip()
            if not raw_url.startswith(("https://", "http://")):
                continue
            ext = "." + str(entry.get("c_wjgs") or entry.get("extname") or "pdf").strip().lstrip(".").lower()
            if ext not in {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png", ".ofd"}:
                ext = ".pdf"
            doc_stem = re.sub(
                r'[\\/:*?"<>|\r\n\t]+',
                "_",
                str(entry.get("c_wsmc") or entry.get("name") or f"法院送达文书_{idx}"),
            ).strip(" ._")[:40] or f"法院送达文书_{idx}"
            try:
                resp = request.get(raw_url, timeout=25000)
                body = resp.body()
                if feeds._login_page(body) or not resp.ok or not body:
                    raise ValueError(f"HTTP {resp.status}")
                if ext == ".pdf" or body.startswith(b"%PDF-"):
                    ext = ".pdf"
                    if not feeds.valid_pdf(body):
                        raise ValueError("PDF 校验未通过")
                dest = stage_dir / f"{doc_stem}_{sdbh[:10]}_{idx:02d}{ext}"
                with tfiles.atomic_output(dest) as out:
                    out.write(body)
                staged.append(dest)
            except Exception as exc:
                errors.append(f"{doc_stem}:{exc}")

        if staged and not errors:
            # Prefer PDFs first so primary intake doc is always a PDF when present
            staged.sort(key=lambda p: (0 if p.suffix.lower() == ".pdf" else 1, p.name))
            return staged

        # Fallback: try batch ZIP endpoint `downloadAllSdws?sdbh=...` when authenticated
        if sdbh and auth_headers and auth_headers.get("Authorization"):
            try:
                zip_resp = request.get(
                    f"https://zxfw.court.gov.cn/yzw/yzw-zxfw-sdfw/api/v1/sdfw/downloadAllSdws?sdbh={sdbh}",
                    headers=auth_headers,
                    timeout=25000,
                )
                if zip_resp.ok:
                    from_zip = self._extract_zip_delivery_files(zip_resp.body(), stage_dir, sdbh)
                    if from_zip:
                        from_zip.sort(key=lambda p: (0 if p.suffix.lower() == ".pdf" else 1, p.name))
                        return from_zip
            except Exception as exc:
                errors.append(f"zip:{exc}")

        if staged:
            staged.sort(key=lambda p: (0 if p.suffix.lower() == ".pdf" else 1, p.name))
            return staged
        raise ValueError("; ".join(errors) or "未能获取送达文书文件列表或有效 PDF")

    def _complete_signed_delivery_closed_loop(
        self,
        *,
        store: Any,
        raw_outcome: dict[str, Any],
        cases_root: Path | None = None,
        create_followup: bool = True,
        followup_source: str = "bot",
        already_notified: bool = False,
    ) -> dict[str, Any]:
        """Run mandatory archive + deadline computation + post-sign obligation registration for one signed delivery."""
        import intake_official_doc as iod

        delivery = dict(raw_outcome["delivery"])
        staged_files = [Path(p) for p in (raw_outcome.get("staged_files") or []) if p]
        sign_error = str(raw_outcome.get("error") or "").strip()
        dkey = court_service.details(delivery)["key"]

        case = None
        case_id = ""
        try:
            case = court_service.resolve_or_create_case(store, delivery)
            case_id = str(case["case_id"])
        except Exception:
            case_id = ""

        intake_res: dict[str, Any] | None = None
        full_text = ""
        if not sign_error and staged_files and case_id:
            try:
                intake_res = self.intake_signed_delivery_file(
                    case_id=case_id,
                    delivery=delivery,
                    file_path=staged_files[0],
                    file_paths=staged_files,
                    cases_root=cases_root,
                    state_dir=store.base_dir,
                )
                archived_paths = [Path(p) for p in (intake_res.get("archived_files") or [])]
                full_text = iod.document_text(archived_paths, ocr=True)
            except Exception as exc:
                sign_error = f"归档算期异常：{exc}"
                intake_res = None
        elif not sign_error and not staged_files:
            sign_error = "签收成功但未下载到文书文件"
        elif not sign_error and not case_id:
            sign_error = "签收成功但缺少案号，需人工确认归属案件"

        if sign_error and case_id:
            try:
                store.add_event(
                    case_id,
                    event_type="official_doc_sign_warning",
                    summary=f"代签收《{delivery.get('doc_name') or '法院文书'}》后下载/归档异常：{sign_error[:160]}",
                    source="court_online",
                )
            except Exception:
                pass

        plan = court_service.plan_post_sign_action(
            delivery=delivery,
            intake_res=intake_res,
            text=full_text,
            sign_error=sign_error,
        )
        obligation = court_service.persist_post_sign_obligation(
            store,
            case_id,
            dkey,
            plan,
            create_followup=create_followup,
            followup_source=followup_source,
            already_notified=already_notified,
        )
        archived_files = list((intake_res or {}).get("archived_files") or [])
        return {
            "ok": bool(intake_res and intake_res.get("ok") and not sign_error),
            "signed_on_server": bool(raw_outcome.get("signed_on_server", True)),
            "was_already_signed": bool(raw_outcome.get("was_already_signed", False)),
            "delivery_id": str(delivery.get("delivery_id") or ""),
            "delivery_key": dkey,
            "case_id": case_id,
            "case_no": str(delivery.get("case_no") or ""),
            "court": str(delivery.get("court") or ""),
            "doc_name": str(delivery.get("doc_name") or ""),
            "doc_type": str((intake_res or {}).get("doc_type") or self.infer_delivery_doc_type(str(delivery.get("doc_name") or ""))),
            "signed_at": str(delivery.get("signed_at") or delivery.get("served_at") or ""),
            "service_date": str((intake_res or {}).get("service_date") or ""),
            "archive_dir": str((intake_res or {}).get("archive_dir") or ""),
            "archived_files": archived_files,
            "deadlines": list((intake_res or {}).get("deadlines") or []),
            "deadline": (intake_res or {}).get("deadline"),
            "dispositive_excerpt": str(plan.get("dispositive_excerpt") or ""),
            "plan": plan,
            "obligation": obligation,
            "error": sign_error,
        }

    def _sign_portal_deliveries_live(
        self,
        *,
        delivery_id: str = "",
        case_no: str = "",
        stage_dir: Path,
    ) -> dict[str, Any]:
        """Execute proxy-signing on `zxfw.court.gov.cn` `文书送达` inside authenticated Playwright session."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法执行法院在线服务文书代签收") from exc

        auth_meta = self._ensure_live_auth_for_ops()
        if auth_meta.get("status") != "AUTH_OK":
            return {
                "ok": False,
                "status": "AUTH_REQUIRED",
                "channel": self.channel_id,
                "detail": str(auth_meta.get("note") or "人民法院在线服务会话未就绪，请先完成登录。"),
                "outcomes": [],
            }

        want_id = str(delivery_id or "").strip()
        want_cno = court_service._normalize_docket_token(case_no)
        chrome_bin = sm.resolve_chromium_bin()
        wssd_url = "https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/common/wssd/index"

        def _matches_filter(row: dict[str, Any]) -> bool:
            rid = str(row.get("sdbh") or row.get("id") or "").strip()
            rcno = court_service._normalize_docket_token(str(row.get("ah") or ""))
            if want_id and rid != want_id:
                return False
            if want_cno and want_cno not in rcno:
                return False
            return True

        outcomes: list[dict[str, Any]] = []
        with self.sessions.profile_lock(self.channel_id) as locked_profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(locked_profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self.sessions.restore_browser(ctx, self.channel_id)

                auth_token_box = {"authorization": ""}
                sd_rows_by_tab: dict[str, list[dict[str, Any]]] = {"1": [], "2": []}
                ws_list_by_sdbh: dict[str, list[dict[str, Any]]] = {}

                def _on_resp(resp: Any) -> None:
                    u = str(resp.url or "")
                    if "zxfw.court.gov.cn/yzw/" not in u:
                        return
                    try:
                        hdrs = resp.request.headers or {}
                        if hdrs.get("authorization"):
                            auth_token_box["authorization"] = str(hdrs["authorization"])
                    except Exception:
                        pass
                    if "sdfw/getSdListByZjhmAndAhdmNew" in u and resp.status == 200:
                        try:
                            post = json.loads(resp.request.post_data or "{}")
                            tab_sdzt = str(post.get("sdzt") or "1")
                        except Exception:
                            tab_sdzt = "1"
                        try:
                            body = resp.json()
                            rows = ((body.get("data") or {}).get("data") or []) if isinstance(body, dict) else []
                            for r in rows:
                                if isinstance(r, dict):
                                    norm_r = feeds.lists.delivery(r)
                                    rk = feeds.delivery_key(norm_r)
                                    bucket = sd_rows_by_tab.setdefault(tab_sdzt, [])
                                    if all(feeds.delivery_key(x) != rk for x in bucket):
                                        bucket.append(norm_r)
                        except Exception:
                            pass
                    elif "sdfw/getWsListBySdbhNew" in u and resp.status == 200:
                        try:
                            post = json.loads(resp.request.post_data or "{}")
                            req_sdbh = str(post.get("sdbh") or "").strip()
                            body = resp.json()
                            if req_sdbh and isinstance(body, dict) and body.get("code") == 200:
                                ws_list_by_sdbh[req_sdbh] = list(body.get("data") or [])
                        except Exception:
                            pass

                import json
                ctx.on("response", _on_resp)

                page.goto(wssd_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3500)
                if not self._is_logged_in_page(page):
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": "人民法院在线服务登录态已失效，请重新登录后再签收文书。",
                        "outcomes": [],
                    }
                if not sd_rows_by_tab["1"] and page.get_by_text("待查阅").count() == 0:
                    page.goto(self.portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(3000)
                    menu = page.locator("text=文书送达 >> visible=true").first
                    if menu.count() > 0:
                        menu.click(timeout=3000)
                        page.wait_for_timeout(3500)

                if not auth_token_box["authorization"]:
                    try:
                        tok = page.evaluate("() => (localStorage.getItem('zxfwtoken') || '').trim()")
                        if tok:
                            auth_token_box["authorization"] = tok
                    except Exception:
                        pass

                auth_headers = {
                    "Authorization": auth_token_box["authorization"],
                    "Content-Type": "application/json",
                    "Referer": "https://zxfw.court.gov.cn/zxfw/",
                } if auth_token_box["authorization"] else {}

                # Paginate additional unsigned pages via API if total > 10
                targets = [r for r in sd_rows_by_tab["1"] if _matches_filter(r)]
                already_signed_targets: list[dict[str, Any]] = []

                # Recovery path: if caller explicitly asked for a delivery_id or case_no and none is unsigned,
                # check the read/signed tab so retries after an interrupted download complete idempotently.
                if not targets and (want_id or want_cno):
                    read_tab = page.get_by_text("已查阅", exact=True).first
                    if read_tab.count() > 0:
                        read_tab.click(timeout=2500)
                        page.wait_for_timeout(3000)
                        already_signed_targets = [r for r in sd_rows_by_tab["2"] if _matches_filter(r)][:3]

                for row in targets:
                    sdbh = str(row.get("sdbh") or row.get("id") or "").strip()
                    sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                    signed_ok = False
                    sign_err = ""

                    # 1. Try UI click on matching card's read/sign button first (L1 natural flow -> L2 AI self-heal)
                    try:
                        cards = page.locator(".fd-com-card")
                        clicked_ui = False
                        for c_idx in range(cards.count()):
                            c_loc = cards.nth(c_idx)
                            c_txt = c_loc.inner_text(timeout=1200) or ""
                            wsmc_probe = str(row.get("wsmc") or "").strip()
                            ah_probe = str(row.get("ah") or "").strip()
                            if (wsmc_probe and wsmc_probe in c_txt) or (ah_probe and ah_probe in c_txt and cards.count() == 1):
                                btn = c_loc.locator(".fd-com-text-btn:has-text('查阅')").first
                                if btn.count() > 0:
                                    sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                                    btn.click(timeout=3000)
                                    clicked_ui = True
                                    page.wait_for_timeout(3000)
                                    break
                        if not clicked_ui and cards.count() == 0:
                            import ai_page_helper as aph

                            healed = aph.locate_control_with_ai(
                                page,
                                channel=self.channel_id,
                                field_key="court_delivery_read_sign_btn",
                                description=f"电子送达文书「{row.get('wsmc') or row.get('ah') or ''}」对应的查阅或签收按钮",
                                fallback_selectors=("text=查阅", "button:has-text('查阅')", "button:has-text('签收')"),
                                allow_sign_only=True,
                            )
                            if healed.get("ok") and healed.get("selector"):
                                sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                                page.locator(str(healed["selector"])).first.click(timeout=3000)
                                clicked_ui = True
                                page.wait_for_timeout(3000)
                        if clicked_ui and sdbh in ws_list_by_sdbh:
                            signed_ok = True
                    except Exception:
                        pass

                    # 2. Deterministic API sign/confirm + file list query if UI popup did not finish both calls
                    if auth_headers.get("Authorization") and sdbh:
                        if not signed_ok:
                            sign_payload = {
                                "sdbh": sdbh,
                                "sdzt": str(row.get("sdzt") or "1"),
                                "tzfs": str(row.get("tzfs") or "16"),
                                "fybm": str(row.get("fybh") or ""),
                                "qdbh": str(row.get("qdbh") or ""),
                                "qdzt": str(row.get("qdzt") or "1"),
                            }
                            sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                            upd_resp = ctx.request.post(
                                "https://zxfw.court.gov.cn/yzw/yzw-zxfw-sdfw/api/v1/sdfw/updateSdxxBySdzt",
                                headers=auth_headers,
                                data=sign_payload,
                                timeout=15000,
                            )
                            upd_body = upd_resp.json() if upd_resp.ok else {}
                            if isinstance(upd_body, dict) and upd_body.get("code") == 200:
                                signed_ok = True
                            else:
                                sign_err = str((upd_body or {}).get("msg") or f"签收接口返回 HTTP {upd_resp.status}")

                        if sdbh not in ws_list_by_sdbh:
                            ws_resp = ctx.request.post(
                                "https://zxfw.court.gov.cn/yzw/yzw-zxfw-sdfw/api/v1/sdfw/getWsListBySdbhNew",
                                headers=auth_headers,
                                data={"sdbh": sdbh, "sdsin": "", "mm": ""},
                                timeout=15000,
                            )
                            if ws_resp.ok:
                                ws_body = ws_resp.json()
                                if isinstance(ws_body, dict) and ws_body.get("code") == 200:
                                    ws_list_by_sdbh[sdbh] = list(ws_body.get("data") or [])
                                    signed_ok = True

                    # Close detail popup if open
                    try:
                        close_btn = page.locator(".fd-wssd-layer uni-button:has-text('关闭'), .fd-wssd-layer button:has-text('关闭')").first
                        if close_btn.count() > 0 and close_btn.is_visible():
                            close_btn.click(timeout=1500)
                            page.wait_for_timeout(600)
                    except Exception:
                        pass

                    if not signed_ok:
                        outcomes.append(
                            {
                                "signed_on_server": False,
                                "was_already_signed": False,
                                "delivery": {
                                    "delivery_id": sdbh,
                                    "doc_name": str(row.get("wsmc") or ""),
                                    "court": str(row.get("fymc") or ""),
                                    "case_no": str(row.get("ah") or ""),
                                    "sign_status": "待查阅",
                                    "is_signed": False,
                                    "sent_at": str(row.get("fssj") or ""),
                                },
                                "staged_files": [],
                                "error": sign_err or "法院平台未返回签收成功确认",
                            }
                        )
                        continue

                    staged_files: list[Path] = []
                    dl_err = ""
                    try:
                        staged_files = self._stage_delivery_files_from_entries(
                            ctx.request,
                            ws_list_by_sdbh.get(sdbh, []),
                            stage_dir,
                            sdbh,
                            auth_headers=auth_headers,
                        )
                    except Exception as exc:
                        dl_err = str(exc)

                    outcomes.append(
                        {
                            "signed_on_server": True,
                            "was_already_signed": False,
                            "delivery": {
                                "delivery_id": sdbh,
                                "doc_name": str(row.get("wsmc") or ""),
                                "court": str(row.get("fymc") or ""),
                                "case_no": str(row.get("ah") or ""),
                                "delivery_status": "已查阅",
                                "sign_status": "已查阅",
                                "is_signed": True,
                                "sent_at": str(row.get("fssj") or ""),
                                "signed_at": sign_ts,
                                "signed_at_source": "signed_at",
                            },
                            "staged_files": [str(p) for p in staged_files],
                            "error": dl_err,
                        }
                    )

                for row in already_signed_targets:
                    sdbh = str(row.get("sdbh") or row.get("id") or "").strip()
                    if sdbh and sdbh not in ws_list_by_sdbh and auth_headers.get("Authorization"):
                        ws_resp = ctx.request.post(
                            "https://zxfw.court.gov.cn/yzw/yzw-zxfw-sdfw/api/v1/sdfw/getWsListBySdbhNew",
                            headers=auth_headers,
                            data={"sdbh": sdbh, "sdsin": "", "mm": ""},
                            timeout=15000,
                        )
                        if ws_resp.ok:
                            ws_body = ws_resp.json()
                            if isinstance(ws_body, dict) and ws_body.get("code") == 200:
                                ws_list_by_sdbh[sdbh] = list(ws_body.get("data") or [])
                    staged_files = []
                    dl_err = ""
                    try:
                        staged_files = self._stage_delivery_files_from_entries(
                            ctx.request,
                            ws_list_by_sdbh.get(sdbh, []),
                            stage_dir,
                            sdbh,
                            auth_headers=auth_headers,
                        )
                    except Exception as exc:
                        dl_err = str(exc)
                    ts_map = court_service.timestamps(row)
                    fallback_ts = (
                        ts_map.get("signed_at")
                        or ts_map.get("served_at")
                        or str(row.get("zhxgsj") or row.get("fssj") or dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S"))
                    )
                    outcomes.append(
                        {
                            "signed_on_server": True,
                            "was_already_signed": True,
                            "delivery": {
                                "delivery_id": sdbh,
                                "doc_name": str(row.get("wsmc") or ""),
                                "court": str(row.get("fymc") or ""),
                                "case_no": str(row.get("ah") or ""),
                                "delivery_status": "已查阅",
                                "sign_status": "已查阅",
                                "is_signed": True,
                                "sent_at": str(row.get("fssj") or ""),
                                **ts_map,
                                **(
                                    {}
                                    if any(ts_map.get(k) for k in ("served_at", "arrived_at", "signed_at"))
                                    else {"signed_at": fallback_ts, "signed_at_source": "signed_at"}
                                ),
                            },
                            "staged_files": [str(p) for p in staged_files],
                            "error": dl_err,
                        }
                    )
            finally:
                ctx.close()

        return {"ok": True, "status": "SIGNED_OK", "channel": self.channel_id, "outcomes": outcomes}

    def _sign_sms_url_delivery_live(
        self,
        *,
        delivery_url: str,
        case_no: str = "",
        stage_dir: Path,
    ) -> dict[str, Any]:
        """Open an official 12368 SMS `.court.gov.cn`/`.gov.cn` link, pass last-4 verification, sign & download."""
        import json
        from urllib.parse import parse_qs, urlsplit

        valid_url = self.validate_official_court_delivery_url(delivery_url)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法打开法院短信电子送达链接") from exc

        tokens = self._resolve_owner_last4_tokens()
        chrome_bin = sm.resolve_chromium_bin()
        parsed_q = parse_qs(urlsplit(valid_url).fragment.partition("?")[2] or urlsplit(valid_url).query)
        sdbh_hint = (parsed_q.get("sdbh") or [""])[0] or hashlib.sha1(valid_url.encode()).hexdigest()[:16]

        ws_entries: list[dict[str, Any]] = []
        direct_pdfs: list[bytes] = []
        signed_confirmed = False
        sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
        doc_title_guess = "法院短信电子送达文书"
        court_guess = ""
        cno_guess = str(case_no or "").strip()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome_bin, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
            try:
                page = ctx.new_page()

                def _on_resp(resp: Any) -> None:
                    nonlocal signed_confirmed
                    u = str(resp.url or "")
                    ctype = str((resp.headers or {}).get("content-type") or "").lower()
                    if "sdfw/getWsListBySdbhNew" in u and resp.status == 200:
                        try:
                            b = resp.json()
                            if isinstance(b, dict) and b.get("code") == 200:
                                ws_entries.extend(x for x in (b.get("data") or []) if isinstance(x, dict))
                        except Exception:
                            pass
                    elif "sdfw/updateSdxxBySdzt" in u and resp.status == 200:
                        try:
                            b = resp.json()
                            if isinstance(b, dict) and b.get("code") == 200:
                                signed_confirmed = True
                        except Exception:
                            pass
                    elif "application/pdf" in ctype and resp.status == 200:
                        try:
                            raw_pdf = resp.body()
                            if feeds.valid_pdf(raw_pdf):
                                direct_pdfs.append(raw_pdf)
                                signed_confirmed = True
                        except Exception:
                            pass

                ctx.on("response", _on_resp)
                page.goto(valid_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3000)

                # Handle zxfw 4-digit phone/ID verification modal if shown
                has_sfhy = (
                    page.locator(".fd-sfhy-container").count() > 0
                    or page.get_by_text("请输入手机号后四位").count() > 0
                    or page.get_by_text("请输入证件号码后四位").count() > 0
                )
                if has_sfhy:
                    for mode_idx in range(2):
                        body_txt = page.inner_text("body") or ""
                        want_zj = "证件号码后四位" in body_txt and "请输入证件号码后四位" in body_txt
                        cand_list = tokens["zjhm"] if want_zj else tokens["sjhm"]
                        verified_here = False
                        for code4 in cand_list:
                            inp = page.locator(".fd-sfhy-input-hidden, .fd-sfhy-container input, input[maxlength='4']").first
                            if inp.count() == 0:
                                import ai_page_helper as aph

                                healed_inp = aph.locate_control_with_ai(
                                    page,
                                    channel=self.channel_id,
                                    field_key="court_sms_last4_input",
                                    description="法院电子送达短信链接身份核验后四位输入框",
                                    fallback_selectors=("input[placeholder*='后四位']", "input[type='tel']", "input[type='text']:visible"),
                                    allow_sign_only=True,
                                )
                                if healed_inp.get("ok") and healed_inp.get("selector"):
                                    inp = page.locator(str(healed_inp["selector"])).first
                            if inp.count() == 0:
                                break
                            inp.fill(code4)
                            page.wait_for_timeout(400)
                            cbtn = page.locator(".fd-sfhy-btn, button:has-text('确 定'), uni-button:has-text('确 定')").first
                            if cbtn.count() == 0:
                                import ai_page_helper as aph

                                healed_cbtn = aph.locate_control_with_ai(
                                    page,
                                    channel=self.channel_id,
                                    field_key="court_sms_last4_confirm_btn",
                                    description="法院电子送达后四位身份核验弹窗的确定提交按钮",
                                    fallback_selectors=("button:has-text('确定')", "uni-button:has-text('确定')", "text=确定"),
                                    allow_sign_only=True,
                                )
                                if healed_cbtn.get("ok") and healed_cbtn.get("selector"):
                                    cbtn = page.locator(str(healed_cbtn["selector"])).first
                            if cbtn.count() > 0:
                                sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                                cbtn.click(timeout=2500)
                                page.wait_for_timeout(2500)
                            if page.locator(".fd-sfhy-container").count() == 0 or ws_entries or direct_pdfs:
                                verified_here = True
                                break
                        if verified_here:
                            break
                        sw = page.locator(".fd-sfhy-switch").first
                        if mode_idx == 0 and sw.count() > 0:
                            sw.click(timeout=1500)
                            page.wait_for_timeout(600)

                # On regional court portals, click explicit sign / read / download button if needed (L1 -> L2 self-heal)
                if not ws_entries and not direct_pdfs:
                    clicked_sign = False
                    for btn_label in ("确认签收", "签收并查看", "签收", "查阅"):
                        btn = page.locator(f"button:has-text('{btn_label}'):visible, uni-button:has-text('{btn_label}'):visible, a:has-text('{btn_label}'):visible").first
                        if btn.count() > 0:
                            sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                            btn.click(timeout=2500)
                            signed_confirmed = True
                            clicked_sign = True
                            page.wait_for_timeout(3000)
                            break
                    if not clicked_sign:
                        import ai_page_helper as aph

                        healed_sign = aph.locate_control_with_ai(
                            page,
                            channel=self.channel_id,
                            field_key="court_sms_sign_view_btn",
                            description="法院短信电子送达页面的确认签收或查阅下载文书按钮",
                            fallback_selectors=("button:has-text('查看')", "a:has-text('下载')"),
                            allow_sign_only=True,
                        )
                        if healed_sign.get("ok") and healed_sign.get("selector"):
                            sign_ts = dt.datetime.now(_COURT_TZ).strftime("%Y-%m-%d %H:%M:%S")
                            page.locator(str(healed_sign["selector"])).first.click(timeout=2500)
                            signed_confirmed = True
                            page.wait_for_timeout(3000)

                body_after = page.inner_text("body") or ""
                import court_sms
                det = court_sms.details(body_after)
                cno_guess = cno_guess or det.get("docket", "")
                court_guess = det.get("court", "")
                if ws_entries:
                    first_e = ws_entries[0]
                    stbh_stem = Path(str(first_e.get("c_stbh") or "")).stem.strip()
                    doc_title_guess = str(
                        first_e.get("c_wsmc") or first_e.get("wsmc") or stbh_stem or doc_title_guess
                    )
                    court_guess = court_guess or str(first_e.get("c_fymc") or first_e.get("fymc") or "")

                staged_files: list[Path] = []
                dl_err = ""
                if ws_entries:
                    try:
                        staged_files = self._stage_delivery_files_from_entries(
                            ctx.request, ws_entries, stage_dir, sdbh_hint
                        )
                        signed_confirmed = True
                    except Exception as exc:
                        dl_err = str(exc)
                if not staged_files and direct_pdfs:
                    import trusted_files as tfiles
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    safe_stem = (
                        re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", doc_title_guess).strip(" ._")[:40]
                        or "短信电子送达"
                    )
                    for idx, pdf_bytes in enumerate(direct_pdfs, 1):
                        dest = stage_dir / f"{safe_stem}_{sdbh_hint[:10]}_{idx:02d}.pdf"
                        with tfiles.atomic_output(dest) as out:
                            out.write(pdf_bytes)
                        staged_files.append(dest)
                    dl_err = ""
                elif not staged_files and not dl_err:
                    dl_err = "短信送达页面需额外人工核验或未能提取文书下载链接"
            finally:
                ctx.close()
                browser.close()

        return {
            "ok": bool(staged_files and not dl_err),
            "status": "SIGNED_OK" if staged_files else "NEEDS_OWNER_ATTENTION",
            "channel": self.channel_id,
            "outcomes": [
                {
                    "signed_on_server": signed_confirmed or bool(staged_files),
                    "was_already_signed": False,
                    "delivery": {
                        "delivery_id": sdbh_hint,
                        "doc_name": doc_title_guess,
                        "court": court_guess,
                        "case_no": cno_guess,
                        "delivery_status": "已查阅" if (signed_confirmed or staged_files) else "待核验",
                        "sign_status": "已查阅" if (signed_confirmed or staged_files) else "待核验",
                        "is_signed": bool(signed_confirmed or staged_files),
                        "signed_at": sign_ts,
                        "signed_at_source": "signed_at",
                    },
                    "staged_files": [str(p) for p in staged_files],
                    "error": dl_err,
                }
            ],
        }

    def sign_and_intake_deliveries(
        self,
        *,
        delivery_id: str = "",
        case_no: str = "",
        delivery_url: str = "",
        cases_root: Path | None = None,
        state_dir: Path | None = None,
        create_followup: bool = True,
        followup_source: str = "bot",
        notify_telegram: bool = False,
        send_files_telegram: bool = False,
        live_sign_fn: Any = None,
    ) -> dict[str, Any]:
        """Controlled closed-loop proxy signing of court electronic deliveries.

        Invariants:
        1. Signs pending delivery on official court portal (`zxfw.court.gov.cn` or `.court.gov.cn` 12368 link),
           recording exact `signed_at` (`Asia/Shanghai`).
        2. Immediately downloads & verifies PDF(s), archives as `0444`, indexes SHA-256, and computes
           statutory deadlines via `legal_deadlines.py`.
        3. Registers durable `CaseStateStore` next_action + `followup_store` obligation (`waiting_owner` or `work`),
           and escalates fail-closed to the owner whenever download fails, parse is uncertain, or strategy needs confirmation.
        """
        import case_state as cs
        import trusted_runtime as tr

        store = cs.CaseStateStore(state_dir) if state_dir is not None else cs.CaseStateStore()
        stage_dir = (state_dir or tr.private_dir()) / "court_deliveries_cache"

        if callable(live_sign_fn):
            live_res = live_sign_fn(
                delivery_id=delivery_id,
                case_no=case_no,
                delivery_url=delivery_url,
                stage_dir=stage_dir,
            )
        elif str(delivery_url or "").strip():
            live_res = self._sign_sms_url_delivery_live(
                delivery_url=delivery_url,
                case_no=case_no,
                stage_dir=stage_dir,
            )
        else:
            live_res = self._sign_portal_deliveries_live(
                delivery_id=delivery_id,
                case_no=case_no,
                stage_dir=stage_dir,
            )

        if live_res.get("status") == "AUTH_REQUIRED":
            return live_res

        raw_outcomes = list(live_res.get("outcomes") or [])
        if not raw_outcomes:
            return {
                "ok": True,
                "status": "NO_PENDING_DELIVERIES",
                "channel": self.channel_id,
                "signed_count": 0,
                "items": [],
                "detail": "当前没有待签收的法院电子送达文书。",
            }

        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        can_tg = bool(tg_tok and tg_cid and (notify_telegram or send_files_telegram))

        items: list[dict[str, Any]] = []
        any_attention = False
        for raw_out in raw_outcomes:
            if not raw_out.get("signed_on_server") and not raw_out.get("staged_files"):
                any_attention = True
                d_meta = raw_out.get("delivery") or {}
                err_txt = str(raw_out.get("error") or "签收请求未获法院平台成功响应")
                fail_summary = (
                    f"{d_meta.get('court') or '法院'}《{d_meta.get('doc_name') or '电子送达文书'}》"
                    f"代签收未成功（{err_txt}），尚未起算签收期限，请核查登录状态或短信链接。"
                )
                items.append(
                    {
                        "ok": False,
                        "signed_on_server": False,
                        "delivery_id": str(d_meta.get("delivery_id") or ""),
                        "case_no": str(d_meta.get("case_no") or ""),
                        "court": str(d_meta.get("court") or ""),
                        "doc_name": str(d_meta.get("doc_name") or ""),
                        "error": err_txt,
                        "plan": {"mode": "ask_owner", "urgent": True, "summary": fail_summary, "question": fail_summary},
                    }
                )
                if notify_telegram and can_tg:
                    try:
                        import tg_client as _tg
                        _tg.tg_send_text(tg_tok, tg_cid, fail_summary)
                    except Exception:
                        pass
                continue

            closed = self._complete_signed_delivery_closed_loop(
                store=store,
                raw_outcome=raw_out,
                cases_root=cases_root,
                create_followup=create_followup,
                followup_source=followup_source,
                already_notified=bool(notify_telegram and can_tg),
            )
            if not closed["ok"] or closed["plan"].get("mode") == "ask_owner":
                any_attention = True
            items.append(closed)

            if can_tg:
                try:
                    import tg_client as _tg

                    arc_paths = [Path(p) for p in (closed.get("archived_files") or []) if Path(p).is_file()]
                    summary_txt = str(closed["plan"].get("summary") or "").strip() if notify_telegram else ""
                    single_combined = len(arc_paths) == 1 and bool(summary_txt) and len(summary_txt) <= 950
                    for idx_f, arc_p in enumerate(arc_paths):
                        disp_name = court_service.clean_display_filename(
                            arc_p,
                            str(closed.get("doc_name") or "") if len(arc_paths) == 1 else "",
                        )
                        cap = summary_txt if single_combined else f"已代签收归档：{Path(disp_name).stem}"
                        _tg.tg_send_document(tg_tok, tg_cid, arc_p, cap, filename=disp_name)
                    if summary_txt and not single_combined:
                        _tg.tg_send_text(tg_tok, tg_cid, summary_txt)
                except Exception:
                    pass

        # Clean verified staging files that are byte-identical to 0444 archives
        for it in items:
            if it.get("archived_files"):
                court_service.finish_staging(
                    [
                        {
                            "delivery_id": it.get("delivery_id"),
                            "case_no": it.get("case_no"),
                            "doc_name": it.get("doc_name"),
                            "archived_file": it["archived_files"][0],
                            "local_file": it["archived_files"][0],
                        }
                    ],
                    stage_dir,
                )

        ok_all = all(it.get("ok") for it in items)
        return {
            "ok": ok_all,
            "status": "SIGNED_OK" if ok_all else "NEEDS_OWNER_ATTENTION",
            "channel": self.channel_id,
            "signed_count": sum(1 for it in items if it.get("signed_on_server")),
            "needs_owner_decision": any_attention,
            "items": items,
        }

    def _prepare_login_page(self, page: Any) -> None:
        url = str(getattr(page, "url", "") or "").lower()
        if "login" not in url and page.get_by_text("扫码登录").count() == 0:
            page.goto(self.login_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
        tab = page.get_by_text("扫码登录")
        if tab.count() > 0:
            tab.first.click()
            # Wait up to 10s for WeChat QR code to finish loading
            for _ in range(20):
                page.wait_for_timeout(500)
                try:
                    if "加载中" not in (page.inner_text("body") or ""):
                        if page.locator("img[src^='data:image/']:visible, canvas:visible, img[src*='qr']:visible").count() > 0:
                            break
                except Exception:
                    break
            page.wait_for_timeout(500)

    @staticmethod
    def _is_auth_rejected_body(body: Any) -> bool:
        if not isinstance(body, dict):
            return False
        if body.get("code") in (401, 403, "401", "403"):
            return True
        msg = str(body.get("msg") or body.get("message") or "")
        return any(k in msg for k in ("未登录", "登录失效", "登录已过期", "重新登录", "请先登录", "token无效", "登录超时", "会话过期"))

    def _verify_live_session(self, page: Any, auth_state: dict[str, bool]) -> bool:
        """Confirm a court_online session is truly accepted server-side (not stale localStorage on guest shell)."""
        if auth_state.get("rejected") or not self._is_logged_in_page(page):
            return False
        wsla = page.locator("text=我的立案 >> visible=true").first
        if wsla.count() > 0:
            try:
                wsla.click(timeout=5000)
            except Exception:
                pass
            # Poll up to 4s so delayed SPA login redirects or non-401 auth errors are caught.
            for _ in range(8):
                page.wait_for_timeout(500)
                if auth_state.get("rejected") or not self._is_logged_in_page(page):
                    return False
                cur_url = str(getattr(page, "url", "") or "").lower()
                if "fwzy/index" not in cur_url and "login" not in cur_url:
                    break
        if auth_state.get("rejected") or not self._is_logged_in_page(page):
            return False
        cur_url = str(getattr(page, "url", "") or "").lower()
        left_guest_home = ("fwzy/index" not in cur_url) and ("login" not in cur_url)
        has_role_badge = (
            page.locator("text=当事人").count() > 0
            or page.locator("text=律师").count() > 0
            or page.locator("text=代理人").count() > 0
        )
        return bool(left_guest_home or auth_state.get("verified_api") or has_role_badge)

    authenticate_with_password_and_telegram_captcha = channel_login.login

    def _quick_login(self, run):
        import ai_page_helper as aph
        import captcha_solver
        page = run.page
        # The shared native probe already checked the portal and rejected guest shells.
        if run.visit(self.login_url, 2500):
            return "persistent_profile"
        pwd_tab = page.get_by_text("密码登录")
        if pwd_tab.count() > 0 and pwd_tab.first.is_visible():
            pwd_tab.first.click()
            page.wait_for_timeout(800)
        inputs = page.locator("input.uni-input-input:visible")
        for _ in range(20):
            if inputs.count() >= 3:
                break
            if self._is_logged_in_page(page):
                return "persistent_profile"
            page.wait_for_timeout(500)
        if inputs.count() >= 3:
            acc_loc, pwd_loc = inputs.nth(0), inputs.nth(1)
        else:
            acc_loc, _ = aph.smart_locate(
                page,
                channel=self.channel_id,
                field_key="court_login_account",
                description="人民法院在线服务账号/手机号/身份证号输入框",
                selectors=["input[placeholder*='手机']:visible", "input[placeholder*='证件']:visible"],
            )
            pwd_loc, _ = aph.smart_locate(
                page,
                channel=self.channel_id,
                field_key="court_login_password",
                description="人民法院在线服务登录密码输入框",
                selectors=["input[type='password']:visible", "input[placeholder*='密码']:visible"],
            )
        run.password(acc_loc, pwd_loc)
        hint = inputs.nth(2) if inputs.count() >= 3 else None
        image = aph.find_nearby_captcha_image(page, hint, trigger_focus=False)
        run.picture(inputs.nth(2), image, captcha_solver.COURT_ONLINE_SPEC)
        run.click(page.get_by_text("登录", exact=True).last, "password")
        run.wait(24, 500)
        page.wait_for_timeout(1200)
        return "password"

    def check_session(self) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="playwright_missing",
                note="当前环境未安装 Playwright，无法探测人民法院在线服务会话",
            )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self.sessions.restore_browser(ctx, self.channel_id)
                auth_state = {"rejected": False, "verified_api": False}

                def _watch_check_resp(resp: Any) -> None:
                    r_url = str(getattr(resp, "url", "") or "")
                    if "zxfw.court.gov.cn/yzw/" not in r_url:
                        return
                    status = int(getattr(resp, "status", 200) or 200)
                    if status in (401, 403):
                        auth_state["rejected"] = True
                        return
                    try:
                        body = resp.json()
                    except Exception:
                        return
                    if self._is_auth_rejected_body(body):
                        auth_state["rejected"] = True
                    elif status == 200 and isinstance(body, dict) and body.get("code") in (200, 0, 1, "200", "0", "1"):
                        auth_state["verified_api"] = True

                try:
                    page.on("response", _watch_check_resp)
                except Exception:
                    pass

                resp = page.goto(self.portal_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                logged_in = self._verify_live_session(page, auth_state)
                if logged_in:
                    try:
                        self.sessions.persist_authenticated_context(self.channel_id, ctx, page)
                    except Exception:
                        pass
                    return self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_OK",
                        auth_method="persistent_profile",
                        note="人民法院在线服务持久化会话有效",
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.channel_id,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "note": "人民法院在线服务网站暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }
                qr_shot = self.sessions.artifact_path(self.channel_id, "qr_login")
                page.screenshot(path=str(qr_shot), full_page=False)
                meta = self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="qr_or_1a_takeover",
                    note="需要微信/小程序扫码实名登录或 1A 接管过码（绝不绕过人机校验）",
                )
                meta["screenshot"] = str(qr_shot)
                meta["sms_relay_ready"] = sr.is_sms_relay_configured()
                return meta
            finally:
                ctx.close()

    @staticmethod
    def _default_court_agent_goal(payload: dict[str, Any], court_name: str, case_summary: str) -> str:
        case_no = str(payload.get("case_no") or "").strip()
        first_cno = str(payload.get("first_instance_case_no") or case_no).strip()
        raw_ft = str(payload.get("filing_type") or "").strip()
        combined = f"{case_summary} {raw_ft}"
        if "阅卷" in combined:
            cno_hint = f"案号「{case_no}」（可在下拉弹窗「搜索关键词」框输入案号检索并点击选中）" if case_no else f"「{court_name}」对应案号"
            return (
                f"在人民法院在线服务点击左侧菜单「在线阅卷」（进入「阅卷申请」页），"
                f"点击「案号」下拉框选择{cno_hint}，点击「申请用途」下拉框选择匹配用途（如「用于诉讼」），"
                f"填写「需查阅内容」（全案卷宗材料）与「其他说明」，保持阅卷方式为「线上」，"
                f"在「身份证明材料」上传框上传本人身份证明材料（{case_summary[:80]}），"
                "推进至「提交」按钮完成提交并等待平台提交成功/阅卷申请记录回执。"
            )
        is_filing_or_appeal = bool(
            payload.get("first_instance_case_no")
            or any(kw in combined for kw in ("上诉", "立案", "起诉", "再审", "执行立案"))
        )
        if case_no and not is_filing_or_appeal:
            return (
                f"在人民法院在线服务进入左侧「我的案件」，在案件列表中定位案号「{case_no}」（{court_name}，若首屏未见可向下滚动或搜索）并点击该案卡片对应的「事项申请」；"
                f"若弹出「未发送送达地址确认书」提示框则点击「OK」，在送达地址确认书浮层选择已有送达地址并勾选电子送达方式后点击「确认生成」；"
                f"进入案件空间事项申请页后，在「选择申请类型」中选择匹配类型（如「诉费减免缓」「人民法院调查取证」或「材料提交」），填写必填申请信息并上传诉讼材料（{case_summary[:80]}），推进至最终提交并等待平台提交成功/待法院审核回执。"
            )
        filing_type = str(raw_ft or ("行政二审" if "上诉" in case_summary and "行" in (first_cno + case_summary) else "民事二审" if "上诉" in case_summary else "")).strip()
        cno_part = f"（关联案号：{first_cno}）" if first_cno else ""
        type_part = f"「{filing_type}」" if filing_type else ""
        return (
            f"在人民法院在线服务进入「我的立案」，查找目标法院「{court_name}」且参与人/案号匹配本案{cno_part}（{case_summary[:48]}）的「待提交」{type_part}草稿"
            f"（若已有草稿属于其他案号/不同被上诉人则绝不误点编辑，应从左侧「在线立案」进入对应类型新建本案独立草稿，且同一案号绝不重复建多份草稿）；"
            f"核对并补齐必传诉讼材料与送达地址确认书、当事人及案件信息（{case_summary[:80]}），"
            "推进至「预览和提交」页完成最终提交并等待平台提交成功/待法院审核回执。"
        )

    def _run_live_court_prefill(self, payload: dict[str, Any]) -> str:
        """Run Muse WebAgentRunner up to pre_submit_pause (allow_final_submit=False) and return screenshot path."""
        import shutil
        import auth_challenge as ac
        import trusted_files as tfiles
        import web_agent_runner as war
        from playwright.sync_api import sync_playwright

        meta = self._ensure_live_auth_for_ops()
        if meta.get("status") != "AUTH_OK":
            raise AdapterError(f"人民法院在线服务会话未就绪（{meta.get('status')}），请先登录后再实时预填")
        send_photo = None
        send_text = None
        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_tok and tg_cid:
            try:
                import tg_client as _tg

                send_photo = lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap)
                send_text = lambda m: _tg.tg_send_text(tg_tok, tg_cid, m)
            except Exception:
                send_photo, send_text = None, None
        runner = war.WebAgentRunner(
            session_mgr=self.sessions,
            channel=self.channel_id,
            artifact_dir=self.sessions.artifacts_dir,
            challenge_store=ac.AuthChallengeStore(),
            notify_photo_fn=send_photo,
            notify_text_fn=send_text,
        )
        target_url = str(payload.get("portal_url") or self.portal_url)
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                user_agent=DEFAULT_UA,
                viewport={"width": 1440, "height": 1100},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(30000)
                self.sessions.restore_browser(ctx, self.channel_id)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1800)
                res = runner.run(
                    page,
                    goal=str(payload.get("agent_goal") or ""),
                    portal_url=target_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=False,
                    max_steps=int(payload.get("max_steps") or 30),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
            finally:
                ctx.close()
        if not (res.get("ok") and str(res.get("status") or "") in {"PRE_SUBMIT_READY", "PRE_SUBMIT_PAUSE"}):
            reason = str(
                res.get("api_message")
                or res.get("note")
                or res.get("reason")
                or res.get("status")
                or "未到达提交前确认环节"
            ).strip()
            raise AdapterError(f"法院平台实时预填未到达提交确认页（{reason[:140]}），未生成待批确认卡")
        raw_shot = str(
            res.get("prefill_screenshot")
            or res.get("preview_screenshot")
            or res.get("receipt_screenshot")
            or res.get("screenshot")
            or ""
        ).strip()
        if not raw_shot or not Path(raw_shot).is_file():
            return ""
        out_dir = Path(os.environ.get("ADVISOR_OUTBOUND_DIR", str(tfiles.workspace_dir() / "outbound"))).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"court_online_prefill_preview_{int(time.time())}.png"
        shutil.copyfile(raw_shot, dest)
        return str(dest)

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate judicial filing materials via gate_check and optionally prefill via Muse WebAgentRunner."""
        court_name = str(payload.get("court_name") or "").strip()
        case_summary = str(payload.get("summary") or "").strip()
        call_brief = str(payload.get("call_brief_card") or "").strip()
        if not court_name:
            raise AdapterError("人民法院在线服务预填失败：缺少目标法院名称 court_name")
        if court_name.endswith("人民法庭") and "人民法院" not in court_name:
            raise AdapterError(
                f"人民法院在线服务预填失败：court_name「{court_name}」为派出人民法庭而非独立法院主体，请填写所属人民法院全称"
            )
        if not case_summary:
            raise AdapterError("人民法院在线服务预填失败：缺少核心诉求摘要 summary")
        tribunal_Check_texts = [case_summary] + [
            str(v) for v in ((payload.get("field_values") or {}).values()) if isinstance(v, str)
        ]
        for txt_item in tribunal_Check_texts:
            m_trib = re.search(r"(?:恳请|请求|申请|呈请|提请)([\u4e00-\u9fff]{2,12}人民法庭)", txt_item)
            if m_trib:
                raise AdapterError(
                    f"人民法院在线服务预填失败：申请摘要或说明中将派出法庭「{m_trib.group(1)}」误作受案法院称呼，"
                    f"请统一使用法定受案法院全称「{court_name}」或「贵院」"
                )

        payload = dict(payload)
        if not payload.get("prefill_spec_json") and not str(payload.get("agent_goal") or "").strip():
            payload["agent_goal"] = self._default_court_agent_goal(payload, court_name, case_summary)
        if not payload.get("upload_map"):
            docs_l = [str(p) for p in (payload.get("docs") or []) if str(p).strip()]
            atts_l = [str(p) for p in (payload.get("attachments") or []) if str(p).strip()]
            umap_auto: dict[str, list[str]] = {}
            if docs_l:
                umap_auto["main_pleading"] = docs_l
            if atts_l:
                umap_auto["supporting_materials"] = atts_l
            if umap_auto:
                payload["upload_map"] = umap_auto

        gate_report = self._run_gate_check(payload)
        if not gate_report["passed"]:
            raise AdapterError("司法硬门禁拦截，拒绝生成法院提交待批单：\n- " + "\n- ".join(gate_report["errors"]))

        preview_shot = str(payload.get("preview_screenshot") or "").strip()
        if payload.get("live_prefill") and not preview_shot:
            preview_shot = self._run_live_court_prefill(payload)

        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"人民法院在线服务 → {court_name}",
            summary=case_summary,
            payload=payload,
            gate_report=gate_report,
            preview_screenshot=preview_shot,
            call_brief_card=call_brief,
        )
        return aps.prepared_result(record)

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        """Submit court filing ONLY after verified approval; never auto-retry on uncertainty."""
        rec = execution_record(self.approvals.claim_for_commit, approval_id)
        payload = rec["payload"]
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=payload)
            elif payload.get("prefill_spec_json"):
                receipt = self._commit_via_prefill_spec(rec, payload)
            else:
                receipt = self._commit_live_court_submission(payload)
        except PreSubmissionError as exc:
            # Only pre-submit guards (missing spec / unauthenticated session) release the commit lock.
            self.approvals.release_commit_claim(approval_id, reason=str(exc))
            raise
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"法院平台提交过程中断或超时，结果待人工登录核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "提交结果未获平台明确回执，已锁定防止重复立案，请先登录人民法院在线服务核查“我的案件”。",
            }

        if isinstance(receipt, dict) and receipt.get("status") == "NEEDS_USER_INPUT":
            detail = str(receipt.get("note") or "提交前网站校验未通过或弹出待确认选项（确认尚未提交）")
            self.approvals.mark_needs_input(approval_id, detail, receipt=receipt)
            return {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "approval_id": approval_id,
                "detail": detail,
                "receipt": receipt,
            }

        if not adapter_receipt(receipt, submit_fn):
            detail = str((receipt or {}).get("note") or f"未检测到明确提交成功回执文案：{receipt}")
            self.approvals.mark_unknown(
                approval_id,
                detail,
                receipt=receipt if isinstance(receipt, dict) else None,
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "页面未出现明确的提交成功/受理编号提示，已按防重红线记为待核实，请人工确认。",
                "receipt": receipt if isinstance(receipt, dict) else {},
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}

    def _commit_via_prefill_spec(self, rec: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        """Run the bound prefill spec through the shared ApprovalStore-gated submitter."""
        import json as _json

        import auth_challenge as ac
        import session_manager as sm

        spec_path = Path(str(payload.get("prefill_spec_json"))).expanduser()
        if not spec_path.is_file():
            raise PreSubmissionError(f"预填 spec 不存在：{spec_path}")
        meta = self._ensure_live_auth_for_ops()
        if meta.get("status") != "AUTH_OK":
            raise PreSubmissionError(f"人民法院在线服务会话未就绪（{meta.get('status')}），请先完成登录验证后再提交")
        spec = _json.loads(spec_path.read_text(encoding="utf-8"))
        send_photo = None
        send_text = None
        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_tok and tg_cid:
            try:
                import tg_client as _tg

                send_photo = lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap)
                send_text = lambda m: _tg.tg_send_text(tg_tok, tg_cid, m)
            except Exception:
                send_photo, send_text = None, None
        res = sm.run_prefill_auto_submit(
            session_mgr=self.sessions,
            spec=spec,
            approval_verified=True,
            notify_photo_fn=send_photo,
            notify_text_fn=send_text,
            challenge_store=ac.AuthChallengeStore(),
        )
        if confirmed_execution(res, spec):
            raw_completed = str(res.get("completed_by") or "").strip()
            clean_receipt = execution_receipt(res)
            return {
                "confirmed": True,
                "receipt_no": clean_receipt,
                "completed_by": raw_completed,
                "status": res.get("status"),
                "screenshot": str(res.get("receipt_screenshot") or ""),
                "receipt_screenshot": str(res.get("receipt_screenshot") or ""),
            }
        return {
            "confirmed": False,
            "status": str(res.get("status") or "SUBMISSION_UNKNOWN"),
            "note": str(res.get("note") or "预填直提未取得明确回执"),
            "modal_text": str(res.get("modal_text") or "")[:200],
            "screenshot": str(res.get("receipt_screenshot") or ""),
            "receipt_screenshot": str(res.get("receipt_screenshot") or ""),
            "not_submitted": res.get("status") == "NEEDS_USER_INPUT",
        }

    def _commit_live_court_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Live browser submission hook supporting goal-driven visual WebAgentRunner."""
        meta = self._ensure_live_auth_for_ops()
        if meta.get("status") != "AUTH_OK":
            raise PreSubmissionError(f"人民法院在线服务会话未就绪（{meta.get('status')}），请先完成登录验证后再提交")
        agent_goal = str(payload.get("agent_goal") or "").strip()
        if not agent_goal:
            raise PreSubmissionError(
                "实时网页表单提交需要 prefill_spec_json 或 agent_goal；"
                "请先在会话中绑定预填草稿或提供 agent_goal 交由视觉 WebAgentRunner 执行。"
            )
        agent_goal = re.sub(
            r"[，,；;。]*\s*(?:严格)?(?:停在|推进至)?最终提交按钮前(?:暂停|并截取[^。；]*?)?(?:（未获授权[^）]*）)?",
            "",
            agent_goal,
        ).strip(" ，,；;。")
        if "完成最终提交" not in agent_goal and "点击最终提交" not in agent_goal:
            agent_goal = f"{agent_goal}；已获委托人确认授权，核对已填内容与附件无误后点击最终提交按钮并等待提交成功回执。"
        import auth_challenge as ac
        import web_agent_runner as war
        from playwright.sync_api import sync_playwright

        send_photo = None
        send_text = None
        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_tok and tg_cid:
            try:
                import tg_client as _tg

                send_photo = lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap)
                send_text = lambda m: _tg.tg_send_text(tg_tok, tg_cid, m)
            except Exception:
                send_photo, send_text = None, None
        runner = war.WebAgentRunner(
            session_mgr=self.sessions, channel=self.channel_id,
            artifact_dir=self.sessions.artifacts_dir,
            challenge_store=ac.AuthChallengeStore(),
            notify_photo_fn=send_photo,
            notify_text_fn=send_text,
        )
        target_url = str(payload.get("portal_url") or self.portal_url)
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                user_agent=DEFAULT_UA,
                viewport={"width": 1440, "height": 1100},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(30000)
                self.sessions.restore_browser(ctx, self.channel_id)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1800)
                result = runner.run(
                    page,
                    goal=agent_goal,
                    portal_url=target_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=True,
                    approval_id=str(payload.get("_approval_id") or "verified_court_commit"),
                    max_steps=int(payload.get("max_steps") or 30),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
                return checked_execution({"channel": self.channel_id}, result)
            finally:
                ctx.close()


