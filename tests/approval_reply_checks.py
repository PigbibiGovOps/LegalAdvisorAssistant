"""Telegram approval and worker delivery checks."""
import json
import os
from unittest.mock import patch

import approval_store as aps
import auth_challenge as ac
import telegram_agy_bridge as br
from parallel_worker_pool import ParallelWorkerPool


def check_owner_replies(ws, shared_pdf, check):
    hardened = aps.ApprovalStore(ws / "approval_checks")
    def make_record(channel="womail", label="材料", batch=""):
        return hardened.create(channel=channel, target_label=label, summary=label,
                               payload={}, batch_id=batch, gate_report={"passed": True})

    legacy = make_record()
    aid = legacy["approval_id"]
    del legacy["confirm_code"]
    hardened._write(legacy)
    replies = []
    prompted = []
    st = {"approval_numbers": {"1": aid}}
    def handle(*messages, **kwargs):
        return br.handle_message_batch(
            [{"chat": {"id": 999}, **m} for m in messages], allowed_chat_id="999", state=st,
            workspace=ws, agy_bin="agy", mode=None, model=None, approval_store=hardened,
            extra_dirs=[], send_text_fn=lambda _, msg: replies.append(msg),
            exec_agy_fn=lambda cmd, _: (0, '{"status":"AUTH_OK"}', "") if "login" in cmd else (prompted.append(cmd[2]) or
                (0, json.dumps({"response": "[LOGIN_BUTTON: womail]"}), "")), **kwargs)

    for locator in ("确认提交", "确认提交 1", "1", aid[-4:], "确认提交 " + aid[-4:]):
        handle({"text": locator})
    code = hardened.get(aid)["confirm_code"]
    check("BR-45 旧单换码重发，编号、后缀和无码确认只找卡",
          len(replies) == 6 and all(code in card for card in replies)
          and code != aid[-4:] and hardened.get(aid)["status"] == "PENDING" and not prompted)
    another = check_auth_reply(ws, handle, make_record, prompted, hardened, check)

    handle({"caption": "这份确认码：" + code, "photo": [{"file_id": "photo"}]}, {"text": "请续办"},
           download_fn=lambda *_: shared_pdf)
    check("BR-47 附件说明与合并消息进入模型及登录续办前遮码",
          len(prompted) == 1 and code not in prompted[0] and "请续办" in prompted[0]
          and code not in json.loads(br._post_login_resume_path().read_text())["user_prompt"])

    saved = ws / "masked_replay.json"
    br.begin_in_flight_turn({}, saved, [{"text": code}], [{"message": {"caption": "附件确认码：" + code}}],
                            approval_store=hardened)
    replay = json.loads(saved.read_text())
    check("BR-47b 重启续办快照遮码且保留确认指令防重放标记",
          replay["pending_updates"][0]["message"]["caption"] == "附件确认码：[确认码]"
          and replay["in_flight_batch"][0]["text"] == "确认提交" and br._is_approval_commit_batch(replay["in_flight_batch"]))

    hardened.cancel(another["approval_id"])
    for _ in range(5):
        handle({"text": "0000"})
    after = hardened.get(aid)
    check("BR-48 唯一待批单收到五次错码后作废并解释原因",
          after["status"] == "CANCELLED" and after["wrong_attempts"] == 5
          and after["cancel_reason"] in replies[-1] and len(prompted) == 1)

    check_legacy_web(make_record, handle, replies, hardened, check)
    check_worker(ws, make_record, hardened, replies, check)


