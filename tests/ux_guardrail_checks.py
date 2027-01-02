"""UX, silent-login guardrail, and closed-loop regression checks."""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def _check_chat_login_notifiers(check) -> None:
    import chat_login

    sent_texts: list[tuple[str, dict]] = []
    sent_photos: list[tuple] = []

    def fake_send(text, **kw):
        sent_texts.append((text, kw))
        return True

    def fake_photo(*args, **kw):
        sent_photos.append((args, kw))
        return True

    with patch.dict(os.environ, {"ADVISOR_AUTONOMOUS_MODE": "1", "CHAT_LOGIN": ""}):
        p_fn, t_fn = chat_login.notifiers(fake_photo, fake_send, login_only=True)
        p_fn("img.png")
        r1 = t_fn("请回复短信验证码", reply_markup={"inline_keyboard": []})
    silent_blocked = r1 is False and not sent_texts and not sent_photos

    sent_texts.clear()
    with patch.dict(os.environ, {"ADVISOR_AUTONOMOUS_MODE": "", "ADVISOR_SILENT_LOGIN": "", "CHAT_LOGIN": ""}):
        _, t_fn = chat_login.notifiers(fake_photo, fake_send, login_only=True)
        r_noise = t_fn("政务平台提示验证码不对，我先停下了。")
        r_card = t_fn("请完成短信核验", reply_markup={"inline_keyboard": [[{"text": "确认", "callback_data": "x"}]]})
        _, t_general = chat_login.notifiers(fake_photo, fake_send)
        r_approval = t_general("待批单：平台提示稍后再试，请确认是否提交。")
    mid_noise_blocked = r_noise is True and r_card is True and r_approval is True and len(sent_texts) == 2 and "待批单" in sent_texts[1][0]
    check("UX-P0-1 静默登录拦截无操作噪声并保留真实交互与非登录审批卡", silent_blocked and mid_noise_blocked, f"s={silent_blocked} n={mid_noise_blocked}")


def _check_broker_and_web_autonomous_guard(check) -> None:
    import broker_client
    import web_agent_runner as war

    received: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        sock_path = Path(td) / "broker.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)

        def serve():
            for _ in range(3):
                conn, _ = srv.accept()
                with conn:
                    received.append(json.loads(conn.makefile("rb").readline()))
                    conn.sendall(broker_client.encode({"rc": 0, "stdout": "{}", "stderr": ""}))

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        try:
            with patch.dict(os.environ, {"ADVISOR_AUTONOMOUS_MODE": "1"}):
                broker_client.request(sock_path, "advisor_ops", ["login-takeover", "--channel", "gd_ysqgk", "--notify-telegram", "--allow-web-takeover"], timeout=5)
                broker_client.request(sock_path, "advisor_ops", ["web-agent", "--channel", "12315", "--notify-telegram"], timeout=5)
                broker_client.request(sock_path, "advisor_ops", ["portal-read", "--channel", "12315", "--notify-telegram"], timeout=5)
        finally:
            th.join(timeout=3)
            srv.close()

    broker_ok = (
        len(received) == 3
        and received[0]["argv"] == ["login", "--channel", "gd_ysqgk", "--background"]
        and "--notify-telegram" not in received[1]["argv"]
        and "--notify-telegram" not in received[2]["argv"]
    )
    asked_calls: list[str] = []
    runner = war.WebAgentRunner(
        session_mgr=SimpleNamespace(artifacts_dir=Path(tempfile.gettempdir())),
        channel="demo_portal",
        challenge_store=SimpleNamespace(),
        notify_text_fn=lambda msg: asked_calls.append(msg),
        env={"ADVISOR_AUTONOMOUS_MODE": "1"},
    )
    ok_live, ans_live = runner._ask_user_live(question="需要确认字段", options=["A", "B"], screenshot_path=Path(tempfile.gettempdir()) / "demo.png")
    check("UX-P0-2 后台自主模式剥离接管参数并禁止网页弹窗追问", broker_ok and not ok_live and ans_live == "" and not asked_calls, f"broker={received}")


