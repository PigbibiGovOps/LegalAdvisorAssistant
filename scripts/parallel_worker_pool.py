#!/usr/bin/env python3
"""Bounded Muse-style parallel worker pool for telegram_agy_bridge.

Allows independent Telegram requests to run concurrently alongside an active main
conversation turn without colliding on the main `--conversation` transcript:
  - Each parallel worker runs in an isolated ephemeral `agy` session (no `--conversation`)
    with read-only memory pointers (`MEMORY.md`, `MEMORY_COMPACT.md`, `ACTIVE_CASES_DIGEST.md`).
  - Browser profile locks (`SessionManager.profile_lock`) and `ApprovalStore` (`flock`)
    already guard per-channel and commit concurrency safely.
  - On completion, each worker sends its Telegram reply and appends a result
    to `parallel_handoffs.txt` so the main window never loses context.
"""
from __future__ import annotations

import json
import followup_login
import chat_activity
import chat_login
import turn_guard
import login_router
from functools import partial
from contextlib import nullcontext
import os
import re
import agent_launcher as launcher
import subprocess
import sys
from approval_codes import BARE_CODE
from approval_delivery import mask_pending, send_worker_cards
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import waiting_requests
import phone_messages
import answer_promises
import parallel_results
import second_look
import ux_guards
from io_utils import atomic_write_json

_CONTINUATION_PREFIXES = ux_guards._CONTINUATION_PREFIXES

_PARALLEL_MEMORY_HEADER = (
    "【并行后台任务模式】委托人在主窗口任务尚未结束时发来了这条独立事项，你正在独立并行会话中处理。\n"
    "1. 开始前请先只读参考 `./MEMORY.md`、`./MEMORY_COMPACT.md` 与 `./ACTIVE_CASES_DIGEST.md` 保持一致上下文；\n"
    "2. 严禁修改 `./MEMORY_COMPACT.md`（由主线程独占维护），其余案卷/门禁/审批单操作照常遵循红黄绿边界；\n"
    "3. 直接给出清晰结论与动作（必要时可使用 `[SEND_FILE:]`/`[SEND_PHOTO:]`/`[APPROVAL_CARD:]`），不要提及并行进程或技术术语；\n"
    "4. 因主窗口同时还在处理另一件事，你的回复可能与其他任务消息交错到达：**首句开头必须明确写出本条针对的具体机关/案名/事项定语**（如“**关于……**：”），严禁以“看完了”“已查好”“对方回复称”等无主语词裸开头。\n\n"
)

_GENERIC_ANCHOR_STOPWORDS = {
    "处理", "今天", "昨天", "前天", "刚才", "那个", "那封", "这份", "那份", "那条", "这条",
    "查看", "查询", "核对", "核查", "跟进", "起草", "拟写", "回复", "答复", "邮件", "来信",
    "意见", "通知", "短信", "事项", "问题", "进展", "情况", "结果", "材料", "文书",
}


def ensure_reply_matter_qualifier(reply_text: str, orig_question: str) -> str:
    """Guarantee an out-of-order parallel worker reply names its target matter in the opening sentence."""
    body = str(reply_text or "").strip()
    if not body or body == "[SILENT]":
        return body
    topic = turn_guard.extract_task_qualifier(orig_question, max_len=20)
    if not topic:
        return body
    head = body[:80]
    if topic in head or head.startswith(("**关于", "关于")):
        return body
    anchors: list[str] = []
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{3,}", topic):
        if chunk in _GENERIC_ANCHOR_STOPWORDS:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{4,}", chunk):
            for idx in range(0, len(chunk) - 1, 2):
                sub = chunk[idx : idx + 2]
                if sub not in _GENERIC_ANCHOR_STOPWORDS:
                    anchors.append(sub)
        anchors.append(chunk)
    if anchors and not any(a in head for a in anchors):
        return f"**关于「{topic}」**：\n{body}"
    return body


def default_parallel_status_path() -> Path:
    return Path(
        os.environ.get(
            "PARALLEL_WORKERS_STATUS_FILE",
            str(Path.home() / ".config/legal-advisor/parallel_workers.json"),
        )
    ).expanduser()


def is_parallel_enabled(env: dict[str, str] | os._Environ[str] = os.environ) -> bool:
    raw = str(env.get("PARALLEL_WORKERS", "on")).strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    try:
        return int(env.get("MAX_PARALLEL_WORKERS", "3")) > 0
    except ValueError:
        return True