def check_worker(ws, make_record, hardened, replies, check):
    first = make_record(label="材料甲", batch="worker")
    second = make_record(label="材料乙", batch="worker")
    code = first["confirm_code"]
    pool = ParallelWorkerPool(max_workers=1, status_path=ws / "worker_status.json")
    resume = ws / "worker_resume.json"
    worker_prompts = []
    with patch.dict(os.environ, {"POST_LOGIN_RESUME_FILE": str(resume)}):
        pool.try_submit({"text": "帮我另查，确认码 " + code}, chat_id="999", workspace=ws, agy_bin="agy",
                        model=None, mode=None, extra_dirs=[], approval_store=hardened,
                        send_text_fn=lambda _, msg: replies.append(msg),
                        exec_agy_fn=lambda cmd, _: (worker_prompts.append(cmd[2]) or
                            (0, json.dumps({"response": "[LOGIN_BUTTON: womail] [APPROVAL_CARD: "
                                            + second["approval_id"] + "]"}), "")))
        pool.wait_all()
    third = make_record(label="材料丙", batch="worker")
    check("BR-50 并行提示与续办文件遮码，单个编号发出全批卡并冻结",
          code not in worker_prompts[0] and code not in json.loads(resume.read_text())["user_prompt"]
          and all(x in replies[-1] for x in ("材料甲", "材料乙", code))
          and third["confirm_code"] != code)


def check_frozen_commit(store42, rec42_1, rec42_2, rec42_3, code42, gate42, ws, st42, check):
    later = store42.create(channel="womail", target_label="后来的一项", summary="单独确认",
                           payload={}, batch_id="matter-batch-42", gate_report=gate42)

    # 43. Replying once with shared 4-digit code commits all 3 sequentially with independent error isolation & 1 summary
    commit_order43: list[str] = []
    texts43: list[str] = []

    def fake_commit43(aid: str) -> dict:
        commit_order43.append(aid)
        if aid == rec42_2["approval_id"]:
            return {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "detail": "沃邮箱网页会话已失效，请先完成续登",
            }
        return {"ok": True, "receipt": {"receipt_no": f"R-{aid[-4:]}"}}

    br.handle_message_batch(
        [{"chat": {"id": 999}, "text": code42}],
        allowed_chat_id="999",
        state=st42,
        workspace=ws,
        agy_bin="agy",
        model=None,
        mode=None,
        send_text_fn=lambda _c, t: texts43.append(t),
        exec_agy_fn=lambda _cmd, _cwd: (_ for _ in ()).throw(AssertionError("should not invoke agy on 4-digit confirm")),
        approval_store=store42,
        commit_fn=fake_commit43,
    )
    check(
        "BR-43 回复一次共享4位码按顺序独立提交全部3项，单项失败不阻断其余项且仅发1条汇总结果",
        commit_order43 == [rec42_1["approval_id"], rec42_2["approval_id"], rec42_3["approval_id"]]
        and later["confirm_code"] != code42 and store42.get(later["approval_id"])["status"] == "PENDING"
        and len(texts43) == 1
        and texts43[0].count("已经提交了") == 2
        and "还需要核对" in texts43[0]
        and all(r["summary"] in texts43[0] for r in (rec42_1, rec42_2, rec42_3))
        and store42.get(rec42_1["approval_id"])["status"] == "APPROVED"
        and store42.get(rec42_3["approval_id"])["status"] == "APPROVED",
        f"order={commit_order43} texts={texts43}",
    )


def check_auth_reply(ws, handle, make_record, prompted, hardened, check):
    auth = ac.AuthChallengeStore(ws / "auth_checks")
    for kind in ("captcha", "sms"):
        challenge = auth.create_challenge(channel="womail", kind=kind)
        handle({"text": "0000"}, challenge_store=auth)
        assert auth.try_consume_code(challenge["challenge_id"]) == "0000"
    another = make_record()
    handle({"text": "0000"})
    check("BR-46 登录回码及无法区分待批单的数字不计错",
          not prompted and all(not r.get("wrong_attempts") for r in hardened.list_records()))
    return another


def check_legacy_web(make_record, handle, replies, hardened, check):
    for channel in ("web_portal", "12309", "unseen_site"):
        old = make_record(channel)
        handle({"text": old["confirm_code"]}, commit_fn=lambda _: (_ for _ in ()).throw(AssertionError()))
        check(f"BR-49 {channel}旧交互单在批准前作废",
              replies[-1] == "这份需要重新准备" and hardened.get(old["approval_id"])["status"] == "CANCELLED"
              and not hardened.get(old["approval_id"])["approved_at"])