def _check_silent_followup_schedule_and_header(check) -> None:
    import followup_runner as fr
    import followup_schedule as fs
    import followup_store as fstore
    import quiet_messages as quiet

    now = int(dt.datetime(2027, 1, 3, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp())
    flags_ok = (
        quiet.silent_autonomous({"silent": True, "goal": "普通目标"})
        and quiet.silent_autonomous({"goal": "以二级静默方式跟进平台公开申请答复"})
        and not quiet.silent_autonomous({"goal": "【新来件自动闭环】处理政务回复邮件"})
        and fs._due({"kind": "work", "source": "bot", "silent": True, "status": "active", "goal": "后台复核", "next_at": now - 10, "until": now + 3600}, now)
        and not fs._due({"kind": "work", "source": "bot", "status": "active", "goal": "普通内部事项", "next_at": now - 10, "until": now + 3600}, now)
    )
    submitted_headers: list[str] = []

    class FakePool:
        timeout_seconds = 300

        def try_submit(self, msg, **kwargs):
            submitted_headers.append(kwargs.get("header", ""))
            return {"accepted": True}

    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"FOLLOWUPS_FILE": str(Path(td) / "followups.json")}):
            with fstore.transaction() as data:
                rec = fstore.add(data, kind="work", goal="跟进示例制度公开申请20个工作日答复进展", at=now - 60, every_days=7, source="bot", silent=True, now=now - 120)
            claimed = fs.claim(now, 300, review=False)
            assert claimed is not None
            runner = fr.Runner(
                FakePool(), lambda *_a, **_k: True, lambda: {},
                {"workspace": Path(td), "model": "demo", "approval_store": None, "challenge_store": SimpleNamespace(get_active=lambda: None)},
                clock=lambda: now,
            )
            runner.submit(claimed, "demo", now)
            with fstore.transaction() as data:
                live = fstore.find(data, rec["number"])
                live["status"], live["question"] = "waiting_owner", "平台登录过期"
            runner.complete(claimed, "demo", 0, json.dumps({"response": "[LOGIN_BUTTON: gd_ysqgk]"}), "")
            no_btns = not fstore.find(fstore.read(), rec["number"]).get("login_buttons")
    check("UX-P0-3a 静默跟进可调度、注入SILENT_HEADER并屏蔽登录按钮注册", flags_ok and submitted_headers == [fr.SILENT_HEADER] and no_btns, f"h={len(submitted_headers)} nb={no_btns}")


