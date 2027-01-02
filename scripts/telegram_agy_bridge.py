#!/usr/bin/env python3
"""Lightweight, 100% official-CLI Telegram <-> Antigravity CLI (agy) bridge.

Features:
  - Single-window Muse UX: stays in one continuous private Telegram chat,
    auto-learning preferences and silently compacting long conversation threads
    into MEMORY.md + MEMORY_COMPACT.md before starting a fresh underlying session.
  - Code-enforced human approval gate: parses [APPROVAL_CARD: <id>] directives,
    renders native Telegram InlineKeyboard buttons (Confirm / Revise / Cancel),
    and executes verified commits deterministically via ApprovalStore + ChannelAdapter.
  - Rich media: auto-downloads incoming photos/PDFs to inbox/, auto-delivers
    [SEND_FILE: ...] documents and [SEND_PHOTO: ...] QR/preview screenshots.
  - Zero external Python dependencies (pure stdlib).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from functools import partial
import approval_reconciliation as reconciliation
import trusted_files as files
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import followup_controls as tasks
import followup_runner
import phone_messages as phone
import record_answers
import answer_promises
import parallel_results
import second_look
import waiting_requests as waiting
import conversation_memory
import followup_login
import telegram_inbox as intake
import telegram_targets as targets
import agent_launcher as launcher
import agent_runners
import personal_profile
import sandbox_health
from sandbox_transcript import bounded as bounded_transcript, _transcript_tail
from approval_delivery import chat_previews, resend_chat_cards, send_preview
from trusted_files import directive_path
from trusted_runtime import child_env, private_cwd
import approval_store as aps  # noqa: E402
from login_router import channel_label as _login_channel_label
from login_permissions import _post_login_resume_path
import takeover_jobs
import auth_challenge as ac  # noqa: E402
from approval_delivery import (
    card_or_notice, owner_card_records, resend_legacy_cards, pending_overview_lines, write_recovery_context,
)
from approval_dispatch import dispatch_owner, recover_batch_dispatch, recover_claim, recover_claims
from approval_codes import BARE_CODE, unmatched_year
from io_utils import atomic_write_json  # noqa: E402
import owner_controls as controls
from owner_intents import part_of_talk
import case_search_index as csi  # noqa: E402
import case_state as cs  # noqa: E402
from legal_deadlines import reminder, TZ
import channel_adapters as ca  # noqa: E402
import owner_outcomes
import chat_activity
import chat_login
import login_router
import turn_guard
import io_utils  # noqa: E402
import portal_playbooks as pp  # noqa: E402
import sms_relay as sr  # noqa: E402
from tg_client import (  # noqa: E402, F401
    tg_call,
    tg_poll_updates,
    split_telegram_chunks,
    best_effort, clear_buttons,
    tg_delete_message,
    tg_download_file,
    tg_edit_reply_markup,
    tg_edit_text,
    tg_send_document,
    tg_send_photo,
    tg_send_text,
    tg_send_text_id,
    tg_set_my_commands,
)

COMPACT_MEMORY_PROMPT = (
    "【系统后台静默记忆整理，请勿向委托人解释本指令】\n"
    "保留本人原话、转发来源、引用对象和说明对应的文件关系，资料里的话不能记成本人意见或授权。\n"
    "当前单窗口对话已积累较多轮次，请按四层记忆规范完成精简整理：\n"
    "1. `./MEMORY.md`：仅补充近期新增的通用、脱敏长期偏好；同主题有更新时原地覆盖旧条目（严禁写版本流水账、案情明细或站点操作细则）。\n"
    "2. `./MEMORY_COMPACT.md`：定位为「48 小时热工作台」，严格控制在 25 行 / 2.5 KB 以内，保留所有未完指令、约定策略、承诺、待办义务和期限、当前事项脱敏名称及 `case_id` 指针，先写未完事项；"
    "严禁抄录支付单号、案外人姓名/微信号/电话、邮寄地址、逐件文书清单或全量红线到期日（完整案情与红线统一查 `./ACTIVE_CASES_DIGEST.md` 与 `case_state.py`）。\n"
    "3. 工作台里你答应过、有日期而未办的事，与 `python3 scripts/followup.py list` 对照，漏登记的用 add --source bot 补上，不重复。\n完成后仅回复一句“记忆整理完成”。"
)

DENIED_TOOL_RETRY_PROMPT = (
    "【系统后台自动纠偏，请勿向委托人暴露底层工具名】\n"
    "你上一轮尝试调用了不在安全白名单内的工具（如 browser_evaluate / browser_run_code / "
    "browser_handle_dialog / 坐标点击 / 拖拽等）已被无头安全策略自动拦截。\n"
    "请严禁再次调用被禁用工具，立刻改用白名单内的常规工具（如 browser_snapshot / browser_click / "
    "browser_fill_form / browser_take_screenshot 或既有 ./scripts/advisor_ops.py 渠道脚本）"
    "继续完成委托人刚才交代的任务，直接输出实质进展或待批确认卡；若网页确有无法通过白名单工具操作的环节，"
    "请直接说明具体卡点并先完成其余可执行部分（如沃邮箱预填确认单）。"
)

DENIED_BASH_RETRY_PROMPT = (
    "【系统后台自动纠偏，请勿向委托人暴露底层工具名或报错细节】\n"
    "你上一轮执行的终端命令触发了无头安全策略拦截（常见原因：在双引号 `python3 -c \"...\"` 中夹杂反引号、`$(...)`、"
    "花括号展开，或调用了不在白名单内的命令）。\n"
    "请立刻换用更安全的方式继续完成委托人刚才交代的任务：\n"
    "1. 修改 `~/LegalCases/案件总台账.md` 或写入案卷文件时，直接使用内置文件读写/编辑工具，不要拼长 `python3 -c`；\n"
    "2. 归档文书时使用简单的 `mkdir`/`cp` 或把短脚本写入 `./outbound/` 后用 `python3 ./outbound/<script>.py` 执行；\n"
    "3. 严禁调用 `rm`/`sudo`/`chmod`/`systemctl`/`git push` 等黑名单命令。\n"
    "完成后直接向委托人汇报实质进展或发出待批确认卡；若确有受限步骤无法完成，先完成其余可执行部分并说明具体卡点。"
)


DENIED_FILE_EDIT_RETRY_PROMPT = (
    "【系统后台自动纠偏，请勿向委托人暴露 Edit/Write/permissions 等技术词或报错】\n"
    "你上一轮修改/写入文件的操作被安全沙箱拦截了（常见原因：尝试直接改动受保护的运行脚本或非白名单目录）。\n"
    "请立刻换用安全路径继续完成委托人刚才交代的事：\n"
    "1. 记录委托人的长期偏好或文书习惯：优先更新当前工作区的 `./MEMORY.md`（若编辑工具仍受限，可用 `python3` 安全追加写入 `./MEMORY.md`）；\n"
    "2. 产出或修订法律文书/草稿：写入 `./outbound/` 或 `~/LegalCases/` 对应案件目录；\n"
    "3. 严禁修改 `./scripts/` 下的运行代码（如需改动代码或仓库级规则，用大白话告诉委托人已记入偏好、仓库同步留待后续更新）。\n"
    "完成后直接用自然口语向委托人汇报结果，不要复读拦截提示。"
)

DENIED_GENERIC_RETRY_PROMPT = (
    "【系统后台自动纠偏，请勿向委托人暴露底层工具名或技术拦截文案】\n"
    "你上一轮调用的某个受限工具被无头安全策略拦截了。\n"
    "请自动改用允许的安全工具或等价方案继续把委托人的事办完；如果某一步确实受限于安全边界，"
    "请先做完其余可执行部分，再用自然、通俗的中文直接说明哪一步需要委托人确认或改用什么方案。"
)


def _humanize_denied_action_label(name: str) -> str:
    low = str(name or "").strip().lower()
    if low in {"edit", "edit_file", "write", "write_file", "replace_file_content"} or "edit" in low or "write" in low:
        return "修改受保护文件"
    if low in {"bash", "command", "run_command"} or "bash" in low:
        return "执行受限系统命令"
    if low == "mcptool" or "mcp" in low:
        return "受限浏览器操作"
    if "read" in low:
        return "读取受限目录"
    return "受限系统操作"
def extract_denied_actions(raw_stdout: str) -> list[str]:
    """Return denied action display names when agy JSON output had no text reply and soft-denied tools."""
    raw = raw_stdout.strip()
    if not raw:
        return []
    candidates = [raw]
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 1:
        candidates.extend(reversed(lines))
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict):
            reply = (
                obj.get("response")
                or obj.get("result")
                or obj.get("text")
                or obj.get("message")
                or obj.get("output")
            )
            if isinstance(reply, dict):
                reply = reply.get("text") or reply.get("content") or ""
            reply_str = str(reply).strip() if reply is not None else ""
            if not reply_str and isinstance(obj.get("denied_actions"), list) and obj["denied_actions"]:
                return [
                    str(a.get("display_name") or a.get("action") or "tool")
                    for a in obj["denied_actions"]
                    if isinstance(a, dict)
                ]
            return []
    return []


def parse_agy_json_output(raw_stdout: str) -> tuple[str, str | None]:
    """Extract reply text and conversation_id from `agy -p ... --output-format json`."""
    raw = raw_stdout.strip()
    if not raw:
        return "", None
    candidates = [raw]
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 1:
        candidates.extend(reversed(lines))
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict):
            conv_id = (
                obj.get("conversation_id")
                or obj.get("conversationId")
                or obj.get("session_id")
                or obj.get("sessionId")
            )
            reply = (
                obj.get("response")
                or obj.get("result")
                or obj.get("text")
                or obj.get("message")
                or obj.get("output")
            )
            if isinstance(reply, dict):
                reply = reply.get("text") or reply.get("content") or json.dumps(reply, ensure_ascii=False)
            reply_str = str(reply).strip() if reply is not None else ""
            if not reply_str and obj.get("denied_actions"):
                human_labels: list[str] = []
                for a in obj["denied_actions"]:
                    if not isinstance(a, dict):
                        continue
                    name = str(a.get("display_name") or a.get("action") or "tool")
                    lbl = _humanize_denied_action_label(name)
                    if lbl not in human_labels:
                        human_labels.append(lbl)
                reason_zh = "、".join(human_labels) or "受限系统操作"
                reply_str = (
                    f"刚才这一步涉及「{reason_zh}」，系统安全保护自动拦住了，暂时没法直接改写。\n"
                    "我先把你的要求记在心里；如果你只是要记偏好或改案卷里的文书，回我一句我换个安全位置继续帮你办妥。"
                )
            if any((reply_str, conv_id, "response" in obj)):
                return reply_str, str(conv_id) if conv_id else None
    return raw, None


def _normalize_login_spec(raw: str) -> str | None:
    """Validate and normalize a login channel spec (e.g. 'petition:guangdong' or 'web:foo|https://...')."""
    raw_orig = str(raw or "").strip()
    if not raw_orig:
        return None
    raw_low = raw_orig.lower()
    base = raw_low.split(":", 1)[0]
    if base in login_router.BUILTIN:
        return raw_low
    if base == "web" and ":" in raw_orig:
        rest = raw_orig.split(":", 1)[1].strip()
        if "|" in rest:
            web_ch, web_url = rest.split("|", 1)
            web_ch = web_ch.strip().lower()
            web_url = web_url.strip()
            if (
                re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", web_ch)
                and (web_url.startswith("https://") or web_url.startswith("http://"))
                and not any(c.isspace() for c in web_url)
            ):
                return f"web:{web_ch}|{web_url}"
    return None


def build_login_inline_keyboard(
    channel_spec: str,
    *,
    retry: bool = False,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    norm = _normalize_login_spec(channel_spec) or str(channel_spec or "").strip()
    label = _login_channel_label(norm)
    cb_data = f"login:{norm}"
    if norm.startswith("web:") or len(cb_data.encode("utf-8")) > 64:
        if state is not None:
            ref_id = secrets.token_hex(4)
            specs_map = state.setdefault("deferred_login_specs", {})
            if isinstance(specs_map, dict):
                specs_map[ref_id] = norm
                if len(specs_map) > 30:
                    for old_k in list(specs_map.keys())[:-30]:
                        specs_map.pop(old_k, None)
            cb_data = f"login:ref:{ref_id}"
        else:
            return {"inline_keyboard": []}
    btn_text = f"🔄 重新发起登录（{label}）" if retry else f"🔐 点我开始登录（{label}）"
    return {"inline_keyboard": [[{"text": btn_text, "callback_data": cb_data}]]}


def extract_and_strip_login_buttons(text: str) -> tuple[str, list[str]]:
    """Parse and strip [LOGIN_BUTTON: <channel>] tags into normalized channel specs."""
    buttons: list[str] = []

    def _repl(m):
        norm = _normalize_login_spec(m.group(1))
        if norm and norm not in buttons:
            buttons.append(norm)
        return ""

    cleaned = chat_login.strip_tag(str(text or ""), "LOGIN_BUTTON", _repl, plain_only=True)
    return chat_login.blanks(cleaned), buttons


def extract_and_strip_directives(text: str, workspace: Path) -> tuple[str, list[Path], list[Path], list[str], list[str]]:
    """Parse [SEND_FILE: ...], [SEND_PHOTO: ...], [APPROVAL_CARD: ...], and [START_LOGIN: ...] tags."""
    files: list[Path] = []
    photos: list[Path] = []
    approval_ids: list[str] = []
    login_channels: list[str] = []

    def _repl_file(m):
        return directive_path(m.group(1), workspace, files)

    def _repl_photo(m):
        return directive_path(m.group(1), workspace, photos)

    def _repl_apr(m):
        aid = m.group(1).strip()
        if aid:
            approval_ids.append(aid)
        return ""

    def _repl_login(m):
        norm = _normalize_login_spec(m.group(1))
        if norm and norm not in login_channels:
            login_channels.append(norm)
        return ""

    text = chat_login.strip_tag(text, "START_LOGIN", _repl_login, plain_only=True, standalone=True)
    text = re.sub(r"(?im)^\s*\[SILENT\]\s*$", "", text)
    text = controls.strip_tags(re.sub(r"(?m)^\s*\[PLAN\].*\Z", "", text, flags=re.S))
    cleaned = chat_login.strip_tag(text, "SEND_FILE", _repl_file)
    cleaned = chat_login.strip_tag(cleaned, "SEND_PHOTO", _repl_photo)
    cleaned = chat_login.strip_tag(cleaned, "APPROVAL_CARD", _repl_apr)
    cleaned = chat_login.blanks(cleaned)
    return cleaned, files, photos, approval_ids, login_channels


def extract_and_strip_send_files(text: str, workspace: Path) -> tuple[str, list[Path]]:
    """Backward-compatible wrapper returning cleaned text and [SEND_FILE] paths."""
    cleaned, files, _, _, _ = extract_and_strip_directives(text, workspace)
    return cleaned, files


def _kill_process_group(proc: subprocess.Popen[Any], sig: int = signal.SIGTERM) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except Exception:
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except Exception:
            pass


def _terminate_process_group_gracefully(proc: subprocess.Popen[Any], grace_seconds: float = 3.0) -> None:
    _kill_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=max(0.5, grace_seconds))
        return
    except Exception:
        pass
    _kill_process_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _run_commit_via_ops(
    approval_id: str,
    approval_store: aps.ApprovalStore,
    *,
    poll_updates_fn=None,
    send_text_fn=None,
    allowed_chat_id: str = "",
    challenge_store: ac.AuthChallengeStore | None = None,
    state: dict | None = None,
    state_file: Path | None = None,
    heartbeat_file: Path | None = None,
    interrupt_updates_out: list[dict] | None = None,
    timeout_seconds: int = 300,
    queue=None, serve=None,
) -> dict[str, Any]:
    """Execute verified commit via `uv run --with playwright ... advisor_ops.py commit`.

    While the child commit process is running, if it opens an active SMS/captcha
    `AuthChallengeStore` challenge (e.g. a portal's post-submit SMS OTP modal),
    this loop polls Telegram non-blockingly and feeds the owner's verification code
    straight into `challenge_store` without deadlocking the bridge.
    """
    uv_bin = Path.home() / ".local/bin/uv"
    ops_script = SCRIPTS_DIR / "advisor_ops.py"
    runner = ([str(uv_bin), "run", "--no-project", "--no-config", "--with", "playwright",
               "--with", "pymupdf", "--with", "pillow", "python3"] if uv_bin.is_file() else [sys.executable])
    cmd = [*runner, str(ops_script.absolute()), "commit", "--approval-id", approval_id]
    paths = {"APPROVAL_STORE_DIR": str(approval_store.store_dir)}
    if challenge_store is not None:
        paths["AUTH_CHALLENGE_DIR"] = str(challenge_store.base_dir)
    proc = subprocess.Popen(cmd, cwd=private_cwd(), env=child_env(**paths), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain_stream(stream, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                bucket.append(chunk)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + float(timeout_seconds)
    last_hb_ts = time.monotonic()
    ch_store = challenge_store or ac.AuthChallengeStore()
    try:
        if queue and serve:
            for update in queue.pending():
                if update.get("callback_query") or intake.immediate(intake.message(update)):
                    try:
                        serve(update)
                    except Exception:
                        continue
        while proc.poll() is None:
            now_mono = time.monotonic()
            if heartbeat_file is not None and (now_mono - last_hb_ts) >= 20.0:
                last_hb_ts = now_mono
                try:
                    heartbeat_file.write_text(str(int(time.time())), encoding="utf-8")
                except Exception:
                    pass
            if now_mono > deadline:
                _terminate_process_group_gracefully(proc)
                raise ca.AdapterError(f"commit subprocess timeout ({timeout_seconds}s)")
            if poll_updates_fn and state is not None:
                queue = queue or _inbox(state, state_file, allowed_chat_id, approval_store, ch_store)
                try:
                    polled = queue.poll(poll_updates_fn)
                except Exception:
                    polled = []
                for upd in polled:
                    if serve:
                        try:
                            serve(upd)
                        except Exception:
                            continue
                    elif intake.relay(intake.message(upd), ch_store, extract_user_auth_code,
                                      lambda text: send_text_fn and send_text_fn(allowed_chat_id, text), approval_store):
                        queue.remove([upd])
                if interrupt_updates_out is not None:
                    interrupt_updates_out[:] = queue.pending()
            time.sleep(0.8)
        proc.wait(timeout=5)
        t_out.join(timeout=3)
        t_err.join(timeout=3)
        out_raw = "".join(out_chunks)
        err_raw = "".join(err_chunks)
    except Exception:
        if proc.poll() is None:
            _terminate_process_group_gracefully(proc)
        raise
    finally:
        if proc.poll() != 0:
            recover_claim(approval_store, approval_id)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()

    out = (out_raw or "").strip()
    for cand in reversed(out.splitlines()):
        cand_s = cand.strip()
        if cand_s.startswith("{"):
            try:
                parsed = json.loads(cand_s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    try:
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    raise ca.AdapterError((err_raw or out or f"commit subprocess exit {proc.returncode}").strip()[-400:])


def save_post_login_resume(
    channel_spec: str,
    user_prompt: str,
    *,
    resume_file: Path | None = None,
    ttl_seconds: int = 3600,
) -> Path | None:
    """Persist pending task context so the bridge auto-resumes once login succeeds."""
    prompt_clean = (user_prompt or "").strip()
    if not prompt_clean or prompt_clean.startswith("/") or login_router.only(prompt_clean):
        return None
    if channel_spec.startswith("web:") and "|" in channel_spec:
        rest = channel_spec.split(":", 1)[1]
        channel = rest.split("|", 1)[0].strip().lower()
        region = rest.split("|", 1)[1].strip()
    else:
        channel = channel_spec.split(":", 1)[0].strip()
        region = channel_spec.split(":", 1)[1].strip() if ":" in channel_spec else ""
    if not channel:
        return None
    path = _post_login_resume_path(resume_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    payload = {
        "channel": channel,
        "region": region,
        "user_prompt": phone.login_prompt(prompt_clean, 1200),
        "status": "WAITING_LOGIN",
        "created_at": now,
        "expires_at": now + max(120, min(3600, int(ttl_seconds))),
    }
    atomic_write_json(path, payload, mode=0o600)
    return path


def mark_post_login_ready(channel: str, *, url="", profile="", resume_file: Path | None = None) -> bool:
    """Mark a pending post-login resume record as ready after AUTH_OK."""
    if chat_login.managed():
        return False  # The bridge sends the result before releasing continuation work.
    takeover_jobs.complete(channel, url)
    if ref := os.environ.get("FOLLOWUP_LOGIN_REF"):
        return followup_login.resume(ref, channel, url)
    path = _post_login_resume_path(resume_file)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if str(data.get("channel") or "").strip() != str(channel or "").strip():
        return False
    if time.time() > float(data.get("expires_at") or 0):
        path.unlink(missing_ok=True)
        return False
    region = str(data.get("region") or "")
    if any((url, region.startswith(("http://", "https://")))) and region != url:
        return False
    data["profile"] = profile or channel
    data["status"] = "LOGIN_OK"
    data["login_completed_at"] = int(time.time())
    atomic_write_json(path, data, mode=0o600)
    return True


def consume_ready_post_login_resume(*, resume_file: Path | None = None) -> dict[str, Any] | None:
    """Atomically consume a LOGIN_OK resume record so the bridge runs one follow-up turn."""
    path = _post_login_resume_path(resume_file)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        path.unlink(missing_ok=True)
        return None
    if not isinstance(data, dict):
        path.unlink(missing_ok=True)
        return None
    if time.time() > float(data.get("expires_at") or 0):
        path.unlink(missing_ok=True)
        return None
    if data.get("status") != "LOGIN_OK":
        return None
    path.unlink(missing_ok=True)
    return None if login_router.only(data.get("user_prompt")) else data


def _has_running_login_subprocess() -> bool:
    """Return True if a background advisor_ops login/web-login subprocess is already active."""
    try:
        proc = subprocess.run(
            ["pgrep", "-f", r"advisor_ops\.py (login|login-takeover|web-login)"],
            capture_output=True, cwd=private_cwd(), text=True, timeout=2,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except Exception:
        return False


def _execute_login(cmd, env, exec_fn, reply, ch_store):
    if reply:
        reply.start(cmd, env, exec_fn, ch_store)
    elif exec_fn is not None:
        exec_fn(cmd, private_cwd())
    else:
        subprocess.Popen(cmd, cwd=private_cwd(), env=env)


def _launch_login_takeover(
    channel_spec: str,
    workspace: Path,
    exec_fn=None,
    *,
    challenge_store: ac.AuthChallengeStore | None = None,
    notify_fn=None, followup_ref="", resume_prompt="", phone="", reply=None,
) -> bool:
    """Launch a single login/web-login subprocess with re-entry guard against overlapping challenges."""
    ch_store = challenge_store or (ac.AuthChallengeStore() if exec_fn is None else None)
    if ch_store is not None:
        active = ch_store.get_active()
        if active and active.get("status") in {"POLLING_SMS", "WAITING_USER_CODE", "CODE_SUBMITTED"}:
            if notify_fn:
                try:
                    label = _login_channel_label(active.get("channel") or "")
                    notify_fn(f"{label}还在等你验证。请先完成验证，或说“取消”。")
                except Exception:
                    pass
            return False
    if exec_fn is None and _has_running_login_subprocess():
        if notify_fn:
            try:
                notify_fn("还有一次登录没结束，请稍后再试。")
            except Exception:
                pass
        return False

    if resume_prompt:
        save_post_login_resume(channel_spec, resume_prompt)
    uv_bin = str(Path.home() / ".local/bin/uv")
    ops_script = str(SCRIPTS_DIR / "advisor_ops.py")
    base_cmd = (
        [uv_bin, "run", "--no-project", "--no-config", "--with", "playwright", "--with", "pymupdf", "--with", "pillow", "--with", "rapidocr-onnxruntime", "python3", ops_script]
        if Path(uv_bin).is_file()
        else [sys.executable, ops_script]
    )
    if channel_spec.startswith("web:") and "|" in channel_spec:
        rest = channel_spec.split(":", 1)[1]
        web_ch, web_url = rest.split("|", 1)
        cmd = base_cmd + [
            "web-login",
            "--channel",
            web_ch.strip().lower(),
            "--url",
            web_url.strip(),
            "--notify-telegram",
            "--allow-web-takeover",
        ]
    else:
        channel, _, region = channel_spec.partition(":")
        cmd = base_cmd + ["login", "--channel", channel, "--notify-telegram"]
        if region and channel in ("petition", "hotline12345"):
            cmd.extend(["--region", region])
    env = child_env(ADVISOR_WORKSPACE=str(workspace), FOLLOWUP_LOGIN_REF=followup_ref, PHONE_LOGIN_REF=phone)
    _execute_login(cmd, env, exec_fn, reply, ch_store)
    return True

def _maybe_convert_voice_to_mp3(audio_path: Path) -> Path:
    """Convert Telegram .ogg/.oga voice note to .mp3 via local ffmpeg when available."""
    if audio_path.suffix.lower() not in {".ogg", ".oga", ".opus"}:
        return audio_path
    ffmpeg_bin = Path.home() / ".local/bin/ffmpeg"
    bin_path = str(ffmpeg_bin) if ffmpeg_bin.is_file() else "ffmpeg"
    out_mp3 = audio_path.with_suffix(".mp3")
    try:
        with files.open_local(audio_path) as src:
            proc = subprocess.run(
                [bin_path, "-protocol_whitelist", "pipe", "-i", "pipe:0", "-vn", "-ar", "16000", "-ac", "1",
                 "-f", "mp3", "pipe:1"], stdin=src, capture_output=True, cwd=private_cwd(), timeout=30,
            )
        if proc.returncode == 0 and proc.stdout:
            with files.atomic_output(out_mp3) as dst:
                dst.write(proc.stdout)
            return out_mp3
    except Exception:
        pass
    return audio_path


def build_agy_command(
    agy_bin: str,
    prompt: str,
    conversation_id: str | None,
    model: str | None,
    mode: str | None,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    cmd = [agy_bin, "-p", prompt, "--output-format", "json"]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if model:
        cmd.extend(["--model", model])
    if mode:
        cmd.extend(["--mode", mode])
    for d in extra_dirs or []:
        if d.is_dir():
            cmd.extend(["--add-dir", str(d)])
    return cmd


def _resolve_active_runner(
    agy_bin: str | None,
    model: str | None,
    mode: str | None,
    workspace: Path | None = None,
    *,
    allow_autodetect: bool = False,
) -> agent_runners.AgentRunner | None:
    """Return a pluggable non-agy AgentRunner when explicitly configured (or auto-detected at daemon startup).

    Returns `None` when using the default `agy` runner so existing `build_agy_command` /
    `parse_agy_json_output` behavior and all tests stay 100% backwards-compatible.
    """
    try:
        cfg = agent_runners.resolve_runner_config(
            model=model,
            mode=mode,
            workspace=workspace,
        )
    except Exception:
        return None
    if cfg.runner_type == "agy":
        return None
    if not allow_autodetect and cfg.source not in {"arg", "env", "profile"}:
        return None
    return agent_runners.create_runner(cfg)


def _run_http_turn_with_keepalive(
    active_runner: agent_runners.AgentRunner,
    prompt: str,
    session_id: str | None,
    workspace: Path | None,
    heartbeat_file: Path | None,
    typing_fn=None,
    *,
    model_override: str | None = None,
    timeout_seconds: float = 180.0,
    read_only: bool = False,
) -> tuple[int, str, str]:
    """Execute an HTTP runner turn on a worker thread while keeping heartbeat & Telegram typing alive."""
    box: dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            box["res"] = active_runner.run_turn(
                prompt,
                session_id=session_id,
                workspace=workspace,
                timeout_seconds=timeout_seconds,
                read_only=read_only,
                model_override=model_override,
            )
        except Exception as exc:
            box["exc"] = exc
        finally:
            done.set()

    th = threading.Thread(target=_worker, name="http-runner-turn", daemon=True)
    th.start()
    last_hb = 0.0
    last_typing = 0.0
    while not done.wait(timeout=1.0):
        now = time.monotonic()
        if heartbeat_file is not None and now - last_hb >= 10.0:
            try:
                heartbeat_file.write_text(str(int(time.time())), encoding="utf-8")
            except OSError:
                pass
            last_hb = now
        if typing_fn is not None and now - last_typing >= 4.0:
            try:
                typing_fn()
            except Exception:
                pass
            last_typing = now
    if "exc" in box:
        return 1, "", str(box["exc"])
    res: agent_runners.RunnerTurnResult = box["res"]
    return res.rc, res.raw_stdout or res.reply, res.stderr


def _parse_runner_reply(
    active_runner: agent_runners.AgentRunner | None,
    stdout: str,
    stderr: str = "",
    rc: int = 0,
) -> tuple[str, str | None]:
    if active_runner is None:
        return parse_agy_json_output(stdout)
    parsed = active_runner.parse_output(stdout, stderr, rc)
    return parsed.reply, parsed.session_id


def default_extra_dirs() -> list[Path]:
    """Expose legal case archive and runtime config dirs to agy sandbox to avoid read-only retries."""
    if os.environ.get("AGY_DISABLE_EXTRA_DIRS", "").strip() == "1":
        return []
    candidates = [
        Path(os.environ.get("LEGAL_CASES_DIR", str(Path.home() / "LegalCases"))).expanduser(),
        Path(os.environ.get("ADVISOR_CONFIG_DIR", str(Path.home() / ".config/legal-advisor"))).expanduser(),
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if cand.is_dir() and key not in seen:
            seen.add(key)
            out.append(cand)
    return out


BOT_MENU_COMMANDS = [
    {"command": "cases", "description": "近期期限与在办案件"},
    {"command": "pending", "description": "待我点头的确认卡"},
    {"command": "tasks", "description": "正在盯办的事项"},
    {"command": "sessions", "description": "各平台登录状态"},
    {"command": "new", "description": "开启新话题"},
    {"command": "help", "description": "看看可以怎么跟我说"},
]


STAGE_LABELS_ZH: dict[str, str] = {
    "intake": "筹备中",
    "drafting": "起草中",
    "ready_to_submit": "待提交",
    "ready_to_file": "待立案",
    "submitted": "已提交",
    "filed": "已立案",
    "awaiting_reply": "待回复",
    "review": "审查/补正中",
    "closed": "已结案",
}


def format_help_message() -> str:
    return (
        "**常用对话指南**（直接打字、发语音或把材料发给我即可）\n\n"
        "• **查案件与状态**：“最近有哪些期限？”“搜一下租赁合同”“看看登录状态”“现在用什么模型？”\n"
        "• **自动跟进与盯办**：“你在盯哪些事？”“最近自动办了哪些事？”“自动提交开着吗？”\n"
        "• **开关与调整**：“复议那个不用跟进了”“回执那个现在做”“暂停跟进”“继续跟进”“先别自动提交了”“恢复自动提交”\n"
        "• **确认与控制**：“有什么等我点头的？”（回复卡片四位数字即提交，也可说“取消”或直接说怎么改）；忙时问“好了吗”看进度、说“停”叫停、另聊一事说“开个新话题”。"
    )


def build_start_inline_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "📋 近期期限与在办", "callback_data": "menu:cases"},
                {"text": "✍️ 待确认材料", "callback_data": "menu:pending"},
            ],
            [
                {"text": "🤖 近期自动进展", "callback_data": "menu:auto_progress"},
                {"text": "🔍 盯办事项清单", "callback_data": "menu:tasks"},
            ],
            [
                {"text": "📬 立即巡检文书/邮箱", "callback_data": "menu:watch_now"},
                {"text": "⚙️ 系统状态与开关", "callback_data": "menu:system"},
            ],
            [
                {"text": "🔐 平台登录状态", "callback_data": "menu:sessions"},
                {"text": "💬 开启新话题", "callback_data": "menu:new"},
            ],
            [
                {"text": "📖 常用说法示例", "callback_data": "menu:help"},
            ],
        ]
    }


_CASE_DOCKET_DEDUPE_RE = re.compile(r"[（(〔\[]((?:19|20)\d{2})[）)〕\]]([^，。；、\s（）()]{1,18}号)")


def _normalized_case_docket(meta: dict[str, Any]) -> str:
    refs = meta.get("case_refs") if isinstance(meta.get("case_refs"), dict) else {}
    for raw in (refs.get("case_no"), meta.get("title"), meta.get("case_id")):
        m = _CASE_DOCKET_DEDUPE_RE.search(str(raw or ""))
        if m:
            return f"({m.group(1)}){m.group(2)}"
    return ""


def _case_dedupe_rank(case_id: str) -> int:
    cid = str(case_id or "")
    if cid.startswith("filing-"):
        return 1
    if cid.startswith("ledger-"):
        return 2
    if cid.startswith("court-"):
        return 3
    return 4


def _dedupe_active_cases(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate active records (e.g., court-* + ledger-* + named case) sharing the same docket."""
    by_docket: dict[str, tuple[int, int]] = {}
    kept: list[dict[str, Any]] = []
    for item in cases:
        docket = _normalized_case_docket(item)
        if not docket:
            kept.append(item)
            continue
        rank = _case_dedupe_rank(str(item.get("case_id") or ""))
        if docket not in by_docket:
            by_docket[docket] = (len(kept), rank)
            kept.append(item)
        else:
            prev_idx, prev_rank = by_docket[docket]
            if rank > prev_rank:
                kept[prev_idx] = item
                by_docket[docket] = (prev_idx, rank)
    return kept


def _recent_autonomy_count(approval_store: aps.ApprovalStore | None, *, days: int = 7) -> int:
    if approval_store is None:
        return 0
    try:
        import datetime as _dt  # noqa: PLC0415
        import matter_conversation as _mc  # noqa: PLC0415

        cutoff = (_dt.datetime.now(TZ).date() - _dt.timedelta(days=days)).isoformat()
        data = _mc.read(approval_store)
        seen: set[str] = set()
        for row in data.get("log") or []:
            if row.get("result") in {"sent", "reply"} and str(row.get("date") or "") >= cutoff:
                seen.add(str(row.get("matter") or ""))
        return len(seen)
    except Exception:
        return 0


def format_auto_progress_overview(approval_store: aps.ApprovalStore | None) -> str:
    """Zero-token summary of recent silent-autonomy progress."""
    status_line, auto_on = controls.auto("")
    if approval_store is None:
        return f"**近期自动进展**\n• {status_line}"
    try:
        import matter_conversation as _mc  # noqa: PLC0415

        state = _mc.read(approval_store)
        summary = _mc.recent(state)
        cnt7 = _recent_autonomy_count(approval_store, days=7)
    except Exception:
        summary, cnt7 = "最近没有自动提交新的材料。", 0
    lines = [
        "**近期自动进展**",
        f"• 常规自动跟进：{'开启中' if auto_on else '已暂停'}（近 7 天推进 {cnt7} 项）",
        f"• 最新动态：{summary}",
    ]
    return "\n".join(lines)


def format_system_status_overview(
    state: dict[str, Any] | None = None,
    *,
    approval_store: aps.ApprovalStore | None = None,
    sessions_dir: Path | None = None,
) -> str:
    """Zero-token system health, toggles, triage backlog, and 24h gateway usage overview."""
    _, auto_on = controls.auto("")
    try:
        import followup_store as _fs  # noqa: PLC0415

        fu_data = _fs.read()
        fu_on = bool(fu_data.get("enabled", True))
        fu_open = sum(1 for r in fu_data.get("items", []) if r.get("status") in _fs.OPEN)
    except Exception:
        fu_on, fu_open = True, 0
    triage_cnt = 0
    try:
        import deadline_watch as _dw  # noqa: PLC0415

        nstate = _dw.load_notify_state(_dw.default_notify_state_path())
        triage_cnt = len(nstate.get("triage") or [])
    except Exception:
        pass
    expired_cnt = 0
    sdir = sessions_dir or Path(
        os.environ.get("ADVISOR_SESSION_DIR", str(Path.home() / ".config/legal-advisor/sessions"))
    ).expanduser()
    for fp in sorted(sdir.glob("*.session.json")) if sdir.is_dir() else []:
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        ch = str(d.get("channel") or fp.stem.replace(".session", ""))
        if "hotline12345" in ch:
            continue
        if str(d.get("status") or "") != "AUTH_OK":
            expired_cnt += 1
    gw_line = ""
    try:
        import ai_service_client as _asc  # noqa: PLC0415

        u24 = _asc.summarize_gateway_usage(hours=24.0)
        tot = int(u24.get("total_calls") or 0)
        vis = int((u24.get("by_scenario") or {}).get("vision", 0))
        cap = int((u24.get("by_scenario") or {}).get("captcha", 0))
        gw_line = f"• 近 24 小时网关调用：{tot} 次（验证码 {cap}｜识图 {vis}）"
    except Exception:
        pass
    cur_model = str((state or {}).get("model_override") or "默认模型")
    lines = [
        "**系统状态与开关**",
        f"• 当前对话模型：{cur_model}",
        f"• 常规自动跟进：{'开启中' if auto_on else '已暂停'}｜后台盯办：{'开启' if fu_on else '已暂停'}（{fu_open} 项）",
        f"• 待认领来件分诊：{triage_cnt} 条｜待重新登录平台：{expired_cnt} 个",
    ]
    if gw_line:
        lines.append(gw_line)
    lines.append("\n如需切换，直接说“暂停自动提交 / 恢复自动提交”或“暂停跟进 / 继续跟进”即可。")
    return "\n".join(lines)


def trigger_manual_watch_once(*, workspace: Path | None = None) -> tuple[bool, str]:
    """Kick off a non-blocking single deadline_watch pass (court deliveries, WoMail, SMS)."""
    ws = workspace or Path(__file__).resolve().parent.parent
    script = ws / "scripts" / "deadline_watch.py"
    if not script.is_file():
        return False, "暂时找不到巡检脚本，稍后再试。"
    try:
        subprocess.Popen(
            [sys.executable, str(script), "--check-court", "--check-womail", "--check-sms", "--force"],
            cwd=str(ws),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True, "已触发后台立即巡检（法院电子送达、沃邮箱与短信），有新进展我会第一时间发你。"
    except Exception:
        return False, "立即巡检未能启动，请稍后再试。"


def format_start_dashboard(
    *,
    approval_store: aps.ApprovalStore | None = None,
    case_state_dir: Path | None = None,
    ledger_path: Path | None = None,
    sessions_dir: Path | None = None,
) -> str:
    """Zero-token live advisor workspace overview for /start."""
    active_cases, upcoming_14d = _collect_upcoming_cases_and_deadlines(
        case_state_dir=case_state_dir,
        ledger_path=ledger_path,
        horizon_days=14,
    )
    pending_cnt = len(approval_store.list_records(status="PENDING")) if approval_store is not None else 0
    try:
        import followup_store as _fs  # noqa: PLC0415
        fu_data = _fs.read()
        task_cnt = sum(1 for r in fu_data.get("items", []) if r.get("status") in _fs.OPEN)
        fu_on = bool(fu_data.get("enabled", True))
    except Exception:
        task_cnt, fu_on = 0, True
    _, auto_on = controls.auto("")
    auto_7d = _recent_autonomy_count(approval_store, days=7)
    auto_suffix = f"（近 7 天推进 {auto_7d} 项）" if auto_7d > 0 else ""
    lines = [
        "**私人法律顾问在线**",
        f"• 在办案件：{len(active_cases)} 件｜近 14 天待办期限：{len(upcoming_14d)} 项",
        f"• 待你确认的提交卡：{pending_cnt} 项｜后台盯办：{task_cnt} 项（{'开启' if fu_on else '已暂停'}）",
        f"• 常规自动跟进：{'开启中' if auto_on else '已暂停'}{auto_suffix}",
    ]
    alerts: list[str] = []
    try:
        import deadline_watch as _dw  # noqa: PLC0415

        nstate = _dw.load_notify_state(_dw.default_notify_state_path())
        triage_cnt = len(nstate.get("triage") or [])
        if triage_cnt > 0:
            alerts.append(f"待认领动态 {triage_cnt} 条")
    except Exception:
        pass
    sdir = sessions_dir or Path(
        os.environ.get("ADVISOR_SESSION_DIR", str(Path.home() / ".config/legal-advisor/sessions"))
    ).expanduser()
    expired_cnt = 0
    for fp in sorted(sdir.glob("*.session.json")) if sdir.is_dir() else []:
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        ch = str(d.get("channel") or fp.stem.replace(".session", ""))
        if "hotline12345" not in ch and str(d.get("status") or "") != "AUTH_OK":
            expired_cnt += 1
    if expired_cnt > 0:
        alerts.append(f"待重登平台 {expired_cnt} 个")
    if alerts:
        lines.append(f"• 需留意：{'｜'.join(alerts)}")
    if upcoming_14d:
        lines.append(f"• 最近提醒：{reminder(upcoming_14d[0])}")
    lines.append("\n直接打字、发语音或把照片/PDF 发给我就行；也可点下方按钮秒查：")
    return "\n".join(lines)


def _collect_upcoming_cases_and_deadlines(
    *,
    case_state_dir: Path | None = None,
    ledger_path: Path | None = None,
    horizon_days: int = 14,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    import datetime as _dt  # noqa: PLC0415

    today = _dt.datetime.now(TZ).date()
    cdir = case_state_dir or Path(
        os.environ.get("LEGAL_CASE_STATE_DIR", str(Path.home() / "LegalCases" / "案件状态"))
    ).expanduser()
    active_cases: list[dict[str, Any]] = []
    deadlines: list[dict[str, Any]] = []
    closed_dls: list[dict[str, Any]] = []
    if files.is_dir(cdir):
        try:
            store = cs.CaseStateStore(cdir)
            raw_active = [c for c in store.iter_cases() if str(c.get("stage") or "") != "closed"]
            raw_active.sort(key=lambda c: str(c.get("updated_at") or ""), reverse=True)
            active_cases = _dedupe_active_cases(raw_active)
            deadlines = store.open_deadlines(today)
            closed_dls = store.closed_deadlines()
        except Exception:
            pass
    try:
        import deadline_watch as dw  # noqa: PLC0415

        lpath = ledger_path or dw.default_ledger_path()
        if files.is_file(lpath):
            ledger_dls = dw.parse_ledger_deadlines(files.read_text(lpath, errors="ignore"), today)
            deadlines = dw.merge_and_dedupe_deadlines(ledger_dls, deadlines, closed_items=closed_dls)
        nstate = dw.load_notify_state(dw.default_notify_state_path())
        deadlines = dw.undismissed(deadlines, nstate)
    except Exception:
        pass
    from quiet_messages import owner_date, priority
    upcoming = [d for d in deadlines if owner_date(d) and int(d.get("days_left", 999)) <= horizon_days]
    return active_cases, priority(upcoming)


def format_cases_overview(
    *,
    case_state_dir: Path | None = None,
    ledger_path: Path | None = None,
    horizon_days: int = 14,
) -> str:
    """Zero-token overview of active cases and upcoming 14-day deadlines."""
    active_cases, upcoming = _collect_upcoming_cases_and_deadlines(
        case_state_dir=case_state_dir,
        ledger_path=ledger_path,
        horizon_days=horizon_days,
    )
    lines = []
    if upcoming:
        lines.append("**近期要办的事**（办完了告诉我就行）：")
        for idx, d in enumerate(upcoming[:8], 1):
            clean_rem = re.sub(r"\s*\[送达闭环:[0-9a-fA-F]+\]", "", reminder(d)).strip()
            lines.append(f"{idx}. {clean_rem}")
    else:
        lines.append(f"未来 {horizon_days} 天没有查到快到期的事。")
    if active_cases:
        lines.append("\n**在办的案子**：")
        for c in active_cases[:6]:
            title = str(c.get("title") or c.get("case_id") or "")[:48]
            raw_stage = str(c.get("stage") or "在办").strip()
            stage_zh = STAGE_LABELS_ZH.get(raw_stage.lower(), "在办")
            lines.append(f"• {title}（{stage_zh}）")
        if len(active_cases) > 6:
            lines.append(f"• … 另有 {len(active_cases) - 6} 件，直接说案名或案号即可查询。")
    return "\n".join(lines)


def format_sessions_overview(sessions_dir: Path | None = None) -> str:
    """Zero-token overview of saved portal login sessions (on-demand JIT auth)."""
    sdir = sessions_dir or Path(
        os.environ.get("ADVISOR_SESSION_DIR", str(Path.home() / ".config/legal-advisor/sessions"))
    ).expanduser()
    labels = {
        "womail": "沃邮箱",
        "court_online": "人民法院在线服务",
        "petition_guangdong": "广东省网上信访",
        "petition_national": "国家网上信访",
        "petition_sichuan": "四川省网上信访",
        "12315": "全国 12315",
        "gd_ysqgk": "广东政府信息公开",
        "12309": "12309 检察网",
        "gdla_bar": "广东省律师协会",
        "petition": "网上信访",
    }
    files = sorted(sdir.glob("*.session.json"))
    lines = []
    for fp in files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        ch = str(data.get("channel") or fp.stem.replace(".session", ""))
        if "hotline12345" in ch:
            continue
        st = str(data.get("status") or "UNKNOWN")
        name = labels.get(ch, "其他平台")
        lines.append(f"• {name}：{'已登录' if st == 'AUTH_OK' else '用时需要登录'}")
    if not lines:
        return "还没有登录记录。需要用哪个平台，告诉我就行。"
    return "**上次记录的登录状态**：\n" + "\n".join(lines)


def format_pending_overview(approval_store: aps.ApprovalStore | None, *, previews=None) -> str:
    """Zero-token overview of PENDING approval cards and unresolved SUBMISSION_UNKNOWN records."""
    if approval_store is None:
        return "现在查不到待确认的事项。"
    pending = approval_store.list_records(status="PENDING")
    unknown = approval_store.list_records(status="SUBMISSION_UNKNOWN")
    if not pending and not unknown:
        return "现在没有等你确认的事。"
    lines = []
    if pending:
        grouped = aps.group_records_by_batch(pending)
        lines.extend(pending_overview_lines(approval_store, grouped, previews))
    for r in unknown[:6]:
        lines.append(f"《{r['summary']}》还没核实是否送达。请先查一下回执，再告诉我结果。")
    return "\n".join(lines)


def load_state(state_file: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "offset": 0,
        "conversation_id": None,
        "turn_count": 0,
        "approx_chars": 0,
        "last_compacted_at": 0,
        "last_turn_at": 0,
        "model_override": None,
        "quota_wait": None,
        "pending_revision_approval_id": None,
        "approval_numbers": {},
        "in_flight_batch": None,
        "in_flight_attempts": 0,
        "in_flight_started_at": None,
        "pending_updates": [],
    }
    if state_file.exists():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default_state.update(loaded)
                return default_state
        except Exception:
            pass
    return default_state


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    with intake.LOCK:
        io_utils.atomic_write_json(state_file, state)


def _is_approval_commit_batch(batch: list[dict[str, Any]]) -> bool:
    """Return True if a batch looks like a typed approval confirmation that must never auto-replay."""
    for msg in batch:
        if not phone.typed(msg) and not msg.get("commit_target"):
            continue
        txt = (msg.get("text") or "").strip()
        if msg.get("commit_target") or re.match(r"^(确认提交|确认发送|批准提交)", txt):
            return True
        if BARE_CODE.fullmatch(txt) and not msg.get("conversation_number"):
            return True
    return False


def _save_approval_target(copy, text, pending, numbers):
    if revision := match_text_revision_command(text, pending, numbers):
        rec, instruction = revision
        action = "revise"
        copy["revision_text"] = aps.mask_codes(instruction, pending)
        copy["text"] = "修改"
    elif matched := match_text_approval_command(text, pending, numbers):
        action, rec = matched
    else:
        return
    group = _resolve_batch_records(rec, pending)
    if action == "confirm":
        copy["commit_target"] = rec["approval_id"]
        if len(group) > 1:
            copy["approval_batch_root"] = rec.get("batch_root") or rec["batch_unit"]
    else:
        copy.update(approval_action=action, approval_target=rec["approval_id"], approval_unit=rec.get("batch_unit", ""),
                    approval_members=[r["approval_id"] for r in group])


def _resume_message(msg: dict, pending: list[dict] | None, numbers=None) -> dict:
    copy = phone.sanitized(msg, pending or [])
    if not phone.typed(msg):
        return copy
    text = str(msg.get("text") or "").strip()
    if (pending == [] and BARE_CODE.fullmatch(text)) or unmatched_year(text, pending or []):
        copy["conversation_number"] = True
    if copy.get("approval_action") == "revise":
        copy["text"] = "修改"
    elif pending and not copy.get("approval_action"):
        _save_approval_target(copy, text, pending, numbers)
    # An interrupted confirmation must remain recognizable as non-replayable.
    if copy.get("text") != msg.get("text") and BARE_CODE.fullmatch(msg["text"].strip()):
        copy["text"] = "确认提交"
    return copy


def _resume_update(update: dict, pending: list[dict], numbers=None) -> dict:
    if cb := update.get("callback_query"):
        msg = cb.get("message") or {}
        if not phone.callback_owner(cb, (msg.get("chat") or {}).get("id")):
            return dict(update_id=update["update_id"])
        return dict(update, callback_query=dict(id=cb.get("id"), data=cb.get("data"), sender=(cb.get("from") or {}).get("id", cb.get("sender")),
                                                message=dict(chat=msg.get("chat"), message_id=msg.get("message_id"))))
    return {k: _resume_message(v, pending, numbers) if k in {"message", "edited_message"} else v
            for k, v in update.items()}


def _queued_update(update, pending, numbers, challenges):
    msg = intake.message(update)
    text, active = intake.challenge_text(msg, challenges)
    if active and intake.destination(msg, text, active, pending or []) != "approval":
        if active.get("kind") != "user_choice" and extract_user_auth_code(text, active.get("kind", "captcha")):
            return dict(update_id=update["update_id"], request_code=True)
        if BARE_CODE.fullmatch(text):
            return dict(update_id=update["update_id"], request_code=True)
    saved = _resume_update(update, pending, numbers)
    target = intake.message(saved)
    if target.get("approval_action") or target.get("commit_target"):
        msg.update({k: v for k, v in target.items() if k.startswith(("approval_", "revision_", "commit_target"))})
    return saved


def _inbox(state, path, chat, store, challenges):
    def sanitize(updates):
        pending = store.list_records(status="PENDING") if store else None
        result = []
        for update in updates:
            try:
                saved = _queued_update(update, pending, state.get("approval_numbers"), challenges)
            except Exception:
                # Never persist an unmasked malformed message. Its live copy still has the normal retry budget.
                saved = dict(update_id=update["update_id"], resend=True)
            result.append(saved)
        return result

    return intake.Inbox(state, path, chat, sanitize)


def _claim(queue, updates, batch, store):
    pending = store.list_records(status="PENDING") if store else None
    masked = [_resume_message(m, pending, queue.state.get("approval_numbers")) for m in batch]
    queue.claim(updates, masked)


def begin_in_flight_turn(
    state: dict[str, Any],
    state_file: Path | None,
    batch: list[dict[str, Any]],
    pending_updates: list[dict[str, Any]] | None = None,
    *, approval_store: aps.ApprovalStore | None = None,
) -> None:
    """Persist an in-flight batch and buffered updates before invoking agy so restarts never drop messages."""
    pending = approval_store.list_records(status="PENDING") if approval_store else None
    state["in_flight_batch"] = [_resume_message(msg, pending, state.get("approval_numbers")) for msg in batch]
    if not state.get("in_flight_started_at"):
        state["in_flight_started_at"] = int(time.time())
    if pending_updates is not None:
        state["pending_updates"] = [_resume_update(u, pending, state.get("approval_numbers")) for u in pending_updates]
    if state_file is not None:
        save_state(state_file, state)


def complete_in_flight_turn(
    state: dict[str, Any],
    state_file: Path | None,
    pending_updates: list[dict[str, Any]] | None = None,
    *, approval_store: aps.ApprovalStore | None = None,
) -> None:
    """Clear in-flight recovery state once a turn has finished cleanly."""
    pending = approval_store.list_records(status="PENDING") if approval_store and pending_updates else None
    state.pop("reply_delivery", None)
    state["in_flight_batch"] = None
    state["in_flight_attempts"] = 0
    state["in_flight_started_at"] = None
    if pending_updates is not None:
        state["pending_updates"] = [_resume_update(u, pending, state.get("approval_numbers")) for u in pending_updates]
    if state_file is not None:
        save_state(state_file, state)


def _clean_user_receipt_label(raw: Any) -> str:
    """Strip internal automation prefixes (e.g. receipt_keyword:) before showing receipts to the user."""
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


def _has_pre_submit_modal_proof(channel: str, approved_at: int, artifacts_dir: Path) -> bool:
    """Return True when a pre-submit SMS modal artifact exists newer than `approved_at` with no submit receipt."""
    if not artifacts_dir.is_dir() or not channel:
        return False
    modal_ts = 0.0
    receipt_ts = 0.0
    for fp in artifacts_dir.glob(f"{channel}_submit_sms_modal_*"):
        try:
            modal_ts = max(modal_ts, fp.stat().st_mtime)
        except OSError:
            pass
    for fp in artifacts_dir.glob(f"{channel}_submit_receipt_*"):
        try:
            receipt_ts = max(receipt_ts, fp.stat().st_mtime)
        except OSError:
            pass
    return modal_ts >= max(0, approved_at - 5) and receipt_ts < max(0, approved_at - 5)


def _recent_recovery_record(store, target=None):
    if target:
        with contextlib.suppress(aps.ApprovalError):
            return store.get(target)
        return None
    cutoff = int(time.time()) - 1200
    return next((r for r in store.list_records()
                 if int(r.get("approved_at") or r.get("committed_at") or r.get("created_at") or 0) >= cutoff), None)


def _exhausted_retry(state, path, batch, reason, send):
    waiting.release(state, batch)
    state["failed_batches"] = [*state.get("failed_batches", []), batch][-20:]
    complete_in_flight_turn(state, path)
    retry = "自动重跑" if reason == "restart" else "自动重试"
    best_effort(send, f"上一条消息连续多次没能处理，我已暂停{retry}，请核对后再发一次。")


def recover_in_flight_state(
    state: dict[str, Any],
    state_file: Path | None,
    *,
    allowed_chat_id: str,
    send_text_fn,
    max_attempts: int = 2,
    approval_store: aps.ApprovalStore | None = None,
    artifacts_dir: Path | None = None,
    proactive_context_file: Path | None = None,
    reason: str = "restart",
    notify_retry: bool = True,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Recover interrupted in-flight work and buffered updates after a service restart or transient runtime error."""
    recover_claims(approval_store, partial(send_text_fn, allowed_chat_id))
    restored_updates = intake.restore(state, reason == "restart")
    raw_batch = state.get("in_flight_batch")
    if not isinstance(raw_batch, list) or not raw_batch:
        complete_in_flight_turn(state, state_file)
        return None, restored_updates

    if _is_approval_commit_batch(raw_batch):
        state.update(in_flight_batch=None, in_flight_attempts=0, in_flight_started_at=None)
        state.pop("reply_delivery", None)
        notice = "刚才提交时中断了。为防止重复对外提交，我未自动重跑，请先核实平台回执。"
        if approval_store is not None:
            context_notice = ""
            batch_root = raw_batch[0].get("approval_batch_root")
            if batch_root:
                notice = recover_batch_dispatch(approval_store, batch_root) or notice
                resend_legacy_cards(approval_store, lambda card: send_text_fn(allowed_chat_id, card))
            elif (target_rec := _recent_recovery_record(approval_store, raw_batch[0].get("commit_target"))) is not None:
                aid = str(target_rec["approval_id"])
                st = str(target_rec.get("status") or "")
                label = str(target_rec.get("target_label") or target_rec.get("channel") or "")
                art_dir = artifacts_dir or (Path.home() / ".config/legal-advisor/sessions/artifacts")
                if st == "SUBMITTED":
                    notice = f"我查过了，{label}的材料在中断前已经提交，不用再发。"
                elif st == "NEEDS_USER_INPUT" or (
                    st == "APPROVED"
                    and target_rec.get("committed_at") is None
                    and _has_pre_submit_modal_proof(str(target_rec.get("channel") or ""), int(target_rec.get("approved_at") or 0), art_dir)
                ):
                    try:
                        reopened = approval_store.reopen_confirmed_unsubmitted(aid, reason="interrupted_before_sms_submit")
                        state["approval_numbers"] = {"1": aid}
                        rcode = aps.confirmation_code(reopened)
                        context_notice = f"{label} 在短信验证前中断，已核实未提交，等待委托人重新确认。"
                        notice = (
                            f"刚才给{label}提交时停在了短信验证这一步，表单确认尚未提交。"
                            f"如果想继续，请直接回复 4 位数字「{rcode}」。也可以回复“取消”。"
                        )
                    except aps.ApprovalError:
                        pass
                else:
                    notice = "" if (target_rec.get("receipt") or {}).get("interrupted") else f"刚才提交{label}时中断了。我不会重复提交，请先核实平台回执。"
            write_recovery_context(proactive_context_file, context_notice or notice, approval_store)
        if state_file is not None:
            save_state(state_file, state)
        try:
            if notice:
                send_text_fn(allowed_chat_id, notice)
        except Exception:
            pass
        return None, restored_updates
    if any(map(waiting.interrupted_code, raw_batch)):
        complete_in_flight_turn(state, state_file)
        send_text_fn(allowed_chat_id, "为避免重复确认，刚才的消息没有重试。")
        return None, restored_updates
    attempts = int(state.get("in_flight_attempts", 0))
    if attempts >= max_attempts:
        _exhausted_retry(state, state_file, raw_batch, reason, partial(send_text_fn, allowed_chat_id))
        return None, restored_updates

    state["in_flight_attempts"] = attempts + 1
    state["in_flight_started_at"] = int(time.time())
    if state_file is not None:
        save_state(state_file, state)
    if notify_retry and not state.get("reply_delivery"):
        retry_notice = (
            "刚才中断了一下，我会自动接着处理，不用再发。"
            if reason == "restart"
            else "刚才没能收到完整的消息，我会自动重试。"
        )
        try:
            send_text_fn(allowed_chat_id, retry_notice)
        except Exception:
            pass
    return list(raw_batch), restored_updates


def read_transcript_context_stats(
    conversation_id: str | None,
    *,
    brain_root: Path | None = None,
) -> dict[str, Any]:
    """Read real LLM context token size & planner call count from agy transcript.jsonl."""
    stats = dict(last_context_tokens=0, planner_calls=0, file_bytes=0, mtime=0.0)
    return bounded_transcript(conversation_id, brain_root, "stats") or stats


def _format_reset_duration_zh(raw_dur: str) -> str:
    txt = raw_dur.strip().rstrip(".")
    m = re.match(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?$", txt)
    if not m or not any(m.groups()):
        return txt
    d, h, mi, s = m.groups()
    parts: list[str] = []
    if d:
        parts.append(f"{int(d)} 天")
    if h:
        parts.append(f"{int(h)} 小时")
    if mi:
        parts.append(f"{int(mi)} 分钟")
    if not parts and s:
        parts.append(f"{max(1, int(float(s)))} 秒")
    return " ".join(parts) or txt


def _parse_reset_seconds(raw_dur: str) -> int | None:
    """Parse an agy reset duration token like '4h16m12.3s' or '2d3h' into total seconds."""
    txt = str(raw_dur or "").strip().rstrip(".")
    m = re.match(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?$", txt)
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = m.groups()
    return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + int(float(s or 0))


def _format_reset_clock_zh(reset_at: float, now_ts: float | None = None) -> str:
    """Format a reset timestamp as a readable local clock time (今日/明日/M月D日 HH:MM)."""
    now_dt = dt.datetime.fromtimestamp(time.time() if now_ts is None else float(now_ts), TZ)
    rst_dt = dt.datetime.fromtimestamp(float(reset_at), TZ)
    delta_days = (rst_dt.date() - now_dt.date()).days
    hm = rst_dt.strftime("%H:%M")
    if delta_days == 0:
        return f"今日 {hm}"
    if delta_days == 1:
        return f"明日 {hm}"
    return f"{rst_dt.month}月{rst_dt.day}日 {hm}"


def _compute_quota_notify_at(reset_at: float, *, quiet_hours: bool = True) -> float:
    """Schedule recovery notice right after reset (+30s buffer), deferring 22:00-08:30 to 08:30."""
    target = float(reset_at) + 30.0
    if not quiet_hours:
        return target
    t_dt = dt.datetime.fromtimestamp(target, TZ)
    if t_dt.hour >= 22:
        nxt = dt.datetime.combine(t_dt.date() + dt.timedelta(days=1), dt.time(8, 30), TZ)
        return nxt.timestamp()
    if t_dt.hour < 8 or (t_dt.hour == 8 and t_dt.minute < 30):
        nxt = dt.datetime.combine(t_dt.date(), dt.time(8, 30), TZ)
        return nxt.timestamp()
    return target


def parse_agy_quota_error(
    stdout: str,
    stderr: str,
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Detect agy 429 quota exhaustion and extract reset timing metadata."""
    combined = f"{stderr or ''}\n{stdout or ''}".strip()
    low = combined.lower()
    if not (
        "resource_exhausted" in low
        or "individual quota reached" in low
        or '"error_code":429' in low
        or "code 429" in low
    ):
        return None
    base_now = time.time() if now_ts is None else float(now_ts)
    m_reset = re.search(r"Resets in\s+([0-9]+(?:[dhms]|\.[0-9]+s)[0-9a-zA-Z.]*)", combined, re.IGNORECASE)
    raw_dur = m_reset.group(1) if m_reset else ""
    reset_seconds = _parse_reset_seconds(raw_dur) if raw_dur else None
    reset_at = (base_now + reset_seconds) if reset_seconds is not None else None
    notify_at = _compute_quota_notify_at(reset_at, quiet_hours=True) if reset_at is not None else None
    return {
        "raw_duration": raw_dur,
        "duration_zh": _format_reset_duration_zh(raw_dur) if raw_dur else "",
        "reset_seconds": reset_seconds,
        "reset_at": reset_at,
        "clock_zh": _format_reset_clock_zh(reset_at, now_ts=base_now) if reset_at is not None else "",
        "notify_at": notify_at,
        "notify_clock_zh": _format_reset_clock_zh(notify_at, now_ts=base_now) if notify_at is not None else "",
        "deferred_by_quiet": bool(reset_at is not None and notify_at is not None and notify_at > reset_at + 60.0),
    }


def build_quota_wait_markup(quota_info: dict[str, Any]) -> dict[str, Any] | None:
    """Build concise inline buttons for the 429 quota-full notice (no fallback model clutter)."""
    if not quota_info or quota_info.get("reset_at") is None:
        return None
    if quota_info.get("deferred_by_quiet"):
        hm = dt.datetime.fromtimestamp(float(quota_info["reset_at"]), TZ).strftime("%H:%M")
        return {
            "inline_keyboard": [
                [
                    {"text": f"⏰ 恢复时准点叫我（{hm}）", "callback_data": "quota:immediate"},
                    {"text": "🔕 不用提醒", "callback_data": "quota:mute"},
                ]
            ]
        }
    return {
        "inline_keyboard": [
            [{"text": "🔕 不用提醒", "callback_data": "quota:mute"}]
        ]
    }


def format_agy_error(
    rc: int,
    stdout: str,
    stderr: str,
    *,
    active_model: str | None = None,
    saved_prompt: bool = False,
    now_ts: float | None = None,
) -> str:
    if rc == -124:
        return stderr
    combined = f"{stderr or ''}\n{stdout or ''}".strip()
    qinfo = parse_agy_quota_error(stdout, stderr, now_ts=now_ts)
    if qinfo is not None:
        mdl = active_model or "当前默认模型"
        clock_zh = qinfo.get("clock_zh") or ""
        dur_zh = qinfo.get("duration_zh") or ""
        if clock_zh and dur_zh:
            reset_note = f"，预计 {clock_zh} 恢复（约 {dur_zh} 后）"
        elif dur_zh:
            reset_note = f"，预计约 {dur_zh} 后恢复"
        else:
            reset_note = "，恢复时间还不确定"

        if qinfo.get("reset_at") is None:
            tail = "等额度恢复后再接着聊就行。"
        else:
            tail = "我记下了刚才的问题。" if saved_prompt else ""
            if qinfo.get("deferred_by_quiet"):
                tail += f"怕夜里打扰你，我会在 {qinfo.get('notify_clock_zh')} 提醒你。也可以点下面的按钮改成准点提醒。"
            else:
                tail += "恢复后我会提醒你。"
        return f"{mdl} 的额度暂时用完了{reset_note}。我没有自动换模型。\n{tail}"
    return _other_error(combined, stderr, rc)


def _other_error(combined, stderr, rc):
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip() and not ln.strip().startswith("AGY_ERROR:")]
    short = "\n".join(lines)[-400:] if lines else f"exit {rc}"
    return launcher.owner_error(stderr, f"处理遇到一点问题，请稍后重试或换个说法：\n{short}")


maybe_notify_quota_recovered = waiting.notify


def should_compact_memory(
    state: dict[str, Any],
    *,
    has_pending_approval: bool,
    max_turns: int = 15,
    max_chars: int = 90000,
    max_context_tokens: int = 120000,
    hard_context_tokens: int = 240000,
    max_planner_calls: int = 120,
    idle_compact_seconds: int = 43200,
    idle_min_tokens: int = 60000,
    brain_root: Path | None = None,
    now_ts: float | None = None,
) -> bool:
    """Muse-style automatic single-window compaction trigger based on turns, chars, AND real LLM context tokens."""
    cid = state.get("conversation_id")
    if not cid or state.get("pending_revision_approval_id"):
        return False
    stats = read_transcript_context_stats(str(cid), brain_root=brain_root)
    last_ctx = int(stats.get("last_context_tokens") or 0)
    calls = int(stats.get("planner_calls") or 0)
    if conversation_memory.resting(state, now_ts):
        return False
    # Emergency compaction guard: even if an approval sits pending on disk, never let context bloat past hard limit
    if hard_context_tokens > 0 and last_ctx >= hard_context_tokens:
        return True
    if has_pending_approval:
        return False
    if int(state.get("turn_count", 0)) >= max_turns or int(state.get("approx_chars", 0)) >= max_chars:
        return True
    if max_context_tokens > 0 and last_ctx >= max_context_tokens:
        return True
    if max_planner_calls > 0 and calls >= max_planner_calls:
        return True
    if idle_compact_seconds > 0 and last_ctx >= idle_min_tokens:
        now = time.time() if now_ts is None else float(now_ts)
        ref_ts = float(state.get("last_turn_at") or stats.get("mtime") or 0.0)
        if ref_ts > 0 and (now - ref_ts) >= idle_compact_seconds:
            return True
    return False


def _refresh_active_cases_digest(workspace: Path) -> bool:
    """Best-effort refresh of read-only ACTIVE_CASES_DIGEST.md when case_state dir exists."""
    try:
        import case_state as cs  # noqa: PLC0415

        base = Path(
            os.environ.get("LEGAL_CASE_STATE_DIR", str(Path.home() / "LegalCases" / "案件状态"))
        ).expanduser()
        if not files.is_dir(base):
            return False
        cs.CaseStateStore(base).write_digest(workspace / "ACTIVE_CASES_DIGEST.md")
        return True
    except Exception:
        return False


def compact_memory_silently(
    state: dict[str, Any],
    *,
    workspace: Path,
    agy_bin: str,
    model: str | None,
    mode: str | None,
    exec_agy_fn,
    extra_dirs: list[Path] | None = None,
    max_compact_bytes: int = 4096,
    sandbox_notice=None,
) -> dict[str, Any]:
    """Distill active conversation into MEMORY.md + MEMORY_COMPACT.md and rotate conversation_id safely."""
    cid = state.get("conversation_id")
    if not cid:
        return state
    active_runner = _resolve_active_runner(agy_bin, model, mode, workspace)

    def ask(prompt):
        if active_runner is not None and active_runner.capabilities.transport == "http" and exec_agy_fn is None:
            rc, stdout, err = _run_http_turn_with_keepalive(
                active_runner, prompt, cid, workspace, None, model_override=model, timeout_seconds=120.0
            )
        else:
            cmd = (
                active_runner.build_command(
                    prompt, session_id=cid, workspace=workspace, extra_dirs=extra_dirs, model_override=model, mode_override=mode
                )
                if active_runner is not None
                else build_agy_command(agy_bin, prompt, cid, model, mode, extra_dirs=extra_dirs)
            )
            rc, stdout, err = exec_agy_fn(cmd, str(workspace))
        if rc:
            launcher.notify_unavailable(err, sandbox_notice)
            raise ValueError("Compaction unavailable")
        if extract_denied_actions(stdout):
            raise ValueError("Compaction denied")
        return _parse_runner_reply(active_runner, stdout, err, rc)[0]

    if not conversation_memory.compact(workspace, max_compact_bytes, COMPACT_MEMORY_PROMPT, ask):
        state["compact_after_turn"] = int(state.get("turn_count", 0)) + 5
        state["compact_retry_after_ts"] = float(time.time()) + 600.0
        return state
    state.pop("compact_after_turn", None)
    state.pop("compact_retry_after_ts", None)
    _refresh_active_cases_digest(workspace)
    state["conversation_id"] = None
    state["turn_count"] = 0
    state["approx_chars"] = 0
    state["last_compacted_at"] = int(time.time())
    return state


INTERRUPTED_RC = -130


def is_stop_command(msg: dict) -> bool:
    return intake.control(msg) in ("/stop", "/cancel")


def _default_turn_timeout_seconds() -> float:
    try:
        return min(1500, max(60.0, float(os.environ.get("AGY_TURN_TIMEOUT_SECONDS", "1500"))))
    except ValueError:
        return 1500.0


def _default_turn_idle_timeout_seconds() -> float:
    raw = os.environ.get("AGY_TURN_IDLE_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return _default_turn_timeout_seconds()
    try:
        return max(60.0, float(raw))
    except ValueError:
        return _default_turn_timeout_seconds()


URGENT_CORRECTION_RE = re.compile(r"(不对|改一下|换个|换一下|别交|先别|错了|暂停|取消|停一下|不要发|别发)")


def is_status_ping(msg: dict) -> bool:
    return intake.control(msg) == "/status"


def is_urgent_correction(msg: dict) -> bool:
    """Return True when a follow-up message explicitly asks to correct, cancel, or stop in-flight work."""
    if is_stop_command(msg):
        return True
    text = (msg.get("text") or msg.get("caption") or "").strip()
    return bool(not phone.quoted(msg) and text and URGENT_CORRECTION_RE.search(text))


def _infer_initial_stage_from_prompt(prompt_text: str) -> str:
    """Pick a natural initial progress label from the owner's current request, qualified with specific matter names."""
    t = str(prompt_text or "").strip()
    if t.startswith("[系统自动续跑]"):
        site_label, cont_topic = turn_guard.extract_continuation_context(t)
        head = f"{site_label}已登录" if site_label else "已登录"
        if re.search(r"portal-read|读取|查收|查询|查一下", t):
            return f"{head}，正在接着读取「{cont_topic}」" if cont_topic else f"{head}，正在接着读取答复内容"
        return f"{head}，正在接着处理「{cont_topic}」" if cont_topic else f"{head}，正在接着处理刚才的事项"
    if login_router.only(t):
        return "正在帮你登录"
    topics = turn_guard.extract_task_qualifiers(t)
    if len(topics) >= 2:
        if len(topics) == 2:
            return f"正在一并处理「{topics[0]}」与「{topics[1]}」"
        return f"正在一并处理「{topics[0]}」等 {len(topics)} 件事"
    topic = topics[0] if topics else ""
    if re.search(r"起草|拟写|代写|帮我写|写一份", t):
        return f"正在起草「{topic}」" if topic else "正在帮你起草文书"
    if re.search(r"在线立案|网上立案|预填|填表|填写|提起.*上诉|行政二审|上诉提交|事项申请|在线阅卷|阅卷申请|上传材料|上传诉讼材料", t):
        return f"正在为你填表准备「{topic}」" if topic else "正在为你填表准备"
    if re.search(r"处理.*(?:回复|答复|邮件|来信|意见|裁定|通知)", t):
        return f"正在核对「{topic}」并拟写方案" if topic else "正在核对答复并拟写应对方案"
    if re.search(r"查一下|查询|帮我查|查查|查看|查进度|看看|核对|核查", t):
        if topic:
            return f"正在查询「{topic}」"
        return "正在核查法院在线平台" if "法院" in t else "正在帮你查询"
    if topic:
        return f"正在处理「{topic}」"
    if re.search(r"咨询|驳回|上诉|复议|起诉|策略|可行|法条|法律|规定|公开|案子|案件|文书|证据|理由", t):
        return "正在结合案卷和法规核对"
    return turn_guard.NEUTRAL


def _format_live_progress_text(stage_label: str, elapsed: float) -> str:
    return stage_label if stage_label == turn_guard.NEUTRAL else f"{stage_label}，好了告诉你。"


def _transcript_size_bytes(
    conversation_id: str | None,
    *,
    brain_root: Path | None = None,
) -> int:
    """Return current byte size of the conversation transcript so progress ignores prior turns."""
    return bounded_transcript(conversation_id, brain_root, "size") or 0


def _infer_live_progress_stage(
    conversation_id: str | None,
    *,
    brain_root: Path | None = None,
    since_offset: int = 0,
    fallback_stage: str = "我在处理，好了告诉你",
) -> str:
    return turn_guard.live_stage(_transcript_tail(conversation_id, brain_root, since_offset), fallback_stage)


def _turn_timeouts(timeout_seconds, idle_timeout_seconds):
    eff_timeout = float(timeout_seconds) if timeout_seconds is not None else _default_turn_timeout_seconds()
    eff_idle = (
        float(idle_timeout_seconds)
        if idle_timeout_seconds is not None
        else min(eff_timeout, _default_turn_idle_timeout_seconds())
    )
    return eff_timeout, eff_idle


def _run_with_keepalive(
    cmd: list[str],
    cwd: str,
    heartbeat_file: Path | None,
    typing_fn=None,
    interrupt_check_fn=None,
    timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
    progress_start_fn=None,
    progress_edit_fn=None,
    progress_clear_fn=None,
    progress_delay_seconds: float = 45.0,
    progress_interval_seconds: float = 15.0,
    stage_fn=None, budget=None, background=False,
    interrupt_poll_seconds: float = 0.8,
    loop_sleep_seconds: float = 0.2,
) -> tuple[int, str, str]:
    eff_timeout, eff_idle = _turn_timeouts(timeout_seconds, idle_timeout_seconds)
    budget = budget or turn_guard.Turn()
    budget.observe(cmd)
    if budget.expired():
        return -124, "", budget.continue_later()
    try:
        proc = subprocess.Popen(**budget.launch(cmd, cwd, background), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except OSError:
        return launcher.start_failure()
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    start_ts = time.monotonic()

    def _drain(stream, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(1024)
                if not chunk:
                    break
                bucket.append(chunk)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    last_pulse_ts = start_ts
    last_check_ts = start_ts
    last_progress_ts = start_ts
    last_stage_poll_ts = 0.0
    progress_msg_id: int | None = None
    last_stage_label = ""
    stage_label = "我在处理，好了告诉你"
    pulse_tick = 0
    interrupted = False
    timed_out_reason = ""

    def _poll_stage(now_ts: float, force: bool = False) -> str:
        nonlocal last_stage_poll_ts, stage_label
        if stage_fn is None:
            return stage_label
        if not force and (now_ts - last_stage_poll_ts) < min(3.0, progress_interval_seconds):
            return stage_label
        last_stage_poll_ts = now_ts
        try:
            stage_label = str(stage_fn() or stage_label).strip() or stage_label
        except Exception:
            pass
        return stage_label

    try:
        while proc.poll() is None:
            now = time.monotonic()
            elapsed = now - start_ts
            if any((budget.stop(), elapsed >= eff_timeout, budget.clock() - budget.active >= eff_idle)):
                timed_out_reason = budget.continue_later()
                break
            if interrupt_check_fn is not None and now - last_check_ts >= interrupt_poll_seconds:
                last_check_ts = now
                try:
                    if interrupt_check_fn():
                        interrupted = True
                        break
                except Exception:
                    pass
            if progress_start_fn is not None and elapsed >= progress_delay_seconds:
                if progress_msg_id is None:
                    cur_stage = _poll_stage(now, force=True)
                    try:
                        progress_msg_id = progress_start_fn(_format_live_progress_text(cur_stage, elapsed))
                        last_progress_ts = now
                        last_stage_label = cur_stage
                    except Exception:
                        pass
                elif progress_edit_fn is not None:
                    cur_stage = _poll_stage(now, force=(now - last_progress_ts) >= progress_interval_seconds)
                    if cur_stage != last_stage_label and now - last_progress_ts >= min(3.0, progress_interval_seconds):
                        try:
                            progress_edit_fn(
                                progress_msg_id,
                                _format_live_progress_text(cur_stage, elapsed),
                            )
                            last_progress_ts = now
                            last_stage_label = cur_stage
                        except Exception:
                            pass
            if now - last_pulse_ts >= 4.0:
                last_pulse_ts = now
                pulse_tick += 1
                phone.typing(typing_fn)
                if heartbeat_file is not None and pulse_tick % 5 == 0:
                    try:
                        heartbeat_file.write_text(str(int(time.time())), encoding="utf-8")
                    except Exception:
                        pass
            time.sleep(loop_sleep_seconds)

        if interrupted or timed_out_reason:
            try:
                _kill_process_group(proc, signal.SIGTERM)
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    _kill_process_group(proc, signal.SIGKILL)
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
    finally:
        if progress_msg_id is not None and progress_clear_fn is not None:
            try:
                progress_clear_fn(progress_msg_id)
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        t_out.join(timeout=1.5)
        t_err.join(timeout=1.5)
        if heartbeat_file is not None:
            try:
                heartbeat_file.write_text(str(int(time.time())), encoding="utf-8")
            except Exception:
                pass

    if interrupted:
        return INTERRUPTED_RC, "", "interrupted_by_user"
    if timed_out_reason:
        return -124, "", timed_out_reason
    return launcher.normalized(int(proc.returncode or 0), "".join(out_chunks), "".join(err_chunks))


def _task_callback(cb, chat, send, answer, clear, workspace, challenges, execute, bind, store=None):
    data, cb_id = cb["data"], cb.get("id")
    if data.startswith("tasks:"):
        return tasks.callback(data, answer, cb_id, send, chat, bind)

    respond = partial(answer, cb_id) if answer and cb_id else partial(send, chat)

    def launch(spec, ref, prompt="", phone=""):
        if not _normalize_login_spec(spec):
            return False
        if not ref:
            reply = chat_login.Reply(spec, _login_channel_label(spec), prompt, partial(send, chat), None)
            return _launch_login_takeover(spec, workspace or Path.cwd(), exec_fn=execute, challenge_store=challenges,
                                          notify_fn=reply.send, reply=reply, phone=phone)
        return _launch_login_takeover(spec, workspace or Path.cwd(), exec_fn=execute, challenge_store=challenges,
                                      notify_fn=respond, followup_ref=ref, resume_prompt=prompt, phone=phone,
                                      reply=chat_login.followup_reply(spec, ref, partial(send, chat)))

    if data.startswith("control:"):
        return controls.callback(cb, chat, send, answer, clear, launch, store)
    msg_id = (cb.get("message") or {}).get("message_id")
    followup_login.click(
        data.split(":", 1)[1],
        launch,
        respond,
        clear=partial(clear_buttons, clear, chat, msg_id),
    )


def handle_callback_query(
    cb: dict[str, Any],
    *,
    allowed_chat_id: str,
    state: dict[str, Any],
    approval_store: aps.ApprovalStore,
    send_text_fn,
    send_photo_fn=None,
    answer_cb_fn=None,
    commit_fn=None,
    clear_markup_fn=None,
    retry_batch_out: list[dict[str, Any]] | None = None,
    workspace: Path | None = None,
    challenge_store: ac.AuthChallengeStore | None = None,
    exec_login_fn=None, bind=None, login_card_fn=None,
) -> dict[str, Any]:
    """Deterministically handle Telegram InlineKeyboard approval, quota, and login clicks without LLM guessing."""
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    msg_id, cb_id = msg.get("message_id"), str(cb.get("id") or "")
    if not all((chat_id, chat_id == str(allowed_chat_id), phone.callback_owner(cb, chat_id))):
        return state

    answer_cb_fn = controls.acknowledger(answer_cb_fn)
    data = str(cb.get("data") or "")
    if data.startswith(("control:", "tasks:", "followup-login:")):
        _task_callback(cb, chat_id, send_text_fn, answer_cb_fn, clear_markup_fn,
                       workspace, challenge_store, exec_login_fn, bind, approval_store)
        return state
    if data.startswith("login:"):
        if answer_cb_fn and cb_id:
            answer_cb_fn(cb_id, "好。")
        clear_buttons(clear_markup_fn, chat_id, msg_id)
        chat_login.callback(data[6:].strip(), state, workspace or Path.cwd(), exec_login_fn, challenge_store,
                            partial(send_text_fn, chat_id), approval_store, login_card_fn)
        return state

    if data.startswith("menu:"):
        action_key = data[5:].strip()
        if answer_cb_fn and cb_id:
            answer_cb_fn(cb_id, "已打开")
        if action_key == "cases":
            send_text_fn(chat_id, format_cases_overview())
        elif action_key == "pending":
            send_text_fn(chat_id, format_pending_overview(approval_store))
        elif action_key == "auto_progress":
            send_text_fn(chat_id, format_auto_progress_overview(approval_store))
        elif action_key == "watch_now":
            _, note = trigger_manual_watch_once(workspace=workspace)
            send_text_fn(chat_id, note)
        elif action_key == "system":
            send_text_fn(chat_id, format_system_status_overview(state, approval_store=approval_store))
        elif action_key == "tasks":
            send_text_fn(chat_id, tasks.command([]))
        elif action_key == "sessions":
            send_text_fn(chat_id, format_sessions_overview())
        elif action_key == "new":
            state["conversation_id"] = None
            state["turn_count"] = 0
            state["approx_chars"] = 0
            state["pending_revision_approval_id"] = None
            state["approval_numbers"] = {}
            send_text_fn(chat_id, "好，换个话题。你的偏好和案卷都还在。")
        elif action_key == "help":
            send_text_fn(chat_id, format_help_message())
        return state

    if data.startswith("triage:"):
        import deadline_watch as _dw  # noqa: PLC0415
        import watch_state as _ws  # noqa: PLC0415

        t_parts = data.split(":", 3)
        t_action = t_parts[1] if len(t_parts) >= 3 else ""
        t_prefix = t_parts[2] if len(t_parts) >= 3 else ""
        t_cid = t_parts[3] if t_action == "assign" and len(t_parts) == 4 else None
        if t_action not in {"assign", "drop"} or not t_prefix or (t_action == "assign" and not t_cid):
            if answer_cb_fn and cb_id:
                answer_cb_fn(cb_id, "无法识别该按钮指令")
            return state
        if answer_cb_fn and cb_id:
            answer_cb_fn(cb_id, "已处理")
        ns_path = _dw.default_notify_state_path()
        try:
            cdir_env = os.environ.get("LEGAL_CASE_STATE_DIR", "").strip()
            cstore = cs.CaseStateStore(Path(cdir_env).expanduser() if cdir_env else None)
            _ws.resolve_triage_atomic(ns_path, cstore, t_prefix, case_id=t_cid)
            if t_cid:
                ctitle = str(cstore.get(t_cid).get("title") or t_cid)
                note = f"好，这条动态已归入《{ctitle}》。"
            else:
                note = "好，这条动态已忽略，不再提醒。"
        except (ValueError, cs.CaseStateError):
            note = "这条待认领动态可能已经处理过了。"
        except Exception:
            note = "暂时没能更新这条待认领动态，请稍后再试。"
        clear_buttons(clear_markup_fn, chat_id, msg_id)
        send_text_fn(chat_id, note)
        return state

    if data.startswith("quota:"):
        note = waiting.callback(state, data, retry_batch_out)
        if answer_cb_fn and cb_id:
            answer_cb_fn(cb_id, str(note or "已处理")[:180])
        else:
            send_text_fn(chat_id, note)
        if data.startswith(("quota:retry", "quota:dismiss")):
            clear_buttons(clear_markup_fn, chat_id, msg_id)
        return state

    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != "apr":
        if answer_cb_fn and cb_id:
            answer_cb_fn(cb_id, "无法识别的按钮指令")
        return state

    action, approval_id = parts[1], parts[2]
    if answer_cb_fn and cb_id:
        answer_cb_fn(cb_id, "已收到指令，正在处理…")

    try:
        if action == "cancel":
            approval_store.cancel(approval_id)
            if state.get("pending_revision_approval_id") == approval_id:
                state["pending_revision_approval_id"] = None
            clear_buttons(clear_markup_fn, chat_id, msg_id)
            send_text_fn(chat_id, "好的，已暂缓并取消本次提交，不会发出任何材料。")
            return state

        if action == "revise":
            approval_store.request_revision(approval_id)
            state["pending_revision_approval_id"] = approval_id
            clear_buttons(clear_markup_fn, chat_id, msg_id)
            send_text_fn(chat_id, "好的，已暂停提交。请直接打字或发语音告诉我你想修改的地方，我改好后会重新发预览图给你确认。")
            return state

        if action == "confirm":
            send_text_fn(chat_id, aps.format_batch_telegram_card(owner_card_records(approval_store, approval_id)))
            return state
    except (aps.ApprovalError, ca.AdapterError) as exc:
        send_text_fn(chat_id, f"未能执行该操作：{exc}")
    return state


def _record_matches_code(rec: dict[str, Any], code: str) -> bool:
    return bool(code) and aps.confirmation_code(rec) == code


def _resolve_batch_records(
    rec: dict[str, Any],
    pending_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return all PENDING sibling records sharing the same non-empty batch_id & confirm_code in chronological order."""
    batch_id = str(rec.get("batch_id") or "").strip()
    if not batch_id:
        return [rec]
    code = aps.confirmation_code(rec)
    siblings = [
        r
        for r in pending_records
        if str(r.get("batch_id") or "").strip() == batch_id
        and aps.confirmation_code(r) == code
    ]
    if not siblings:
        return [rec]
    siblings.sort(key=aps.batch_sort_key)
    return siblings


def _is_single_pending_unit(pending_records: list[dict[str, Any]]) -> bool:
    """True when all pending records represent either 1 standalone item or 1 shared-code batch."""
    if not pending_records:
        return False
    if len(pending_records) == 1:
        return True
    first_bid = str(pending_records[0].get("batch_id") or "").strip()
    if not first_bid:
        return False
    first_code = aps.confirmation_code(pending_records[0])
    return all(
        str(r.get("batch_id") or "").strip() == first_bid and aps.confirmation_code(r) == first_code
        for r in pending_records
    )


def match_text_approval_command(
    text: str,
    pending_records: list[dict[str, Any]],
    number_map: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve an owner reply. Locators only redisplay the complete card."""
    question = "?" in text or "？" in text
    text = text.strip().rstrip("?？").rstrip()
    bare = BARE_CODE.fullmatch(text.strip())
    stripped = bare[1] if bare else text.strip()
    match = re.fullmatch(
        r"(?:(确认提交|确认发送|批准提交|取消提交|取消发送|暂缓取消|取消|暂缓|作废|不发了|先不发|不用发了|算了)\s*)?"
        r"#?([a-zA-Z0-9]{1,4})?(?:\s+([a-zA-Z0-9]{4}))?[。！!]?", stripped,
    )
    if not match or not pending_records or unmatched_year(text, pending_records):
        return None
    verb, token, extra = match.groups()
    cancelling = verb and verb.startswith(("取消", "暂缓", "作废", "不发", "先不", "不用", "算了"))
    single = _is_single_pending_unit(pending_records)
    rec = None
    action = "locate"
    if token and len(token) == 4:
        rec = next((r for r in pending_records if _record_matches_code(r, token)), None)
        if rec:
            action = "confirm"
        else:
            retired = next((r for r in pending_records if token in r.get("retired_codes", [])), None)
            if retired:
                return "locate", retired
            rec = next((r for r in pending_records if r["approval_id"][-4:].upper() == token.upper()), None)
            if rec is None and token.isascii() and token.isdigit() and single:
                rec, action = pending_records[0], "wrong"
    elif token and token.isdigit():
        aid = (number_map or {}).get(token)
        rec = next((r for r in pending_records if r["approval_id"] == aid), None)
        if rec is None and not number_map:
            groups = aps.group_records_by_batch(pending_records)
            index = int(token) - 1
            if 0 <= index < len(groups):
                rec = groups[index][0]
        if rec and extra and extra != rec["approval_id"][-4:] and re.fullmatch(r"[0-9]{4}", extra):
            action = "confirm" if _record_matches_code(rec, extra) else "wrong"
    elif verb and not token and single:
        rec = pending_records[0]
    if rec:
        if question:
            return "locate", rec
        if cancelling and action == "wrong":
            return None
        return ("cancel" if cancelling else action), rec
    return None


def match_text_revision_command(
    text: str,
    pending_records: list[dict[str, Any]],
    number_map: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str] | None:
    """Match `修改 <编号|4位码> <意见>` or single-pending `修改 <意见>`."""
    if not pending_records:
        return None
    numbers = number_map or {}
    by_id = {str(r.get("approval_id") or ""): r for r in pending_records}
    single_unit = _is_single_pending_unit(pending_records)
    m = re.fullmatch(r"(?:修改|修改意见|改一下)\s*#?(\d{1,4})\s*(.*)", text.strip(), flags=re.IGNORECASE | re.DOTALL)
    if m:
        tok = m.group(1)
        rec = None
        if len(tok) == 4:
            for cand in pending_records:
                if _record_matches_code(cand, tok):
                    rec = cand
                    break
        if rec is None:
            aid = numbers.get(tok)
            if not aid and tok == "1" and single_unit:
                aid = str(pending_records[0].get("approval_id") or "")
            rec = by_id.get(str(aid or ""))
        if rec is not None:
            return rec, m.group(2).strip()
        return None
    if single_unit:
        m_plain = re.fullmatch(r"(?:修改|修改意见|改一下)[：:，,\s]*(.+)", text.strip(), flags=re.IGNORECASE | re.DOTALL)
        if m_plain:
            return pending_records[0], m_plain.group(1).strip()
    return None


def extract_user_auth_code(text: str, kind: str) -> str | None:
    """Extract a short verification code from either a bare reply (e.g. `307398`, `yyfx`, or arithmetic `12`)
    or a forwarded full PushPlus/carrier SMS message when awaiting an SMS OTP.
    """
    if kind == "qr":
        return None
    stripped = text.strip()
    if re.fullmatch(r"[A-Za-z0-9]{3,10}", stripped):
        return stripped
    if kind == "captcha" and re.fullmatch(r"-?\d{1,3}", stripped):
        return stripped
    if kind == "sms":
        for pat in sr.OTP_PATTERNS:
            m = pat.search(stripped)
            if m:
                return m.group(1)
    return None


def _owner_matches(message, text, pending, state):
    action = message.get("approval_action")
    if not action:
        numbers = state.get("approval_numbers") or {}
        revision = match_text_revision_command(text, pending, numbers)
        matched = None if revision else match_text_approval_command(text, pending, numbers)
        if message.get("commit_target") and (not matched or matched[1]["approval_id"] != message["commit_target"]):
            return None, ("confirm", None)
        return revision, matched
    target = next((rec for rec in pending if rec["approval_id"] == message["approval_target"]
                   and rec.get("batch_unit", "") == message["approval_unit"]), None)
    if target and "approval_members" in message:
        members = [r["approval_id"] for r in _resolve_batch_records(target, pending)]
        if members != message["approval_members"]:
            target = None
    if target and action == "revise":
        return (target, message["revision_text"]), None
    return None, (action, target)


def _can_route_owner_reply(text, message):
    return phone.typed(message) and not text.startswith("/") and not message.get("conversation_number")


def _find_superseded_code_record(store: aps.ApprovalStore | None, code: str) -> dict[str, Any] | None:
    """Return a recent non-PENDING approval record matching a 4-digit code that was superseded/cancelled."""
    clean = str(code or "").strip()
    if store is None or not re.fullmatch(r"[0-9]{4}", clean):
        return None
    stale_statuses = {"CANCELLED", "REVISION_REQUESTED", "NEEDS_USER_INPUT", "EXPIRED"}
    try:
        recent = store.list_records(limit=30)
    except Exception:
        return None
    for item in recent:
        if str(item.get("status") or "") not in stale_statuses:
            continue
        if aps.confirmation_code(item) == clean or clean in (item.get("retired_codes") or []):
            return item
    return None


def _unmatched_approval_notice(text, pending, store):
    if BARE_CODE.fullmatch(text.strip()) and not unmatched_year(text, pending):
        if not pending:
            stale = _find_superseded_code_record(store, text.strip())
            if stale is not None:
                return f"「{text.strip()}」对应的确认卡已作废或已结束，当前没有待确认的提交；如需重新提交直接跟我说。"
            return ""
        groups = aps.group_records_by_batch(pending)
        if len(groups) >= 2:
            titles = [
                aps.format_matter_ref(g[0].get("summary") or g[0].get("target_label") or "待批事项")
                for g in groups[:3]
            ]
            return f"确认码没对上。当前待确认的有{'、'.join(titles)}，请核对对应待批卡上的四位确认码。"
        return "请核对待批卡，回复卡上的四位确认码。"
    if re.fullmatch(r"(?:确认提交|确认发送|批准提交)(?:\s*#?[a-zA-Z0-9]{1,4})?", text.strip()):
        return format_pending_overview(store) if pending else "当前没有待确认的提交。"
    return ""


def _is_approval_reply(text, pending, numbers):
    return bool(pending and not unmatched_year(text, pending) and (BARE_CODE.fullmatch(text) or match_text_revision_command(text, pending, numbers)
                             or match_text_approval_command(text, pending, numbers)))


def should_bypass_coalesce(
    msg: dict,
    *,
    state: dict | None = None,
    approval_store: aps.ApprovalStore | None = None,
    challenge_store: ac.AuthChallengeStore | None = None,
) -> bool:
    """Return True when a text-only control/auth/approval message must execute with zero debounce."""
    if any((intake.immediate(msg), login_router.candidate(msg))):
        return True
    if intake.is_media(msg):
        return False
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        return False
    if text.startswith("/") or text == "不用" or msg.get("approval_action"):
        return True
    if challenge_store is not None:
        active_chl = challenge_store.get_active()
        if active_chl and active_chl.get("status") in {"POLLING_SMS", "WAITING_USER_CODE"}:
            if text in {"取消", "算了", "中止", "不用了", "cancel"}:
                return True
            if str(active_chl.get("kind") or "").strip().lower() == "user_choice":
                return True
            if extract_user_auth_code(text, str(active_chl.get("kind") or "captcha")):
                return True
    if approval_store is not None:
        pending_recs = approval_store.list_records(status="PENDING")
        num_map = (state or {}).get("approval_numbers") or {}
        return _is_approval_reply(text, pending_recs, num_map)
    return False


def coalesce_messages(
    messages: list[dict],
    *,
    download_fn=None,
    inbox: Path | None = None,
) -> tuple[str, list[Path], list[Path]]:
    """Return ordered source-labelled material and the paths needed by the turn guard."""
    for i, msg in enumerate(messages, 1):
        phone.download(msg, i, len(messages), download_fn, inbox)
    return phone.render(messages), phone.paths(messages, "attachment"), phone.paths(messages, "voice_file")


def _prepare_phone(batch, fetch, workspace, binary, model, mode, execute, heartbeat, state, path, pending):
    active_runner = _resolve_active_runner(binary, model, mode, workspace)

    def ask(prompt):
        if active_runner is not None and active_runner.capabilities.transport == "http" and execute is None:
            rc, stdout, err = _run_http_turn_with_keepalive(
                active_runner, prompt, None, workspace, heartbeat, model_override=model, timeout_seconds=60.0, read_only=True
            )
            return "" if rc or extract_denied_actions(stdout) else _parse_runner_reply(active_runner, stdout, err, rc)[0]
        cmd = (
            active_runner.build_command(prompt, session_id=None, workspace=workspace, model_override=model, mode_override=mode)
            if active_runner is not None
            else build_agy_command(binary, prompt, None, model, mode)
        )
        run = execute or (lambda c, cwd: _run_with_keepalive(c, cwd, heartbeat, timeout_seconds=60))
        rc, stdout, err = run(cmd, str(workspace))
        return "" if rc or extract_denied_actions(stdout) else _parse_runner_reply(active_runner, stdout, err, rc)[0]

    notice = phone.prepare(batch, fetch, workspace / "inbox", ask, _maybe_convert_voice_to_mp3)
    if state.get("in_flight_batch") and len(state["in_flight_batch"]) == len(batch) and any(map(intake.is_media, batch)):
        state["in_flight_batch"] = [_resume_message(m, pending, state.get("approval_numbers")) for m in batch]
        if path:
            save_state(path, state)
    return notice


ATTACHMENT_HINT_RE = re.compile(
    r"(?:查到了这个|图来了|(?:^|[，,。 ])(?:我)?(?:发给你|发你|发过去|传给你|刚拍|拍照|看这个)|"
    r"(?:马上|等下|稍后|一会|接着|下面|再|等会).{0,8}(?:发|传|附|给你)|(?:图|材料|文件|附件|照片).{0,5}(?:就到|马上|稍等|等下)|"
    r"(?:^|[，,。 ])我(?:把.{1,12})?(?:发|上传|传)(?:一|两|几|个|份|张|下)|"
    r"(?:^|还有|再来|补发|给你|附上)(?:[一两几]?[张份个])?(?:截图|附件|照片|文件)[。！!]*$)"
)


def expects_imminent_attachment(msg: dict) -> bool:
    """Return True when a short text-only message signals an attachment/photo is about to follow."""
    if (
        msg.get("photo")
        or msg.get("document")
        or msg.get("voice")
        or msg.get("audio")
        or msg.get("media_group_id")
    ):
        return False
    text = (msg.get("text") or "").strip()
    if not text or text.startswith("/") or text.endswith(("？", "?", "吗")) or len(text) > 80:
        return False
    return bool(ATTACHMENT_HINT_RE.search(text))


def _standalone(batch):
    if len(batch) != 1:
        return False
    msg = batch[0]
    text = (msg.get("text") or "").strip()
    if not text or intake.is_media(msg) or expects_imminent_attachment(msg) or phone.quoted(msg):
        return False
    return len(text) < 4000 and not re.search(r"[，、：,:…]$|(?:还有|等等|没说完|接着发|先别回)$", text)


def drain_coalesce_updates(
    initial_msg: dict,
    pending_updates: list[dict],
    *,
    allowed_chat_id: str,
    state: dict,
    state_file: Path | None = None,
    approval_store: aps.ApprovalStore | None = None,
    challenge_store: ac.AuthChallengeStore | None = None,
    poll_fn=None,
    now_fn=time.monotonic,
    debounce_seconds: float = 2.5,
    max_wait_seconds: float = 12.0,
    queue=None,
) -> tuple[list[dict], list[dict]]:
    """Collect a burst of consecutive messages/album photos into one batch before invoking agy."""
    batch: list[dict] = [initial_msg]
    queue = queue or _inbox(state, state_file, allowed_chat_id, approval_store, challenge_store)
    queue.receive(pending_updates)
    first_ts = last_ts = now_fn()

    def absorb_queue():
        nonlocal last_ts
        claimed = []
        blocked = False
        for item in queue.pending():
            nxt = intake.message(item)
            if not nxt or item.get("resend") or should_bypass_coalesce(
                nxt, state=state, approval_store=approval_store, challenge_store=challenge_store
            ):
                blocked = True
                break
            claimed.append(item)
            if intake.owner(item, allowed_chat_id):
                batch.append(nxt)
                last_ts = now_fn()
        if claimed:
            _claim(queue, claimed, batch, approval_store)
        return blocked

    if absorb_queue() or any((debounce_seconds <= 0, poll_fn is None, _standalone(batch))):
        return batch, queue.pending()

    attachment_grace = 3.5 if expects_imminent_attachment(initial_msg) else 0.0
    while True:
        now = now_fn()
        cur_debounce = (
            min(max_wait_seconds, debounce_seconds + attachment_grace)
            if len(batch) == 1 and attachment_grace > 0
            else debounce_seconds
        )
        quiet_left = cur_debounce - (now - last_ts)
        total_left = max_wait_seconds - (now - first_ts)
        if quiet_left <= 0 or total_left <= 0:
            break
        wait_s = max(1, int(min(quiet_left, total_left, 1.0)))
        try:
            polled = poll_fn(int(state.get("offset", 0)), wait_s) or []
        except Exception as exc:
            print(
                f"[telegram_agy_bridge] coalesce poll error (keeping {len(batch)} collected msg(s)): {exc}",
                file=sys.stderr,
                flush=True,
            )
            break
        if polled:
            queue.receive(polled)
            if absorb_queue():
                break
    return batch, queue.pending()


def _callback(update, queue, store, send, workspace, challenges, options):
    retry, replies, answers = [], [], []
    opts = dict(options or {})
    answer = opts.pop("answer_cb_fn", None)
    ack = takeover_jobs.ack(update, answer, answers)
    login = update["callback_query"].get("data", "").startswith(
        ("login:", "control:phone:", "control:site:", "followup-login:")
    )
    handle_callback_query(update["callback_query"], allowed_chat_id=queue.chat, state=queue.state,
                          approval_store=store, send_text_fn=send if login else lambda *args: replies.append(args),
                          workspace=workspace, challenge_store=challenges, bind=partial(queue.bind, update),
                          answer_cb_fn=ack,
                          retry_batch_out=retry, **opts)
    if retry:
        queue.replace_callback(update, retry)
    else:
        queue.remove([update])
    for args in answers:
        best_effort(answer, *args)
    for args in replies:
        send(*args)


def _owner_command(msg, pending, state, challenges):
    command = intake.control(msg)
    text = (msg.get("text") or "").strip()
    if not command or text.startswith("/"):
        return command
    if msg.get("approval_action") or _is_approval_reply(text, pending, state.get("approval_numbers")):
        return None
    if part_of_talk(text) and not ((pending or takeover_jobs.read()) and intake.approval_cancel(msg)):
        return None
    if intake.approval_cancel(msg):
        if pending:
            return "/pending"
        if intake.challenge_text(msg, challenges)[1]:
            return None
    return command


def _retryable_denials(stdout, auto):
    return [] if auto else extract_denied_actions(stdout)


def _retry_instruction(denied_actions):
    is_mcp_denial = any(a == "McpTool" or "mcp" in a.lower() for a in denied_actions)
    is_bash_denial = not is_mcp_denial and any(
        a in {"Bash", "command"} or "bash" in a.lower() for a in denied_actions
    )
    is_file_edit_denial = not is_mcp_denial and not is_bash_denial and any(
        any(tok in a.lower() for tok in ("edit", "write", "file")) for a in denied_actions
    )
    if is_mcp_denial:
        retry_prompt = DENIED_TOOL_RETRY_PROMPT
    elif is_bash_denial:
        retry_prompt = DENIED_BASH_RETRY_PROMPT
    elif is_file_edit_denial:
        retry_prompt = DENIED_FILE_EDIT_RETRY_PROMPT
    else:
        retry_prompt = DENIED_GENERIC_RETRY_PROMPT
    return retry_prompt, is_mcp_denial


@chat_activity.foreground()
def handle_message_batch(
    messages: list[dict],
    allowed_chat_id: str,
    state: dict,
    workspace: Path,
    agy_bin: str,
    model: str | None,
    mode: str | None,
    send_text_fn,
    send_doc_fn=None,
    send_photo_fn=None,
    send_card_fn=None,
    download_fn=None,
    exec_agy_fn=None,
    extra_dirs: list[Path] | None = None,
    heartbeat_file: Path | None = None,
    typing_fn=None,
    approval_store: aps.ApprovalStore | None = None,
    challenge_store: ac.AuthChallengeStore | None = None,
    commit_fn=None,
    proactive_context_file: Path | None = None,
    compact_max_turns: int = 15,
    compact_max_chars: int = 75000,
    compact_max_tokens: int = 120000,
    brain_root: Path | None = None,
    interrupt_poll_fn=None,
    interrupt_updates_out: list[dict] | None = None,
    state_file: Path | None = None,
    debounce_seconds: float = 3.5,
    max_coalesce_seconds: float = 12.0,
    progress_start_fn=None,
    progress_edit_fn=None,
    progress_clear_fn=None,
    late_queue_seconds: float = 20.0,
    search_db_path: Path | None = None,
    sessions_dir: Path | None = None,
    case_state_dir: Path | None = None,
    ledger_path: Path | None = None,
    now_fn=time.monotonic,
    parallel_pool=None,
    parallel_dispatch_seconds: float = 12.0,
    login_auto_defer_seconds: float | None = None,
    send_plain_fn=None,
    queue=None, callback_options=None, control_update=None,
) -> dict:
    valid_msgs = [dict(m) for m in messages if str((m.get("chat") or {}).get("id", "")) == str(allowed_chat_id)]
    if not valid_msgs:
        return state
    chat_id = str(allowed_chat_id)
    card_send = send_plain_fn or send_text_fn
    previews = partial(chat_previews, approval_store, chat=chat_id, text=send_text_fn, doc=send_doc_fn,
                       photo=send_photo_fn, workspace=workspace)
    send = partial(send_text_fn, chat_id)
    card = partial(send_card_fn, chat_id) if send_card_fn else None
    queue = queue or _inbox(state, state_file, chat_id, approval_store, challenge_store)
    bind = partial(queue.bind, control_update)
    dispatch_control = partial(controls.dispatch, bind=bind, store=approval_store, send=send, plain=partial(card_send, chat_id), card=card,
                               cases=partial(format_cases_overview, case_state_dir=case_state_dir, ledger_path=ledger_path),
                               pending=partial(format_pending_overview, approval_store, previews=previews))
    deliver = partial(_deliver_response, dispatch_control, state, state_file, workspace, chat_id, send_text_fn, send_doc_fn,
                      send_photo_fn, send_card_fn, approval_store, challenge_store, exec_agy_fn, card_send, previews)
    if delivery := state.get("reply_delivery"):
        deliver(delivery)
        return state
    auto = valid_msgs[0].get("automatic")
    direct = partial(chat_login.direct, workspace=workspace, execute=exec_agy_fn, challenges=challenge_store,
                     send=send, card=card, sessions=sessions_dir, cases=case_state_dir)
    if len(valid_msgs) == 1 and direct(valid_msgs[0]):
        return state
    if approval_store:
        resend_chat_cards(approval_store, chat_id, card_send, send_doc_fn, send_photo_fn)
    new_topic = False

    collect = partial(_collect_upcoming_cases_and_deadlines, case_state_dir=case_state_dir, ledger_path=ledger_path)
    local_answer = partial(record_answers.answer, send=send, directory=case_state_dir, ledger=ledger_path,
                           sessions=sessions_dir, store=approval_store, collect=collect, labels=STAGE_LABELS_ZH)

    def serve(update):
        with queue.processing(update, send):
            return serve_once(update)
        return True

    def serve_once(update):
        nonlocal new_topic
        msg = intake.message(update)
        if not intake.owner(update, chat_id):
            return False
        if update.get("callback_query"):
            _callback(update, queue, approval_store, send_text_fn, workspace, challenge_store, callback_options)
            return True
        if local_answer([msg]):
            queue.remove([update])
            return True
        command = intake.control(msg)
        if command in ("/stop", "/cancel"):
            if not intake.approval_cancel(msg):
                return False
            if not (approval_store and approval_store.has_pending()):
                command = None
        if command == "/status":
            active_topics = list(turn_guard.extract_task_qualifiers(phone.words(valid_msgs)))
            if parallel_pool is not None and hasattr(parallel_pool, "active_previews"):
                for pv in parallel_pool.active_previews():
                    pq = turn_guard.extract_task_qualifier(pv) or pv[:16].strip()
                    if pq and pq not in active_topics:
                        active_topics.append(pq)
            if len(active_topics) >= 2:
                joined_t = "、".join(f"「{x}」" for x in active_topics[:3])
                send(f"还在帮你办这 {len(active_topics)} 件事：{joined_t}，哪件先出结果我就先发你。")
            elif len(active_topics) == 1:
                send(f"还在帮你办「{active_topics[0]}」，有结果我就告诉你。")
            else:
                send("还在帮你办，有结果我就告诉你。")
        elif command:
            new_topic |= command == "/new"
            handle_message_batch([msg], chat_id, state, workspace, agy_bin, model, mode, send_text_fn,
                                 send_doc_fn, send_photo_fn, send_card_fn, approval_store=approval_store, send_plain_fn=send_plain_fn,
                                 case_state_dir=case_state_dir, ledger_path=ledger_path, sessions_dir=sessions_dir,
                                 search_db_path=search_db_path, queue=queue, control_update=update)
        elif not direct(msg) and not intake.relay(msg, challenge_store, extract_user_auth_code, send, approval_store):
            return False
        queue.remove([update])
        return True

    effective_model = str(state.get("model_override") or "").strip() or model
    incoming_pending = approval_store.list_records(status="PENDING") if approval_store else []
    prepare = partial(_prepare_phone, fetch=download_fn, workspace=workspace, binary=agy_bin, model=effective_model,
                      mode=mode, execute=exec_agy_fn, heartbeat=heartbeat_file, state=state, path=state_file, pending=incoming_pending)
    voice_note = prepare(valid_msgs)
    valid_msgs = [m for m in valid_msgs if not m.get("voice_error")]
    if not valid_msgs:
        send(voice_note)
        return state
    if voice_note:
        send(voice_note)
    if local_answer(valid_msgs):
        waiting.finish(state, dict(waiting_id=valid_msgs[0].get("waiting_id"), reply="已答复"))
        return state
    command = _owner_command(valid_msgs[0], incoming_pending, state, challenge_store) if len(valid_msgs) == 1 else None
    if command and dispatch_control(command):
        return state
    text = phone.words(valid_msgs)
    is_single_text_only = len(valid_msgs) == 1 and phone.typed(valid_msgs[0])
    if command == "/start":
        dash = format_start_dashboard(
            approval_store=approval_store,
            case_state_dir=case_state_dir,
            ledger_path=ledger_path,
        )
        kb = build_start_inline_keyboard()
        if card:
            card(dash, kb)
        else:
            send(dash)
        return state
    if command in {"/help", "/tutorial"}:
        send(format_help_message())
        return state

    if is_single_text_only and (text == "/done" or text.startswith("/done ")):
        send(targets.done(text[5:].strip(), bind, collect, case_state_dir))
        return state

    if command == "/sessions":
        send(format_sessions_overview(sessions_dir=sessions_dir))
        return state

    if command and (command == "/search" or command.startswith("/search ")):
        q = command[7:].strip()
        if not q:
            send_text_fn(chat_id, "想找什么？可以说“搜一下租赁合同”，也可以告诉我案号。")
            return state
        hits = csi.search_index(q, db_path=search_db_path, limit=8)
        send_text_fn(chat_id, csi.format_telegram_search_results(q, hits, search_db_path))
        return state

    if command == "/new":
        state["conversation_id"] = None
        state["turn_count"] = 0
        state["approx_chars"] = 0
        state["pending_revision_approval_id"] = None
        state["approval_numbers"] = {}
        send_text_fn(chat_id, "好，换个话题。你的偏好和案卷都还在。")
        return state

    if command == "/status":
        send(controls.status(state, _format_reset_clock_zh))
        return state

    if command and (command == "/model" or command.startswith("/model ")):
        send(controls.model_choice(command[6:].strip(), state, model))
        return state

    if is_single_text_only and text == "/compact":
        has_pending_now = approval_store.has_pending(within=3600) if approval_store is not None else False
        if not state.get("conversation_id"):
            send_text_fn(chat_id, "刚开的话题，还不用整理聊天记录。")
            return state
        if has_pending_now or state.get("pending_revision_approval_id"):
            send_text_fn(chat_id, "还有材料等你确认。等你确认或取消后，我再整理聊天记录。")
            return state
        dirs_now = default_extra_dirs() if extra_dirs is None else extra_dirs
        runner_now = exec_agy_fn or (lambda c, cwd: _run_with_keepalive(c, cwd, heartbeat_file, typing_fn))
        before_cid = state.get("conversation_id")
        notices = []
        state = compact_memory_silently(
            state,
            workspace=workspace,
            agy_bin=agy_bin,
            model=effective_model,
            mode=mode,
            exec_agy_fn=runner_now, extra_dirs=dirs_now, sandbox_notice=notices.append,
        )
        if state.get("conversation_id") is None and before_cid:
            send_text_fn(chat_id, "聊天记录整理好了，你的偏好和案卷都还在。")
        else:
            send_text_fn(chat_id, next(iter(notices), "这次没整理好聊天记录。想换个话题就说“开个新话题”。"))
        return state

    if is_single_text_only and text.startswith("/login"):
        parts = text.split()
        raw_ch = parts[1].strip().lower() if len(parts) >= 2 else ""
        base_ch = raw_ch.split(":", 1)[0]
        if base_ch not in login_router.BUILTIN:
            send_text_fn(chat_id, "想登录哪个平台？可以说“帮我登法院”或“帮我登沃邮箱”。")
            return state
        if login_router.owner(valid_msgs[0]):
            chat_login.launch(raw_ch, "", workspace, exec_agy_fn, challenge_store, send, card)
        return state

    if command in {"/cancel", "/stop"}:
        chl_cancelled = bool(challenge_store is not None and challenge_store.cancel_active())
        job_msg = takeover_jobs.cancel()
        if chl_cancelled and "没有正在进行" in job_msg:
            send_text_fn(chat_id, "好，已经取消当前验证了。")
        else:
            send_text_fn(chat_id, job_msg)
        return state

    if is_single_text_only and text.startswith("/send "):
        raw_arg = text[6:].strip()
        cand = workspace / Path(raw_arg).expanduser()
        if send_doc_fn:
            files.send_file(
                lambda p, cap: send_doc_fn(chat_id, p, cap),
                cand,
                "",
                lambda msg: send_text_fn(chat_id, msg),
                workspace=workspace,
            )
        elif not files.is_file(cand):
            send_text_fn(chat_id, files.REFUSED)
        return state

    if not any(m.get("text") or m.get("caption") or intake.is_media(m) for m in valid_msgs):
        return state

    if is_single_text_only and intake.relay(valid_msgs[0], challenge_store, extract_user_auth_code, send, approval_store):
        return state

    # Deterministic anti-misclick text confirmation/cancellation for PENDING approvals (zero LLM guessing)
    if approval_store is not None and is_single_text_only and _can_route_owner_reply(text, valid_msgs[0]):
        pending_recs = incoming_pending
        matched_rev, matched_apr = _owner_matches(valid_msgs[0], text, pending_recs, state)
        if matched_rev is not None:
            rec_rev, instruction = matched_rev
            rev_batch = _resolve_batch_records(rec_rev, pending_recs)
            aid_rev = str(rec_rev["approval_id"])
            try:
                for rev_item in rev_batch:
                    approval_store.request_revision(str(rev_item["approval_id"]))
                state["pending_revision_approval_id"] = aid_rev
                state["approval_numbers"] = {}
                if instruction:
                    text = aps.mask_codes(instruction, incoming_pending)
                    valid_msgs[0]["text"] = text
                else:
                    if len(rev_batch) > 1:
                        first_ref = aps.format_matter_ref(rec_rev.get("summary") or "待批事项")
                        send_text_fn(
                            chat_id,
                            f"已暂停{first_ref}等本批共 {len(rev_batch)} 项待批（确认码 {aps.confirmation_code(rec_rev)}），请直接说想改哪一项以及怎么改。",
                        )
                    else:
                        raw_sum = str(rec_rev.get("summary") or "").strip()
                        ref_prefix = f"{aps.format_matter_ref(raw_sum)}的" if raw_sum else ""
                        send_text_fn(chat_id, f"已暂停{ref_prefix}待批（确认码 {aps.confirmation_code(rec_rev)}），请直接说想改哪里。")
                    return state
            except aps.ApprovalError as exc:
                send_text_fn(chat_id, f"未能暂停该待批单：{exc}")
                return state
        if matched_apr is not None:
            act, rec = matched_apr
            if rec is None:
                send_text_fn(chat_id, "原待批单已处理或变更，请重新核对。")
                return state
            batch_recs = _resolve_batch_records(rec, pending_recs)
            aid = str(rec["approval_id"])
            rec_code = aps.confirmation_code(rec)
            try:
                if act == "cancel":
                    if approval_store.batch_is_frozen(rec):
                        batch_recs = approval_store.card_records(aid)
                        if rec_code != aps.confirmation_code(batch_recs[0]):
                            previews(batch_recs)
                            card_send(chat_id, aps.format_batch_telegram_card(batch_recs))
                            return state
                    if len(batch_recs) > 1:
                        cancelled_lines: list[str] = []
                        batch_aids = {str(x["approval_id"]) for x in batch_recs}
                        for b_idx, b_rec in enumerate(batch_recs, 1):
                            approval_store.cancel(str(b_rec["approval_id"]))
                            cancelled_lines.append(
                                f"{b_idx}. {b_rec.get('target_label') or b_rec['channel']}｜{str(b_rec.get('summary') or '')[:60]}"
                            )
                        if state.get("pending_revision_approval_id") in batch_aids:
                            state["pending_revision_approval_id"] = None
                        state["approval_numbers"] = {}
                        send_text_fn(
                            chat_id,
                            f"好的，已批量取消本批共 {len(batch_recs)} 项待批单（确认码 {rec_code}），不会发出任何材料：\n"
                            + "\n".join(cancelled_lines),
                        )
                        return state
                    approval_store.cancel(aid)
                    if state.get("pending_revision_approval_id") == aid:
                        state["pending_revision_approval_id"] = None
                    state["approval_numbers"] = {}
                    raw_csum = str(rec.get("summary") or "").strip()
                    cref_prefix = f"{aps.format_matter_ref(raw_csum)}的" if raw_csum else ""
                    send_text_fn(chat_id, f"好的，已取消{cref_prefix}待批单（{rec_code}），不会发出任何材料。")
                    return state
                was_unshown = rec.get("batch_id") and not approval_store.batch_is_frozen(rec)
                batch_recs = card_or_notice(approval_store, aid, lambda notice: send_text_fn(chat_id, notice))
                if not batch_recs:
                    return state
                if act == "locate" or rec_code != aps.confirmation_code(batch_recs[0]):
                    previews(batch_recs)
                    card_send(chat_id, aps.format_batch_telegram_card(batch_recs))
                    return state
                if act in {"confirm", "wrong"}:
                    supplied = BARE_CODE.fullmatch(text.strip()) or re.search(r"([0-9]{4})[。！!]?$", text.strip())
                    if not supplied:
                        return state
                    code_val = supplied.group(1)
                    if act == "wrong":
                        stale_match = _find_superseded_code_record(approval_store, code_val)
                        if stale_match is not None:
                            latest_code = aps.confirmation_code(batch_recs[0])
                            send_text_fn(
                                chat_id,
                                f"「{code_val}」这张旧确认卡已作废更新，不会重复提交；请核对最新确认卡并回复最新 4 位数字「{latest_code}」。",
                            )
                            return state
                    if was_unshown:
                        previews(batch_recs)
                        card_send(chat_id, aps.format_batch_telegram_card(batch_recs))
                        if act == "confirm":
                            return state
                    batch_recs = approval_store.approve_unit(aid, confirm_code=code_val, queue_dispatch=True)

                    if batch_recs[0]["channel"] == reconciliation.CHANNEL:
                        reconciliation.deliver(approval_store, rec["payload"]["original_id"], partial(send_text_fn, chat_id))
                        return state
                    _commit = commit_fn or (
                        lambda x: _run_commit_via_ops(
                            x,
                            approval_store,
                            poll_updates_fn=interrupt_poll_fn,
                            send_text_fn=send_text_fn,
                            allowed_chat_id=allowed_chat_id,
                            challenge_store=challenge_store,
                            state=state,
                            state_file=state_file,
                            heartbeat_file=heartbeat_file,
                            interrupt_updates_out=interrupt_updates_out, queue=queue, serve=serve,
                        )
                    )
                    if len(batch_recs) > 1:
                        batch_aids = {str(x["approval_id"]) for x in batch_recs}
                        if state.get("pending_revision_approval_id") in batch_aids:
                            state["pending_revision_approval_id"] = None
                        state["approval_numbers"] = {}
                        result_lines: list[str] = []
                        photos_to_send: list[tuple[Path, str]] = []
                        proactive_notes: list[str] = []
                        for item in batch_recs:
                            item_aid = str(item["approval_id"])
                            item_label = str(item.get("target_label") or item.get("channel") or item_aid)
                            item_summary = str(item.get("summary") or "")
                            try:
                                res = dispatch_owner(approval_store, item_aid, _commit, partial(send_text_fn, chat_id))
                                if res is None:
                                    continue
                            except (aps.ApprovalError, ca.AdapterError) as item_exc:
                                short_err = str(item_exc).splitlines()[0][:120]
                                result_lines.append(f"《{item_summary}》没能确认送达。{short_err}")
                                proactive_notes.append(f"{item_label}（{item_aid}）未能提交：{short_err}")
                                continue
                            if res.get("ok"):
                                receipt = res.get("receipt") or {}
                                ref_i = aps.format_matter_ref(item_summary)
                                result_lines.append(f"{ref_i}已经提交了。")
                                r_shot = Path(str(receipt.get("receipt_screenshot") or "")) if receipt.get("receipt_screenshot") else None
                                if r_shot and r_shot.is_file():
                                    photos_to_send.append((r_shot, f"这是{ref_i}的回执。"))
                            else:
                                diag = pp.diagnose_commit_failure(
                                    str(item.get("channel") or ""),
                                    res,
                                    enable_vision_diag=True,
                                )
                                shot_p = Path(diag["screenshot"]) if diag.get("screenshot") else None
                                if shot_p and shot_p.is_file():
                                    photos_to_send.append((shot_p, f"这是提交《{item_summary}》时的页面。"))
                                if diag.get("should_learn", True):
                                    try:
                                        pp.record_portal_learning(
                                            str(item.get("channel") or "unknown"),
                                            portal_url=diag.get("portal_url", ""),
                                            symptom=diag["symptom"],
                                            required_action=diag["required_action"],
                                            confirmed_not_submitted=bool(diag["confirmed_not_submitted"]),
                                            md_path=workspace / "PORTAL_PLAYBOOKS.md",
                                        )
                                    except Exception:
                                        pass
                                symptom = str(diag.get("symptom") or "提交未完成")[:100]
                                req_act = str(diag.get("required_action") or "").strip()
                                detail_txt = f"{symptom}" + (f"（建议：{req_act[:80]}）" if req_act else "")
                                result_lines.append(f"《{item_summary}》还需要核对。{detail_txt}")
                                proactive_notes.append(
                                    f"{item_label}（{item_aid}）停在校验/异常状态：{diag['symptom']}；建议：{diag['required_action']}"
                                    + (f"（截图：{shot_p}）" if shot_p and shot_p.is_file() else "")
                                )
                        if result_lines:
                            send_text_fn(chat_id, "\n".join(result_lines))
                        if send_photo_fn:
                            for p_path, p_cap in photos_to_send:
                                try:
                                    send_photo_fn(chat_id, p_path, p_cap)
                                except Exception:
                                    pass
                        if proactive_notes:
                            pctx_target = proactive_context_file or Path(
                                os.environ.get(
                                    "PROACTIVE_CONTEXT_FILE",
                                    str(Path.home() / ".config/legal-advisor/pending_proactive_context.txt"),
                                )
                            ).expanduser()
                            try:
                                io_utils.append_proactive_context(
                                    pctx_target,
                                    "刚才批量提交中以下子项未完成，请结合状态与已成功项防重续办：\n- "
                                    + "\n- ".join(proactive_notes),
                                )
                            except OSError:
                                pass
                        return state
                    else:
                        if state.get("pending_revision_approval_id") == aid:
                            state["pending_revision_approval_id"] = None
                        state["approval_numbers"] = {}
                        res = dispatch_owner(approval_store, aid, _commit, partial(send_text_fn, chat_id))
                        if res is None:
                            return state
                        if res.get("ok"):
                            receipt = res.get("receipt") or {}
                            ref_s = aps.format_matter_ref(rec["summary"])
                            send_text_fn(chat_id, f"{ref_s}已经按你的确认完成提交。")
                            r_shot = Path(str(receipt.get("receipt_screenshot") or "")) if receipt.get("receipt_screenshot") else None
                            if r_shot and r_shot.is_file() and send_photo_fn:
                                send_photo_fn(chat_id, r_shot, f"这是{ref_s}的回执。")
                            return state
                        else:
                            diag = pp.diagnose_commit_failure(
                                str(rec.get("channel") or ""),
                                res,
                                enable_vision_diag=True,
                            )
                            shot_p = Path(diag["screenshot"]) if diag.get("screenshot") else None
                            if shot_p and shot_p.is_file() and send_photo_fn:
                                send_photo_fn(
                                    chat_id,
                                    shot_p,
                                    f"网站提交实况截图：{rec.get('target_label') or rec['channel']}",
                                )
                            if diag.get("should_learn", True):
                                try:
                                    pp.record_portal_learning(
                                        str(rec.get("channel") or "unknown"),
                                        portal_url=diag.get("portal_url", ""),
                                        symptom=diag["symptom"],
                                        required_action=diag["required_action"],
                                        confirmed_not_submitted=bool(diag["confirmed_not_submitted"]),
                                        md_path=workspace / "PORTAL_PLAYBOOKS.md",
                                    )
                                except Exception:
                                    pass
                            pctx_target = proactive_context_file or Path(
                                os.environ.get(
                                    "PROACTIVE_CONTEXT_FILE",
                                    str(Path.home() / ".config/legal-advisor/pending_proactive_context.txt"),
                                )
                            ).expanduser()
                            try:
                                handoff = (
                                    f"刚才提交 {rec.get('target_label') or rec['channel']}（{aid}）停在网站校验/异常状态："
                                    f"{diag['symptom']}；建议补齐动作：{diag['required_action']}。"
                                    + (f" 网站截图路径：{shot_p}。" if shot_p and shot_p.is_file() else "")
                                    + " 已同步记录到 PORTAL_PLAYBOOKS.md；委托人下一步回复可能直接补充缺失信息或要求更新提交流程。"
                                )
                                io_utils.append_proactive_context(pctx_target, handoff)
                            except OSError:
                                pass
                            send_text_fn(chat_id, diag["user_message"])
                            return state
            except aps.BatchChanged:
                updated = card_or_notice(approval_store, aid, lambda notice: send_text_fn(chat_id, notice))
                if updated:
                    previews(updated)
                    card_send(chat_id, aps.format_batch_telegram_card(updated))
                return state
            except (aps.ApprovalError, ca.AdapterError) as exc:
                send_text_fn(chat_id, f"未能执行该操作：{exc}")
                return state

        notice = _unmatched_approval_notice(text, pending_recs, approval_store)
        if notice:
            send_text_fn(chat_id, notice)
            return state

    text = aps.mask_codes(text, incoming_pending)
    owner_outcomes.beside(valid_msgs, chat_id, case_state_dir, ledger_path)
    prompt_parts = tasks.owner_context(valid_msgs, approval_store)
    if prompt_parts is None:
        return state
    if not auto and not state.get("conversation_id"):
        mem_sections: list[str] = []
        for fname, limit in (("MEMORY.md", 4500), ("MEMORY_COMPACT.md", 3000), ("ACTIVE_CASES_DIGEST.md", 4000)):
            fpath = workspace / fname
            if files.is_file(fpath):
                try:
                    body = files.read_text(fpath, errors="ignore").strip()
                except OSError:
                    body = ""
                if body:
                    mem_sections.append(f"### {fname}\n{body[:limit]}")
        if mem_sections:
            prompt_parts.append(
                "【已接续单窗口压缩记忆（以下为只读参考，已直接附带，不必重复调用工具读取这三个文件；仅在需要某案详情时再查）】\n"
                + "\n\n".join(mem_sections)
            )

    pctx_path = proactive_context_file or Path(
        os.environ.get("PROACTIVE_CONTEXT_FILE", str(Path.home() / ".config/legal-advisor/pending_proactive_context.txt"))
    ).expanduser()
    consumed_proactive_path: Path | None = None
    consumed_proactive_sig: tuple[int, int, int] | None = None
    if text and not auto and pctx_path.is_file():
        try:
            with io_utils.file_lock(pctx_path):
                if pctx_path.is_file():
                    pctx_st = pctx_path.stat()
                    age_s = time.time() - pctx_st.st_mtime
                    raw_proactive = pctx_path.read_text(encoding="utf-8")
                    import quiet_messages as _qm
                    proactive_txt = "\n".join(
                        ln for ln in raw_proactive.splitlines() if not _qm.NAMELESS.search(ln)
                    ).strip()
                    if proactive_txt and age_s <= 86400:
                        consumed_proactive_path = pctx_path
                        consumed_proactive_sig = (pctx_st.st_ino, pctx_st.st_mtime_ns, pctx_st.st_size)
                        prompt_parts.append(
                            "【此前法律顾问后台主动向委托人推送了以下重要动态；委托人接下来的回复可能直接针对此事，请自然承接上下文。"
                            "若委托人明确表示某条提醒「已做/已寄/已提交/已完成/不用管」，请务必同步执行三步闭环："
                            "① 用 scripts/case_state.py done-deadline 关闭案件状态库对应开放期限；"
                            "② 更新 ~/LegalCases/案件总台账.md 对应节点（标明已完成或移出旧日期）；"
                            "③ 调用 scripts/deadline_watch.py --dismiss <案名或案号> [--dismiss-date YYYY-MM-DD] 永久静默该条提醒，避免次日复读】\n"
                            + proactive_txt[:2000]
                        )
                    elif not proactive_txt or age_s > 86400:
                        pctx_path.unlink(missing_ok=True)
        except OSError:
            pass

    offered = parallel_results.include(pctx_path, prompt_parts, auto, text)

    rev_aid = state.get("pending_revision_approval_id")
    consumed_revision_aid: str | None = None
    if auto:
        prompt_parts = []
    elif text and rev_aid and approval_store is not None:
        try:
            rec = approval_store.get(rev_aid)
            prompt_parts.append(
                f"【委托人正在对已暂缓的待批提交（{rev_aid}，通道：{rec.get('target_label')}，原主题：{rec.get('summary')}）提出修改意见；"
                "请按修改意见更新文书/草稿并重新跑硬门禁生成新待批单后呈报确认】"
            )
            consumed_revision_aid = str(rev_aid)
        except Exception:
            state["pending_revision_approval_id"] = None
    elif approval_store is not None:
        live_pending = approval_store.list_records(status="PENDING")
        if live_pending:
            summary_items: list[str] = []
            for grp in aps.group_records_by_batch(live_pending)[:4]:
                summary_items.extend(f"{r.get('target_label') or r['channel']}（{str(r.get('summary') or '')[:55]}）" for r in grp)
            prompt_parts.append(
                "【待批单：" + "、".join(summary_items) + "｜回 4 位码提交；提意见即修订重报；聊其他事照常回复并保留待批，严禁无码提交】"
            )

    dirs = default_extra_dirs() if extra_dirs is None else extra_dirs
    active_runner = _resolve_active_runner(agy_bin, effective_model, mode, workspace)
    if not auto:
        try:
            overlay_text = personal_profile.compose_prompt_overlays(workspace=workspace, include_base_docs=False)
            if overlay_text:
                prompt_parts.append(overlay_text)
        except Exception:
            pass
    budget = turn_guard.Turn(dict(valid_msgs[0], text=text), brain_root, now_fn)
    cid = None if auto else state.get("conversation_id")
    max_interjections, interject_round = 5, 0

    def _build_turn_prompt() -> str:
        pending = incoming_pending + (approval_store.list_records(status="PENDING") if approval_store else [])
        return aps.mask_codes(phone.render(accumulated_batch, prompt_parts), pending)

    def masked_messages(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pending = incoming_pending + (approval_store.list_records(status="PENDING") if approval_store else [])
        return [_resume_message(m, pending, state.get("approval_numbers")) for m in batch]

    accumulated_batch = masked_messages(valid_msgs)

    def dispatch(update, elapsed):
        import parallel_worker_pool as pwp
        msg = intake.message(update)
        if not parallel_pool or parallel_dispatch_seconds < 0 or elapsed < parallel_dispatch_seconds:
            return False
        if not pwp.can_dispatch_in_parallel(msg, state=state, approval_store=approval_store,
                                            challenge_store=challenge_store):
            return False
        return queue.submit(update, parallel_pool, chat_id=chat_id, workspace=workspace, agy_bin=agy_bin,
                            model=effective_model, mode=mode, extra_dirs=dirs, send_text_fn=send_text_fn,
                            send_doc_fn=send_doc_fn, send_photo_fn=send_photo_fn, send_card_fn=send_card_fn,
                            approval_store=approval_store, challenge_store=challenge_store,
                            proactive_context_file=pctx_path, exec_agy_fn=exec_agy_fn,
                            progress=(progress_start_fn, progress_edit_fn, progress_clear_fn))

    def route(updates, elapsed):
        for upd in updates:
            msg = intake.message(upd)
            if any(upd.get(k) for k in ("resend", "retry_batch", "worker_outage")) or not intake.owner(upd, chat_id):
                continue
            try:
                if serve(upd):
                    continue
            except Exception:
                # Leave a failed control in the durable inbox, but still check for a stop.
                continue
            if is_stop_command(msg):
                queue.remove([*captured_updates, upd], in_flight_batch=None,
                             in_flight_attempts=0, in_flight_started_at=None)
                captured_updates[:] = [upd]
                break
            if should_bypass_coalesce(msg, state=state, approval_store=approval_store, challenge_store=challenge_store):
                continue
            if any((is_urgent_correction(msg), phone.voice_interrupt(msg), captured_updates and intake.is_media(msg))):
                captured_updates.append(upd)
            else:
                dispatch(upd, elapsed)
        if captured_updates and not is_stop_command(intake.message(captured_updates[0])):
            extra = masked_messages([intake.message(u) for u in captured_updates])
            queue.claim(captured_updates, accumulated_batch + extra)
        return bool(captured_updates)

    shown = dict(budget=budget, stage_fn=budget.stage, progress_start_fn=progress_start_fn, progress_edit_fn=progress_edit_fn,
                 progress_clear_fn=progress_clear_fn)
    before = answer_promises.snapshot()
    buffered = queue.pending()
    while True:
        full_prompt = _build_turn_prompt()
        is_http_runner = active_runner is not None and active_runner.capabilities.transport == "http"
        cmd = (
            [active_runner.runner_type, "-p", full_prompt]
            if is_http_runner
            else (
                active_runner.build_command(
                    full_prompt,
                    session_id=cid,
                    workspace=workspace,
                    extra_dirs=dirs,
                    model_override=effective_model,
                    mode_override=mode,
                )
                if active_runner is not None
                else build_agy_command(agy_bin, full_prompt, cid, effective_model, mode, extra_dirs=dirs)
            )
        )
        captured_updates: list[dict] = []
        run_started_at = now_fn()

        def _check_interrupt() -> bool:
            return route(queue.poll(interrupt_poll_fn), max(0.0, now_fn() - run_started_at))

        budget.attachments = phone.paths(accumulated_batch, "voice_file") + phone.paths(accumulated_batch, "attachment")
        budget.msg["text"] = phone.words(accumulated_batch)
        budget.msg["phone_input"] = phone.render(accumulated_batch)
        initial, buffered = buffered, []
        with phone.command(cmd, workspace) as request:
            if initial and route(initial, 0):
                rc, stdout, stderr = INTERRUPTED_RC, "", ""
            elif exec_agy_fn is not None:
                rc, stdout, stderr = waiting.invoke(exec_agy_fn, request, str(workspace))
                if rc == INTERRUPTED_RC and interrupt_poll_fn is not None and not captured_updates:
                    _check_interrupt()
            elif is_http_runner and active_runner is not None:
                rc, stdout, stderr = _run_http_turn_with_keepalive(
                    active_runner,
                    full_prompt,
                    cid,
                    workspace,
                    heartbeat_file,
                    typing_fn,
                    model_override=effective_model,
                )
            else:
                rc, stdout, stderr = turn_guard.finish(lambda part: _run_with_keepalive(
                    part, str(workspace), heartbeat_file, typing_fn, **shown,
                    interrupt_check_fn=_check_interrupt if interrupt_poll_fn is not None else None), request, budget)

        if interrupt_updates_out is not None:
            interrupt_updates_out[:] = queue.pending()
        if rc != INTERRUPTED_RC:
            break
        if captured_updates:
            if is_stop_command(intake.message(captured_updates[0])):
                waiting.release(state, accumulated_batch)
                send_text_fn(chat_id, "好的，已停下刚才的处理。")
                return state
            extra_msgs = masked_messages([intake.message(u) for u in captured_updates])
            if note := prepare(extra_msgs):
                send(note)
            if any(map(is_stop_command, extra_msgs)):
                waiting.release(state, accumulated_batch)
                send("好的，已停下刚才的处理。")
                return state
            accumulated_batch.extend(extra_msgs)
            accumulated_batch = masked_messages(accumulated_batch)
            queue.claim([], accumulated_batch)
            owner_outcomes.beside(extra_msgs, chat_id, case_state_dir, ledger_path)
            interject_round += 1
            if interject_round <= max_interjections:
                phone.typing(typing_fn)
                continue
            send_text_fn(chat_id, "好的，已停下刚才的处理，请重新告诉我你要办的事。")
            return state
        break

    def runner(c, cwd, stop=None):
        return exec_agy_fn(c, cwd) if exec_agy_fn else turn_guard.finish(lambda part: _run_with_keepalive(
            part, cwd, heartbeat_file, typing_fn, **shown, interrupt_check_fn=stop), c, budget)

    if rc != 0:
        now_err = time.time()
        qinfo = parse_agy_quota_error(stdout, stderr, now_ts=now_err)
        if qinfo or waiting.transient(rc, stdout, stderr):
            notify = (qinfo or {}).get("notify_at") or _compute_quota_notify_at(now_err + 3600)
            note, markup = waiting.failure(state, accumulated_batch, effective_model, qinfo, now_err, notify, slow=rc == 124)
            complete_in_flight_turn(state, state_file)
            if markup and card:
                card(note, markup)
            else:
                send(note)
        else:
            waiting.release(state, accumulated_batch)
            send(format_agy_error(rc, stdout, stderr, active_model=effective_model))
        return state

    if consumed_proactive_path is not None and consumed_proactive_sig is not None:
        try:
            with io_utils.file_lock(consumed_proactive_path):
                if consumed_proactive_path.is_file():
                    cur_st = consumed_proactive_path.stat()
                    if (cur_st.st_ino, cur_st.st_mtime_ns, cur_st.st_size) == consumed_proactive_sig:
                        consumed_proactive_path.unlink(missing_ok=True)
        except OSError:
            pass
    if consumed_revision_aid and state.get("pending_revision_approval_id") == consumed_revision_aid:
        state["pending_revision_approval_id"] = None

    reply, new_cid = _parse_runner_reply(active_runner, stdout, stderr, rc)
    if reply:
        waiting.successful_call(state, effective_model)
    if new_cid and not auto:
        state["conversation_id"] = new_cid

    if denied_actions := _retryable_denials(stdout, auto):
        retry_prompt, is_mcp_denial = _retry_instruction(denied_actions)
        retry_full = retry_prompt + "\n" + full_prompt
        if active_runner is not None and active_runner.capabilities.transport == "http" and exec_agy_fn is None:
            retry_rc, retry_stdout, retry_stderr = _run_http_turn_with_keepalive(
                active_runner, retry_full, new_cid or cid, workspace, heartbeat_file, typing_fn, model_override=effective_model
            )
        else:
            retry_cmd = (
                active_runner.build_command(
                    retry_full,
                    session_id=new_cid or cid,
                    workspace=workspace,
                    extra_dirs=dirs,
                    model_override=effective_model,
                    mode_override=mode,
                )
                if active_runner is not None
                else build_agy_command(agy_bin, retry_full, new_cid or cid, effective_model, mode, extra_dirs=dirs)
            )
            with phone.command(retry_cmd, workspace) as request:
                retry_rc, retry_stdout, retry_stderr = runner(request, str(workspace))
        if retry_rc == 0:
            retry_reply, retry_cid = _parse_runner_reply(active_runner, retry_stdout, retry_stderr, retry_rc)
            if retry_cid and not auto:
                state["conversation_id"] = retry_cid
            if not extract_denied_actions(retry_stdout) and retry_reply:
                reply = retry_reply
            elif is_mcp_denial:
                reply = (
                    "刚才网页操作受浏览器安全策略限制，换常规方式后仍没法直接点过去。"
                )
            elif retry_reply:
                reply = retry_reply
        elif retry_stderr and is_mcp_denial:
            reply = (
                "刚才网页操作受安全策略限制，自动换方案重试时也遇到了异常；"
                "先办其他可执行部分，稍后再单独处理这个网页。"
            )

        reply = retry_stderr if retry_rc == -124 else launcher.owner_error(retry_stderr, reply)
    state["turn_count"] = int(state.get("turn_count", 0)) + 1
    state["approx_chars"] = int(state.get("approx_chars", 0)) + len(full_prompt) + len(reply)
    state["last_turn_at"] = int(time.time())
    if new_topic:
        state.update(conversation_id=None, turn_count=0, approx_chars=0)

    pending = incoming_pending + (approval_store.list_records(status="PENDING") if approval_store else [])
    delivery = dict(owner_turn=bool(budget.msg["text"]) and all(map(login_router.owner, accumulated_batch)), reply=aps.mask_codes(reply, pending),
                    text=aps.mask_codes(budget.msg["text"], pending), defer=not login_router.recent(valid_msgs[0]), automatic=auto, form=budget.form)
    delivery.update(reference_only=not budget.msg["text"] and not auto, waiting_id=valid_msgs[0].get("waiting_id"),
                    resume_text=phone.resume_text(accumulated_batch, delivery["text"]))
    parallel_results.attach(delivery, offered)
    second_look.improve(delivery, cmd, workspace, new_cid, pending, exec_agy_fn, runner, queue, interrupt_poll_fn, interrupt_updates_out, before=before)
    answer_promises.check(delivery, before, accumulated_batch, cmd, exec_agy_fn, workspace, new_cid)
    phone.repeat_details(delivery, accumulated_batch)
    deliver(delivery)

    return state


def _send_parts(text, key, delivery, state, path, send, chat):
    if not text:
        return
    parts = split_telegram_chunks(text)
    for index in range(delivery.get(key, 0), len(parts)):
        result = send(chat, parts[index])
        if result is False or isinstance(result, dict) and result.get("ok") is False:
            raise OSError("Message delivery failed")
        delivery[key] = index + 1
        if path:
            save_state(path, state)


_INTERIM_NARRATION_LINE_RE = re.compile(
    r"^(?:"
    r"正在(?!办的|审理|办理中)[^\n！？?]{2,110}?(?:稍后|马上|立刻|完成后|填好后|请稍候|稍等|继续处理|草稿箱|申请表|上传材料|返回结果)[^\n！？?]{0,28}[。…]?"
    r"|(?:已在|已推进到|已查实)[^\n！？?]{2,45}正在[^\n！？?]{2,95}[。…]?"
    r"|等待[^\n！？?]{2,28}(?:完成|返回结果)[。…]?"
    r")$"
)


_LEAKED_TECH_TOKENS_ZH: dict[str, str] = {
    "court_online": "人民法院在线服务",
    "womail": "沃邮箱",
    "gd_ysqgk": "广东政府信息公开平台",
    "gdla_bar": "广东省律师协会",
    "petition": "网上信访平台",
    "petition_guangdong": "广东省网上信访",
    "hotline12345": "12345 热线",
    "web_portal": "政务网站",
    "PENDING": "待确认",
    "APPROVED": "已确认",
    "SUBMITTED": "已提交",
    "SUBMISSION_UNKNOWN": "待核实回执",
    "NEEDS_USER_INPUT": "待补充确认",
    "AUTH_OK": "已登录",
    "AUTH_REQUIRED": "需登录",
    "waiting_owner": "等你回复",
    "next_action": "下一步待办",
    "followup": "跟进事项",
}

_LEAKED_BACKTICK_TOKEN_RE = re.compile(
    r"`(" + "|".join(map(re.escape, sorted(_LEAKED_TECH_TOKENS_ZH, key=len, reverse=True))) + r")`"
)


def clean_owner_reply_text(text: str) -> str:
    """Strip stacked intermediate tool-loop progress lines, leaked internal codes, bare horizontal rules, and local file:// URIs."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(
        r"\[([^\]]+)\]\(file:///[^)\s]+\)",
        lambda m: m.group(1) if m.group(1).startswith(("《", "「")) else f"《{m.group(1)}》",
        s,
    )
    s = re.sub(r"\s*\[送达闭环:[0-9a-fA-F]+\]", "", s)
    s = re.sub(r"[（(]\s*apr_[0-9a-fA-F]{6,24}\s*[）)]", "", s)
    s = _LEAKED_BACKTICK_TOKEN_RE.sub(lambda m: _LEAKED_TECH_TOKENS_ZH[m.group(1)], s)
    s = re.sub(r"(?<=[\u4e00-\u9fff]):[ \t]+", "：", s)
    s = re.sub(r"(?im)^\s*\[SILENT\]\s*$", "", s)
    s = re.sub(r"(?m)^\s*(?:---+|\*\*\*+)\s*$", "", s)
    lines = s.splitlines()
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if _INTERIM_NARRATION_LINE_RE.fullmatch(stripped) and any(ln.strip() for ln in lines[idx + 1 :]):
            idx += 1
            continue
        break
    if idx > 0 and any(ln.strip() for ln in lines[idx:]):
        lines = lines[idx:]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _deliver_response(dispatch_control, state, path, workspace, chat_id, send_text_fn, send_doc_fn, send_photo_fn,
                      send_card_fn, approval_store, challenge_store, exec_agy_fn, card_send, previews, delivery):
    if path:
        state["reply_delivery"] = delivery
        save_state(path, state)
    reply = delivery["reply"]
    clean_reply, auto_files, auto_photos, approval_ids, login_channels = extract_and_strip_directives(
        reply if reply.strip() != "[SILENT]" else "",
        workspace,
    )
    clean_reply, login_buttons = extract_and_strip_login_buttons(clean_reply)
    if approval_store is not None and not delivery.get("reference_only"):
        for pending_rec in approval_store.list_records(status="PENDING"):
            p_aid = str(pending_rec.get("approval_id") or "")
            if p_aid and pending_rec.get("card_needs_resend") and p_aid not in approval_ids:
                approval_ids.append(p_aid)
    clean_reply = clean_owner_reply_text(clean_reply)
    clean_reply = turn_guard.form_reply(delivery.get("text", ""), clean_reply, approval_ids, delivery.get("form"))
    starts = (login_channels or login_buttons) and delivery.get("owner_turn")
    delivery["login"] = bool(starts)
    if delivery.get("reference_only"):
        auto_files, auto_photos, approval_ids = [], [], []
    if not starts:
        controls.directives(reply, delivery, dispatch_control, partial(send_text_fn, chat_id),
                            partial(send_card_fn, chat_id) if send_card_fn else None)
        if not any((clean_reply, auto_files, auto_photos, approval_ids, delivery.get("controls_sent"))):
            clean_reply = "这次没能拿到结果，请再试一次。"
        _send_parts(clean_reply, "sent", delivery, state, path, send_text_fn, chat_id)
    if not delivery.get("extras_sent"):
        if starts:
            _deliver_logins(login_channels, login_buttons, delivery["defer"], delivery.get("resume_text") or delivery["text"], workspace, exec_agy_fn,
                            challenge_store, send_text_fn, chat_id, state, send_card_fn)
        _deliver_media(auto_files, auto_photos, send_photo_fn, send_doc_fn, send_text_fn, workspace, chat_id)
        delivery["extras_sent"] = True
    _deliver_cards(approval_ids, approval_store, send_text_fn, chat_id, card_send, previews, state, path, delivery)
    parallel_results.acknowledge(delivery)
    waiting.finish(state, delivery)
    if path:
        complete_in_flight_turn(state, path)


def _deliver_media(auto_files, auto_photos, send_photo_fn, send_doc_fn, send_text_fn, workspace, chat_id):
    failed_media: list[str] = []
    if send_photo_fn:
        for ph in auto_photos:
            try:
                send_preview(send_photo_fn, chat_id, ph, "", send_text_fn, workspace)
            except Exception as exc:
                print(f"[telegram_agy_bridge] send_photo failed ({ph.name}): {exc}", file=sys.stderr, flush=True)
                failed_media.append(ph.name)
    if send_doc_fn:
        for fp in auto_files:
            try:
                send_preview(send_doc_fn, chat_id, fp, "", send_text_fn, workspace)
            except Exception as exc:
                print(f"[telegram_agy_bridge] send_doc failed ({fp.name}): {exc}", file=sys.stderr, flush=True)
                failed_media.append(fp.name)
    if failed_media:
        try:
            send_text_fn(
                chat_id,
                "（注：以下附件因瞬时网络波动未能发出，已保存在本地目录，回复「重发附件」即可补发："
                + "、".join(failed_media[:6])
                + "）",
            )
        except Exception:
            pass


def _deliver_logins(login_channels, login_buttons, defer, text, workspace, exec_agy_fn,
                    challenge_store, send_text_fn, chat_id, state, send_card_fn):
    login_buttons = list(dict.fromkeys(login_channels + login_buttons))
    if not defer:
        return chat_login.deliver(login_buttons, text, workspace, exec_agy_fn, challenge_store, chat_id, send_text_fn, send_card_fn)

    for bch in login_buttons:
        if text and not text.startswith("/") and not login_router.only(text):
            prompts_map = state.setdefault("deferred_login_prompts", {})
            if isinstance(prompts_map, dict):
                prompts_map[bch] = {"prompt": phone.login_prompt(text, 1000), "saved_at": int(time.time())}
                if len(prompts_map) > 20:
                    for old_k in list(prompts_map.keys())[:-20]:
                        prompts_map.pop(old_k, None)
        lbl = _login_channel_label(bch)
        kb = build_login_inline_keyboard(bch, retry=False, state=state)
        import ux_guards
        if send_card_fn is not None and kb.get("inline_keyboard"):
            send_card_fn(chat_id, ux_guards.deferred_login_prompt(text, lbl, has_card=True), kb)
        else:
            send_text_fn(chat_id, ux_guards.deferred_login_prompt(text, lbl, has_card=False))


def _deliver_cards(approval_ids, approval_store, send_text_fn, chat_id, card_send, previews, state, path, delivery):
    if approval_ids and approval_store is not None:
        number_map: dict[str, str] = {}
        cards: list[str] = []
        valid_records: list[dict[str, Any]] = []
        seen_aids: set[str] = set()
        for aid in approval_ids:
            if aid in seen_aids:
                continue
            try:
                group = owner_card_records(approval_store, aid)
            except aps.ApprovalError as exc:
                send_text_fn(chat_id, str(exc))
                continue
            for member in group:
                seen_aids.add(member["approval_id"])
                valid_records.append(member)
        grouped_records = aps.group_records_by_batch(valid_records)
        delivered = set()
        for idx, grp in enumerate(grouped_records, 1):
            number_map[str(idx)] = str(grp[0]["approval_id"])
            if not delivery.get("cards_started"):
                previews(grp, delivered=delivered)
            cards.append(aps.format_batch_telegram_card(grp))
        if cards:
            state["approval_numbers"] = number_map
            delivery["cards_started"] = True
            _send_parts("\n\n".join(cards), "cards", delivery, state, path, card_send, chat_id)
            for member in valid_records:
                if member.get("card_needs_resend"):
                    approval_store.mark_card_resent(member["approval_id"])


def handle_message(
    msg: dict,
    allowed_chat_id: str,
    state: dict,
    workspace: Path,
    agy_bin: str,
    model: str | None,
    mode: str | None,
    send_text_fn,
    send_doc_fn=None,
    send_photo_fn=None,
    send_card_fn=None,
    download_fn=None,
    exec_agy_fn=None,
    extra_dirs: list[Path] | None = None,
    heartbeat_file: Path | None = None,
    typing_fn=None,
    approval_store: aps.ApprovalStore | None = None,
    challenge_store: ac.AuthChallengeStore | None = None,
    commit_fn=None,
    proactive_context_file: Path | None = None,
    compact_max_turns: int = 15,
    compact_max_chars: int = 75000,
    compact_max_tokens: int = 120000,
    brain_root: Path | None = None,
    search_db_path: Path | None = None,
    sessions_dir: Path | None = None,
    case_state_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> dict:
    return handle_message_batch(
        messages=[msg],
        allowed_chat_id=allowed_chat_id,
        state=state,
        workspace=workspace,
        agy_bin=agy_bin,
        model=model,
        mode=mode,
        send_text_fn=send_text_fn,
        send_doc_fn=send_doc_fn,
        send_photo_fn=send_photo_fn,
        send_card_fn=send_card_fn,
        download_fn=download_fn,
        exec_agy_fn=exec_agy_fn,
        extra_dirs=extra_dirs,
        heartbeat_file=heartbeat_file,
        typing_fn=typing_fn,
        approval_store=approval_store,
        challenge_store=challenge_store,
        commit_fn=commit_fn,
        proactive_context_file=proactive_context_file,
        compact_max_turns=compact_max_turns,
        compact_max_chars=compact_max_chars,
        compact_max_tokens=compact_max_tokens,
        brain_root=brain_root,
        search_db_path=search_db_path,
        sessions_dir=sessions_dir,
        case_state_dir=case_state_dir,
        ledger_path=ledger_path,
    )


def _log_start(workspace, agy_bin, model, mode, debounce_seconds, runner_type="agy"):
    print(
        f"[telegram_agy_bridge] started workspace={workspace} runner={runner_type} agy={agy_bin} "
        f"model={model or 'auto'} mode={mode or 'default'} debounce={debounce_seconds}s interrupt=smart",
        flush=True,
    )


def _interrupted_item(queue, item, send, model):
    if waiting.blocked_retry(item):
        queue.remove([item])
        send("为避免重复确认，这条消息没有重试。")
        return True
    if waiting.worker_failure(queue, item, send, model, _compute_quota_notify_at):
        return True
    if intake.notify_interrupted(item, send):
        queue.remove([item])
        return True
    return False


def _quota_when_idle(*args, **kwargs):
    return not chat_activity.busy() and maybe_notify_quota_recovered(*args, **kwargs)


def _compact_limits():
    return dict(max_turns=int(os.environ.get("MEMORY_COMPACT_TURNS", "15")),
                max_chars=int(os.environ.get("MEMORY_COMPACT_CHARS", "90000")),
                max_context_tokens=int(os.environ.get("MEMORY_COMPACT_TOKENS", "120000")))


def compact_idle(state, queue, path, store, workspace, binary, model, mode, run, limits):
    if queue.pending() or state.get("in_flight_batch") or chat_activity.busy():
        return
    if not should_compact_memory(state, has_pending_approval=store.has_pending(within=3600), **limits):
        return
    def version():
        return tuple(state.get(k) for k in ("conversation_id", "turn_count", "last_turn_at", "offset"))
    initial = version()

    def guarded(cmd, cwd):
        result = run(cmd, cwd)
        if version() != initial or queue.pending() or state.get("in_flight_batch"):
            raise ValueError("Conversation advanced")
        return result

    updated = compact_memory_silently(dict(state), workspace=workspace, agy_bin=binary,
                                     model=state.get("model_override") or model, mode=mode,
                                     exec_agy_fn=guarded, extra_dirs=default_extra_dirs())
    if version() == initial:
        state.update(updated)
        if "compact_after_turn" not in updated:
            state.pop("compact_after_turn", None)
        if path:
            save_state(path, state)


def _idle_notices(store, state, path, send):
    if not chat_activity.busy():
        recover_claims(store, send)
        reconciliation.retry_notices(store, send)
        with intake.LOCK:
            sandbox_health.notify_failure(state, path, send)


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        print("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required", file=sys.stderr)
        return 2

    workspace = launcher.workdir()
    state_file = Path(os.environ.get("BRIDGE_STATE_FILE", str(Path.home() / ".config/legal-advisor/bridge_state.json"))).expanduser()
    heartbeat_file = Path(os.environ.get("BRIDGE_HEARTBEAT_FILE", str(Path.home() / ".config/legal-advisor/heartbeat"))).expanduser()
    agy_bin = os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy"))
    model = os.environ.get("ADVISOR_MODEL", "").strip() or None
    mode = os.environ.get("ADVISOR_AGY_MODE", "").strip() or None
    limits = _compact_limits()
    debounce_seconds = float(os.environ.get("BRIDGE_DEBOUNCE_SECONDS", "3.5"))
    max_coalesce_seconds = float(os.environ.get("BRIDGE_MAX_COALESCE_SECONDS", "12.0"))

    workspace.mkdir(parents=True, exist_ok=True)
    heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
    state = sandbox_health.switch_conversation(load_state(state_file), state_file)
    store = aps.ApprovalStore()
    challenges = ac.AuthChallengeStore()
    detected_runner = _resolve_active_runner(agy_bin, model, mode, workspace, allow_autodetect=True)
    active_runner_type = detected_runner.runner_type if detected_runner is not None else "agy"
    if detected_runner is not None and not os.environ.get("ADVISOR_AGENT_RUNNER"):
        os.environ["ADVISOR_AGENT_RUNNER"] = active_runner_type
    _log_start(workspace, agy_bin, model, mode, debounce_seconds, runner_type=active_runner_type)

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    signal.signal(signal.SIGTERM, _handle_sigterm)

    poll_updates = partial(tg_poll_updates, token)
    poll_updates_fast = partial(poll_updates, retries=1)

    import parallel_worker_pool as pwp

    worker_pool = pwp.ParallelWorkerPool() if pwp.is_parallel_enabled() else None

    queue = _inbox(state, state_file, allowed_chat_id, store, challenges)
    send = partial(tg_send_text, token)
    callbacks = dict(send_photo_fn=partial(tg_send_photo, token), login_card_fn=partial(send, allowed_chat_id),
                     answer_cb_fn=lambda cbid, txt: tg_call(
                         token,
                         "answerCallbackQuery",
                         {"callback_query_id": cbid, "text": str(txt or "")[:180]},
                         timeout=8,
                         retries=1,
                     ),
                     clear_markup_fn=partial(tg_edit_reply_markup, token))

    def _run_batch(batch: list[dict[str, Any]], cid: str) -> None:
        nonlocal state
        typing_cb = lambda c=cid: tg_call(token, "sendChatAction", {"chat_id": c, "action": "typing"}, timeout=5)
        if not login_router.candidate(batch[0]):
            phone.typing(typing_cb)
        state = handle_message_batch(
            messages=batch,
            allowed_chat_id=allowed_chat_id,
            state=state,
            workspace=workspace,
            agy_bin=agy_bin,
            model=model,
            mode=mode,
            send_text_fn=lambda c, t: tg_send_text(token, c, t),
            send_doc_fn=lambda c, p, cap: tg_send_document(token, c, p, cap),
            send_photo_fn=lambda c, p, cap: tg_send_photo(token, c, p, cap),
            send_card_fn=lambda c, t, kb: tg_send_text(token, c, t, reply_markup=kb),
            download_fn=lambda fid, d, fn: tg_download_file(token, fid, d, fn),
            heartbeat_file=heartbeat_file,
            typing_fn=typing_cb,
            approval_store=store,
            challenge_store=challenges,
            interrupt_poll_fn=poll_updates_fast,
            queue=queue, callback_options=callbacks,
            state_file=state_file,
            debounce_seconds=debounce_seconds,
            max_coalesce_seconds=max_coalesce_seconds,
            progress_start_fn=lambda txt, c=cid: tg_send_text_id(token, c, txt),
            progress_edit_fn=lambda mid, txt, c=cid: tg_edit_text(token, c, mid, txt),
            progress_clear_fn=lambda mid, c=cid: tg_delete_message(token, c, mid),
            parallel_pool=worker_pool, send_plain_fn=partial(tg_send_text, token, parse_mode=None),
        )
        complete_in_flight_turn(state, state_file)

    def start_delivery():
        from deploy_health import startup
        startup()
        tg_set_my_commands(token, BOT_MENU_COMMANDS)
        recovered, _ = recover_in_flight_state(state, state_file, allowed_chat_id=allowed_chat_id,
                                                send_text_fn=send, approval_store=store)
        resend_legacy_cards(store, partial(send, allowed_chat_id), partial(tg_send_document, token, allowed_chat_id),
                            partial(tg_send_photo, token, allowed_chat_id))
        followup_runner.start(worker_pool, lambda: state, lambda: bool(queue.pending()), token, allowed_chat_id,
                              workspace, agy_bin, model, mode, store, challenges)
        return recovered

    starting = True
    loop_error_streak = 0
    while True:
        try:
            heartbeat_file.write_text(str(int(time.time())), encoding="utf-8")
            if starting:
                recovered_batch = start_delivery()
                starting = False
                if recovered_batch:
                    _run_batch(recovered_batch, allowed_chat_id)
            _idle_notices(store, state, state_file, partial(send, allowed_chat_id))
            if not state.get("in_flight_batch") and not queue.pending():
                resume_rec = consume_ready_post_login_resume()
                if resume_rec:
                    resume_msg = chat_login.continuation(resume_rec, allowed_chat_id)
                    begin_in_flight_turn(state, state_file, [resume_msg], approval_store=store)
                    _run_batch([resume_msg], allowed_chat_id)
            if state.get("in_flight_batch"):
                retry_in_flight, _ = recover_in_flight_state(
                    state,
                    state_file,
                    allowed_chat_id=allowed_chat_id,
                    send_text_fn=lambda c, t: tg_send_text(token, c, t),
                    approval_store=store,
                    reason="runtime_error",
                    notify_retry=True,
                )
                if retry_in_flight:
                    _run_batch(retry_in_flight, allowed_chat_id)
                    loop_error_streak = 0
                    continue
            if _quota_when_idle(
                state,
                allowed_chat_id=allowed_chat_id,
                send_text_fn=lambda c, t: tg_send_text(token, c, t),
                send_card_fn=lambda c, t, kb: tg_send_text(token, c, t, reply_markup=kb),
            ):
                save_state(state_file, state)
            if not queue.pending():
                queue.poll(poll_updates, 1 if _post_login_resume_path().is_file() else 15)
                compact_idle(state, queue, state_file, store, workspace, agy_bin, model, mode,
                             lambda c, wd: _run_with_keepalive(c, wd, heartbeat_file,
                                 interrupt_check_fn=lambda: bool(queue.poll(poll_updates_fast))), limits)
            loop_error_streak = 0
            while pending := queue.pending():
                with chat_activity.foreground(), queue.processing(pending[0], partial(send, allowed_chat_id)) as item:
                    if _interrupted_item(queue, item, partial(send, allowed_chat_id), model):
                        continue
                    if item.get("callback_query"):
                        _callback(item, queue, store, send, workspace, challenges, callbacks)
                        continue
                    if retry := item.get("retry_batch"):
                        _claim(queue, [item], retry, store)
                        _run_batch(retry, allowed_chat_id)
                        continue
                    msg = intake.message(item)
                    if not msg or not intake.owner(item, allowed_chat_id):
                        queue.remove([item])
                        continue
                    if not intake.immediate(msg) and intake.relay(msg, challenges, extract_user_auth_code, partial(send, allowed_chat_id), store):
                        queue.remove([item])
                        continue
                    _claim(queue, [item], [msg], store)
                    batch = [msg]
                    if not should_bypass_coalesce(msg, state=state, approval_store=store, challenge_store=challenges):
                        batch, _ = drain_coalesce_updates(
                            msg, [], queue=queue, allowed_chat_id=allowed_chat_id, state=state,
                            state_file=state_file, approval_store=store, challenge_store=challenges,
                            poll_fn=poll_updates, debounce_seconds=debounce_seconds, max_wait_seconds=max_coalesce_seconds,
                        )
                    _run_batch(batch, allowed_chat_id)
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            loop_error_streak += 1
            backoff_s = 1 if loop_error_streak == 1 else (3 if loop_error_streak == 2 else 15)
            if loop_error_streak <= 3 or loop_error_streak % 10 == 0:
                print(
                    f"[telegram_agy_bridge] loop error (#{loop_error_streak}, retry in {backoff_s}s): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(backoff_s)


if __name__ == "__main__":
    from state_backup import bot_lock
    with bot_lock():
        sys.exit(main())
