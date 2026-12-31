#!/usr/bin/env python3
"""Ephemeral human-in-the-loop Telegram challenge store.

Used for:
  - CAPTCHA / SMS OTP human fallback (`kind="captcha"` | `"sms"`), and
  - Live in-place browser modal/step decisions (`kind="user_choice"`), allowing
    `WebAgentRunner` to pause an open Playwright page, ask the owner a one-line
    question with a screenshot in Telegram, and resume on the exact same page.

Security guarantees:
  - Directory chmod 0700, state file chmod 0600.
  - Submitted code / reply is immediately scrubbed from disk upon consumption.
  - Automatic TTL expiry (default 300s) prevents stale challenges from
    intercepting normal advisor conversations.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any


class AuthChallengeError(RuntimeError):
    """Raised when an auth/interactive challenge is cancelled, expired, or missing."""


class AuthChallengeStore:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or Path(
            os.environ.get("AUTH_CHALLENGE_DIR", str(Path.home() / ".config/legal-advisor/auth_challenges"))
        ).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass
        self.active_file = self.base_dir / "active.json"

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.base_dir / f".active.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.active_file)

    def get_active(self) -> dict[str, Any] | None:
        if not self.active_file.is_file():
            return None
        try:
            data = json.loads(self.active_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("status") in {"POLLING_SMS", "WAITING_USER_CODE"} and time.time() > float(data.get("expires_at", 0)):
            data["status"] = "EXPIRED"
            data["code"] = ""
            self._write(data)
            return None
        if data.get("status") not in {"POLLING_SMS", "WAITING_USER_CODE", "CODE_SUBMITTED"}:
            return None
        return data

    def create_challenge(
        self,
        *,
        channel: str,
        kind: str = "captcha",
        ttl_seconds: int = 300,
        initial_status: str = "WAITING_USER_CODE",
        prompt: str = "",
        options: list[str] | None = None,
        screenshot_path: str = "", pipe_name: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        data: dict[str, Any] = {
            "challenge_id": f"chl_{secrets.token_hex(6)}",
            "channel": channel,
            "kind": kind,
            "status": initial_status if initial_status in {"POLLING_SMS", "WAITING_USER_CODE"} else "WAITING_USER_CODE",
            "code": "",
            "created_at": int(now),
            "expires_at": int(now + max(60, min(600, int(ttl_seconds)))),
        }
        if pipe_name:
            data["pipe_name"] = pipe_name
        if prompt:
            data["prompt"] = str(prompt).strip()[:300]
        if options:
            data["options"] = [str(o).strip()[:40] for o in options if str(o).strip()][:10]
        if screenshot_path:
            data["screenshot_path"] = str(screenshot_path).strip()
        self._write(data)
        return data

    def promote_to_waiting_user(self, challenge_id: str) -> bool:
        active = self.get_active()
        if not active or active.get("challenge_id") != challenge_id:
            return False
        if active.get("status") == "POLLING_SMS":
            active["status"] = "WAITING_USER_CODE"
            self._write(active)
        return True

    def try_consume_code(self, challenge_id: str) -> str | None:
        """Non-blocking check: if the user already submitted/forwarded a reply in Telegram, consume & scrub it."""
        if not self.active_file.is_file():
            return None
        try:
            data = json.loads(self.active_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        if data.get("challenge_id") != challenge_id:
            return None
        if data.get("status") == "CANCELLED":
            self.clear()
            raise AuthChallengeError("委托人已取消当前交互确认")
        if data.get("status") == "CODE_SUBMITTED":
            code = str(data.get("code") or "").strip()
            data["code"] = ""
            data["status"] = "CONSUMED"
            self._write(data)
            if code:
                return code
        return None

    def submit_code(self, challenge_id: str, raw_code: str) -> dict[str, Any]:
        active = self.get_active()
        if not active or active.get("challenge_id") != challenge_id:
            raise AuthChallengeError("当前没有等待回复的验证/确认会话或已过期")
        if active.get("status") not in {"POLLING_SMS", "WAITING_USER_CODE"}:
            raise AuthChallengeError("该回复已提交，请稍候处理结果")
        kind = str(active.get("kind") or "captcha").strip().lower()
        code = raw_code.strip()
        max_len = 200 if kind == "user_choice" else 16
        if not code or len(code) > max_len:
            if kind == "user_choice":
                raise AuthChallengeError("回复内容为空或过长（请控制在 200 字以内）")
            raise AuthChallengeError("验证码格式无效，请直接回复图片或短信中的字符")
        if active.get("pipe_name"):
            fd = os.open(self.base_dir / active["pipe_name"], os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "wb") as writer:
                writer.write((code + "\n").encode())
            return {"challenge_id": challenge_id, "channel": active["channel"], "kind": kind, "status": "CODE_SUBMITTED"}
        active["code"] = code
        active["status"] = "CODE_SUBMITTED"
        self._write(active)
        return {"challenge_id": challenge_id, "channel": active["channel"], "kind": kind, "status": "CODE_SUBMITTED"}

    def submit_reply(self, challenge_id: str, reply_text: str) -> dict[str, Any]:
        """Semantic alias of `submit_code` for natural-language `user_choice` challenges."""
        return self.submit_code(challenge_id, reply_text)

    def cancel_active(self) -> bool:
        active = self.get_active()
        if not active:
            return False
        active["status"] = "CANCELLED"
        active["code"] = ""
        self._write(active)
        return True

    def clear(self) -> None:
        try:
            self.active_file.unlink(missing_ok=True)
        except OSError:
            pass

    def wait_for_code(
        self,
        challenge_id: str,
        *,
        timeout_seconds: float = 300.0,
        poll_interval: float = 0.5,
    ) -> str:
        """Block until the owner submits a code/reply via Telegram, then immediately scrub it from disk."""
        deadline = time.monotonic() + float(timeout_seconds)
        while time.monotonic() < deadline:
            if not self.active_file.is_file():
                raise AuthChallengeError("当前验证/确认已被取消")
            try:
                data = json.loads(self.active_file.read_text(encoding="utf-8"))
            except Exception:
                time.sleep(poll_interval)
                continue
            if data.get("challenge_id") != challenge_id:
                raise AuthChallengeError("当前验证/确认已被新任务替代")
            st = data.get("status")
            if st == "CANCELLED":
                self.clear()
                raise AuthChallengeError("委托人已取消当前验证/确认")
            if st == "CODE_SUBMITTED":
                code = str(data.get("code") or "").strip()
                # Immediately scrub submitted code/reply from disk
                data["code"] = ""
                data["status"] = "CONSUMED"
                self._write(data)
                if code:
                    return code
            if time.time() > float(data.get("expires_at", 0)):
                self.clear()
                raise AuthChallengeError("等待回复超时，已自动结束当前等待")
            time.sleep(poll_interval)
        self.clear()
        raise AuthChallengeError("等待回复超时，已自动结束当前等待")