def independent(msg):
    return isinstance(msg, dict) and not msg.get("reply_to_message") and not phone_messages.quoted(msg)


def can_dispatch_in_parallel(
    msg: dict[str, Any],
    *,
    state: dict[str, Any],
    approval_store: Any = None,
    challenge_store: Any = None,
) -> bool:
    """Return True only when `msg` is a safe, independent text request for parallel execution."""
    if not independent(msg):
        return False
    # Media / attachments stay on main thread for inbox download & multi-photo coalescing
    if any(msg.get(k) for k in ("photo", "document", "voice", "audio", "video", "media_group_id")):
        return False
    text = str(msg.get("text") or "").strip()
    if not text or len(text) < 4:
        return False
    if text.startswith("/"):
        return False
    if state.get("pending_revision_approval_id"):
        return False
    if ux_guards.is_parallel_continuation_text(text):
        return False
    # Pure 4-digit confirmation code or explicit submit/cancel phrases belong on main thread
    if BARE_CODE.fullmatch(text) or re.fullmatch(r"\d{5,6}", text):
        return False
    if any(k in text for k in ("确认提交", "取消提交", "作废")):
        return False
    if challenge_store is not None:
        try:
            active_chl = challenge_store.get_active()
            if active_chl and active_chl.get("status") in {"POLLING_SMS", "WAITING_USER_CODE"}:
                return False
        except Exception:
            pass
    return True


def _run_isolated_agy(cmd: list[str], cwd: str, timeout_seconds: float, background=False, msg=None, progress=None) -> tuple[int, str, str]:
    try:
        import telegram_agy_bridge as bridge
        budget = turn_guard.Turn(dict(msg or {}, automatic=True, scheduled=True) if background else msg)
        start, edit, clear = progress or (None, None, None)
        return turn_guard.finish(lambda part: bridge._run_with_keepalive(
            part, cwd, None, timeout_seconds=timeout_seconds, background=background,
            budget=budget, stage_fn=budget.stage, progress_start_fn=start, progress_edit_fn=edit, progress_clear_fn=clear), cmd, budget)
    except subprocess.TimeoutExpired:
        return 124, "", "parallel_worker_timeout"
    except Exception as exc:
        return 1, "", str(exc)


def _command(agy_bin, prompt, model, mode, extra_dirs):
    cmd = [agy_bin, "-p", prompt, "--output-format", "json"]
    if model:
        cmd.extend(["--model", model])
    if mode:
        cmd.extend(["--mode", mode])
    for directory in extra_dirs or []:
        cmd.extend(["--add-dir", str(directory)])
    return cmd


def _reply_text(rc, stdout):
    if rc:
        return ""
    try:
        parsed = json.loads((stdout or "").strip())
        if isinstance(parsed, dict):
            return str(parsed.get("response") or parsed.get("text") or "").strip()
        return ""
    except ValueError:
        return (stdout or "").strip()


def _reply_cid(rc, stdout):
    if rc:
        return None
    try:
        parsed = json.loads((stdout or "").strip())
        if isinstance(parsed, dict):
            return parsed.get("conversation_id") or None
    except ValueError:
        pass
    return None


_SILENT_LINE_RE = re.compile(r"(?im)^\s*\[SILENT\]\s*$")


def _strip_silent(text: str) -> str:
    s = _SILENT_LINE_RE.sub("", str(text or ""))
    while s.rstrip().endswith("[SILENT]"):
        s = s.rstrip().removesuffix("[SILENT]")
    return s.strip()


def own_reply(rc, stdout):
    """What a run nobody is waiting for has to say. Its working notes are no news."""
    reply = _reply_text(rc, stdout)
    had_silent = bool(_SILENT_LINE_RE.search(reply)) or reply.rstrip().endswith("[SILENT]")
    cleaned = _strip_silent(reply)
    if not had_silent:
        return ux_guards.strip_interim_working_note(cleaned, reply)
    return re.sub(r"(?m)^\s*正在[^。\n]*(?:。|$)\s*", "", cleaned).strip() or "[SILENT]"