def _check_silent_promotion_and_worker_buttons(check) -> None:
    import answer_promises
    import followup_store as fstore
    import parallel_worker_pool as pwp

    now = int(time.time())
    cn_tz = dt.timezone(dt.timedelta(hours=8))
    day_slot = dt.datetime.fromtimestamp(now, cn_tz).replace(hour=10, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
    slot_at = int(day_slot.timestamp())
    slot_until = int((day_slot + dt.timedelta(days=30)).timestamp())
    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"FOLLOWUPS_FILE": str(Path(td) / "followups.json")}):
            with fstore.transaction() as data:
                bot_rec = fstore.add(data, kind="work", goal="跟进定期巡检事项", at=slot_at, next="按约定查看或准备，把结果告诉本人。不向外提交、发送或付款。", every_days=3, until=slot_until, source="bot", now=now)
                owner_rec = fstore.add(data, kind="work", goal="定期跟进示例信息公开进度", at=slot_at, next="按约定查看或准备，把结果告诉本人。不向外提交、发送或付款。", every_days=7, until=slot_until, source="owner", now=now)
            answer_promises.persist([{"kind": "work", "goal": "跟进定期巡检事项", "at": fstore.local_time(slot_at)[:16], "every_days": 3, "until": fstore.local_time(slot_until)[:16]}], [bot_rec], authorized=True, allow_existing_recurring=True)
            answer_promises.persist([{"kind": "work", "goal": "定期跟进示例信息公开进度", "at": fstore.local_time(slot_at)[:16], "every_days": 7, "until": fstore.local_time(slot_until)[:16]}], [], authorized=True, allow_existing_recurring=True)
            promoted = fstore.find(fstore.read(), bot_rec["number"])
            owner_upd = fstore.find(fstore.read(), owner_rec["number"])
    promo_ok = promoted.get("source") == "owner" and promoted.get("silent") is True and owner_upd.get("silent") is True

    sent_cards: list[str] = []
    fake_br = SimpleNamespace(_login_channel_label=lambda _spec: "示例平台")
    pwp._send_login_buttons(fake_br, ["gd_ysqgk"], "123", lambda _c, t: sent_cards.append(t), lambda _c, t, _k: sent_cards.append(t), {"goal": "静默盯办事项", "silent": True})
    suppressed = not sent_cards
    with patch("followup_login.keyboard_with_notice_state", return_value=({"inline_keyboard": [[{"text": "去登录", "callback_data": "x"}]]}, False)):
        pwp._send_login_buttons(fake_br, ["gd_ysqgk"], "123", lambda _c, t: sent_cards.append(t), lambda _c, t, _k: sent_cards.append(t), {"goal": "【新来件自动闭环】核对示例答复书"})
    normal_ctx = len(sent_cards) == 1 and "「核对示例答复书」" in sent_cards[0]
    check("UX-P0-3b 静默跟进原地晋升并抑制静默登录卡、普通卡带事项标题", promo_ok and suppressed and normal_ctx, f"p={promo_ok} s={suppressed} c={sent_cards}")


def _check_portal_and_petition_copy(check) -> None:
    import muse_portal_reader as mpr
    import petition_queue as pq

    class FakeAuthReader:
        def fetch_and_extract(self, **_kw):
            return {"status": "AUTH_REQUIRED"}

    with tempfile.TemporaryDirectory() as td:
        rf = Path(td) / "resume.json"
        r_12315 = mpr.execute_closed_loop_portal_intake({"target_url": "https://www.12315.cn/cuser/portal/jbcase", "profile_key": "12315", "target_organ": "市场监管局"}, reader=FakeAuthReader(), resume_file=rf, today=dt.date(2027, 1, 2), env={})
        r_court = mpr.execute_closed_loop_portal_intake({"target_url": "https://zxfw.court.gov.cn/zxfw/", "profile_key": "court_online", "target_organ": "示例法院"}, reader=FakeAuthReader(), resume_file=rf, today=dt.date(2027, 1, 2), env={})
        r_gd = mpr.execute_closed_loop_portal_intake({"target_url": "https://ts.gdwsxf.gd.gov.cn/web/index", "profile_key": "petition_guangdong", "target_organ": "省信访局"}, reader=FakeAuthReader(), resume_file=rf, today=dt.date(2027, 1, 2), env={})
        r_silent = mpr.execute_closed_loop_portal_intake({"target_url": "https://ts.gdwsxf.gd.gov.cn/web/index", "profile_key": "petition_guangdong", "target_organ": "省信访局"}, reader=FakeAuthReader(), resume_file=rf, today=dt.date(2027, 1, 2), env={"ADVISOR_AUTONOMOUS_MODE": "1"})
    portal_ok = all((
        "粤信签" not in r_12315["advisor_card"],
        "完成一次平台登录" in r_12315["advisor_card"],
        "完成一次法院平台登录" in r_court["advisor_card"],
        "粤信签" in r_gd["advisor_card"],
        r_silent["reply_markup"] is None,
        "后台静默模式" in r_silent["advisor_card"],
    ))

    notes: list[str] = []
    pq._failed({"target_organ": "市信访局", "summary": "某事项办理进度核查", "consecutive_failures": 1}, dt.datetime(2027, 1, 2, 20, 30), "submit", "picture_code", lambda m: (notes.append(m), True)[1])
    tg_calls: list[tuple[str, dict | None]] = []
    with patch.object(pq, "_default_notify_telegram", side_effect=lambda msg, reply_markup=None: (tg_calls.append((msg, reply_markup)), True)[1]):
        pq._failed({"target_organ": "市信访局", "summary": "某事项办理进度核查", "region": "guangdong", "consecutive_failures": 1}, dt.datetime(2027, 1, 2, 20, 30), "login", "login", None)
    pq_ok = all((
        len(notes) == 1,
        "请帮我核对图片验证码" not in notes[0],
        "（某事项办理进度核查）" in notes[0],
        notes[0].count("。") == 1,
        len(tg_calls) == 1,
        bool(tg_calls[0][1]),
        tg_calls[0][1]["inline_keyboard"][0][0]["callback_data"] == "login:petition:guangdong",
    ))
    check("UX-P1-1/2 平台登录提示按站点区分且信访失败附主题与去登录按钮", portal_ok and pq_ok, f"portal={portal_ok} pq={pq_ok}")


