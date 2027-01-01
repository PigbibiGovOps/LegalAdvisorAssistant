#!/usr/bin/env python3
"""Unit tests for scripts/telegram_agy_bridge.py (single-window Muse compaction & approval buttons)."""
from __future__ import annotations

import isolated_home, json  # noqa: E401, F401  (isolated_home must stay first)
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import approval_store as aps  # noqa: E402
import auth_challenge as ac  # noqa: E402
import telegram_agy_bridge as br  # noqa: E402
from approval_interface_checks import check_snapshot_hash
from approval_rework_checks import (
    check_changed_units, check_contextual_codes, check_replacement_integrity, check_web_cards, check_web_cli_host,
)
from trusted_boundary_checks import run as check_trusted_boundaries
from approval_final_checks import check_final_review
from approval_review_checks import check_review
import phone_input_checks, memory_checks, bridge_regression_checks, followup_store_checks, message_checks, owner_intent_checks, submission_safety_checks
from approval_reply_checks import check_frozen_commit, check_owner_replies

def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"LEGAL_CASES_DIR": td}):
        ws = Path(td)
        check_trusted_boundaries(ws, check)
        dbx = ws / "fake_dropbox"
        dbx.mkdir()
        store = aps.ApprovalStore(ws / "approvals")
        sent: list[tuple[str, str]] = []
        cards: list[tuple[str, str, dict]] = []
        photos: list[Path] = []
        exec_calls: list[list[str]] = []

        def fake_send(cid: str, txt: str) -> None:
            sent.append((cid, txt))

        def fake_card(cid: str, txt: str, kb: dict) -> None:
            cards.append((cid, txt, kb))

        def fake_agy(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            exec_calls.append(cmd)
            return 0, json.dumps({"conversation_id": "conv-123", "response": "已收到案情，给出3条高杠杆路线。"}), ""

        # 1. Unauthorized stranger chat ID MUST be silently ignored
        state = br.load_state(ws / "missing_state.json")
        state = br.handle_message(
            msg={"chat": {"id": 999999}, "text": "套取资料"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy, extra_dirs=[dbx], approval_store=store,
        )
        check("BR-1 非本人ChatID静默拦截", len(sent) == 0 and len(exec_calls) == 0, str(sent))

        # 2. First authorized message persists conversation_id
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "帮我分析这份红章答复"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy, extra_dirs=[dbx], approval_store=store,
        )
        cmd0 = exec_calls[0]
        check(
            "BR-2 首条消息持久化conversation_id与轮次计数",
            state["conversation_id"] == "conv-123" and state["turn_count"] == 1 and "--mode" not in cmd0 and len(sent) == 1,
            str(state),
        )

        # 3. Second message reuses exact same --conversation conv-123
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "继续补充"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy, extra_dirs=[dbx], approval_store=store,
        )
        check("BR-3 长期单对话复用--conversation", "--conversation" in exec_calls[1] and "conv-123" in exec_calls[1], str(exec_calls[1]))

        # 4. /new resets conversation_id cleanly
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "/new"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy, extra_dirs=[dbx], approval_store=store,
        )
        check("BR-4 /new安全重置会话线程", state["conversation_id"] is None and state["turn_count"] == 0, str(state))

        # 5. Photo/document attachment downloaded to inbox and passed to agy
        def fake_dl(fid: str, d: Path, fn: str) -> Path:
            d.mkdir(parents=True, exist_ok=True)
            p = d / fn
            p.write_bytes(b"img")
            return p

        state = br.handle_message(
            msg={"chat": {"id": 123456}, "photo": [{"file_id": "p1"}], "caption": "看下这张红章"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, download_fn=fake_dl, exec_agy_fn=fake_agy, extra_dirs=[dbx], approval_store=store,
        )
        check("BR-5 手机发图自动落盘inbox并传给agy", "photo.jpg" in exec_calls[-1][2] and "看下这张红章" in exec_calls[-1][2], str(exec_calls[-1][2]))

        out_pdf = ws / "测试材料.pdf"
        out_pdf.write_bytes(b"%PDF-1.4")
        preview_png = ws / "preview.png"
        preview_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        qr_png = ws / "qr.png"
        qr_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        rec = store.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="政务公开履职监督反映",
            payload={"to": ["office@example.gov.cn"], "subject": "政务公开履职监督反映", "attachments": [str(out_pdf)]},
            gate_report={"passed": True, "errors": [], "warnings": []},
            preview_screenshot=str(preview_png),
        )
        aid = rec["approval_id"]
        docs_auto: list[Path] = []

        def fake_agy_rich(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            return 0, json.dumps({
                "conversation_id": "conv-124",
                "response": f"已预填完成，请查收确认。\n[SEND_FILE: {out_pdf}]\n[SEND_PHOTO: {qr_png}]\n[APPROVAL_CARD: {aid}]",
            }), ""

        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "帮我预填好沃邮箱"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            send_doc_fn=lambda c, p, cap: docs_auto.append(p),
            send_photo_fn=lambda c, p, cap: photos.append(p),
            send_card_fn=fake_card,
            exec_agy_fn=fake_agy_rich,
            extra_dirs=[dbx],
            approval_store=store,
        )
        rec1_code = aps.confirmation_code(store.get(aid))
        check(
            "BR-6 自动解析[SEND_FILE]/[SEND_PHOTO]/[APPROVAL_CARD]并先回传待审材料文档与随机4位码防误触确认卡",
            len(docs_auto) == 2
            and len(photos) == 2
            and len(cards) == 0
            and "政务公开履职监督反映" in sent[-1][1]
            and f"回 4 位数字「{rec1_code}」" in sent[-1][1]
            and "要改或者不交了" in sent[-1][1]
            and "[APPROVAL_CARD" not in sent[-1][1],
            f"docs={len(docs_auto)} photos={len(photos)} card={sent[-1][1][:140]}",
        )

        # 7. Anti-misclick: tapping legacy confirm button is BLOCKED; typed confirm command + 4-char code executes deterministic commit
        commits: list[str] = []
        state = br.handle_callback_query(
            {"id": "cb0", "data": f"apr:confirm:{aid}", "message": {"chat": {"id": 999999}}},
            allowed_chat_id="123456", state=state, approval_store=store,
            send_text_fn=fake_send, commit_fn=lambda x: commits.append(x) or {"ok": True},
        )
        check("BR-7a 非本人按钮回调静默拦截", len(commits) == 0, str(commits))

        state = br.handle_callback_query(
            {"id": "cb1", "data": f"apr:revise:{aid}", "message": {"chat": {"id": 123456}}},
            allowed_chat_id="123456", state=state, approval_store=store,
            send_text_fn=fake_send,
        )
        check(
            "BR-7b 点击[提修改意见]挂起待改单并绑定下轮上下文",
            state["pending_revision_approval_id"] == aid and store.get(aid)["status"] == "REVISION_REQUESTED",
            str(state),
        )

        # Create fresh approval: tapping legacy confirm button MUST NOT commit; typed confirm command + code commits!
        rec2 = store.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="修订版监督反映",
            payload={"to": ["office@example.gov.cn"], "subject": "修订版监督反映", "attachments": [str(out_pdf)]},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        aid2 = rec2["approval_id"]
        code2 = aps.confirmation_code(rec2)
        state = br.handle_callback_query(
            {"id": "cb2", "data": f"apr:confirm:{aid2}", "message": {"chat": {"id": 123456}}},
            allowed_chat_id="123456", state=state, approval_store=store,
            send_text_fn=fake_send, commit_fn=lambda x: commits.append(x) or {"ok": True},
        )
        blocked_btn = len(commits) == 0 and code2 in sent[-1][1]
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": code2},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("typed confirm must not call LLM")),
            extra_dirs=[dbx], approval_store=store,
            commit_fn=lambda x: commits.append(x) or {"ok": True, "receipt": {"receipt_no": "R-001"}},
        )
        check(
            "BR-7c 防误触拦截旧一键按钮且直接回复随机4位数字码执行确定性commit",
            blocked_btn and commits == [aid2] and "完成提交" in sent[-1][1] and "R-001" not in sent[-1][1],
            f"blocked_btn={blocked_btn} commits={commits} last={sent[-1][1][:90]}",
        )

        # 7d. Batch cards use numbers; confirm only the requested item; no inline keyboard.
        rec3 = store.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="批量事项甲",
            payload={"to": ["office@example.gov.cn"], "subject": "批量事项甲", "attachments": [str(out_pdf)]},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        rec4 = store.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="批量事项乙",
            payload={"to": ["office@example.gov.cn"], "subject": "批量事项乙", "attachments": [str(out_pdf)]},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        aid3, aid4 = rec3["approval_id"], rec4["approval_id"]
        state["pending_revision_approval_id"] = None

        def fake_agy_batch(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            return 0, json.dumps({
                "conversation_id": "conv-batch",
                "response": f"两件都预填好了。\n[APPROVAL_CARD: {aid3}]\n[APPROVAL_CARD: {aid4}]",
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "批量预填两件"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, send_doc_fn=lambda *args: None, exec_agy_fn=fake_agy_batch, extra_dirs=[dbx], approval_store=store,
        )
        batch_card = sent[-1][1]
        code4 = aps.confirmation_code(rec4)
        batch_commits: list[str] = []
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": code4},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("4-digit confirm must not call LLM")),
            extra_dirs=[dbx], approval_store=store,
            commit_fn=lambda x: batch_commits.append(x) or {"ok": True, "receipt": {"receipt_no": "R-002"}},
        )
        check(
            "BR-7d 批量待批用独立4位随机码一张卡确认且只提交指定项、无内联按钮",
            "批量事项甲" in batch_card
            and "批量事项乙" in batch_card
            and f"回 4 位数字「{code4}」" in batch_card
            and len(cards) == 0
            and batch_commits == [aid4]
            and state.get("approval_numbers") == {},
            f"commits={batch_commits} state_numbers={state.get('approval_numbers')}",
        )
        # 7e. Direct natural-language revision & cancellation on single remaining pending approval (aid3)
        rev_prompts: list[str] = []
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "把诉求里的金额改成50元"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: (rev_prompts.append(c[2]), (0, json.dumps({"conversation_id": "conv-batch", "response": "好的，马上改。"}), ""))[1],
            extra_dirs=[dbx], approval_store=store,
        )
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "取消"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("direct cancel must not call LLM")),
            extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-7e 单条待批支持直接打字提修改意见（自动带待批上下文）和直接回复「取消」作废",
            len(rev_prompts) == 1
            and aps.confirmation_code(rec3) not in rev_prompts[0]
            and rec3["summary"] in rev_prompts[0]
            and store.get(aid3)["status"] == "CANCELLED"
            and br._is_approval_commit_batch([{"text": code4}]),
            f"status={store.get(aid3)['status']} prompts={len(rev_prompts)}",
        )

        # 8. Single-window Muse auto-compaction rotates conversation_id cleanly and injects MEMORY_COMPACT on next turn
        compact_calls: list[list[str]] = []

        def fake_agy_compact(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            compact_calls.append(cmd)
            if cmd[2].startswith("【只读校对】"):
                return memory_checks.verified()
            if "系统后台静默记忆整理" in cmd[2]:
                (ws / "MEMORY_COMPACT.md").write_text("# 压缩记忆\n- 活跃案卷 A", encoding="utf-8")
                return 0, json.dumps({"conversation_id": "conv-old", "response": "记忆整理完成"}), ""
            return 0, json.dumps({"conversation_id": "conv-fresh", "response": "明白，继续处理。"}), ""

        state["conversation_id"] = "conv-old"
        state["turn_count"] = 2
        state["pending_revision_approval_id"] = None
        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "再来一轮触发压缩"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_compact, extra_dirs=[dbx],
            approval_store=store, compact_max_turns=3,
        )
        check("BR-8 foreground stops after the answer", len(compact_calls) == 1)
        br.compact_idle(state, br._inbox(state, None, "123456", store, None), None, store, ws, "agy", None, None, fake_agy_compact, dict(max_turns=3))
        compacted_ok = (
            state["conversation_id"] is None
            and state["turn_count"] == 0
            and (ws / "MEMORY_COMPACT.md").is_file()
            and any("系统后台静默记忆整理" in c[2] for c in compact_calls)
        )
        check("BR-8a 单窗口到达阈值自动静默压缩记忆并轮换底层会话", compacted_ok, str(state))

        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "压缩后的下一句话"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_compact, extra_dirs=[dbx],
            approval_store=store, compact_max_turns=10,
        )
        check("BR-8b 压缩后新回合无缝挂载MEMORY_COMPACT.md记忆", "MEMORY_COMPACT.md" in compact_calls[-1][2] and state["conversation_id"] == "conv-fresh", compact_calls[-1][2])

        (ws / "MEMORY_COMPACT.md").write_text("# 旧热记忆\n- 焦点 A\n", encoding="utf-8")
        st_guard = {"conversation_id": "conv-keep", "turn_count": 30, "approx_chars": 80000}

        def fake_agy_wipe(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            (ws / "MEMORY_COMPACT.md").write_text("   \n", encoding="utf-8")
            return 0, json.dumps({"conversation_id": "conv-keep", "response": "记忆整理完成"}), ""

        st_after_wipe = br.compact_memory_silently(
            dict(st_guard), workspace=ws, agy_bin="agy", model=None, mode=None, exec_agy_fn=fake_agy_wipe,
        )
        check(
            "BR-8c 压缩写空MEMORY_COMPACT时回滚备份且不清空conversation_id",
            st_after_wipe.get("conversation_id") == "conv-keep" and "焦点 A" in (ws / "MEMORY_COMPACT.md").read_text(encoding="utf-8"),
            str(st_after_wipe),
        )

        def fake_agy_bloat(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            if cmd[2].startswith("【只读校对】"):
                return memory_checks.verified()
            (ws / "MEMORY_COMPACT.md").write_text("\n".join(f"- 第 {i} 条超长内容 " + ("x" * 120) for i in range(60)), encoding="utf-8")
            return 0, json.dumps({"conversation_id": "conv-bloat", "response": "记忆整理完成"}), ""

        st_after_bloat = br.compact_memory_silently(
            {"conversation_id": "conv-bloat", "turn_count": 30, "approx_chars": 80000},
            workspace=ws, agy_bin="agy", model=None, mode=None, exec_agy_fn=fake_agy_bloat,
            max_compact_bytes=1200,
        )
        trimmed_bytes = len((ws / "MEMORY_COMPACT.md").read_bytes())
        check(
            "BR-8d 超长MEMORY_COMPACT被确定性截断在字节上限内",
            st_after_bloat.get("conversation_id") is None and trimmed_bytes <= 1200 and "已自动截断" in (ws / "MEMORY_COMPACT.md").read_text(encoding="utf-8"),
            f"bytes={trimmed_bytes}",
        )

        # 9. Denied actions produce honest warning
        def fake_agy_denied(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            return 0, json.dumps({"conversation_id": "conv-125", "response": "", "denied_actions": [{"action": "command", "display_name": "Bash"}]}), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "跑一下门禁"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_denied, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-9 denied_actions自动纠偏仍受限时用大白话提示且不泄露英文工具名与死板模板",
            "系统安全保护" in sent[-1][1]
            and "执行受限系统命令" in sent[-1][1]
            and "Bash" not in sent[-1][1]
            and "默认放行：本仓文书" not in sent[-1][1],
            sent[-1][1],
        )

        # 9b. Edit tool denial automatically self-heals on retry without surfacing scary error to user
        edit_retry_calls: list[list[str]] = []

        def fake_agy_edit_then_ok(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            edit_retry_calls.append(cmd)
            if len(edit_retry_calls) == 1:
                return 0, json.dumps({
                    "conversation_id": "conv-edit-heal",
                    "response": "",
                    "denied_actions": [{"display_name": "Edit", "target": "MEMORY.md"}],
                }), ""
            return 0, json.dumps({
                "conversation_id": "conv-edit-heal",
                "response": "已把法庭文书克制措辞偏好记入长期记忆，后续起草都会默认按这个标准执行。",
            }), ""

        edit_heal_sent: list[tuple[str, str]] = []
        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "把刚才的措辞规范记进长期记忆"},
            allowed_chat_id="123456",
            state=state,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon",
            mode=None,
            send_text_fn=lambda c, t: edit_heal_sent.append((c, t)),
            exec_agy_fn=fake_agy_edit_then_ok,
            extra_dirs=[dbx],
            approval_store=store,
        )
        check(
            "BR-9b Edit权限被拦时后台自动换安全方案自愈继续，不向委托人甩拦截报错",
            len(edit_retry_calls) == 2
            and "安全沙箱拦截" in " ".join(edit_retry_calls[1])
            and len(edit_heal_sent) == 1
            and "已把法庭文书克制措辞偏好记入长期记忆" in edit_heal_sent[-1][1]
            and "Edit" not in edit_heal_sent[-1][1],
            f"calls={len(edit_retry_calls)} reply={edit_heal_sent}",
        )

        # 10. /login court_online spawns login-takeover command cleanly
        login_cmds: list[list[str]] = []
        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "/login court_online"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=lambda c, cwd: login_cmds.append(c) or (0, "", ""),
            extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-10 /login命令触发智能登录流程",
            len(login_cmds) == 1 and "login" in login_cmds[0] and "court_online" in login_cmds[0] and "--notify-telegram" in login_cmds[0],
            str(login_cmds),
        )

        # 11. Natural-language [START_LOGIN: ...] tag triggers takeover with zero slash commands
        nl_login_cmds: list[list[str]] = []

        def fake_agy_nl_login(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            if "login" in cmd and "advisor_ops.py" in " ".join(cmd):
                nl_login_cmds.append(cmd)
                return 0, "", ""
            return 0, json.dumps({
                "conversation_id": "conv-126",
                "response": "好的，马上给您打开人民法院在线服务的登录验证。\n[START_LOGIN: court_online]",
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "帮我登一下人民法院在线服务"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_nl_login, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-11 自然语言指挥自动解析[START_LOGIN]拉起登录且无标签残留",
            len(nl_login_cmds) == 1 and "court_online" in nl_login_cmds[0] and "[START_LOGIN" not in sent[-1][1],
            sent[-1][1],
        )

        # 11b. A task needing login still uses the agent.
        pet_login_cmds: list[list[str]] = []

        def fake_agy_pet_login(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            if "login" in cmd and "advisor_ops.py" in " ".join(cmd):
                pet_login_cmds.append(cmd)
                return 0, "", ""
            return 0, json.dumps({
                "conversation_id": "conv-127",
                "response": "好的，马上帮您登录网上信访平台。\n[START_LOGIN: petition]",
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "帮我查网上信访进度"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_pet_login, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-11b 自然语言指挥[START_LOGIN: petition]拉起网上信访登录",
            len(pet_login_cmds) == 1 and "petition" in pet_login_cmds[0] and "[START_LOGIN" not in sent[-1][1],
            str(pet_login_cmds),
        )

        # 11c. Regional [START_LOGIN: petition:guangdong] passes --region guangdong cleanly
        gd_login_cmds: list[list[str]] = []

        def fake_agy_gd_login(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            if "login" in cmd and "advisor_ops.py" in " ".join(cmd):
                gd_login_cmds.append(cmd)
                return 0, "", ""
            return 0, json.dumps({
                "conversation_id": "conv-128",
                "response": "好的，马上直连广东省网上信访平台。\n[START_LOGIN: petition:guangdong]",
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "帮我登广东省信访"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_gd_login, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-11c [START_LOGIN: petition:guangdong]透传省级属地参数直达省信访",
            len(gd_login_cmds) == 1 and "--region" in gd_login_cmds[0] and "guangdong" in gd_login_cmds[0],
            str(gd_login_cmds),
        )

        voice_calls: list[list[str]] = []
        br.handle_message(
            msg={"chat": {"id": 123456}, "voice": {"file_id": "v1"}},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, download_fn=fake_dl,
            exec_agy_fn=lambda c, cwd: voice_calls.append(c) or (0, json.dumps({"conversation_id": "conv-129", "response": "已听取您的语音修改意见。"}), ""),
            extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-13 手机发语音消息自动落盘inbox并传给agy处理",
            all(("没听清" in sent[-1][1], len(voice_calls) == 1, "语音消息" in voice_calls[0][2], "voice" in voice_calls[0][2])),
            voice_calls[0][2] if voice_calls else "",
        )

        # 12. Fast-path: active captcha challenge intercepts 4-char reply without invoking agy
        cstore = ac.AuthChallengeStore(ws / "challenges")
        chl = cstore.create_challenge(channel="court_online", kind="captcha", ttl_seconds=120)
        agy_called_for_captcha = []
        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "gumd"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: agy_called_for_captcha.append(c) or (0, "", ""),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
        )
        got_code = cstore.wait_for_code(chl["challenge_id"], timeout_seconds=2)
        disk_after = json.loads(cstore.active_file.read_text(encoding="utf-8"))
        check(
            "BR-12 验证码直通快轨不耗大模型且消费后磁盘即刻抹除明文",
            len(agy_called_for_captcha) == 0 and got_code == "gumd" and disk_after.get("code") == "",
            str(disk_after),
        )

        # 12b. Forwarded full PushPlus SMS during POLLING_SMS is extracted & consumed immediately with zero LLM turn
        sms_chl = cstore.create_challenge(channel="womail", kind="sms", ttl_seconds=120, initial_status="POLLING_SMS")
        agy_called_for_sms = []
        fwd_sms = (
            "📩 PushPlus SMS\n发件人：10680000\n短信内容：\n"
            "【联通在线】验证码： 307398，有效期5分钟，如非本人操作，请忽略此短信。"
        )
        br.handle_message(
            msg={"chat": {"id": 123456}, "text": fwd_sms},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: agy_called_for_sms.append(c) or (0, "", ""),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
        )
        got_sms_code = cstore.try_consume_code(sms_chl["challenge_id"])
        check(
            "BR-12b 静默轮询期直接转发整条短信秒提6位验证码不耗大模型",
            len(agy_called_for_sms) == 0 and got_sms_code == "307398",
            f"code={got_sms_code}",
        )

        # 12c. Arithmetic captcha (1-3 digit) accepted; QR waiting mode does NOT hijack normal text
        check(
            "BR-12c 算式验证码支持1-3位数字且扫码等待期不劫持普通回复",
            br.extract_user_auth_code("15", "captcha") == "15"
            and br.extract_user_auth_code("8", "captcha") == "8"
            and br.extract_user_auth_code("123456", "qr") is None,
            f"arith={br.extract_user_auth_code('15', 'captcha')} qr={br.extract_user_auth_code('123456', 'qr')}",
        )

        # 14. Proactive alert context is injected once into next user reply then deleted
        pctx = ws / "pending_proactive_context.txt"
        pctx.write_text("【私人法律顾问 · 重要动态提醒】\n• 广东信访 DEMO-WT-0001 已办结", encoding="utf-8")
        seen_proactive_prompts: list[str] = []
        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "好，帮我查下这个答复"},
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: seen_proactive_prompts.append(c[2]) or (0, json.dumps({"response": "收到", "conversation_id": "conv-p1"}), ""),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore, proactive_context_file=pctx,
        )
        check(
            "BR-14 后台主动提醒自动接续至下轮单窗口对话并阅后即焚",
            len(seen_proactive_prompts) == 1
            and "DEMO-WT-0001" in seen_proactive_prompts[0]
            and not pctx.exists(),
            f"exists={pctx.exists()}",
        )

        # 15a. Burst text + 5-photo media_group_id album coalesce into a single agy turn and single reply
        clock = [100.0]

        def fake_now() -> float:
            return clock[0]

        polled_batches = [
            [
                {"update_id": 203, "message": {"chat": {"id": 123456}, "media_group_id": "grp-1", "photo": [{"file_id": "p3"}]}},
                {"update_id": 204, "message": {"chat": {"id": 123456}, "media_group_id": "grp-1", "photo": [{"file_id": "p4"}]}},
                {"update_id": 205, "message": {"chat": {"id": 123456}, "media_group_id": "grp-1", "photo": [{"file_id": "p5"}]}},
            ],
            [],
        ]

        def fake_poll(offset: int, wait_s: int) -> list[dict]:
            if polled_batches:
                nxt = polled_batches.pop(0)
                clock[0] += 0.5 if nxt else 3.0
                return nxt
            clock[0] += 3.0
            return []

        batch_msgs, remaining_u = br.drain_coalesce_updates(
            {"chat": {"id": 123456}, "text": "帮我写投诉书提交去律协"},
            [
                {"update_id": 201, "message": {"chat": {"id": 123456}, "media_group_id": "grp-1", "photo": [{"file_id": "p1"}]}},
                {"update_id": 202, "message": {"chat": {"id": 123456}, "media_group_id": "grp-1", "photo": [{"file_id": "p2"}]}},
            ],
            allowed_chat_id="123456",
            state=state,
            approval_store=store,
            challenge_store=cstore,
            poll_fn=fake_poll,
            now_fn=fake_now,
            debounce_seconds=2.5,
            max_wait_seconds=12.0,
        )
        batch_prompts: list[str] = []
        sent_before_batch = len(sent)
        br.handle_message_batch(
            messages=batch_msgs,
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            download_fn=lambda fid, d, fn: (d.mkdir(parents=True, exist_ok=True) or (d / f"{fid}_{fn}")),
            exec_agy_fn=lambda c, cwd: batch_prompts.append(c[2]) or (0, json.dumps({"response": "5页答复书已一次看完，马上起草投诉书", "conversation_id": "conv-batch5"}), ""),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
        )
        check(
            "BR-15a 文字加5页多图相册合批为单次agy调用与单条回复",
            len(batch_msgs) == 6
            and len(remaining_u) == 0
            and len(batch_prompts) == 1
            and len(sent) - sent_before_batch == 1
            and "5 个附件" in batch_prompts[0]
            and all(f"p{i}_photo_{i + 1}.jpg" in batch_prompts[0] for i in range(1, 6))
            and "帮我写投诉书提交去律协" in batch_prompts[0],
            f"batch_len={len(batch_msgs)} prompts={len(batch_prompts)} replies={len(sent) - sent_before_batch}",
        )

        mixed_prompts: list[str] = []
        br.handle_message_batch(
            messages=[
                {"chat": {"id": 123456}, "voice": {"file_id": "v1", "transcript": "请看照片"}},
                {"chat": {"id": 123456}, "photo": [{"file_id": "p9"}]},
            ],
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            download_fn=lambda fid, d, fn: (d.mkdir(parents=True, exist_ok=True) or (d / f"{fid}_{fn}")),
            exec_agy_fn=lambda c, cwd: mixed_prompts.append(c[2]) or (0, json.dumps({"response": "语音和图片都收到了", "conversation_id": "conv-mix"}), ""),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
        )
        check(
            "BR-15b 语音加图片混发同时保留音频与图片附件不互相覆盖",
            len(mixed_prompts) == 1
            and "v1_voice_1.ogg" in mixed_prompts[0]
            and "p9_photo_2.jpg" in mixed_prompts[0],
            mixed_prompts[0][:160] if mixed_prompts else "empty",
        )

        check(
            "BR-15c 斜杠指令与待确认命令零延迟直通、图片相册走防抖合批",
            br.should_bypass_coalesce({"chat": {"id": 123456}, "text": "/new"})
            and not br.should_bypass_coalesce({"chat": {"id": 123456}, "text": "帮我写投诉书"})
            and not br.should_bypass_coalesce({"chat": {"id": 123456}, "media_group_id": "g1", "photo": [{"file_id": "x"}]}),
            "bypass-check",
        )

        # 16a. Mid-turn interjection interrupts agy, merges extra text + photo, and sends one unified reply
        interject_prompts: list[str] = []
        interject_polls = [
            [
                {"update_id": 301, "message": {"chat": {"id": 123456}, "text": "等等，把暂停指派半年那句放最前面"}},
                {"update_id": 302, "message": {"chat": {"id": 123456}, "photo": [{"file_id": "extra_p1"}]}},
            ],
            [],
        ]
        sent_before_16a = len(sent)

        def fake_exec_interject(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            interject_prompts.append(cmd[2])
            if len(interject_prompts) == 1:
                return br.INTERRUPTED_RC, "", "interrupted_by_user"
            return 0, json.dumps({"response": "已结合你中途补充和新增图片重新整理完成", "conversation_id": "conv-int1"}), ""

        br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "帮我写投诉书"}],
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            download_fn=lambda fid, d, fn: (d.mkdir(parents=True, exist_ok=True) or (d / f"{fid}_{fn}")),
            exec_agy_fn=fake_exec_interject,
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
            interrupt_poll_fn=lambda off, wait_s: interject_polls.pop(0) if interject_polls else [],
            debounce_seconds=0.0,
        )
        check(
            "BR-16a 思考中途插话打断旧思考并合并新文字与图片重想且只回一条",
            len(interject_prompts) == 2
            and len(sent) - sent_before_16a == 1
            and "帮我写投诉书" in interject_prompts[1]
            and "把暂停指派半年那句放最前面" in interject_prompts[1]
            and "extra_p1_photo_2.jpg" in interject_prompts[1],
            f"calls={len(interject_prompts)} replies={len(sent) - sent_before_16a}",
        )

        # 16b. Mid-turn stop interjection halts cleanly without re-running agy
        stop_calls: list[str] = []
        stop_polls = [[{"update_id": 305, "message": {"chat": {"id": 123456}, "text": "停"}}]]
        sent_before_16b = len(sent)
        br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "起草一份长报告"}],
            allowed_chat_id="123456",
            state=state, workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send,
            exec_agy_fn=lambda c, cwd: stop_calls.append(c[2]) or (br.INTERRUPTED_RC, "", "interrupted_by_user"),
            extra_dirs=[dbx], approval_store=store, challenge_store=cstore,
            interrupt_poll_fn=lambda off, wait_s: stop_polls.pop(0) if stop_polls else [],
            debounce_seconds=0.0,
        )
        check(
            "BR-16b 思考中途发停字立刻刹车不重跑并给出停下回执",
            len(stop_calls) == 1
            and len(sent) - sent_before_16b == 1
            and "已停下" in sent[-1][1],
            f"calls={len(stop_calls)} last={sent[-1][1] if sent else ''}",
        )

        # 16c. Real subprocess under _run_with_keepalive terminates promptly on interrupt_check_fn
        checks_n = [0]

        def trip_on_first() -> bool:
            checks_n[0] += 1
            return True

        rc_live, _, err_live = br._run_with_keepalive(
            [sys.executable, "-c", "import time; time.sleep(15)"],
            str(ws),
            heartbeat_file=None,
            interrupt_check_fn=trip_on_first,
            timeout_seconds=10.0,
            interrupt_poll_seconds=0.02,
            loop_sleep_seconds=0.01,
        )
        check(
            "BR-16c 真实子进程在插话检查触发时立即终止并返回INTERRUPTED_RC",
            rc_live == br.INTERRUPTED_RC and err_live == "interrupted_by_user",
            f"rc={rc_live} err={err_live}",
        )

        # 17a. In-flight persistence & restart auto-recovery
        rec_state_file = ws / "recovery_state.json"
        rec_state = br.load_state(rec_state_file)
        in_flight_msg = [{"chat": {"id": 123456}, "text": "邮箱投没问题，网站也一并去弄"}]
        queued_tail = [{"update_id": 901, "message": {"chat": {"id": 123456}, "text": "补充说明"}}]
        br.begin_in_flight_turn(rec_state, rec_state_file, in_flight_msg, queued_tail)
        reloaded = br.load_state(rec_state_file)
        rec_notices: list[tuple[str, str]] = []
        recovered_batch, recovered_pending = br.recover_in_flight_state(
            reloaded,
            rec_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rec_notices.append((c, t)),
        )
        check(
            "BR-17a 重启后自动恢复在途消息与排队update并通知用户",
            recovered_batch == in_flight_msg
            and recovered_pending == queued_tail
            and reloaded["in_flight_attempts"] == 1
            and len(rec_notices) == 1
            and "自动接着处理" in rec_notices[0][1],
            f"batch={recovered_batch} pending={recovered_pending} notices={rec_notices}",
        )

        # 17b. Completion clears in-flight state cleanly
        br.complete_in_flight_turn(reloaded, rec_state_file, [])
        reloaded_after = br.load_state(rec_state_file)
        check(
            "BR-17b 正常回复完成后清空在途状态",
            reloaded_after["in_flight_batch"] is None and reloaded_after["in_flight_attempts"] == 0,
            str(reloaded_after),
        )

        # 17c. Poison-message guard halts auto-replay after max_attempts
        br.begin_in_flight_turn(reloaded_after, rec_state_file, in_flight_msg, [])
        reloaded_after["in_flight_attempts"] = 2
        br.save_state(rec_state_file, reloaded_after)
        loop_notices: list[tuple[str, str]] = []
        skipped_batch, _ = br.recover_in_flight_state(
            br.load_state(rec_state_file),
            rec_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: loop_notices.append((c, t)),
            max_attempts=2,
        )
        check(
            "BR-17c 连续两次中断后停止自动重跑防死循环",
            skipped_batch is None and len(loop_notices) == 1 and "暂停自动重跑" in loop_notices[0][1],
            f"batch={skipped_batch} notices={loop_notices}",
        )

        # 17d. Typed approval confirmation commands NEVER auto-replay on restart
        approval_msg = [{"chat": {"id": 123456}, "text": "确认提交 1"}]
        br.begin_in_flight_turn(reloaded_after, rec_state_file, approval_msg, [])
        safe_notices: list[tuple[str, str]] = []
        blocked_batch, _ = br.recover_in_flight_state(
            br.load_state(rec_state_file),
            rec_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: safe_notices.append((c, t)),
        )
        check(
            "BR-17d 确认提交类指令重启后绝不自动重跑防重复提交",
            blocked_batch is None and len(safe_notices) == 1 and "防止重复对外提交" in safe_notices[0][1],
            f"batch={blocked_batch} notices={safe_notices}",
        )

        # 18a. Soft-denied McpTool auto-retries once in the same conversation with safe fallback instructions
        denied_calls: list[list[str]] = []
        sent_before_18a = len(sent)

        def fake_agy_denied_then_ok(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            denied_calls.append(cmd)
            if len(denied_calls) == 1:
                return 0, json.dumps({
                    "conversation_id": "conv-mcp-1",
                    "response": "",
                    "denied_actions": [{"display_name": "McpTool"}],
                }), ""
            return 0, json.dumps({
                "conversation_id": "conv-mcp-1",
                "response": "已改用白名单浏览工具核对完毕，并先为您备好沃邮箱待批确认单。",
            }), ""

        state = br.handle_message(
            msg={"chat": {"id": 123456}, "text": "邮箱和律协网站一并去弄"},
            allowed_chat_id="123456",
            state=br.load_state(ws / "mcp_retry_state.json"),
            workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_denied_then_ok, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-18a 命中McpTool白名单软拦截时自动在同会话换用安全工具重试一次并静默恢复",
            len(denied_calls) == 2
            and "--conversation" in denied_calls[1]
            and "conv-mcp-1" in denied_calls[1]
            and len(sent) - sent_before_18a == 1
            and "已改用白名单浏览工具核对完毕" in sent[-1][1]
            and "McpTool" not in sent[-1][1],
            f"calls={len(denied_calls)} last={sent[-1][1] if sent else ''}",
        )

        # 18b. Second consecutive denial stops cleanly without looping and gives friendly explanation
        double_denied_calls: list[list[str]] = []
        sent_before_18b = len(sent)

        def fake_agy_always_denied(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            double_denied_calls.append(cmd)
            return 0, json.dumps({
                "conversation_id": "conv-mcp-2",
                "response": "",
                "denied_actions": [{"display_name": "McpTool"}],
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "打开受限网页"},
            allowed_chat_id="123456",
            state=br.load_state(ws / "mcp_retry_state2.json"),
            workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_always_denied, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-18b 连续两次触发拦截时仅重试1次不死循环并给出清晰说明",
            len(double_denied_calls) == 2
            and len(sent) - sent_before_18b == 1
            and "安全策略限制" in sent[-1][1]
            and "McpTool" not in sent[-1][1],
            f"calls={len(double_denied_calls)} last={sent[-1][1] if sent else ''}",
        )

        # 18c. Soft-denied Bash auto-retries once in the same conversation and recovers silently
        bash_denied_calls: list[list[str]] = []
        sent_before_18c = len(sent)

        def fake_agy_bash_denied_then_ok(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            bash_denied_calls.append(cmd)
            if len(bash_denied_calls) == 1:
                return 0, json.dumps({
                    "conversation_id": "conv-bash-1",
                    "response": "",
                    "denied_actions": [{"action": "command", "display_name": "Bash"}],
                }), ""
            return 0, json.dumps({
                "conversation_id": "conv-bash-1",
                "response": "已改用文件编辑工具清理台账测试记录并登记第 24 号案。",
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "同意清理更新，补交"},
            allowed_chat_id="123456",
            state=br.load_state(ws / "bash_retry_state.json"),
            workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_bash_denied_then_ok, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-18c 命中Bash软拦截时自动在同会话纠偏重试一次并静默恢复",
            len(bash_denied_calls) == 2
            and "--conversation" in bash_denied_calls[1]
            and "conv-bash-1" in bash_denied_calls[1]
            and "python3 -c" in bash_denied_calls[1][2]
            and len(sent) - sent_before_18c == 1
            and "已改用文件编辑工具清理台账测试记录" in sent[-1][1]
            and "安全确认拦截" not in sent[-1][1],
            f"calls={len(bash_denied_calls)} last={sent[-1][1] if sent else ''}",
        )

        # 18d. Second consecutive Bash denial stops after 1 retry and reports honestly
        bash_double_denied: list[list[str]] = []
        sent_before_18d = len(sent)

        def fake_agy_bash_always_denied(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            bash_double_denied.append(cmd)
            return 0, json.dumps({
                "conversation_id": "conv-bash-2",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            }), ""

        br.handle_message(
            msg={"chat": {"id": 123456}, "text": "执行受限命令"},
            allowed_chat_id="123456",
            state=br.load_state(ws / "bash_retry_state2.json"),
            workspace=ws, agy_bin="agy", model="gemini-4-neon", mode=None,
            send_text_fn=fake_send, exec_agy_fn=fake_agy_bash_always_denied, extra_dirs=[dbx], approval_store=store,
        )
        check(
            "BR-18d 连续两次Bash拦截仅重试1次不死循环并给大白话提示不泄英文工具名",
            len(bash_double_denied) == 2
            and len(sent) - sent_before_18d == 1
            and "系统安全保护" in sent[-1][1]
            and "执行受限系统命令" in sent[-1][1]
            and "Bash" not in sent[-1][1],
            f"calls={len(bash_double_denied)} last={sent[-1][1] if sent else ''}",
        )

        # 11d. [START_LOGIN: 12315] directive launches 12315 login cleanly
        clean_12315, _, _, _, logins_12315 = br.extract_and_strip_directives(
            "好的，马上为您登录全国 12315 平台。\n[START_LOGIN: 12315]",
            ws,
        )
        check(
            "BR-11d [START_LOGIN: 12315]自然语言登录指令解析无标签残留",
            logins_12315 == ["12315"] and "START_LOGIN" not in clean_12315,
            f"logins={logins_12315} clean={clean_12315}",
        )

        # 19. Commit stall on website modal -> pushes screenshot, explains clearly, learns into PORTAL_PLAYBOOKS.md, writes handoff
        modal_shot = ws / "modal_shot.png"
        modal_shot.write_bytes(b"\x89PNG\r\n\x1a\n")
        rec_bar = store.create(
            channel="gdla_bar",
            target_label="广东省律协 → 示例律师",
            summary="律协实名投诉",
            payload={"region": "广州市"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        bar_aid = rec_bar["approval_id"]
        bar_state = br.load_state(ws / "bar_state.json")
        bar_state["approval_numbers"] = {"1": bar_aid}
        bar_photos: list[Path] = []
        bar_texts: list[str] = []
        bar_pctx = ws / "bar_proactive.txt"
        old_pb_env = os.environ.get("PORTAL_PLAYBOOK_FILE")
        os.environ["PORTAL_PLAYBOOK_FILE"] = str(ws / "portal_playbooks.json")
        try:
            br.handle_message(
                msg={"chat": {"id": 123456}, "text": rec_bar["confirm_code"]},
                allowed_chat_id="123456",
                state=bar_state,
                workspace=ws,
                agy_bin="agy",
                model="gemini-4-neon",
                mode=None,
                send_text_fn=lambda c, t: bar_texts.append(t),
                send_photo_fn=lambda c, p, cap: bar_photos.append(p),
                exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("commit must not call LLM")),
                extra_dirs=[dbx],
                approval_store=store,
                proactive_context_file=bar_pctx,
                commit_fn=lambda x: {
                    "ok": False,
                    "status": "NEEDS_USER_INPUT",
                    "receipt": {
                        "portal_url": "https://tszx.lawyermine.org.cn/gdla/jubao/",
                        "not_submitted": True,
                        "modal_text": "提示：系统已向您的手机发送了验证码，请注意查收。",
                        "receipt_screenshot": str(modal_shot),
                    },
                },
            )
        finally:
            if old_pb_env is None:
                os.environ.pop("PORTAL_PLAYBOOK_FILE", None)
            else:
                os.environ["PORTAL_PLAYBOOK_FILE"] = old_pb_env
        pb_md = ws / "PORTAL_PLAYBOOKS.md"
        check(
            "BR-19 提交遇网站弹窗时自动发实况截图、自然说明未提交与下一步（无内部英文术语外泄）并沉淀至PORTAL_PLAYBOOKS.md",
            len(bar_photos) == 1
            and bar_photos[0] == modal_shot
            and "没有重复提交风险" in bar_texts[-1]
            and "系统已向您的手机发送了验证码" in bar_texts[-1]
            and "PORTAL_PLAYBOOKS.md" not in bar_texts[-1]
            and "SUBMISSION_UNKNOWN" not in bar_texts[-1]
            and pb_md.is_file()
            and "gdla_bar" in pb_md.read_text(encoding="utf-8")
            and bar_pctx.is_file(),
            f"photos={len(bar_photos)} last={bar_texts[-1] if bar_texts else ''}",
        )

        # 20. Interrupted commit proven to have stopped at SMS modal auto-reopens to PENDING with 1-step confirm
        rec_int = store.create(
            channel="gdla_bar",
            target_label="广东省律协 → 示例律师",
            summary="律协实名投诉（重启中断恢复测试）",
            payload={"region": "广州市"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        int_aid = rec_int["approval_id"]
        store.approve(int_aid, confirm_code=store.get(int_aid)["confirm_code"])
        art_dir = ws / "fake_artifacts"
        art_dir.mkdir(exist_ok=True)
        (art_dir / "gdla_bar_submit_sms_modal_999999.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        rec_state_file = ws / "rec_commit_state.json"
        rec_state = br.load_state(rec_state_file)
        rec_state["in_flight_batch"] = [{"chat": {"id": 123456}, "text": "确认提交 1"}]
        rec_notices: list[str] = []
        rec_pctx = ws / "rec_pctx.txt"
        rec_batch, _ = br.recover_in_flight_state(
            rec_state,
            rec_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rec_notices.append(t),
            approval_store=store,
            artifacts_dir=art_dir,
            proactive_context_file=rec_pctx,
        )
        int_code = aps.confirmation_code(store.get(int_aid))
        check(
            "BR-20 重启中断在短信验证码弹窗阶段时自动核查未提交并恢复待批单支持一步4位码继续",
            rec_batch is None
            and store.get(int_aid)["status"] == "PENDING"
            and rec_state.get("approval_numbers", {}).get("1") == int_aid
            and len(rec_notices) == 1
            and "表单确认尚未提交" in rec_notices[0]
            and f"直接回复 4 位数字「{int_code}」" in rec_notices[0]
            and int_code not in rec_pctx.read_text(),
            f"status={store.get(int_aid)['status']} notices={rec_notices}",
        )

        # 21. Zero-LLM /auto off / /auto status / /auto on kill-switch
        auto_pol = ws / "autonomy_test.json"
        auto_pol.write_text(json.dumps({"version": 1, "enabled": True, "max_per_day": 5}), encoding="utf-8")
        auto_msgs: list[str] = []
        old_ap = os.environ.get("AUTONOMY_POLICY_FILE")
        old_pq = os.environ.get("PETITION_QUEUE_FILE")
        os.environ["AUTONOMY_POLICY_FILE"] = str(auto_pol)
        os.environ["PETITION_QUEUE_FILE"] = str(ws / "pq_empty.json")
        try:
            for cmd_txt in ("/auto off", "/auto status", "/auto on"):
                br.handle_message(
                    msg={"chat": {"id": 123456}, "text": cmd_txt},
                    allowed_chat_id="123456",
                    state=br.load_state(ws / "auto_sw_state.json"),
                    workspace=ws,
                    agy_bin="agy",
                    model="gemini-4-neon",
                    mode=None,
                    send_text_fn=lambda c, t: auto_msgs.append(t),
                    exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("/auto must not call LLM")),
                    extra_dirs=[dbx],
                    approval_store=store,
                )
        finally:
            if old_ap is None:
                os.environ.pop("AUTONOMY_POLICY_FILE", None)
            else:
                os.environ["AUTONOMY_POLICY_FILE"] = old_ap
            if old_pq is None:
                os.environ.pop("PETITION_QUEUE_FILE", None)
            else:
                os.environ["PETITION_QUEUE_FILE"] = old_pq
        final_enabled = json.loads(auto_pol.read_text(encoding="utf-8")).get("enabled")
        check(
            "BR-21 /auto off|status|on零延迟直通一键急停与恢复且不耗大模型",
            len(auto_msgs) == 3
            and "不会自动提交" in auto_msgs[0]
            and "已暂停" in auto_msgs[1]
            and "已恢复" in auto_msgs[2]
            and final_enabled is True,
            f"msgs={auto_msgs} final={final_enabled}",
        )

        # 22. Transcript-aware compaction triggers on high real context tokens even when turn_count is small
        brain_tmp = Path(td) / "agy_brain"
        cid_big = "conv-big-context-1"
        t_dir = brain_tmp / cid_big / ".system_generated" / "logs"
        t_dir.mkdir(parents=True, exist_ok=True)
        t_file = t_dir / "transcript.jsonl"
        t_file.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_INPUT", "content": "hi"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 12000, "cache_read_tokens": 135000}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        st_big = {"conversation_id": cid_big, "turn_count": 4, "approx_chars": 2500, "last_turn_at": 1700000000}
        trig_tok = br.should_compact_memory(
            st_big,
            has_pending_approval=False,
            max_turns=15,
            max_chars=75000,
            max_context_tokens=120000,
            brain_root=brain_tmp,
            now_ts=1700000100,
        )
        blocked_tok = br.should_compact_memory(
            st_big,
            has_pending_approval=True,
            max_turns=15,
            max_chars=75000,
            max_context_tokens=120000,
            brain_root=brain_tmp,
            now_ts=1700000100,
        )
        # Idle >12h with >=60k tokens also triggers compaction
        cid_idle = "conv-idle-context-2"
        ti_dir = brain_tmp / cid_idle / ".system_generated" / "logs"
        ti_dir.mkdir(parents=True, exist_ok=True)
        (ti_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 65000}) + "\n",
            encoding="utf-8",
        )
        st_idle = {"conversation_id": cid_idle, "turn_count": 3, "approx_chars": 1500, "last_turn_at": 1700000000}
        trig_idle = br.should_compact_memory(
            st_idle,
            has_pending_approval=False,
            max_turns=15,
            max_chars=75000,
            max_context_tokens=120000,
            idle_compact_seconds=43200,
            idle_min_tokens=60000,
            brain_root=brain_tmp,
            now_ts=1700050000,
        )
        check(
            "BR-22 真实transcript高上下文token与长闲置触发自动压缩(待批时仍阻塞)",
            trig_tok and (not blocked_tok) and trig_idle,
            f"trig_tok={trig_tok} blocked={blocked_tok} trig_idle={trig_idle}",
        )

        # 23. 429 RESOURCE_EXHAUSTED formats cleanly in Chinese without leaking raw AGY_ERROR JSON
        quota_stderr = (
            "error: Individual quota reached. Please upgrade your subscription to increase your limits. "
            "Resets in 60h35m14s.\n"
            'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)","status":"RESOURCE_EXHAUSTED","error_code":429}'
        )
        fmt_429 = br.format_agy_error(1, "", quota_stderr, active_model="gemini-4-neon-high")
        fmt_other = br.format_agy_error(1, "", 'boom error\nAGY_ERROR: {"error_id":"secret-123"}', active_model="gemini-4-neon-high")
        check(
            "BR-23 429额度耗尽友好提示并剥离原始AGY_ERROR JSON",
            "60 小时 35 分钟" in fmt_429
            and "gemini-4-neon-high" in fmt_429
            and "没有自动换模型" in fmt_429
            and "AGY_ERROR" not in fmt_429
            and "AGY_ERROR" not in fmt_other
            and "boom error" in fmt_other,
            f"fmt_429={fmt_429[:100]} fmt_other={fmt_other}",
        )

        # 24. /model manual override + /model reset + /compact command
        mdl_msgs: list[str] = []
        seen_cmds: list[list[str]] = []
        mdl_store = aps.ApprovalStore(Path(td) / "mdl_approvals")
        st_mdl = br.load_state(ws / "mdl_state.json")
        st_mdl = br.handle_message(
            {"chat": {"id": 123456}, "text": "/model gemini-4-neon-medium"},
            allowed_chat_id="123456",
            state=st_mdl,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: mdl_msgs.append(t),
            exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("/model must not call LLM")),
            extra_dirs=[dbx],
            approval_store=mdl_store,
        )

        def _cap_cmd(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            seen_cmds.append(list(cmd))
            if cmd[2].startswith("【只读校对】"):
                return memory_checks.verified()
            if "系统后台静默记忆整理" in cmd[2]:
                (ws / "MEMORY_COMPACT.md").write_text("# 热工作台\n- 示例争议\n", encoding="utf-8")
                return 0, json.dumps({"response": "记忆整理完成", "conversation_id": "cid-mdl-1"}), ""
            return 0, json.dumps({"response": "收到", "conversation_id": "cid-mdl-1"}), ""

        st_mdl = br.handle_message(
            {"chat": {"id": 123456}, "text": "继续分析"},
            allowed_chat_id="123456",
            state=st_mdl,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: mdl_msgs.append(t),
            exec_agy_fn=_cap_cmd,
            extra_dirs=[dbx],
            approval_store=mdl_store,
        )
        st_mdl = br.handle_message(
            {"chat": {"id": 123456}, "text": "/compact"},
            allowed_chat_id="123456",
            state=st_mdl,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: mdl_msgs.append(t),
            exec_agy_fn=_cap_cmd,
            extra_dirs=[dbx],
            approval_store=mdl_store,
        )
        st_mdl = br.handle_message(
            {"chat": {"id": 123456}, "text": "/model reset"},
            allowed_chat_id="123456",
            state=st_mdl,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: mdl_msgs.append(t),
            exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("/model reset must not call LLM")),
            extra_dirs=[dbx],
            approval_store=mdl_store,
        )
        check(
            "BR-24 /model显式手动覆盖与重置及/compact手动压缩生效",
            st_mdl.get("model_override") is None
            and st_mdl.get("conversation_id") is None
            and len(seen_cmds) == 3
            and "gemini-4-neon-medium" in seen_cmds[0]
            and any("聊天记录整理好了" in m for m in mdl_msgs)
            and any("已恢复默认模型" in m for m in mdl_msgs),
            f"cmds={len(seen_cmds)} msgs={mdl_msgs}",
        )

        # 25. Imminent attachment hint extends debounce grace so follow-up PDF merges in one batch
        clock = [0.0]

        def _fake_now() -> float:
            return clock[0]

        def _fake_poll(offset: int, wait_s: int) -> list[dict]:
            clock[0] += float(wait_s)
            if 3.5 <= clock[0] < 4.5:
                return [
                    {
                        "update_id": 500,
                        "message": {
                            "chat": {"id": 123456},
                            "document": {"file_id": "doc_late", "file_name": "查档.pdf"},
                        },
                    }
                ]
            return []

        b_att, _ = br.drain_coalesce_updates(
            {"chat": {"id": 123456}, "text": "查到了这个了"},
            [],
            allowed_chat_id="123456",
            state={"offset": 499},
            poll_fn=_fake_poll,
            now_fn=_fake_now,
            debounce_seconds=2.5,
            max_wait_seconds=12.0,
        )
        check(
            "BR-25 短提示词触发附件等待宽限并将紧随PDF合并为同一轮",
            br.expects_imminent_attachment({"text": "查到了这个了"})
            and not br.expects_imminent_attachment({"text": "请问起诉状怎么改"})
            and len(b_att) == 2
            and bool(b_att[1].get("document")),
            f"batch_len={len(b_att)}",
        )

        # 26. Zero-token commands: /help, /cases, /sessions, /pending, /search (SQLite FTS5)
        import case_search_index as csi  # noqa: PLC0415
        import case_state as cs_mod  # noqa: PLC0415

        cases_root = Path(td) / "cases_root"
        case_sub = cases_root / "民事诉讼" / "示例测试案"
        case_sub.mkdir(parents=True, exist_ok=True)
        (case_sub / "笔录.md").write_text(
            "案号：（2026）示0001民初9001号\n联系人：示例联系人，联系电话：13900008899，公司：示例测试公司。\n",
            encoding="utf-8",
        )
        search_db = Path(td) / "case_search.db"
        idx_res = csi.update_index(cases_root, search_db)
        cstate_dir = Path(td) / "case_states"
        cs_store = cs_mod.CaseStateStore(cstate_dir)
        cs_store.create(case_id="case-demo-1", title="示例在办民事案", track="judicial", stage="awaiting_reply")
        sess_dir = Path(td) / "sess_view"
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "womail.session.json").write_text(
            json.dumps({"channel": "womail", "status": "AUTH_OK", "note": "SMTP正常"}, ensure_ascii=False),
            encoding="utf-8",
        )
        zero_msgs: list[str] = []
        for cmd_txt in ("/help", "/cases", "/sessions", "/pending", "/search 示例联系人"):
            br.handle_message(
                {"chat": {"id": 123456}, "text": cmd_txt},
                allowed_chat_id="123456",
                state=br.load_state(ws / "zero_state.json"),
                workspace=ws,
                agy_bin="agy",
                model="gemini-4-neon-high",
                mode=None,
                send_text_fn=lambda c, t: zero_msgs.append(t),
                exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError(f"{cmd_txt} must not call LLM")),
                extra_dirs=[dbx],
                approval_store=store,
                search_db_path=search_db,
                sessions_dir=sess_dir,
                case_state_dir=cstate_dir,
                ledger_path=Path(td) / "no_ledger.md",
            )
        check(
            "BR-26 /help /cases /sessions /pending /search全量零额度秒查与FTS5联系人检索",
            idx_res.get("ok")
            and len(zero_msgs) == 5
            and "/search" not in zero_msgs[0]
            and "搜一下" in zero_msgs[0]
            and "示例在办民事案" in zero_msgs[1]
            and "沃邮箱" in zero_msgs[2]
            and "已登录" in zero_msgs[2]
            and "13900008899" in zero_msgs[4]
            and "（2026）示0001民初9001号" in zero_msgs[4],
            f"idx={idx_res} lens={[len(m) for m in zero_msgs]} search={zero_msgs[4][:90]}",
        )

        # 27. Live progress indicator starts, edits in place, and clears after subprocess completes
        prog_events: list[tuple[str, Any]] = []
        rc_prog, out_prog, _ = br._run_with_keepalive(
            [sys.executable, "-c", "import time; time.sleep(0.18); print('done')"],
            str(ws),
            None,
            progress_start_fn=lambda txt: prog_events.append(("start", txt)) or 999,
            progress_edit_fn=lambda mid, txt: prog_events.append(("edit", mid)) or True,
            progress_clear_fn=lambda mid: prog_events.append(("clear", mid)) or True,
            progress_delay_seconds=0.04, progress_interval_seconds=0.05,
            loop_sleep_seconds=0.01,
            stage_fn=lambda: "正在帮你查询" if prog_events else "我在处理，好了告诉你",
        )
        check(
            "BR-27 长任务原地进度消息自动创建、刷新并在完成后清理",
            rc_prog == 0
            and "done" in out_prog
            and any(e[0] == "start" for e in prog_events)
            and any(e[0] == "edit" and e[1] == 999 for e in prog_events)
            and any(e[0] == "clear" and e[1] == 999 for e in prog_events),
            f"events={prog_events}",
        )

        # 28. Smart interjection: status ping does not kill; late follow-up queues instead of killing
        ping_replies: list[str] = []
        late_out: list[dict] = []
        late_clock = [0.0]

        def _late_now() -> float:
            return late_clock[0]

        polled_once = [False]

        def _late_poll(offset: int, timeout_s: int) -> list[dict]:
            if polled_once[0]:
                return []
            polled_once[0] = True
            return [
                {"update_id": 701, "message": {"chat": {"id": 123456}, "text": "好了吗？"}},
                {"update_id": 702, "message": {"chat": {"id": 123456}, "text": "顺便再查一下另一个案子"}},
            ]

        def _late_exec(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            late_clock[0] = 35.0
            # Simulate a poll happening mid-run at t=35s (beyond 20s late_queue_seconds)
            return br.INTERRUPTED_RC, "", "interrupted_by_user"

        st_late = br.load_state(ws / "late_state.json")
        br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "帮我起草诉状"}],
            allowed_chat_id="123456",
            state=st_late,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: ping_replies.append(t),
            exec_agy_fn=_late_exec,
            extra_dirs=[dbx],
            approval_store=mdl_store,
            interrupt_poll_fn=_late_poll,
            interrupt_updates_out=late_out,
            late_queue_seconds=20.0,
            now_fn=_late_now,
        )
        check(
            "BR-28 催问进度不杀进程且超时补充自动排队而非打断重跑",
            br.is_status_ping({"text": "好了吗？"})
            and br.is_urgent_correction({"text": "不对，改一下"})
            and any("还在帮你办" in r for r in ping_replies)
            and not any("避免打断前序进度" in r for r in ping_replies)
            and [u["update_id"] for u in late_out] == [702],
            f"replies={ping_replies} queued={late_out}",
        )

        # 29. default_extra_dirs includes LEGAL_CASES_DIR and ADVISOR_CONFIG_DIR when present
        old_lc = os.environ.get("LEGAL_CASES_DIR")
        old_ac = os.environ.get("ADVISOR_CONFIG_DIR")
        os.environ["LEGAL_CASES_DIR"] = str(cases_root)
        os.environ["ADVISOR_CONFIG_DIR"] = str(sess_dir)
        try:
            edirs = br.default_extra_dirs()
        finally:
            if old_lc is None:
                os.environ.pop("LEGAL_CASES_DIR", None)
            else:
                os.environ["LEGAL_CASES_DIR"] = old_lc
            if old_ac is None:
                os.environ.pop("ADVISOR_CONFIG_DIR", None)
            else:
                os.environ["ADVISOR_CONFIG_DIR"] = old_ac
        check(
            "BR-29 default_extra_dirs自动挂载案卷与配置目录消除沙箱只读报错",
            cases_root in edirs and sess_dir in edirs,
            f"edirs={edirs}",
        )

        # 30. Muse UX: safe Telegram HTML rendering, paragraph chunking, /done zero-token dismiss, and callback markup cleanup
        import tg_client as tgc  # noqa: PLC0415

        rendered_html = tgc.markdown_to_telegram_html("### 标题\n**加粗** 与 `code <1>` & 文本")
        long_paras = ("第一段内容。" * 400) + "\n\n" + ("第二段内容。" * 400)
        chunks = tgc.split_telegram_chunks(long_paras, max_len=2500)

        # /done 1 closes CaseStateStore deadline + dismisses notify state with zero LLM calls
        done_case_dir = Path(td) / "done_cases"
        done_store = cs_mod.CaseStateStore(done_case_dir)
        done_store.create(case_id="case-done-1", title="示例已办民事案", track="judicial", stage="submitted")
        import datetime as _dt_mod  # noqa: PLC0415

        soon_due = (_dt_mod.datetime.now(br.TZ).date() + _dt_mod.timedelta(days=1)).isoformat()
        done_store.add_deadline("case-done-1", name="寄送纸质材料", date=soon_due, source="court_online")
        done_ns_file = Path(td) / "done_notify_state.json"
        old_ns_env = os.environ.get("DEADLINE_NOTIFY_STATE_FILE")
        os.environ["DEADLINE_NOTIFY_STATE_FILE"] = str(done_ns_file)
        done_msgs: list[str] = []
        try:
            br.handle_message(
                {"chat": {"id": 123456}, "text": "/done 1"},
                allowed_chat_id="123456",
                state=br.load_state(ws / "done_state.json"),
                workspace=ws,
                agy_bin="agy",
                model="gemini-4-neon-high",
                mode=None,
                send_text_fn=lambda c, t: done_msgs.append(t),
                exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("/done must not call LLM")),
                extra_dirs=[dbx],
                approval_store=store,
                case_state_dir=done_case_dir,
                ledger_path=Path(td) / "no_ledger.md",
            )
            after_cases_txt = br.format_cases_overview(
                case_state_dir=done_case_dir,
                ledger_path=Path(td) / "no_ledger.md",
            )
        finally:
            if old_ns_env is None:
                os.environ.pop("DEADLINE_NOTIFY_STATE_FILE", None)
            else:
                os.environ["DEADLINE_NOTIFY_STATE_FILE"] = old_ns_env

        # Callback cancel clears inline keyboard markup on the original message
        cleared_markups: list[tuple[str, int]] = []
        rec_cb = store.create(
            channel="womail",
            target_label="测试机关",
            summary="测试取消按钮清理",
            payload={"to": ["office@example.gov.cn"], "subject": "测试", "attachments": []},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        br.handle_callback_query(
            {"id": "cb_clean", "data": f"apr:cancel:{rec_cb['approval_id']}", "message": {"chat": {"id": 123456}, "message_id": 888}},
            allowed_chat_id="123456",
            state=state,
            approval_store=store,
            send_text_fn=lambda c, t: None,
            clear_markup_fn=lambda c, mid: cleared_markups.append((c, mid)),
        )
        # /sessions renders JIT on-demand text for expired sessions and hides hotline12345
        (sess_dir / "court_online.session.json").write_text(
            json.dumps({"channel": "court_online", "status": "AUTH_REQUIRED", "note": "expired"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (sess_dir / "hotline12345_guangzhou.session.json").write_text(
            json.dumps({"channel": "hotline12345_guangzhou", "status": "AUTH_REQUIRED"}, ensure_ascii=False),
            encoding="utf-8",
        )
        sess_txt = br.format_sessions_overview(sess_dir)
        check(
            "BR-30 Muse体验升级：HTML安全渲染、段落切分、/done零额度消警、按钮清残留与按需登录展示",
            "<b>标题</b>" in rendered_html
            and "<b>加粗</b>" in rendered_html
            and "<code>code &lt;1&gt;</code>" in rendered_html
            and len(chunks) == 2
            and chunks[0].endswith("第一段内容。")
            and any("已标记完成" in m for m in done_msgs)
            and "寄送纸质材料" not in after_cases_txt
            and cleared_markups == [("123456", 888)]
            and "用时需要登录" in sess_txt
            and "hotline12345" not in sess_txt
            and "帮我登人民" not in br.format_help_message(),
            f"html={rendered_html} chunks={len(chunks)} done={done_msgs} cleared={cleared_markups}",
        )

        # 31. Emergency hard-limit compaction & semantic live progress stage inference
        hard_brain = Path(td) / "hard_brain"
        hard_dir = hard_brain / "conv-hard-1" / ".system_generated" / "logs"
        hard_dir.mkdir(parents=True, exist_ok=True)
        (hard_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 5000,
                    "cache_read_tokens": 250000,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 scripts/build_pleading.py"}}],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        hard_compact = br.should_compact_memory(
            {"conversation_id": "conv-hard-1", "turn_count": 2, "approx_chars": 1000},
            has_pending_approval=True,
            max_context_tokens=120000,
            hard_context_tokens=240000,
            brain_root=hard_brain,
        )
        inferred_stage = br._infer_live_progress_stage("conv-hard-1", brain_root=hard_brain)
        check(
            "BR-31 超240k硬上限强制安全压缩防卡死且实时进度条识别语义阶段",
            hard_compact is True and "排版文书" in inferred_stage,
            f"hard_compact={hard_compact} stage={inferred_stage}",
        )

        q_cards: list[tuple[str, dict]] = []
        q_texts: list[str] = []
        q_store = aps.ApprovalStore(Path(td) / "quota_approvals")
        st_q = br.load_state(ws / "quota_state.json")
        quota_429_err = (
            "error: Individual quota reached. Resets in 4h16m.\n"
            'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)","status":"RESOURCE_EXHAUSTED","error_code":429}'
        )
        st_q = br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "帮我看看示例行政诉讼案是否适用中止审理？"}],
            allowed_chat_id="123456",
            state=st_q,
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: q_texts.append(t),
            send_card_fn=lambda c, t, kb: q_cards.append((t, kb)),
            exec_agy_fn=lambda c, cwd: (1, "", quota_429_err),
            extra_dirs=[dbx],
            approval_store=q_store,
        )
        qw = st_q.get("quota_wait") or {}
        card_txt_429 = q_cards[0][0] if q_cards else ""
        import datetime as _dt_q
        night_ts = _dt_q.datetime(2026, 12, 16, 0, 7, 0, tzinfo=br.TZ).timestamp()
        night_qinfo = br.parse_agy_quota_error("", quota_429_err, now_ts=night_ts)
        night_kb = br.build_quota_wait_markup(night_qinfo or {})
        night_txt = br.format_agy_error(
            1, "", quota_429_err, active_model="gemini-4-neon-high", saved_prompt=True, now_ts=night_ts
        )
        rec_cards: list[tuple[str, dict]] = []
        rec_texts: list[str] = []
        notified_early = br.maybe_notify_quota_recovered(
            st_q,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rec_texts.append(t),
            send_card_fn=lambda c, t, kb: rec_cards.append((t, kb)),
            now_ts=float(qw.get("notify_at") or 0) - 10.0,
        )
        notified_due = br.maybe_notify_quota_recovered(
            st_q,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rec_texts.append(t),
            send_card_fn=lambda c, t, kb: rec_cards.append((t, kb)),
            now_ts=float(qw.get("notify_at") or 0) + 5.0,
        )
        retry_out: list[dict] = []
        q_cleared: list[tuple[str, int]] = []
        st_q = br.handle_callback_query(
            {
                "id": "cb-q-retry",
                "data": rec_cards[0][1]["inline_keyboard"][0][0]["callback_data"],
                "message": {"chat": {"id": 123456}, "message_id": 901},
            },
            allowed_chat_id="123456",
            state=st_q,
            approval_store=q_store,
            send_text_fn=lambda c, t: q_texts.append(t),
            clear_markup_fn=lambda c, mid: q_cleared.append((c, mid)),
            retry_batch_out=retry_out,
        )
        st_retry_fail = {
            "quota_wait": {
                "model": "gemini-4-neon-high",
                "notify_at": 100.0,
                "notify_enabled": True,
                "notified": False,
                "pending_batch": [{"chat": {"id": 123456}, "text": "原问题"}],
                "prompt_preview": "原问题",
            }
        }
        try:
            br.maybe_notify_quota_recovered(
                st_retry_fail,
                allowed_chat_id="123456",
                send_text_fn=lambda c, t: None,
                send_card_fn=lambda c, t, kb: (_ for _ in ()).throw(RuntimeError("network blip")),
                now_ts=120.0,
            )
            fail_raised = False
        except RuntimeError:
            fail_raised = True
        notified_still_false = st_retry_fail["quota_wait"]["notified"] is False
        check(
            "BR-32 429额度满去命令行与备用模型干扰、静默记下问题、夜间勿扰顺延并支持恢复主动提醒与一键重跑",
            len(q_cards) == 1
            and "/model" not in card_txt_429
            and "我记下了刚才的问题" in card_txt_429
            and "gemini" not in card_txt_429
            and bool(night_qinfo and night_qinfo.get("deferred_by_quiet"))
            and "04:23" in night_txt
            and "08:30" in night_txt
            and bool(night_kb and any("04:23" in btn["text"] for btn in night_kb["inline_keyboard"][0]))
            and notified_early is False
            and notified_due is True
            and fail_raised is True
            and notified_still_false is True
            and len(rec_cards) == 1
            and "已恢复" not in rec_cards[0][0]
            and any(btn["callback_data"].startswith("quota:retry:") for btn in rec_cards[0][1]["inline_keyboard"][0])
            and len(retry_out) == 1
            and "中止审理" in str(retry_out[0].get("text") or "")
            and st_q["waiting_requests"][0]["retrying"]
            and q_cleared == [("123456", 901)],
            f"card={card_txt_429[:90]} night={night_txt[:90]} rec={len(rec_cards)} retry={retry_out}",
        )

        # BR-33: tg_download_file retries transient SSL/EOF errors and fails fast on non-retryable HTTP 400
        import io
        import ssl
        import urllib.error
        import urllib.request
        from unittest import mock
        import tg_client as tgc

        dl_dir = ws / "tg_dl_retry"
        dl_calls = {"n": 0}

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _flaky_urlopen(url_or_req, timeout=60):
            dl_calls["n"] += 1
            if dl_calls["n"] == 1:
                raise urllib.error.URLError(ssl.SSLEOFError("EOF occurred in violation of protocol"))
            return _FakeResp(b"JPEGDATA123")

        with (
            mock.patch.object(tgc, "tg_call", return_value={"ok": True, "result": {"file_path": "photos/test.jpg"}}),
            mock.patch.object(urllib.request, "urlopen", side_effect=_flaky_urlopen),
            mock.patch.object(tgc.time, "sleep", return_value=None),
        ):
            saved_dl = tgc.tg_download_file("tok", "AgAC_file_id_123", dl_dir, "photo.jpg", retries=3)

        bad_calls = {"n": 0}

        def _http_400_urlopen(url_or_req, timeout=60):
            bad_calls["n"] += 1
            raise urllib.error.HTTPError("https://api.telegram.org/file/bot/x", 400, "Bad Request", {}, None)

        bad_raised = False
        with (
            mock.patch.object(tgc, "tg_call", return_value={"ok": True, "result": {"file_path": "photos/bad.jpg"}}),
            mock.patch.object(urllib.request, "urlopen", side_effect=_http_400_urlopen),
            mock.patch.object(tgc.time, "sleep", return_value=None),
        ):
            try:
                tgc.tg_download_file("tok", "AgAC_bad_400", dl_dir, "bad.jpg", retries=3)
            except urllib.error.HTTPError:
                bad_raised = True

        check(
            "BR-33 tg_download_file 遇到瞬时 SSL EOF 自动重试落盘，遇到不可重试 HTTP 400 快速失败",
            saved_dl.is_file()
            and saved_dl.read_bytes() == b"JPEGDATA123"
            and dl_calls["n"] == 2
            and bad_raised is True
            and bad_calls["n"] == 1,
            f"dl_calls={dl_calls['n']} bad_calls={bad_calls['n']} bad_raised={bad_raised}",
        )

        # BR-34: drain_coalesce_updates keeps collected batch when poll_fn throws transient SSL error
        coal_state = {"offset": 100}
        coal_msg = {"chat": {"id": 123456}, "text": "发你一张截图"}
        coal_tick = {"t": 0.0}

        def _coal_now():
            coal_tick["t"] += 0.2
            return coal_tick["t"]

        b_err, rem_err = br.drain_coalesce_updates(
            coal_msg,
            [],
            allowed_chat_id="123456",
            state=coal_state,
            poll_fn=lambda off, w: (_ for _ in ()).throw(ssl.SSLEOFError("EOF during coalesce")),
            now_fn=_coal_now,
            debounce_seconds=2.5,
            max_wait_seconds=10.0,
        )
        check(
            "BR-34 drain_coalesce_updates 合并等待期间遇到网络异常保留已收消息不丢弃",
            b_err == [coal_msg] and rem_err == [],
            f"b_err={b_err} rem_err={rem_err}",
        )

        # BR-35: runtime_error recovery replays normal in-flight batch up to max_attempts, then notifies & clears; never auto-replays approval commit
        rt_state_file = ws / "rt_bridge_state.json"
        rt_state = br.load_state(rt_state_file)
        rt_batch = [{"chat": {"id": 123456}, "text": "帮我起草撤回行政复议申请书"}]
        br.begin_in_flight_turn(rt_state, rt_state_file, rt_batch, [])
        rt_notices: list[str] = []
        rt_first, _ = br.recover_in_flight_state(
            rt_state,
            rt_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rt_notices.append(t),
            max_attempts=2,
            reason="runtime_error",
        )
        rt_second, _ = br.recover_in_flight_state(
            rt_state,
            rt_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rt_notices.append(t),
            max_attempts=2,
            reason="runtime_error",
        )
        rt_third, _ = br.recover_in_flight_state(
            rt_state,
            rt_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rt_notices.append(t),
            max_attempts=2,
            reason="runtime_error",
        )
        rt_commit_notices: list[str] = []
        br.begin_in_flight_turn(rt_state, rt_state_file, [{"chat": {"id": 123456}, "text": "2259"}], [])
        rt_commit_res, _ = br.recover_in_flight_state(
            rt_state,
            rt_state_file,
            allowed_chat_id="123456",
            send_text_fn=lambda c, t: rt_commit_notices.append(t),
            reason="runtime_error",
        )
        check(
            "BR-35 运行期异常恢复支持重放普通消息并记录开始时间，超限清晰通知且严禁重放提交确认",
            rt_first == rt_batch
            and rt_second == rt_batch
            and rt_third is None
            and rt_state.get("in_flight_batch") is None
            and rt_state.get("in_flight_started_at") is None
            and any("自动重试" in n for n in rt_notices)
            and any("暂停自动重试" in n for n in rt_notices)
            and rt_commit_res is None
            and any("未自动重跑" in n for n in rt_commit_notices),
            f"notices={rt_notices} commit_notices={rt_commit_notices}",
        )

        # BR-36: post-reply media delivery failure degrades gracefully without throwing & re-running agy
        media_ws = ws / "media_ws"
        media_ws.mkdir(parents=True, exist_ok=True)
        out_img = media_ws / "outbound" / "preview.png"
        out_img.parent.mkdir(parents=True, exist_ok=True)
        out_img.write_bytes(b"PNG")
        media_texts: list[str] = []
        st_media = br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "生成预览图"}],
            allowed_chat_id="123456",
            state={"conversation_id": None, "turn_count": 0, "approx_chars": 0},
            workspace=media_ws,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda c, t: media_texts.append(t),
            send_photo_fn=lambda c, p, cap: (_ for _ in ()).throw(ssl.SSLEOFError("photo upload eof")),
            exec_agy_fn=lambda cmd, cwd: (
                0,
                json.dumps(
                    {
                        "conversation_id": "cid-media-1",
                        "response": f"已生成预览图。\n[SEND_PHOTO: {out_img}]",
                    }
                ),
                "",
            ),
        )
        check(
            "BR-36 主回复已发出后若附件上传断链则降级文字提示，不抛异常导致 agy 重跑",
            st_media.get("conversation_id") == "cid-media-1"
            and st_media.get("turn_count") == 1
            and any("已生成预览图" in t for t in media_texts)
            and any("重发附件" in t and "preview.png" in t for t in media_texts),
            f"state={st_media} texts={media_texts}",
        )

        chl_dir_37 = Path(td) / "chl_37"
        chl_store_37 = ac.AuthChallengeStore(chl_dir_37)
        chl_rec_37 = chl_store_37.create_challenge(channel="12315", kind="captcha", ttl_seconds=120)
        br37_texts: list[str] = []
        br37_polled = {"done": False}
        br37_consumed: dict[str, str | None] = {"code": None}

        def _poll_code_mid_run(offset: int, timeout_s: int):
            if not br37_polled["done"]:
                br37_polled["done"] = True
                return [{"update_id": 9901, "message": {"chat": {"id": 123456}, "text": "A7K9"}}]
            return []

        def _fake_keepalive(cmd, cwd, hb, typing_fn, interrupt_check_fn=None, **kwargs):
            # Trigger interrupt_check_fn while login subprocess is waiting on AuthChallengeStore
            was_interrupted = interrupt_check_fn() if interrupt_check_fn else False
            br37_consumed["code"] = chl_store_37.try_consume_code(str(chl_rec_37["challenge_id"]))
            if was_interrupted:
                return br.INTERRUPTED_RC, "", "interrupted_by_user"
            return 0, json.dumps({"conversation_id": "cid-37", "response": "12315 登录完成并已核查完毕。"}), ""

        orig_keepalive = br._run_with_keepalive
        try:
            br._run_with_keepalive = _fake_keepalive
            st_37 = br.handle_message_batch(
                messages=[{"chat": {"id": 123456}, "text": "帮我查全国12315那3件举报进度"}],
                allowed_chat_id="123456",
                state={"offset": 9900, "conversation_id": None, "turn_count": 0, "approx_chars": 0},
                workspace=ws,
                agy_bin="agy",
                model=None,
                mode=None,
                send_text_fn=lambda c, t: br37_texts.append(t),
                challenge_store=chl_store_37,
                interrupt_poll_fn=_poll_code_mid_run,
            )
        finally:
            br._run_with_keepalive = orig_keepalive

        check(
            "BR-37 同步登录等码期间用户回复验证码直通消费且不中断杀死agy/登录子进程",
            br37_consumed["code"] == "A7K9"
            and st_37.get("conversation_id") == "cid-37"
            and any("收到验证码" in t for t in br37_texts)
            and any("12315 登录完成" in t for t in br37_texts),
            f"code={br37_consumed['code']} state={st_37} texts={br37_texts}",
        )

        # 38. Live progress ignores stale prior-turn tool calls, tracks new web_agent calls, and uses concise progressive copy
        br38_brain = ws / "brain_38"
        br38_log = br38_brain / "conv-38" / ".system_generated" / "logs" / "transcript.jsonl"
        br38_log.parent.mkdir(parents=True, exist_ok=True)
        br38_log.write_text(
            json.dumps({"tool_calls": [{"name": "run_command", "args": {"cmd": "python3 scripts/case_state.py"}}]}) + "\n",
            encoding="utf-8",
        )
        turn_offset = br._transcript_size_bytes("conv-38", brain_root=br38_brain)
        init_stage = br._infer_initial_stage_from_prompt("帮我查法院立案进度")
        # Before current turn writes any new tool call, prior-turn case_state must not bleed in
        stale_avoided = br._infer_live_progress_stage(
            "conv-38",
            brain_root=br38_brain,
            since_offset=turn_offset,
            fallback_stage=init_stage,
        )
        with br38_log.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"tool_calls": [{"name": "run_command", "args": {"cmd": "advisor_ops.py web-agent"}}]}) + "\n"
            )
        live_stage = br._infer_live_progress_stage(
            "conv-38",
            brain_root=br38_brain,
            since_offset=turn_offset,
            fallback_stage=init_stage,
        )
        msg_10s = br._format_live_progress_text(live_stage, 10.0)
        msg_45s = br._format_live_progress_text(live_stage, 45.0)
        msg_100s = br._format_live_progress_text(live_stage, 100.0)
        os.environ["PROGRESS_TEMPLATE"] = "🔄 {stage} ({elapsed})"
        try:
            msg_custom = br._format_live_progress_text(live_stage, 12.0)
        finally:
            os.environ.pop("PROGRESS_TEMPLATE", None)
        check(
            "BR-38 进度提示不再串显上轮台账标签、精准识别视觉代理阶段且旧模板不再显示时长",
            stale_avoided == "正在核查法院在线平台"
            and live_stage == "正在帮你操作网页"
            and "想中止" not in msg_10s
            and "好了告诉你" in msg_45s
            and "好了告诉你" in msg_100s
            and msg_custom == msg_10s,
            f"stale={stale_avoided} live={live_stage} m10={msg_10s} custom={msg_custom}",
        )

        # 39. Muse-style parallel worker pool runs independent mid-run requests concurrently without killing main task
        import parallel_worker_pool as pwp
        import threading as _threading

        par_pool = pwp.ParallelWorkerPool(max_workers=1, status_path=ws / "par_status.json")
        par_texts: list[str] = []
        par_cmds: list[list[str]] = []
        par_pctx = ws / "par_proactive.txt"
        par_clock = [0.0]
        par_polled = [False]
        par_deferred: list[dict] = []
        par_gate = _threading.Event()

        def _par_poll(offset: int, timeout_s: int) -> list[dict]:
            if par_polled[0]:
                return []
            par_polled[0] = True
            return [
                {"update_id": 801, "message": {"chat": {"id": 123456}, "text": "帮我查一下广州12315投诉进度"}},
                {"update_id": 802, "message": {"chat": {"id": 123456}, "text": "顺便再查一下另一个信访案件"}},
            ]

        def _par_exec(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            par_cmds.append(cmd)
            if "并行后台任务模式" in " ".join(cmd):
                par_gate.wait(timeout=3.0)
                return 0, json.dumps({"response": "12315 进度已查：目前处于已立案调查阶段。"}), ""
            par_clock[0] = 25.0
            return br.INTERRUPTED_RC, "", "interrupted_by_user"

        br.handle_message_batch(
            messages=[{"chat": {"id": 123456}, "text": "帮我起草一份行政起诉状"}],
            allowed_chat_id="123456",
            state={"offset": 800, "conversation_id": "conv-main-39", "turn_count": 2, "approx_chars": 500},
            workspace=ws,
            agy_bin="agy",
            model="gemini-4-neon-high",
            mode=None,
            send_text_fn=lambda c, t: par_texts.append(t),
            exec_agy_fn=_par_exec,
            extra_dirs=[dbx],
            approval_store=store,
            proactive_context_file=par_pctx,
            interrupt_poll_fn=_par_poll,
            interrupt_updates_out=par_deferred,
            now_fn=lambda: par_clock[0],
            parallel_pool=par_pool,
            parallel_dispatch_seconds=12.0,
            late_queue_seconds=20.0,
        )
        par_gate.set()
        par_pool.wait_all(timeout=5.0)
        worker_cmds = [c for c in par_cmds if "并行后台任务模式" in " ".join(c)]
        par_handoff_file = par_pctx.parent / "parallel_handoffs.txt"
        pctx_content = par_handoff_file.read_text(encoding="utf-8") if par_handoff_file.is_file() else ""
        check(
            "BR-39 Muse式并行工作池立即并发处理独立新任务(不碰主--conversation)、独立回写parallel_handoffs且满载回退排队",
            len(worker_cmds) == 1
            and "--conversation" not in worker_cmds[0]
            and not any("已并行开办" in t for t in par_texts)
            and any("已立案调查" in t for t in par_texts)
            and "[并行任务已完成]" in pctx_content
            and len(par_deferred) == 1
            and par_deferred[0]["update_id"] == 802
            and par_pool.active_count() == 0,
            f"workers={len(worker_cmds)} deferred={len(par_deferred)} texts={par_texts}",
        )

        # 40. Parallel dispatch strictly blocks commands, confirmations, continuations, media, and active auth challenges
        rec40 = store.create(
            channel="womail",
            target_label="沃邮箱 -> test@example.gov.cn",
            summary="测试并发安全拦截",
            payload={"to": ["test@example.gov.cn"]},
            gate_report={"passed": True, "errors": []},
        )
        code40 = str(rec40.get("confirm_code") or "4829")
        blocked_cases = [
            {"text": "/new"},
            {"text": code40},
            {"text": "确认提交 1"},
            {"text": "补充一下刚才那份起诉状的事实"},
            {"text": "帮我看看这张图", "photo": [{"file_id": "f1"}]},
        ]
        all_blocked = all(
            not pwp.can_dispatch_in_parallel(
                m, state={"pending_revision_approval_id": None}, approval_store=store
            )
            for m in blocked_cases
        )
        rev_blocked = not pwp.can_dispatch_in_parallel(
            {"text": "帮我查一下广州12315投诉进度"},
            state={"pending_revision_approval_id": rec40["approval_id"]},
            approval_store=store,
        )
        safe_allowed = pwp.can_dispatch_in_parallel(
            {"text": "帮我查一下广州12315投诉进度"},
            state={"pending_revision_approval_id": None},
            approval_store=store,
        )
        check(
            "BR-40 并行分发严格拦截斜杠命令/4位确认码/续说补充/图片附件与待修订态，仅放行独立纯文本任务",
            all_blocked and rev_blocked and safe_allowed,
            f"blocked={all_blocked} rev={rev_blocked} safe={safe_allowed}",
        )

        # 41. A slow chat turn still starts login immediately. Old buttons remain usable.
        clean41, btns41 = br.extract_and_strip_login_buttons(
            "方便时点一下完成验证。[LOGIN_BUTTON: petition:guangdong]"
        )
        cards41: list[tuple[str, dict]] = []
        texts41: list[str] = []
        launched41: list[list[str]] = []
        clock_ticks41 = iter([100.0, 260.0])  # 160s elapsed >= 90s auto-defer threshold
        st41: dict = {"offset": 0, "conversation_id": None}
        st41 = br.handle_message_batch(
            [{"chat": {"id": 999}, "text": "帮我把示例省级信访那件排进自动跟进"}],
            allowed_chat_id="999",
            state=st41,
            workspace=ws,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda _c, t: texts41.append(t),
            send_card_fn=lambda _c, t, kb: cards41.append((t, kb)),
            exec_agy_fn=lambda cmd, _cwd: (
                launched41.append(cmd) or (0, '{"status":"AUTH_OK"}', "")
                if "advisor_ops.py" in " ".join(cmd)
                else (
                    0,
                    json.dumps(
                        {
                            "conversation_id": "cid-41",
                            "response": "已排入今晚 20:30 队列，接下来需要续登。\n[START_LOGIN: petition:guangdong]",
                        },
                        ensure_ascii=False,
                    ),
                    "",
                )
            ),
            now_fn=lambda: next(clock_ticks41, 260.0),
            login_auto_defer_seconds=90.0,
        )
        cb_texts41: list[str] = []
        cb_ans41: list[str] = []
        cb_cmds41: list[list[str]] = []
        cb_cleared41: list[int] = []
        resume41_path = ws / "post_login_resume_41.json"
        old_resume_env = os.environ.get("POST_LOGIN_RESUME_FILE")
        os.environ["POST_LOGIN_RESUME_FILE"] = str(resume41_path)
        try:
            st41["deferred_login_prompts"] = {"petition:guangdong": {"prompt": "帮我把示例省级信访那件排进自动跟进"}}
            st41 = br.handle_callback_query(
                {
                    "id": "cb-login-1",
                    "data": "login:petition:guangdong",
                    "message": {"chat": {"id": 999}, "message_id": 4101},
                },
                allowed_chat_id="999",
                state=st41,
                approval_store=store,
                send_text_fn=lambda _c, t: cb_texts41.append(t),
                answer_cb_fn=lambda _cid, t: cb_ans41.append(t),
                clear_markup_fn=lambda _c, mid: cb_cleared41.append(mid),
                workspace=ws,
                exec_login_fn=lambda cmd, _cwd: cb_cmds41.append(cmd),
            )
            resume_created_on_click = resume41_path.is_file() and (
                "帮我把示例省级信访那件排进自动跟进" in resume41_path.read_text(encoding="utf-8")
            )
        finally:
            if old_resume_env is None:
                os.environ.pop("POST_LOGIN_RESUME_FILE", None)
            else:
                os.environ["POST_LOGIN_RESUME_FILE"] = old_resume_env
        check(
            "BR-41 耗时超过旧阈值仍直接登录且不发多余过程话，旧按钮可继续使用",
            clean41 == "方便时点一下完成验证。"
            and btns41 == ["petition:guangdong"]
            and len(launched41) == 1 and "guangdong" in launched41[0]
            and not cards41 and not texts41
            and resume_created_on_click
            and len(cb_cmds41) == 1
            and "petition" in cb_cmds41[0]
            and "guangdong" in cb_cmds41[0]
            and cb_cleared41 == [4101]
            and bool(cb_ans41),
            f"launched={launched41} cards={cards41} texts={texts41} cb_cmds={cb_cmds41} resume_ok={resume_created_on_click}",
        )
        # 42. Shared-code batch renders 1 consolidated card (deduped attachments) and groups in /pending
        store42 = aps.ApprovalStore(ws / "approvals_42")
        shared_pdf = ws / "shared_evidence.pdf"
        shared_pdf.write_bytes(b"%PDF-1.4\nshared\n")
        gate42 = {"passed": True, "errors": [], "warnings": []}
        rec42_1 = store42.create(
            channel="womail",
            target_label="沃邮箱 → organ1@example.gov.cn",
            summary="同案第1封信息公开邮件",
            payload={"to": ["organ1@example.gov.cn"], "attachments": [str(shared_pdf)], "batch_id": "matter-batch-42"},
            gate_report=gate42,
        )
        rec42_2 = store42.create(
            channel="womail",
            target_label="沃邮箱 → organ2@example.gov.cn",
            summary="同案第2封执法监督邮件",
            payload={"to": ["organ2@example.gov.cn"], "attachments": [str(shared_pdf)], "batch_id": "matter-batch-42"},
            gate_report=gate42,
        )
        rec42_3 = store42.create(
            channel="womail",
            target_label="沃邮箱 → organ3@example.gov.cn",
            summary="同案第3封补发答复邮件",
            payload={"to": ["organ3@example.gov.cn"], "attachments": [str(shared_pdf)], "batch_id": "matter-batch-42"},
            gate_report=gate42,
        )
        code42 = str(rec42_1["confirm_code"])
        texts42: list[str] = []
        docs42: list[Path] = []
        st42: dict = {"offset": 0, "conversation_id": None}
        st42 = br.handle_message_batch(
            [{"chat": {"id": 999}, "text": "把这三封整理好发我确认"}],
            allowed_chat_id="999",
            state=st42,
            workspace=ws,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda _c, t: texts42.append(t),
            send_doc_fn=lambda _c, p, _cap: docs42.append(p),
            exec_agy_fn=lambda _cmd, _cwd: (
                0,
                json.dumps(
                    {
                        "conversation_id": "cid-42",
                        "response": f"三封邮件已备齐，请核对。[APPROVAL_CARD: {rec42_1['approval_id']}]",
                    },
                    ensure_ascii=False,
                ),
                "",
            ),
            approval_store=store42,
        )
        pending_view42 = br.format_pending_overview(store42)
        check(
            "BR-42 同批[APPROVAL_CARD]自动合并为1张确认卡、去重共享附件并在/pending按1个4位码分组显示",
            code42 == rec42_2["confirm_code"] == rec42_3["confirm_code"]
            and len(docs42) == 1
            and len(texts42) == 2
            and "一起提交这些材料" in texts42[-1]
            and f"「{code42}」" in texts42[-1]
            and "同案第1封信息公开邮件" in texts42[-1]
            and "同案第2封执法监督邮件" in texts42[-1]
            and "同案第3封补发答复邮件" in texts42[-1]
            and texts42[-1] in pending_view42,
            f"docs={len(docs42)} texts={texts42} pending={pending_view42[:160]}",
        )

        check_frozen_commit(store42, rec42_1, rec42_2, rec42_3, code42, gate42, ws, st42, check)
        # 44. Bare natural-language cancel cancels entire single pending batch cleanly
        store44 = aps.ApprovalStore(ws / "approvals_44")
        c44_1 = store44.create(
            channel="womail",
            target_label="沃邮箱 → a@example.gov.cn",
            summary="批取消项1",
            payload={"to": ["a@example.gov.cn"], "batch_id": "cancel-batch-44"},
            gate_report=gate42,
        )
        c44_2 = store44.create(
            channel="womail",
            target_label="沃邮箱 → b@example.gov.cn",
            summary="批取消项2",
            payload={"to": ["b@example.gov.cn"], "batch_id": "cancel-batch-44"},
            gate_report=gate42,
        )
        texts44: list[str] = []
        br.handle_message_batch(
            [{"chat": {"id": 999}, "text": "取消"}],
            allowed_chat_id="999",
            state={"offset": 0, "conversation_id": None},
            workspace=ws,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda _c, t: texts44.append(t),
            exec_agy_fn=lambda _cmd, _cwd: (_ for _ in ()).throw(AssertionError("should not invoke agy on batch cancel")),
            approval_store=store44,
        )
        check(
            "BR-44 仅单批待批时回复「取消」整批作废所有子项并只回1条汇总确认",
            len(texts44) == 1
            and "已批量取消本批共 2 项" in texts44[0]
            and store44.get(c44_1["approval_id"])["status"] == "CANCELLED"
            and store44.get(c44_2["approval_id"])["status"] == "CANCELLED"
            and not store44.has_pending(),
            f"texts={texts44} pending={store44.has_pending()}",
        )

        # 45. Docket preservation in progress qualifier, prefill stage inference, action-phrase matter_ref formatting,
        #     active-case docket deduplication, and upgraded /start dashboard + zero-token menu buttons
        import turn_guard as tg45
        import case_state as cs45

        q_docket45 = tg45.extract_task_qualifier("请核对（2026）示0101行初1234号案行政二审上诉预填", max_len=16)
        stage_prefill45 = br._infer_initial_stage_from_prompt(
            "请帮我把（2026）示0101行初1234号案行政二审上诉在人民法院在线服务完成预填并核对"
        )
        ref_xiang45 = aps.format_matter_ref("向某中级人民法院提起（2026）示0101行初1234号案行政二审上诉（不服一审裁定）")

        cdir45 = ws / "cases_45"
        cstore45 = cs45.CaseStateStore(cdir45)
        cstore45.create(
            case_id="court-aaa1111111",
            title="某法院 （2026）示0101民初8888号 示例案",
            stage="awaiting_reply",
            case_refs={"case_no": "（2026）示0101民初8888号"},
        )
        cstore45.create(
            case_id="ledger-bbb2222222",
            title="（2026）示0101民初8888号 台账重复项",
            stage="awaiting_reply",
            case_refs={"case_no": "(2026)示0101民初8888号"},
        )
        cstore45.create(
            case_id="named-case-8888",
            title="示例原告诉示例被告（2026）示0101民初8888号",
            stage="awaiting_reply",
            case_refs={"case_no": "（2026）示0101民初8888号"},
        )
        cstore45.create(
            case_id="named-case-other",
            title="示例独立在办案",
            stage="drafting",
        )
        active45, _ = br._collect_upcoming_cases_and_deadlines(
            case_state_dir=cdir45,
            ledger_path=ws / "missing_ledger.md",
            horizon_days=14,
        )
        dash45 = br.format_start_dashboard(
            approval_store=store44,
            case_state_dir=cdir45,
            ledger_path=ws / "missing_ledger.md",
            sessions_dir=ws / "empty_sessions_45",
        )
        kb45 = br.build_start_inline_keyboard()
        cb_keys45 = {
            btn["callback_data"]
            for row in kb45["inline_keyboard"]
            for btn in row
        }
        menu_texts45: list[str] = []
        br.handle_callback_query(
            {"id": "cb45-1", "data": "menu:auto_progress", "message": {"chat": {"id": 999}, "message_id": 1}, "from": {"id": 999}},
            allowed_chat_id="999",
            state={"offset": 0, "conversation_id": None},
            approval_store=store44,
            send_text_fn=lambda _c, t: menu_texts45.append(t),
            answer_cb_fn=lambda _id, _txt: None,
        )
        br.handle_callback_query(
            {"id": "cb45-2", "data": "menu:system", "message": {"chat": {"id": 999}, "message_id": 2}, "from": {"id": 999}},
            allowed_chat_id="999",
            state={"offset": 0, "conversation_id": None, "model_override": "demo-model"},
            approval_store=store44,
            send_text_fn=lambda _c, t: menu_texts45.append(t),
            answer_cb_fn=lambda _id, _txt: None,
        )
        check(
            "BR-45 案号完整保留不断字、填表阶段识别、向字句用方引号、同案号在办去重与新版/start看板按钮",
            q_docket45 == "（2026）示0101行初1234号"
            and stage_prefill45 == "正在为你填表准备「（2026）示0101行初1234号」"
            and ref_xiang45.startswith("「向某中级人民法院") and ref_xiang45.endswith("」")
            and len(active45) == 2
            and any(c["case_id"] == "named-case-8888" for c in active45)
            and "在办案件：2 件｜近 14 天待办期限：" in dash45
            and {"menu:auto_progress", "menu:watch_now", "menu:system", "menu:cases", "menu:pending", "menu:help"}.issubset(cb_keys45)
            and len(menu_texts45) == 2
            and "近期自动进展" in menu_texts45[0]
            and "demo-model" in menu_texts45[1],
            f"q={q_docket45!r} stage={stage_prefill45!r} ref={ref_xiang45!r} active={[c['case_id'] for c in active45]} dash={dash45!r} texts={menu_texts45!r}",
        )
        # 46. Long-poll fails fast (retries=1, timeout=timeout_s+5) and triage callbacks acknowledge before clearing markup
        import tg_client as tgc46
        import deadline_watch as dw46

        poll_calls46: list[tuple] = []
        orig_tg_call46 = tgc46.tg_call
        try:
            def _fake_tg_call46(token, method, payload=None, timeout=40, retries=3):
                poll_calls46.append((method, payload, timeout, retries))
                return {"ok": True, "result": []}

            tgc46.tg_call = _fake_tg_call46
            tgc46.tg_poll_updates("tok", 100, 15)
        finally:
            tgc46.tg_call = orig_tg_call46

        ns46_path = ws / "ns46.json"
        ns46_path.write_text(
            json.dumps(
                {
                    "triage": [
                        {
                            "event_key": "0000111100001111",
                            "source": "email",
                            "event_type": "email_reply",
                            "summary": "测试待分拣回复",
                            "deadline": None,
                            "notified": True,
                        }
                    ],
                    "ingested_case_event_keys": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        order46: list[str] = []
        replies46: list[str] = []
        orig_ns_path46 = dw46.default_notify_state_path
        orig_cdir46 = os.environ.get("LEGAL_CASE_STATE_DIR")
        try:
            dw46.default_notify_state_path = lambda: ns46_path
            os.environ["LEGAL_CASE_STATE_DIR"] = str(ws / "cases_46")
            br.handle_callback_query(
                {"id": "cb46", "data": "triage:drop:00001111", "message": {"chat": {"id": 999}, "message_id": 46}, "from": {"id": 999}},
                allowed_chat_id="999",
                state={"offset": 0, "conversation_id": None},
                approval_store=store44,
                send_text_fn=lambda _c, t: replies46.append(t),
                answer_cb_fn=lambda _id, txt: order46.append(f"answer:{txt}"),
                clear_markup_fn=lambda _c, _m: order46.append("clear"),
            )
        finally:
            dw46.default_notify_state_path = orig_ns_path46
            if orig_cdir46 is None:
                os.environ.pop("LEGAL_CASE_STATE_DIR", None)
            else:
                os.environ["LEGAL_CASE_STATE_DIR"] = orig_cdir46
        saved46 = json.loads(ns46_path.read_text(encoding="utf-8"))
        check(
            "BR-46 长轮询单次快速重连且分拣按钮先应答后清按钮并落盘忽略",
            len(poll_calls46) == 1
            and poll_calls46[0][0] == "getUpdates"
            and poll_calls46[0][2] == 20
            and poll_calls46[0][3] == 1
            and order46 == ["answer:已处理", "clear"]
            and saved46.get("triage") == []
            and "0000111100001111" in saved46.get("ingested_case_event_keys", [])
            and replies46 == ["好，这条动态已忽略，不再提醒。"],
            f"poll={poll_calls46!r} order={order46!r} saved={saved46!r} replies={replies46!r}",
        )

        # BR-47: menu:pending must not raise TypeError and must format pending overview
        pending_store47 = aps.ApprovalStore(ws / "approvals_47")
        pending_store47.create(
            channel="womail",
            target_label="示例机关",
            summary="补充说明函",
            payload={"to": ["office@example.invalid"], "subject": "补充说明函", "body": "测试正文"},
            gate_report={"passed": True},
        )
        replies47: list[str] = []
        ans47: list[str] = []
        br.handle_callback_query(
            {"id": "cb47", "data": "menu:pending", "message": {"chat": {"id": 999}, "message_id": 47}, "from": {"id": 999}},
            allowed_chat_id="999",
            state={"offset": 0, "conversation_id": None},
            approval_store=pending_store47,
            send_text_fn=lambda _c, t: replies47.append(t),
            answer_cb_fn=lambda _id, txt: ans47.append(txt),
        )
        check(
            "BR-47 menu:pending 按钮不再抛 TypeError 并正常输出待确认总览",
            len(replies47) == 1 and "补充说明函" in replies47[0] and len(ans47) == 1,
            f"replies={replies47!r} ans={ans47!r}",
        )

        # BR-48: followup-login: delivers via real send and handles launch()=False with error toast + clear
        import followup_login as fl48

        fl48_answers: list[str] = []
        fl48_clears: list[int] = []
        with patch.object(fl48, "lookup", return_value=({"number": 1}, {"spec": "petition", "revision": 1})):
            fl48.click(
                "ref-48",
                lambda _spec, _ref: False,
                lambda txt: fl48_answers.append(txt),
                clear=lambda: fl48_clears.append(1),
            )
        fl48_bridge_sent: list[str] = []
        fl48_bridge_ans: list[str] = []
        fl48_bridge_cleared: list[int] = []
        fl48_queue = br._inbox({"offset": 0, "conversation_id": None}, ws / "q48.json", "999", pending_store47, None)
        fl48_upd = {
            "update_id": 48,
            "callback_query": {
                "id": "cb48",
                "data": "followup-login:ref-48",
                "message": {"chat": {"id": 999}, "message_id": 48},
                "from": {"id": 999},
            },
        }
        fl48_queue.receive([fl48_upd])

        def fake_launch48(spec, _ws, **kw):
            # Must receive real send (not deferred replies.append) so background login reply delivers immediately
            kw["reply"].send("登录入口已启动")
            return True

        with patch.object(fl48, "lookup", return_value=({"number": 1}, {"spec": "petition", "revision": 1})), patch.object(
            br, "_launch_login_takeover", side_effect=fake_launch48
        ):
            br._callback(
                fl48_upd,
                fl48_queue,
                pending_store47,
                lambda _c, t: fl48_bridge_sent.append(t),
                ws,
                None,
                {
                    "answer_cb_fn": lambda _id, txt: fl48_bridge_ans.append(txt),
                    "clear_markup_fn": lambda _c, m: fl48_bridge_cleared.append(m),
                },
            )
        check(
            "BR-48 followup-login 走真实发送通道且启动失败时反馈错误并清理按钮",
            any("没能打开" in x or "稍后" in x for x in fl48_answers)
            and fl48_clears == [1]
            and fl48_bridge_sent == ["登录入口已启动"]
            and any("打开登录页面" in x for x in fl48_bridge_ans)
            and not fl48_bridge_cleared,
            f"ans={fl48_answers!r} clears={fl48_clears!r} sent={fl48_bridge_sent!r} bridge_ans={fl48_bridge_ans!r} cleared={fl48_bridge_cleared!r}",
        )

        # BR-49: takeover_jobs / owner_controls / login_permissions / followup_controls immediate answer & expiry toast
        import followup_controls as fc49
        import login_permissions as lp49
        import owner_controls as oc49
        import takeover_jobs as tj49

        ev49: list[str] = []
        oc49.callback(
            {"id": "cb49a", "data": "control:unknown_action", "message": {"chat": {"id": 999}, "message_id": 49}, "from": {"id": 999}},
            "999",
            lambda _c, t: ev49.append(f"oc_send:{t}"),
            lambda _id, txt: ev49.append(f"oc_ans:{txt}"),
            lambda _c, _m: ev49.append("oc_clear"),
        )
        lp49.callback(
            {"id": "cb49b", "data": "control:site:bad:invalid", "message": {"chat": {"id": 999}, "message_id": 49}, "from": {"id": 999}},
            "999",
            lambda _id, txt: ev49.append(f"lp_ans:{txt}"),
            lambda _c, _m: ev49.append("lp_clear"),
        )
        fc_ev: list[str] = []
        with patch.object(fc49, "command", return_value="已取消该跟进"):
            fc49.callback(
                "tasks:cancel:1",
                lambda _id, txt: fc_ev.append(f"ans:{txt}"),
                "cb49c",
                lambda _c, t: fc_ev.append(f"send:{t}"),
                "999",
            )
        tj_ev: list[str] = []
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999"}), patch.object(
            tj49, "claim", return_value=({"spec": "petition", "pid": 0, "followup": "", "prompt": "", "created": 1}, "我正在为你打开页面。")
        ):
            tj49.callback(
                {"id": "cb49d", "data": "control:phone:" + ("a" * 32), "message": {"chat": {"id": 999}, "message_id": 49}, "from": {"id": 999}},
                "999",
                lambda _c, t: tj_ev.append(f"send:{t}"),
                lambda _id, txt: tj_ev.append(f"ans:{txt}"),
                lambda *_a, **_kw: (tj_ev.append("launch"), True)[1],
            )
        check(
            "BR-49 各回调处理器对失效按钮即时应答且合法按钮先 answerCallbackQuery 再启动/发消息",
            any(x.startswith("oc_ans:") for x in ev49)
            and any(x.startswith("lp_ans:") for x in ev49)
            and fc_ev == ["ans:已取消该跟进", "send:已取消该跟进"]
            and tj_ev == ["ans:我正在为你打开页面。", "launch"],
            f"ev49={ev49!r} fc_ev={fc_ev!r} tj_ev={tj_ev!r}",
        )

        # BR-50: triage invalid action rejected cleanly and internal exception hidden from user
        triage_ans50: list[str] = []
        triage_replies50: list[str] = []
        br.handle_callback_query(
            {"id": "cb50a", "data": "triage:bogus:00001111", "message": {"chat": {"id": 999}, "message_id": 50}, "from": {"id": 999}},
            allowed_chat_id="999",
            state={"offset": 0, "conversation_id": None},
            approval_store=pending_store47,
            send_text_fn=lambda _c, t: triage_replies50.append(t),
            answer_cb_fn=lambda _id, txt: triage_ans50.append(txt),
        )
        triage_ans50b: list[str] = []
        triage_replies50b: list[str] = []
        import watch_state as ws50

        with patch.object(ws50, "resolve_triage_atomic", side_effect=RuntimeError("SECRET_INTERNAL_PATH_/etc/shadow")):
            br.handle_callback_query(
                {"id": "cb50b", "data": "triage:drop:00001111", "message": {"chat": {"id": 999}, "message_id": 51}, "from": {"id": 999}},
                allowed_chat_id="999",
                state={"offset": 0, "conversation_id": None},
                approval_store=pending_store47,
                send_text_fn=lambda _c, t: triage_replies50b.append(t),
                answer_cb_fn=lambda _id, txt: triage_ans50b.append(txt),
            )
        check(
            "BR-50 triage 非法动作被拒绝且异常时不向用户泄露底层堆栈/路径细节",
            bool(triage_ans50)
            and not triage_replies50
            and all("SECRET_INTERNAL_PATH" not in x for x in triage_ans50b + triage_replies50b)
            and bool(triage_replies50b),
            f"ans50={triage_ans50!r} rep50={triage_replies50!r} ans50b={triage_ans50b!r} rep50b={triage_replies50b!r}",
        )

        # BR-51: pending_proactive_context append merges cleanly and mid-turn concurrent update is NOT unlinked
        import io_utils as iou51

        pctx51 = ws / "pctx51.txt"
        iou51.append_proactive_context(pctx51, "第一条提醒", dedupe_key="第一条提醒")
        iou51.append_proactive_context(pctx51, "第一条提醒", dedupe_key="第一条提醒")
        iou51.append_proactive_context(pctx51, "第二条提醒", dedupe_key="第二条提醒")
        merged51 = pctx51.read_text(encoding="utf-8")
        # Simulate mid-turn write while handle_message_batch runs
        pctx_live = ws / "pending_proactive_context.txt"
        iou51.append_proactive_context(pctx_live, "旧的后台通知", dedupe_key="旧的后台通知")

        def fake_agy_with_concurrent_write(cmd: list[str], cwd: str) -> tuple[int, str, str]:
            iou51.append_proactive_context(pctx_live, "对话期间新到的紧急裁定通知", dedupe_key="对话期间新到的紧急裁定通知")
            return 0, json.dumps({"conversation_id": "conv-51", "response": "已收到。"}), ""

        orig_pctx_env = os.environ.get("PROACTIVE_CONTEXT_FILE")
        try:
            os.environ["PROACTIVE_CONTEXT_FILE"] = str(pctx_live)
            br.handle_message(
                msg={"chat": {"id": 999}, "text": "好的"},
                allowed_chat_id="999",
                state={"offset": 0, "conversation_id": None},
                workspace=ws,
                agy_bin="agy",
                model="gemini-4-neon",
                mode=None,
                approval_store=pending_store47,
                send_text_fn=lambda _c, _t: None,
                exec_agy_fn=fake_agy_with_concurrent_write,
            )
        finally:
            if orig_pctx_env is None:
                os.environ.pop("PROACTIVE_CONTEXT_FILE", None)
            else:
                os.environ["PROACTIVE_CONTEXT_FILE"] = orig_pctx_env
        still_exists51 = pctx_live.is_file() and "对话期间新到的紧急裁定通知" in pctx_live.read_text(encoding="utf-8")
        check(
            "BR-51 pending_proactive_context 原子追加去重且对话中并发写入不会被误删",
            merged51.count("第一条提醒") == 1 and "第二条提醒" in merged51 and still_exists51,
            f"merged={merged51!r} still_exists={still_exists51}",
        )

        # BR-52: tg_client._send_text_chunk re-raises TimeoutError/URLError without duplicate fallback send
        import io as io52
        import urllib.error as ue52
        import tg_client as tgc52

        calls52_to: list[dict] = []

        def fake_call_timeout(_tok, _method, params, **_kw):
            calls52_to.append(dict(params))
            raise TimeoutError("read timed out")

        timeout_raised52 = False
        with patch.object(tgc52, "tg_call", side_effect=fake_call_timeout):
            try:
                tgc52.tg_send_text("fake-tok", "999", "**测试消息**", retries=1)
            except TimeoutError:
                timeout_raised52 = True
        calls52_400: list[dict] = []

        def fake_call_400(_tok, _method, params, **_kw):
            calls52_400.append(dict(params))
            if "parse_mode" in params:
                raise ue52.HTTPError("https://api.example.invalid", 400, "Bad Request", {}, io52.BytesIO(b"bad html"))
            return {"ok": True}

        with patch.object(tgc52, "tg_call", side_effect=fake_call_400):
            tgc52.tg_send_text("fake-tok", "999", "**测试消息**", retries=1)
        check(
            "BR-52 tg_client 遇超时/网络异常直接上抛避免重复发送，仅 400 格式错回退纯文本",
            timeout_raised52
            and len(calls52_to) == 1
            and len(calls52_400) == 2
            and "parse_mode" not in calls52_400[1],
            f"to_raised={timeout_raised52} to_calls={len(calls52_to)} c400={calls52_400!r}",
        )

        # BR-53: daily_review persists delivered sent_message so quoted replies match quiet-rewritten text
        import daily_review as dr53
        import followup_store as fs53

        dr_dir53 = ws / "daily_rev_53"
        dr_dir53.mkdir()
        fs53_file = dr_dir53 / "followups.json"
        fs53_file.write_text(json.dumps({"enabled": True, "review_runs": [1798700000], "items": []}), encoding="utf-8")
        with patch.object(dr53, "path", return_value=dr_dir53 / "daily_review.json"), patch.object(
            fs53, "path", return_value=fs53_file
        ), patch.object(dr53.quiet, "review", return_value="你昨天说的示例案，要不要今天先起草复议申请？"):
            dr53.complete(
                {"review": 1798700000, "existing_cards": set(), "actions": []},
                1798700100,
                0,
                json.dumps(
                    {
                        "case": "示例案",
                        "idea": "起草复议申请",
                        "message": "示例案的复议申请要不要现在起草？",
                        "outcome": "question",
                    },
                    ensure_ascii=False,
                ),
                pending_store47,
                lambda _txt: True,
            )
            fb53 = dr53.feedback(
                {
                    "text": "好，帮我起草",
                    "reply_to_message": {"text": "你昨天说的示例案，要不要今天先起草复议申请？"},
                }
            )
        check(
            "BR-53 daily_review 持久化实际送达文案并支持引用该文案匹配用户反馈",
            isinstance(fb53, list) and len(fb53) == 1 and "你昨天说的示例案" in fb53[0],
            f"fb53={fb53!r}",
        )

        # BR-54: approval_dispatch.recover_claims retains interrupted_notice when send fails and clears on retry
        import approval_dispatch as ad54

        st54 = aps.ApprovalStore(ws / "approvals_54")
        rec54 = st54.create(
            channel="womail",
            target_label="示例复议机关",
            summary="复议补正材料",
            payload={"to": ["fuyi@example.invalid"], "subject": "复议补正材料", "body": "补正正文内容示例文本"},
            gate_report={"passed": True},
        )
        aid54 = rec54["approval_id"]
        with patch.dict(os.environ, {"ADVISOR_QUIET_HOURS": "off"}):
            cur54 = st54.get(aid54)
            cur54.update(
                status="SUBMISSION_UNKNOWN",
                committed_at=1798700000,
                last_claim_at=1798700000,
                interrupted_notice=True,
                receipt={"status": "SUBMISSION_UNKNOWN", "interrupted": True},
            )
            st54._write(cur54)
            sent_res54 = {
                "ok": True,
                "messages": [
                    {
                        "subject": "复议补正材料",
                        "to": "fuyi@example.invalid",
                        "message_id": "<msg-54@example.invalid>",
                        "date": "Thu, 31 Dec 2026 15:00:00 +0800",
                        "snippet": "补正正文内容示例文本",
                    }
                ],
            }
            ad54.recover_claims(st54, lambda _m: False, sent_checker=lambda: sent_res54, now=1798700100)
            after_fail54 = st54.get(aid54)
            delivered54: list[str] = []
            ad54.recover_claims(st54, lambda m: delivered54.append(m) or True, sent_checker=lambda: sent_res54, now=1798700200)
            after_ok54 = st54.get(aid54)
        check(
            "BR-54 approval_dispatch 发送通知失败时保留 interrupted_notice，下次重试成功送达后才清除",
            after_fail54.get("status") == "SUBMITTED"
            and bool(after_fail54.get("interrupted_notice"))
            and bool(after_fail54.get("interrupted_notice_message"))
            and len(delivered54) == 1
            and "确认送达" in delivered54[0]
            and not after_ok54.get("interrupted_notice"),
            f"fail={after_fail54.get('interrupted_notice')}/{after_fail54.get('status')} delivered={delivered54!r} ok={after_ok54.get('interrupted_notice')}",
        )

        # BR-55: Immediate callback acknowledgement must be best-effort so a failing answerCallbackQuery never aborts apr:cancel
        st55 = aps.ApprovalStore(ws / "approvals_55")
        rec55 = st55.create(
            channel="womail",
            target_label="示例机关55",
            summary="测试回调容错",
            payload={"to": ["test55@example.invalid"], "subject": "测试55", "body": "正文55"},
            gate_report={"passed": True},
        )
        aid55 = rec55["approval_id"]
        q55 = br.intake.Inbox({}, ws / "inbox_55.json", "1001", lambda x: x)
        upd55 = {
            "update_id": 5501,
            "callback_query": {
                "id": "cb-55-expired",
                "data": f"apr:cancel:{aid55}",
                "message": {"chat": {"id": 1001}, "message_id": 551},
            },
        }
        q55.receive([upd55])
        sent55: list[str] = []
        ans_attempts55: list[tuple] = []

        def _failing_answer55(*a):
            ans_attempts55.append(a)
            raise RuntimeError("Bad Request: query is too old")

        br._callback(
            upd55,
            q55,
            st55,
            lambda _cid, text, *_, **__: sent55.append(text),
            ws,
            ac.AuthChallengeStore(ws / "ch_55.json"),
            {"answer_cb_fn": _failing_answer55},
        )
        after55 = st55.get(aid55)
        check(
            "BR-55 takeover_jobs.ack 立即应答异常时 best_effort 兜底，不阻断 apr:cancel 执行",
            len(ans_attempts55) == 1
            and after55.get("status") == "CANCELLED"
            and any("取消" in m for m in sent55),
            f"attempts={ans_attempts55!r} status={after55.get('status')!r} sent={sent55!r}",
        )

        # BR-56: Inbox.poll self-heals when Telegram update_id regresses below persisted offset, while ignoring already-seen replays
        st56 = {"offset": 341622507, "pending_updates": []}
        q56_path = ws / "inbox_56.json"
        q56 = br.intake.Inbox(st56, q56_path, "1001", lambda x: x)
        regressed_upd = {"update_id": 341622494, "message": {"chat": {"id": 1001}, "text": "帮我检索法律规定"}}
        # Direct receive() still filters update_id < offset
        direct_ignored56 = q56.receive([regressed_upd])
        # Poll 1 sees regressed unseen update -> confirms once, does not resync on a single transient replay
        p56_1 = q56.poll(lambda off, t: [regressed_upd])
        # Poll 2 sees same regressed unseen update again -> resyncs offset to 341622495 and accepts update
        p56_2 = q56.poll(lambda off, t: [regressed_upd])
        offset_after_resync = st56["offset"]
        q56.remove([regressed_upd])
        # Subsequent replay of already-seen 341622494 must NOT be reprocessed even across 3 polls
        p56_dup = [q56.poll(lambda off, t: [regressed_upd]) for _ in range(3)]
        check(
            "BR-56 Telegram update_id 回退低于持久化 offset 时连续两轮自动自愈重同步，且已处理更新绝不重复入队",
            direct_ignored56 == []
            and p56_1 == []
            and len(p56_2) == 1
            and p56_2[0]["update_id"] == 341622494
            and offset_after_resync == 341622495
            and all(res == [] for res in p56_dup),
            f"direct={direct_ignored56} p1={p56_1} p2={p56_2} off={offset_after_resync} dup={p56_dup}",
        )
        import chat_login_checks
        chat_login_checks.run(ws, check)
        check_owner_replies(ws, shared_pdf, check)
        check_contextual_codes(ws, check)
        check_changed_units(ws, check)
        check_snapshot_hash(aps.ApprovalStore(ws / "snapshot"), check)
        check_web_cards(ws, check)
        check_web_cli_host(ws, check)
        check_review(ws, check)
        memory_checks.run(ws, check)
        followup_store_checks.run(ws, check)
        message_checks.run(ws, check)
        owner_intent_checks.run(ws, check)
        bridge_regression_checks.run(ws, check)
        phone_input_checks.run(ws, check)
        check_final_review(ws, check)
        submission_safety_checks.run(ws, check)
        check_replacement_integrity(ws, check)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nBRIDGE SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
