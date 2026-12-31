"""Regression checks for login, delivery, migration and evening queue handling."""
from contextlib import nullcontext, redirect_stdout, suppress
import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import advisor_ops as ops
import approval_delivery as delivery
import approval_store as aps
import business_content
import channel_adapters as ca
import login_sites
import petition_queue as queue
import portal_login
import telegram_agy_bridge as bridge
from trusted_boundary_checks import make_record, rejected


def cli(*args):
    output = io.StringIO()
    with patch.object(sys, "argv", ["advisor_ops", *args]), redirect_stdout(output):
        result = ops.main()
    return result, output.getvalue()


def check_migration(root, check):
    store = aps.ApprovalStore(root / "migration")
    upload = root / "missing.txt"
    upload.touch()
    bad = make_record(store, {"upload_map": {"附件": [str(upload)]}})
    bad.pop("payload_hash_version")
    store._write(bad)
    good = make_record(store, {})
    store.mark_card_for_resend(good["approval_id"])
    upload.unlink()
    cards = []
    delivery.resend_legacy_cards(store, cards.append)
    changed = store.get(bad["approval_id"])
    check("PR1 缺件的旧单标记重新准备，同次启动仍发有效卡",
          changed["status"] == "REVISION_REQUESTED" and "重新准备" in changed["revision_note"]
          and any(good["confirm_code"] in card for card in cards))


def check_sichuan(root, check):
    adapter = ca.PetitionAdapter(region="sichuan")
    with patch.object(adapter, "check_session", return_value={"status": "AUTH_REQUIRED"}), \
         patch.object(portal_login, "smart_login_url", return_value={"status": "AUTH_REQUIRED"}) as general, \
         patch.object(ops.ca, "get_adapter", return_value=adapter):
        result, _ = cli("login", "--channel", "petition", "--region", "sichuan")
    site = login_sites.LoginSite(*general.call_args.args, ((), (), ()), {"PETITION_USER": "sample"}, None)
    check("PR2 Regional login does not transfer unbound credentials",
          result == 2 and not any(site.values[:2]) and general.call_args.args[0] == adapter.session_key)


@patch.object(login_sites.permissions, "granted", lambda value, account="": bool(login_sites.configured(value)))
def check_aliases(root, check):
    cases = [("womail", "https://mail.wo.cn"), ("court_online", "https://zxfw.court.gov.cn"),
             ("12315", "https://www.12315.cn"), ("12309", "https://www.12309.gov.cn"),
             ("sz_medicare", "https://tyrz.gd.gov.cn")]
    passed = True
    for channel, url in cases:
        for suffix in ("PWD", "PASSWORD"):
            names = [f"{channel.upper()}_{key}" for key in ("USER", suffix, "PHONE")]
            env = dict(zip(names, ("sample-account", "sample-password", "sample-phone")))
            for flags in (([], [], []), tuple([key] for key in names)):
                site = login_sites.LoginSite(channel, url, flags, env, Mock())
                passed &= site.values == tuple(env.values())
    site = login_sites.LoginSite("womail", cases[0][1], ([], ["COURT_ONLINE_PASSWORD"], []),
                                {"COURT_ONLINE_PASSWORD": "other"}, Mock())
    check("PR3 同站点账号密码手机号别名支持默认和显式选择", passed and not site.values[1])


def typing_fixture(active_url, is_input):
    events = []
    page = Mock(url="https://mail.wo.cn/login")
    placeholder = Mock()
    real = Mock(visible=False)
    real.owner_frame.return_value = Mock(url=active_url)
    real.evaluate.side_effect = lambda script: real.visible and is_input
    placeholder.owner_frame.return_value = page
    def click():
        real.visible = True
        events.append("click")
    placeholder.click.side_effect = click
    placeholder.fill.side_effect = lambda value: events.append("fill placeholder")
    placeholder.evaluate_handle.return_value.as_element.side_effect = lambda: real if real.visible else placeholder
    page.keyboard.press.side_effect = events.append
    page.keyboard.type.side_effect = lambda value, delay: events.append((value, delay, real.visible))
    page.wait_for_timeout.side_effect = events.append
    locator = Mock()
    locator.element_handle.return_value = placeholder
    return page, locator, events