def _send_login_buttons(br, specs, chat_id, send_text_fn, send_card_fn, followup):
    import followup_runner
    import quiet_messages as quiet
    if quiet.silent_autonomous(followup) and not (isinstance(followup, dict) and followup.get("asked")):
        return
    topic = followup_runner.title(followup.get("goal", "")) if isinstance(followup, dict) and followup.get("goal") else ""
    for spec in specs:
        label = br._login_channel_label(spec)
        kb, on_notice = followup_login.keyboard_with_notice_state(followup, spec)
        if kb is None or on_notice:
            continue  # Registered on the queued question notice itself, not in a second message.
        from quiet_messages import gate
        if topic:
            text = f"「{topic}」需要登录{label}后才能继续，方便时请点下方按钮。"
        else:
            text = gate(f"方便时请登录{label}。", "请点下面的按钮登录。")
        if send_card_fn and kb.get("inline_keyboard"):
            send_card_fn(chat_id, text, kb)
        else:
            send_text_fn(chat_id, text)


def _foreground(work, complete):
    with chat_activity.foreground() if complete is None else nullcontext():
        work()


def _guard_worker(run, cmd, workspace, complete, msg, text, execute, approvals=None):
    before = answer_promises.snapshot()
    reply, error, cid = _run_worker(run, cmd, workspace, complete)
    if not reply or reply == "[SILENT]":
        return reply, error
    response = dict(reply=reply, text=text, owner_turn=login_router.owner(msg) and not complete, automatic=bool(complete))
    pending = approvals.list_records(status="PENDING") if approvals else []
    second_look.improve(response, cmd, workspace, cid, pending, execute, lambda c, wd, stop=None: run(c, wd), before=before)
    answer_promises.check(response, before, [msg], cmd, execute, workspace, cid)
    return (None if response["reply"] == "[SILENT]" else response["reply"]), error


def _run_worker(run, cmd, workspace, on_complete):
    try:
        with phone_messages.command(cmd, workspace) as request:
            rc, stdout, stderr = waiting_requests.invoke(run, request, str(workspace))
    except Exception:
        if on_complete is None:
            raise
        rc, stdout, stderr = 1, "", ""
    reply = _reply_text(rc, stdout)
    if on_complete is not None:
        reply = own_reply(rc, stdout)
        chat_activity.wait()
        if on_complete(rc, stdout, stderr) is False or not reply or reply == "[SILENT]":
            return None, stderr, None
        return re.sub(r"\[START_LOGIN\s*:", "[LOGIN_BUTTON:", reply, flags=re.I), stderr, None
    if rc and rc != -124:
        from telegram_agy_bridge import parse_agy_quota_error
        quota = parse_agy_quota_error(stdout, stderr)
        if quota or waiting_requests.transient(rc, stdout, stderr):
            return None, dict(outage=quota or {}, at=time.time()), None
    cid = _reply_cid(rc, stdout)
    return stderr if rc == -124 else _strip_silent(reply), stderr, cid


def _dispatch_login(specs, question, workspace, execute, challenges, chat, send, card, recent):
    if recent:
        chat_login.deliver(specs, question, workspace, execute, challenges, chat, send, card)
    else:
        chat_login.deferred(specs[0], question, chat, send, card)


def worker_message(text, followup):
    if followup:
        if str(followup.get("goal") or "").startswith("【新来件自动闭环】"):
            return text.strip()
        from quiet_messages import spoken
        return spoken(text)
    return text