def _check_parallel_pool_guardrails(check) -> None:
    import parallel_worker_pool as pwp

    blocked = any(
        pwp.can_dispatch_in_parallel({"text": s}, state={})
        for s in ("我们的云盘", "不止哦，你看看人民法院平台里面的数据", "除了你说的那两个实体案件都是驳回", "为什么没有呢")
    )
    allowed = pwp.can_dispatch_in_parallel({"text": "帮我查一下示例市12315投诉进度"}, state={})
    interim = pwp.own_reply(0, json.dumps({"response": "正在查收平台附件，完成后继续处理。"})) == "[SILENT]"
    status = pwp.own_reply(0, "正在审理中。") == "正在审理中。"

    pool = pwp.ParallelWorkerPool(max_workers=1)
    fallback_msgs: list[str] = []
    doc_captions: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        (ws / "outbound").mkdir()
        sample_pdf = ws / "outbound" / "demo.pdf"
        sample_pdf.write_bytes(b"%PDF-1.4\n")
        common = dict(followup=None, owner=True, recent=True, chat_id="1", workspace=ws, send_photo_fn=None, send_card_fn=None, approval_store=None, challenge_store=None, proactive_context_file=None)
        pool._deliver_reply("", orig_question="查一下示例市司法局政府信息公开申请进展", send_text_fn=lambda _c, t: fallback_msgs.append(t), send_doc_fn=None, **common)
        pool._deliver_reply(f"[SEND_FILE: {sample_pdf}]", orig_question="把示例市法院行政裁定书发给我", send_text_fn=lambda _c, _t: None, send_doc_fn=lambda _c, _p, cap: doc_captions.append(cap), **common)
    ok = not blocked and allowed and interim and status and len(fallback_msgs) == 1 and "关于「" in fallback_msgs[0] and len(doc_captions) == 1 and "相关附件" in doc_captions[0]
    check("UX-P1-3 并行防失忆续问、剥离过程播报、兜底带事项与附件自动配说明", ok, f"fb={fallback_msgs} cap={doc_captions}")