def womail_login_trace(root):
    page, placeholder, events = typing_fixture("https://mail.wo.cn/", True)
    page.url = "https://mail.wo.cn/#normalForm"
    user = Mock()
    user.element_handle.return_value.owner_frame.return_value = page
    user.element_handle.return_value.fill.side_effect = lambda value: events.append(("user", value))
    user.count.return_value = placeholder.count.return_value = 1
    other = Mock()
    other.count.return_value = 0
    def locate(selector):
        if "#fakePassword" in selector:
            return SimpleNamespace(first=placeholder)
        return SimpleNamespace(first=user if "input#uid" in selector else other)
    page.locator.side_effect = locate
    # Stop at the agreement step, just after the two credential fields.
    page.evaluate.side_effect = StopIteration
    adapter = ca.WoMailAdapter(session_mgr=ops.sm.SessionManager(root / "typing"))
    with patch.object(adapter.sessions, "open_persistent_context", return_value=nullcontext((Mock(), page, ""))), \
            patch.object(adapter, "_check_webmail_session", return_value={"status": "AUTH_REQUIRED"}), \
            patch.object(adapter, "_is_logged_in_page", return_value=False), \
            patch.object(portal_login, "_run_site", return_value={"status": "AUTH_REQUIRED"}):
        adapter.authenticate_with_password(account="account", password="sample", allow_human_fallback=False)
    return events


def check_typing(root, check):
    events = womail_login_trace(root)
    trace = [2000, ("user", "account"), "click", 200, "Control+A", "Backspace", ("sample", 10, True)]
    safe = True
    for url, is_input in (("https://other.invalid", True), ("https://mail.wo.cn", False)):
        bad, target, stop = typing_fixture(url, is_input)
        try:
            login_sites.fill_builtin("womail", bad, target, "sample", "pwd", typing_delay=10)
            safe = False
        except ValueError:
            safe &= stop == ["click"]
    check("PR4 沃邮箱点占位框后在真实密码框按原顺序清空并输入", safe and events == trace)


def check_resume(root, check):
    requested, profile = "example", "manual_sample"
    url = "https://unlisted.invalid/Login"
    bridge.save_post_login_resume(f"web:{requested}|{url}", "查询办理进度")
    with patch.object(portal_login, "smart_login_url", return_value={"ok": True, "channel": profile}):
        cli("web-login", "--channel", requested, "--url", url.lower())
        wrong_url = bridge.consume_ready_post_login_resume()
        cli("web-login", "--channel", "another", "--url", url)
        wrong_site = bridge.consume_ready_post_login_resume()
        cli("web-login", "--channel", requested, "--url", url)
        ready = bridge.consume_ready_post_login_resume() or {}
    check("PR5 网页扫码按原渠道和网址续跑并使用独立会话", wrong_url is None and wrong_site is None
          and ready.get("profile") == profile and ready.get("user_prompt") == "查询办理进度")


def check_directories(root, check):
    outside = root / "outside-cases"
    ws = root / "workspace"
    cursor = outside / "watch" / "cursor.json"
    outbound = outside / "out"
    cache = cursor.parent / "court_deliveries_cache"
    for directory in (outbound, cache):
        directory.mkdir(parents=True)
    good = [outbound / "out.txt", cache / "signed.pdf"]
    for path in [*good, cursor]:
        path.write_bytes(b"sample")
    link = cache / "linked.pdf"
    link.symlink_to(cursor)
    with patch.dict(os.environ, {"COURT_WATCH_CURSOR_FILE": str(cursor), "ADVISOR_OUTBOUND_DIR": str(outbound),
                                 "LEGAL_CASES_DIR": str(ws / "cases")}):
        store = aps.ApprovalStore(root / "directories")
        results = []
        for path in [*good, cursor, link]:
            _, files, *_ = bridge.extract_and_strip_directives(f"[SEND_FILE: {path}]", ws)
            results.append((files == [path], not rejected(lambda: make_record(store, {"attachments": [str(path)]}))))
    check("PR6 签收缓存和独立发件箱可发送及预填，相邻文件与链接被拒",
          results == [(True, True)] * 2 + [(False, False)] * 2)