class ParallelWorkerPool:
    """Bounded thread pool running isolated ephemeral `agy` workers safely alongside the main turn."""

    def __init__(
        self,
        *,
        max_workers: int | None = None,
        timeout_seconds: float = 1500.0,
        status_path: Path | None = None,
    ) -> None:
        if max_workers is None:
            try:
                max_workers = max(0, min(6, int(os.environ.get("MAX_PARALLEL_WORKERS", "3"))))
            except ValueError:
                max_workers = 3
        self.max_workers = max(0, int(max_workers))
        self.timeout_seconds = min(1500, max(30.0, float(timeout_seconds)))
        self.status_path = status_path or default_parallel_status_path()
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._threads: list[threading.Thread] = []
        self._persist_status_locked()  # Workers of a previous process are gone.

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def active_previews(self) -> list[str]:
        with self._lock:
            return [str(info.get("preview") or "").strip() for info in self._active.values() if str(info.get("preview") or "").strip()]

    def _persist_status_locked(self) -> None:
        try:
            payload = {
                "active": len(self._active),
                "tasks": [
                    {"id": tid, "started_at": info["started_at"], "preview": info["preview"]}
                    for tid, info in self._active.items()
                ],
                "updated_at": int(time.time()),
            }
            atomic_write_json(self.status_path, payload, mode=0o600)
        except Exception:
            pass

    def _reserve(self, task_id, text, scheduled):
        with self._lock:
            if len(self._active) >= self.max_workers or (scheduled and self._active):
                return 0
            self._active[task_id] = {"started_at": int(time.time()), "preview": text[:40]}
            self._persist_status_locked()
            return len(self._active)

    def try_submit(
        self,
        msg: dict[str, Any],
        *,
        chat_id: str,
        workspace: Path,
        agy_bin: str,
        model: str | None,
        mode: str | None,
        extra_dirs: list[Path] | None,
        send_text_fn: Callable[[str, str], Any],
        send_doc_fn: Callable[[str, Path, str], Any] | None = None,
        send_photo_fn: Callable[[str, Path, str], Any] | None = None,
        send_card_fn: Callable[[str, str, dict[str, Any]], Any] | None = None,
        approval_store: Any = None,
        challenge_store: Any = None,
        proactive_context_file: Path | None = None,
        exec_agy_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        header: str = _PARALLEL_MEMORY_HEADER, progress=None,
        followup: dict | None = None,
        on_finished: Callable[[bool], None] | None = None,
        on_complete: Callable[[int, str, str], bool | None] | None = None,
    ) -> dict[str, Any]:
        """Submit an independent message to an isolated parallel worker if capacity allows."""
        text = mask_pending(str(msg.get("text") or "").strip(), approval_store)
        if self.max_workers <= 0 or not text:
            return {"accepted": False, "reason": "disabled_or_empty"}
        task_id = f"pw_{uuid.uuid4().hex[:8]}"
        active_now = self._reserve(task_id, text, on_complete is not None)
        if not active_now:
            return {"accepted": False, "reason": "pool_full", "active": self.active_count()}

        prompt = header + text if on_complete else phone_messages.render([dict(msg, text=text)], [header])
        active_runner = None
        try:
            import agent_runners  # noqa: PLC0415

            cfg = agent_runners.resolve_runner_config(model=model, mode=mode, workspace=workspace)
            if cfg.runner_type != "agy" and cfg.source in {"arg", "env", "profile"}:
                active_runner = agent_runners.create_runner(cfg)
        except Exception:
            active_runner = None

        if active_runner is not None and active_runner.capabilities.transport == "http" and exec_agy_fn is None:
            cmd = [active_runner.runner_type, "-p", prompt]

            def run(_args, _cwd):
                res = active_runner.run_turn(
                    prompt, workspace=workspace, timeout_seconds=self.timeout_seconds, model_override=model
                )
                return res.rc, res.raw_stdout or res.reply, res.stderr
        elif active_runner is not None:
            cmd = active_runner.build_command(
                prompt, workspace=workspace, extra_dirs=extra_dirs, model_override=model, mode_override=mode
            )
            base_run = exec_agy_fn or (
                lambda args, cwd: _run_isolated_agy(args, cwd, self.timeout_seconds, on_complete is not None, msg, progress)
            )

            def run(args, cwd):
                rc, out, err = base_run(args, cwd)
                parsed = active_runner.parse_output(out, err, rc)
                normalized = json.dumps(
                    {"response": parsed.reply, "conversation_id": parsed.session_id},
                    ensure_ascii=False,
                )
                return rc, normalized, err
        else:
            cmd = _command(agy_bin, prompt, model, mode, extra_dirs)
            run = exec_agy_fn or (lambda args, cwd: _run_isolated_agy(args, cwd, self.timeout_seconds, on_complete is not None, msg, progress))

        def work() -> None:
            delivered = False
            try:
                if on_complete is None and chat_login.direct(
                        msg, workspace, exec_agy_fn, challenge_store, partial(send_text_fn, chat_id),
                        partial(send_card_fn, chat_id) if send_card_fn else None):
                    delivered = True
                    return
                reply_text, stderr = _guard_worker(run, cmd, workspace, on_complete, msg, text, exec_agy_fn, approval_store)
                if reply_text is None:
                    delivered = stderr if isinstance(stderr, dict) else False
                    return
                if not reply_text:
                    send_text_fn(chat_id, launcher.owner_error(stderr, f"「{text[:24]}」没能办完，请稍后再发给我。"))
                    delivered = True
                    return

                self._deliver_reply(
                    reply_text,
                    orig_question=text, followup=followup, owner=login_router.owner(msg),
                    recent=on_complete is None and login_router.recent(msg),
                    chat_id=chat_id, workspace=workspace,
                    send_text_fn=send_text_fn, send_doc_fn=send_doc_fn,
                    send_photo_fn=send_photo_fn, send_card_fn=send_card_fn,
                    approval_store=approval_store, challenge_store=challenge_store,
                    proactive_context_file=proactive_context_file, exec_agy_fn=exec_agy_fn,
                )
                delivered = True
            except Exception as exc:
                if on_complete is not None:
                    print("[parallel_worker_pool] scheduled worker failed", file=sys.stderr, flush=True)
                    return
                print(f"[parallel_worker_pool] worker {task_id} failed: {exc}", file=sys.stderr, flush=True)
                try:
                    send_text_fn(chat_id, f"「{text[:24]}」没能办完，请稍后再发给我。")
                    delivered = True
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._active.pop(task_id, None)
                    self._persist_status_locked()
                if on_finished:
                    on_finished(delivered)

        th = threading.Thread(target=partial(_foreground, work, on_complete), name=f"agy-{task_id}", daemon=True)
        self._start_thread(th, task_id)
        return {"accepted": True, "task_id": task_id, "active_workers": active_now}

    def _start_thread(self, thread, task_id):
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            try:
                thread.start()
            except RuntimeError:
                self._active.pop(task_id, None)
                self._persist_status_locked()
                raise
            self._threads.append(thread)

    def _deliver_reply(
        self,
        raw_reply: str,
        *,
        orig_question: str, owner=True, recent=True,
        followup: dict | None = None,
        chat_id: str,
        workspace: Path,
        send_text_fn: Callable[[str, str], Any],
        send_doc_fn: Callable[[str, Path, str], Any] | None,
        send_photo_fn: Callable[[str, Path, str], Any] | None,
        send_card_fn: Callable[[str, str, dict[str, Any]], Any] | None,
        approval_store: Any,
        challenge_store: Any,
        proactive_context_file: Path | None,
        exec_agy_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
    ) -> None:
        import telegram_agy_bridge as br

        clean_text, file_paths, photo_paths, approval_ids, login_chs = br.extract_and_strip_directives(
            raw_reply, workspace
        )
        if clean_text and not followup:
            clean_text = ensure_reply_matter_qualifier(clean_text, orig_question)
        clean_text, login_btns = br.extract_and_strip_login_buttons(clean_text)
        clean_text = br.clean_owner_reply_text(clean_text)
        clean_text = turn_guard.form_reply(orig_question, worker_message(clean_text, followup), approval_ids)
        if turn_guard.english_interim(clean_text):
            clean_text = "" if followup or not owner else "这件事还在后台办，有结果我再告诉你。"
        specs = list(dict.fromkeys(login_chs + login_btns))
        if specs and owner and not followup:
            clean_text = ""
            _dispatch_login(specs, mask_pending(orig_question, approval_store), workspace, exec_agy_fn,
                            challenge_store, chat_id, send_text_fn, send_card_fn, recent)
        elif clean_text:
            result = send_text_fn(chat_id, clean_text)
            if result is False or isinstance(result, dict) and result.get("ok") is False:
                raise OSError("Reply delivery failed")
        elif not any((followup, file_paths, photo_paths, approval_ids)):
            send_text_fn(chat_id, ux_guards.deliver_fallback_text(orig_question))

        media_caption = ux_guards.deliver_media_caption(clean_text, file_paths, photo_paths, followup, orig_question)

        for p in file_paths:
            if send_doc_fn is not None:
                try:
                    br.send_preview(send_doc_fn, chat_id, p, media_caption, send_text_fn, workspace)
                except Exception:
                    pass

        for p in photo_paths:
            if send_photo_fn is not None:
                try:
                    br.send_preview(send_photo_fn, chat_id, p, media_caption, send_text_fn, workspace)
                except Exception:
                    pass

        orig_question = mask_pending(orig_question, approval_store)
        if followup:
            _send_login_buttons(br, specs, chat_id, send_text_fn, send_card_fn, followup)

        send_worker_cards(approval_ids, approval_store, chat_id, send_text_fn, send_doc_fn, send_photo_fn, send_card_fn)

        try:
            parallel_results.append(proactive_context_file, orig_question, clean_text)
        except (OSError, ValueError):
            print("[parallel_worker_pool] handoff unavailable", file=sys.stderr, flush=True)

    def wait_all(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + max(0.1, float(timeout))
        with self._lock:
            threads = list(self._threads)
        for th in threads:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            th.join(timeout=rem)