def _check_continuation_and_nudge_context(check) -> None:
    import chat_login
    import followup_login
    import followup_runner as fr
    import followup_store as fstore
    import turn_guard

    cont = chat_login.continuation({"channel": "12315", "region": "", "user_prompt": "查示例市市场监管局投诉进度"}, "1")
    cont_site, cont_qual = turn_guard.extract_continuation_context(cont["text"])
    cont_ok = "（）" not in cont["text"] and "12315" in cont["text"] and bool(cont_site) and "市场监管局" in cont_qual

    deferred_msgs: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"ADVISOR_PRIVATE_DIR": td}):
            chat_login.deferred("gd_ysqgk", "提交示例市司法局政府信息公开申请", "1", lambda _c, m: deferred_msgs.append(m), lambda _c, m, _kb: deferred_msgs.append(m))
    deferred_ok = len(deferred_msgs) == 1 and "关于「" in deferred_msgs[0] and "登好后我接着办" in deferred_msgs[0]

    nudge_sent: list[tuple[str, object]] = []
    now = int(dt.datetime(2027, 1, 3, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp())
    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"FOLLOWUPS_FILE": str(Path(td) / "f.json")}):
            with fstore.transaction() as data:
                created = now - 5 * 86400
                rec = fstore.add(data, kind="work", goal="核对示例公开答复", at=created + 3600, now=created)
                rec["status"], rec["question"], rec["pending_notices"], rec["updated_at"] = "waiting_owner", "请先登录后核对答复书。", [], now - 4 * 86400
                followup_login.register_on_record(rec, "gd_ysqgk", on_notice=True)
            fr.announce(rec, now, lambda txt, kb=None: (nudge_sent.append((txt, kb)), True)[1])
    nudge_ok = len(nudge_sent) == 1 and "「核对示例公开答复」" in nudge_sent[0][0] and bool(nudge_sent[0][1])
    check("UX-P1-4a 续跑去空括号且可解析、延迟登录带事项、3天追问保留标题与按钮", cont_ok and deferred_ok and nudge_ok, f"c={cont_ok} d={deferred_msgs} n={nudge_ok}")


def _check_waiting_receipts_sms_and_watch_mute(check) -> None:
    import performance_duties as pd
    import quiet_messages as quiet
    import sms_daily_advisor as sms
    import waiting_requests as wr
    import watch_polling as wp

    subj = wr.subject_of({"text": "帮我看一下2026年第123号行政裁定进度"})
    case_obj = {
        "case_id": "demo-case-1",
        "title": "示例合同纠纷案",
        "court_services": {"svc1": {"analysis": {"performance": [{"receivable": True, "end_date": "2027-01-01", "amount": "5000", "conditional": False}]}}},
    }
    receipt_rows = list(pd.receipts(case_obj, {}, dt.date(2027, 1, 2)))
    receipt_ok = len(receipt_rows) == 1 and "「示例合同纠纷案」中，" in receipt_rows[0]["summary"] and quiet.valid(receipt_rows[0]["summary"])

    fb_items = sms._l1_fallback_items([{"sender": "10690000", "text": "您提交的信访事项已出具处理意见书，请及时登录平台查看答复内容。", "received_at": "2027-01-02"}])
    sms_ok = len(fb_items) == 1 and "30 日" in fb_items[0]["advice"]

    with patch.dict(os.environ, {"WATCH_AUTH_REMIND_MODE": "silent", "PETITION_AUTH_REMIND_MODE": "", "WOMAIL_AUTH_REMIND_MODE": "jit"}):
        wp_ok = wp._muted("petition") is True and wp._muted("womail") is False
    check("UX-P1-4b/P2 等待事项提案号、款项含案名、短信建议具体化及全局静默开关", bool(subj) and "行政裁定" in subj and receipt_ok and sms_ok and wp_ok, f"subj={subj!r} rcpt={receipt_rows} wp={wp_ok}")