def check_ledger(root, check):
    directory = root / "private-ledger"
    directory.mkdir()
    ledger, other = directory / "ledger.md", directory / "other.md"
    for path in (ledger, other):
        path.touch()
    rec = {"channel": "petition", "summary": "示例"}
    with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(root / "cases"), "LEGAL_LEDGER_PATH": str(ledger)}):
        saved = ca.append_receipt_to_ledger(rec, {"receipt_no": "sample"})
        blocked = not ca.append_receipt_to_ledger(rec, {}, ledger_path=other)
        row = ledger.read_text()
        ledger.unlink()
        ledger.symlink_to(other)
        blocked &= not ca.append_receipt_to_ledger(rec, {})
    cases = root / "ledger-cases"
    cases.mkdir()
    alias = root / "ledger-alias"
    alias.symlink_to(cases)
    target = cases / "designated.md"
    target.touch()
    with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(alias), "LEGAL_LEDGER_PATH": str(target)}):
        saved &= ca.append_receipt_to_ledger(rec, {}, ledger_path=alias / target.name)
    check("PR7 外置台账仅指定文件能追加回执与期限", saved and "sample" in row and "下次查看" in row and "截止" not in row
          and blocked and not other.read_bytes())


def check_screenshot(root, check):
    store = aps.ApprovalStore(root / "screenshot")
    preview, document = root / "preview.png", root / "reviewed.txt"
    for path in (preview, document):
        path.write_bytes(b"reviewed")
    payload = {"to": ["sample@example.invalid"], "body": "sample", "preview_screenshot": str(preview),
               "attachments": [str(document)]}
    rec = make_record(store, payload, preview_screenshot=str(preview))
    photo = Mock()
    delivery.send_worker_cards([rec["approval_id"]], store, "1", Mock(), Mock(), photo, Mock())
    store.approve(rec["approval_id"], confirm_code=rec["confirm_code"])
    preview.unlink()
    sender = Mock(return_value={"confirmed": True})
    ca.WoMailAdapter(approval_store=store).commit(rec["approval_id"], send_fn=sender)
    check("PR8 已交付的预览图删除后仍可提交已核验材料", photo.called and sender.called)


def check_preview_retry(root, check):
    store = aps.ApprovalStore(root / "retry")
    paths = [root / "first.txt", root / "second.txt"]
    for path in paths:
        path.touch()
    rec = make_record(store, {"docs": list(map(str, paths))})
    attempts, notes, cards = [], [], []
    def upload(path, caption):
        attempts.append(path.name)
        if len(attempts) == 1:
            raise OSError("offline")
    delivery.send_worker_cards([rec["approval_id"]], store, "1", lambda _, msg: notes.append(msg),
                               lambda _, p, c: upload(p, c), None, lambda _, msg, kb: cards.append(msg))
    first_pass = list(attempts)
    if first_pass == [p.name for p in paths]:
        for _ in range(2):
            delivery.resend_legacy_cards(aps.ApprovalStore(store.store_dir), notes.append, upload)
    check("PR9 单件预览上传失败仍发送后件与卡片，重启后仅补失败件", first_pass == [p.name for p in paths]
          and attempts == [paths[0].name, paths[1].name, paths[0].name] and len(cards) == 1
          and any(paths[0].name in msg for msg in notes))


def check_incidents(root, check):
    base = {"body": "示例", "target_organ": "示例单位"}
    def key(**changes):
        return business_content.business_key("petition", base | changes, "", "")
    variants = [{"occurred_date": "2026-01-02"}, {"address_detail": "乙地"}, {"city": "乙市"},
                {"district": "乙区"}, {"purpose": "举报"}, {"respondent_unit": "乙单位"},
                {"category_path": ["乙类"]}, {"allow_public": True}]
    check("PR10a 信访防重键包含提交的事发信息", all(key(**v) != key() for v in variants)
          and key(respondent="乙单位") == key(respondent_unit="乙单位")
          and key(purpose="举报") == key(purpose="揭发控告") and key(category_path=["党务政务", "政务服务"]) == key())


def check_queue(root, check):
    store = aps.ApprovalStore(root / "queue-store")
    qpath = root / "queue.json"
    now = dt.datetime.now(queue.ap.LEGAL_TZ).replace(hour=21)
    base = {"target_organ": "示例机关", "summary": "查询进度", "body": "示例", "occurred_date": "2026-01-01"}
    prior = make_record(store, base, "petition")
    store._write(dict(prior, status="SUBMITTED", committed_at=int(time.time()) - 86400,
                      business_key=prior["business_key"].partition(":")[0]))
    for date in ("2026-01-01", "2026-01-02"):
        queue.enqueue_petition(region="guangdong", target_organ=base["target_organ"], summary=base["summary"],
                               payload=dict(base, occurred_date=date), queue_path=qpath)
    adapter = Mock()
    adapter.prepare.side_effect = lambda payload: make_record(store, payload, "petition")
    adapter.commit.side_effect = lambda aid: store.mark_submitted(aid, {"receipt_no": "sample"}) | {"ok": True}
    notices = []
    policy = {"enabled": True, "trial_until": now.date().isoformat(), "actions": ["evening_petition_dispatch"],
              "channels": ["petition"], "max_per_day": 1}
    queue._dispatch_prepared(store=store, queue_path=qpath, notify_state_path=root / "digest.json",
                                 policy=policy, now=now, adapter_factory=lambda _: adapter, notify_fn=notices.append)
    items = queue.list_queue(queue_path=qpath)
    check("PR10b 重复项转待核对并通知委托人，同次投放下一件", [x["status"] for x in items] == ["NEEDS_REVIEW", "DISPATCHED"]
          and adapter.commit.call_count == 1 and any("重复" in text for text in notices))


def check_takeover(root, check):
    spec = root / "form.json"
    spec.write_text("{}")
    with patch.object(ops.sm, "run_prefill_takeover", return_value={"ok": True}) as run_window:
        rc, output = cli("prefill-takeover", "--spec-json", str(spec))
    check("PR11 缺少委托人私聊时在打开预填窗口前返回", rc != 0 and not run_window.called and "Telegram" in output)


def check_drafts(root, check):
    path = str(root / "court_drafts_sample.png")
    adapter = Mock()
    adapter.cleanup_duplicate_drafts.return_value = {"ok": True, "status": "AUTH_OK", "screenshot": path,
                                                      "captcha": {"screenshot": "private.png"}}
    with patch.object(ops.ca, "CourtOnlineAdapter", return_value=adapter):
        rc, output = cli("court-drafts", "--action", "cleanup", "--dry-run")
    check("PR12 草稿预览保留截图并隐藏嵌套验证图", rc == 0 and path in output and "private.png" not in output)


CHECKS = (check_migration, check_sichuan, check_aliases, check_typing, check_resume, check_directories,
          check_ledger, check_screenshot, check_preview_retry, check_incidents, check_queue, check_takeover, check_drafts)


def run(root, check):
    root = root / "prereview"
    root.mkdir()
    with patch.dict(os.environ, {"HOME": str(root), "LEGAL_CASES_DIR": str(root),
                                 "POST_LOGIN_RESUME_FILE": str(root / "resume.json")}):
        for fn in CHECKS:
            fn(root, check)