def _check_natural_progress_copy(check) -> None:
    import parallel_worker_pool as pwp
    import telegram_agy_bridge as br
    import turn_guard as tg

    chatty = "旧的没有了，系统关了，就汇总下一共多少案件，一二审再审检察院属于同一个的报一个"
    q_chatty = tg.extract_task_qualifier(chatty)
    st_chatty = br._infer_initial_stage_from_prompt(chatty)
    q_region = tg.extract_task_qualifier("省里和市里的案件分开算一下")
    st_region = br._infer_initial_stage_from_prompt("省里和市里的案件分开算一下")
    q_clean = tg.extract_task_qualifier("好的，帮我查一下示例市司法局信息公开答复进度")
    st_clean = br._infer_initial_stage_from_prompt("好的，帮我查一下示例市司法局信息公开答复进度")
    par_blocked = not pwp.can_dispatch_in_parallel({"text": chatty}, state={})
    ok = (
        q_chatty == ""
        and st_chatty == "正在帮你汇总整理案件"
        and q_region == ""
        and st_region == "正在帮你汇总整理案件"
        and q_clean == "示例市司法局信息公开答复进度"
        and st_clean == "正在查询「示例市司法局信息公开答复进度」"
        and par_blocked
    )
    check(
        "UX-P2-5 进度文案不复读截断口语、自然概括汇总类意图且剥离寒暄前缀",
        ok,
        f"q={q_chatty!r}/{q_region!r}/{q_clean!r} st={st_chatty!r}/{st_region!r}/{st_clean!r} par={par_blocked}",
    )


def _check_blank_review30(check) -> None:
    import case_event_bus as bus
    import channel_adapters as ca
    import deadline_watch as dw
    import petition_closures as pc

    today = dt.date(2027, 1, 2)
    fresh_rows = [
        {"petition_no": "WT-DEMO-PROC-1", "record_id": "rec-proc-1", "status": "已办结/已答复",
         "target_organ": "示例市人民检察院", "submitted_at": "2026-12-05", "closed_at": "2026-12-08",
         "summary": "向示例市人民检察院提交民事检察监督申请"},
        {"petition_no": "WT-DEMO-PSEUDO-1", "record_id": "rec-pseudo-1", "status": "已办结/已答复",
         "target_organ": "示例市行政局", "submitted_at": "2026-12-05", "closed_at": "2026-12-08",
         "summary": "程序受理假办结示例"},
        {"petition_no": "WT-DEMO-TEXT-1", "record_id": "rec-text-1", "status": "已办结/已答复",
         "target_organ": "示例区监管局", "submitted_at": "2026-12-05", "closed_at": "2026-12-08",
         "summary": "带正文冲突标记示例", "closure": "blank", "verified_blank": True,
         "notice_text": "经核查，现作出书面处理意见如下。"},
    ]
    prev_snap = {
        "petitions": [
            dict(fresh_rows[0], closure="blank", verified_blank=True, notice_text="", reply_date="2026-12-08"),
            dict(fresh_rows[1], closure="pseudo_closure", verified_blank=False, notice_text="予以受理，将在60日内答复"),
            dict(fresh_rows[2]),
        ]
    }
    alerts = ca.PetitionAdapter.summarize_petition_updates(
        {"petitions": fresh_rows}, prev_snapshot=prev_snap, today=today, within_days=180, notify_state={"petitions": []},
    )
    by_ref = {a["case_ref"]: a for a in alerts}
    proc_al = by_ref.get("WT-DEMO-PROC-1", {})
    ev_by_ref = {e["case_ref"]: e for e in bus._build_events_from_watch(petition_alerts=alerts)}
    proc_ev = ev_by_ref.get("WT-DEMO-PROC-1", {})
    text_ev = ev_by_ref.get("WT-DEMO-TEXT-1", {})
    late_snap = {"petitions": [dict(fresh_rows[0])]}
    late_prev = {"petitions": [dict(prev_snap["petitions"][0])]}
    late_alerts = ca.PetitionAdapter.summarize_petition_updates(
        late_snap, prev_snapshot=late_prev, today=today, within_days=180, notify_state={"petitions": []},
    )
    pc.pending_closures(late_snap["petitions"], late_prev, late_alerts)
    fake_pet = SimpleNamespace(
        fetch_petition_detail=lambda rid: {
            "ok": True, "record_id": rid, "blank_closure": False, "has_substantive_notice": True,
            "timeline": [{"step": "已办结", "notice": "经核查，现书面答复处理意见如下。"}],
            "notice_text": "经核查，现书面答复处理意见如下。", "reply_attachments": [], "reply_date": "2027-01-02",
        }
    )
    with patch("petition_closures.reply_nature", return_value="substantive"):
        reconciled, _ = pc.collect_details(fake_pet, late_snap, late_alerts, {}, dw._enrich_blank_closure_alerts)
    ok = all([
        "WT-DEMO-PSEUDO-1" not in by_ref,
        proc_al.get("verified_blank") is True,
        proc_al.get("closure") == "blank",
        "12309" in proc_al.get("summary", ""),
        proc_ev.get("event_type") == "petition_blank_closure",
        proc_ev.get("verified_blank") is True,
        proc_ev.get("event_date") == "2026-12-08",
        not list(pc.worth_chasing([proc_al])),
        text_ev.get("verified_blank") is False,
        text_ev.get("event_type") == "petition_update",
        late_snap["petitions"][0].get("closure") == "reply",
        len(reconciled) == 1 and reconciled[0].get("closure") == "reply",
        all(a.get("blank_milestone") != "review30" for a in reconciled),
    ])
    check("UX-P2-6a review30保留已验证空白办结、补答复时自动对账清理且过滤假办结", ok, f"proc_ev={proc_ev} rec={reconciled}")


def _check_judicial_owner_guidance(check) -> None:
    import approval_store as aps
    import matter_conversation as mc_chat
    import matter_plan as mp
    import matter_records as mr

    today = dt.date(2027, 1, 2)
    row = mr.portal_row({
        "petition_no": "WT-DEMO-PROC-1", "record_id": "rec-proc-1", "status": "已办结/已答复",
        "target_organ": "示例市人民检察院", "submitted_at": "2026-12-05", "closed_at": "2026-12-08",
        "summary": "向示例市人民检察院提交民事检察监督申请", "closure": "blank", "verified_blank": True,
        "notice_text": "", "reply_date": "2026-12-08", "is_judicial_litigation": True,
    })
    group, = mr.clustered([row])
    info = mp.choose(mp.assess(group, today))
    notes: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        store = aps.ApprovalStore(Path(td) / "approvals")
        state = dict(log=[], plans={}, signals={}, proposals={}, history={})
        mc_chat.proposal(info, lambda m: (notes.append(m), True)[1], state)
        draft = state["proposals"].get(group["key"], {})
        rendered = mc_chat.prepare(draft, store)
        no_pending = not store.list_records()
    court_info = dict(info, organ="示例市中级人民法院", subject="向示例市中级人民法院申请审判监督", request="向示例市中级人民法院申请审判监督")
    court_body, court_err = mc_chat.owner_draft(court_info, "")
    ok = all([
        info.get("reason") == "owner_only",
        info.get("means") == "decision",
        info.get("score") == 0,
        len(notes) == 1,
        "涉法涉诉" in (notes[0] if notes else ""),
        draft.get("error") == "judicial_channel",
        "12309" in rendered,
        "空白办结" in rendered,
        "不适用行政复议" in rendered,
        no_pending,
        court_err == "judicial_channel",
        "人民法院在线服务" in court_body,
        "审务督察" in court_body,
    ])
    check("UX-P2-6b 司法检察空白办结守住owner_only硬红线并输出专用渠道建议", ok, f"draft={draft} court={court_err}")


def run(check) -> None:
    _check_chat_login_notifiers(check)
    _check_broker_and_web_autonomous_guard(check)
    _check_silent_followup_schedule_and_header(check)
    _check_silent_promotion_and_worker_buttons(check)
    _check_portal_and_petition_copy(check)
    _check_parallel_pool_guardrails(check)
    _check_continuation_and_nudge_context(check)
    _check_waiting_receipts_sms_and_watch_mute(check)
    _check_natural_progress_copy(check)
    _check_blank_review30(check)
    _check_judicial_owner_guidance(check)
