#!/usr/bin/env python3
"""Pluggable agent and LLM runner abstraction for LegalAdvisorAssistant.

Decouples the Telegram bridge, parallel workers, and web-planning helpers from any single
vendor CLI (`agy`), while remaining 100% backwards compatible when `agy` is installed.

Supported runner types:
  - `agy`           : Antigravity CLI (native session resume + optional bwrap sandbox)
  - `claude`        : Claude Code CLI (`claude -p ... --output-format json --resume ...`)
  - `codex`         : OpenAI Codex CLI (`codex exec --json` / `codex exec resume`)
  - `gemini`        : Gemini CLI (`gemini -p ... --output-format json --resume ...`)
  - `openai_compat` : Zero-CLI HTTP runner for OpenAI, DeepSeek, Qwen, OpenRouter, vLLM, Ollama
  - `custom`        : Safe argv-list template runner (never invokes `shell=True`)

Zero network or subprocess calls happen at import time (safe under offline audit hooks).
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import personal_profile
from io_utils import atomic_write_json, file_lock

SUPPORTED_RUNNERS = ("agy", "claude", "codex", "gemini", "openai_compat", "custom")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_USER_AGENT = "LegalAdvisorAssistant-Runner/1.0"


@dataclasses.dataclass(frozen=True)
class RunnerCapabilities:
    supports_tools: bool
    supports_session_resume: bool
    supports_bwrap_sandbox: bool
    supports_transcript_stats: bool
    supports_vision: bool
    transport: str  # "cli" or "http"


@dataclasses.dataclass
class RunnerTurnResult:
    rc: int
    reply: str
    session_id: str | None = None
    raw_stdout: str = ""
    stderr: str = ""
    quota_info: dict[str, Any] | None = None
    denied_actions: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class RunnerConfig:
    runner_type: str
    binary: str = ""
    model: str = ""
    mode: str = ""
    extra_args: tuple[str, ...] = ()
    base_url: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    allow_insecure_localhost: bool = False
    max_history_turns: int = 16
    argv_template: tuple[str, ...] = ()
    model_args: tuple[str, ...] = ()
    resume_args: tuple[str, ...] = ()
    output_mode: str = "auto"
    json_text_keys: tuple[str, ...] = ("response", "result", "text", "message", "output")
    json_session_keys: tuple[str, ...] = ("conversation_id", "session_id", "thread_id")
    planner_type: str = "auto"
    planner_model: str = ""
    source: str = "default"


def _truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _which_binary(name: str, env: Mapping[str, str] = os.environ) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    expanded = Path(raw).expanduser()
    if expanded.is_file():
        return str(expanded)
    path_arg = env.get("PATH") if env is os.environ else env.get("PATH", "")
    found = shutil.which(raw, path=path_arg)
    if found:
        return found
    if "/" not in raw and (env is os.environ or "PATH" in env):
        local_bin = Path.home() / ".local" / "bin" / raw
        if local_bin.is_file():
            return str(local_bin)
    return ""


def validate_openai_base_url(base_url: str, *, allow_insecure_localhost: bool = False) -> str:
    """Validate an OpenAI-compatible base URL (HTTPS required; HTTP only on explicit localhost)."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("openai_compat base_url 未配置")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.username or parsed.password:
        raise ValueError("base_url 禁止内嵌账号或密码")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError(f"base_url 缺少有效主机名：{raw}")
    if parsed.scheme == "https":
        return raw
    if parsed.scheme == "http" and allow_insecure_localhost and host in _LOOPBACK_HOSTS:
        return raw
    raise ValueError(
        "base_url 必须使用 https://（仅本机 localhost/127.0.0.1 在显式开启 allow_insecure_localhost=true 时允许 http://）"
    )


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    # Check JSONL lines from bottom up
    for ln in reversed([line.strip() for line in text.splitlines() if line.strip()]):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            obj = json.loads(text[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def _extract_json_value(obj: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _default_binary_for(runner_type: str, env: Mapping[str, str]) -> str:
    if runner_type == "agy":
        return (
            str(env.get("AGY_BIN") or "").strip()
            or _which_binary("agy", env)
            or str(Path.home() / ".local/bin/agy")
        )
    if runner_type in {"claude", "codex", "gemini"}:
        env_key = f"{runner_type.upper()}_BIN"
        return str(env.get(env_key) or "").strip() or _which_binary(runner_type, env) or runner_type
    return ""


def detect_available_runner(
    *,
    profile: Mapping[str, Any] | None = None,
    env: Mapping[str, str] = os.environ,
) -> str:
    """Auto-detect the best available runner, keeping `agy` first for backwards compatibility."""
    if str(env.get("AGY_BIN") or "").strip() or _which_binary("agy", env):
        return "agy"
    for cand in ("claude", "codex", "gemini"):
        if str(env.get(f"{cand.upper()}_BIN") or "").strip() or _which_binary(cand, env):
            return cand
    prof_ar = (profile or {}).get("agent_runner") if isinstance((profile or {}).get("agent_runner"), Mapping) else {}
    compat = prof_ar.get("openai_compat") if isinstance(prof_ar.get("openai_compat"), Mapping) else {}
    if (
        str(env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or compat.get("base_url") or "").strip()
        or str(env.get(str(compat.get("api_key_env") or "OPENAI_API_KEY")) or "").strip()
    ):
        return "openai_compat"
    return "agy"


def resolve_runner_config(
    *,
    runner_type: str | None = None,
    binary: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    profile_dir: Path | str | None = None,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> RunnerConfig:
    """Resolve effective RunnerConfig from explicit args > env vars > personal overlay > auto-detect."""
    prof = personal_profile.load_profile(profile_dir, workspace=workspace, env=env)
    ar = prof.get("agent_runner") if isinstance(prof.get("agent_runner"), Mapping) else {}
    runners_map = ar.get("runners") if isinstance(ar.get("runners"), Mapping) else {}

    source = "default"
    raw_type = str(runner_type or "").strip().lower()
    if raw_type:
        source = "arg"
    else:
        env_type = str(env.get("ADVISOR_AGENT_RUNNER") or env.get("LEGAL_ADVISOR_RUNNER") or "").strip().lower()
        if env_type:
            raw_type = env_type
            source = "env"
        else:
            prof_type = str(ar.get("type") or "").strip().lower()
            if prof_type and prof_type != "auto":
                raw_type = prof_type
                source = "profile"
            else:
                raw_type = "auto"

    if raw_type == "auto":
        effective_type = detect_available_runner(profile=prof, env=env)
        if source == "default":
            source = "auto"
    else:
        effective_type = raw_type

    if effective_type not in SUPPORTED_RUNNERS:
        raise ValueError(
            f"不支持的 agent runner 类型：{effective_type!r}（支持：{', '.join(SUPPORTED_RUNNERS)}）"
        )

    per_runner = runners_map.get(effective_type) if isinstance(runners_map.get(effective_type), Mapping) else {}
    compat_cfg = ar.get("openai_compat") if isinstance(ar.get("openai_compat"), Mapping) else {}
    if effective_type == "openai_compat" and isinstance(per_runner, Mapping):
        compat_cfg = {**compat_cfg, **per_runner}

    eff_binary = (
        str(binary or "").strip()
        or str(env.get("ADVISOR_RUNNER_BIN") or "").strip()
        or str(per_runner.get("binary") or "").strip()
        or _default_binary_for(effective_type, env)
    )
    eff_model = (
        str(model or "").strip()
        or str(env.get("ADVISOR_MODEL") or "").strip()
        or (str(env.get("OPENAI_MODEL") or "").strip() if effective_type == "openai_compat" else "")
        or str(per_runner.get("model") or "").strip()
        or str(ar.get("model") or "").strip()
        or (str(compat_cfg.get("model") or "").strip() if effective_type == "openai_compat" else "")
    )
    eff_mode = (
        str(mode or "").strip()
        or str(env.get("ADVISOR_MODE") or "").strip()
        or str(per_runner.get("mode") or "").strip()
        or str(ar.get("mode") or "").strip()
    )
    raw_extra = per_runner.get("extra_args") or ar.get("extra_args") or []
    extra_args = tuple(str(x) for x in raw_extra if str(x).strip()) if isinstance(raw_extra, list) else ()

    base_url = (
        str(env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or "").strip()
        or str(compat_cfg.get("base_url") or "").strip()
        or ("https://api.openai.com/v1" if effective_type == "openai_compat" else "")
    )
    api_key_env = (
        str(env.get("OPENAI_API_KEY_ENV") or "").strip()
        or str(compat_cfg.get("api_key_env") or "OPENAI_API_KEY").strip()
        or "OPENAI_API_KEY"
    )
    allow_local = _truthy(env.get("ADVISOR_ALLOW_INSECURE_LOCALHOST")) or bool(
        compat_cfg.get("allow_insecure_localhost")
    )
    try:
        max_hist = max(2, min(64, int(compat_cfg.get("max_history_turns") or 16)))
    except (TypeError, ValueError):
        max_hist = 16

    custom_cfg = ar.get("custom") if isinstance(ar.get("custom"), Mapping) else {}
    if effective_type == "custom" and isinstance(per_runner, Mapping):
        custom_cfg = {**custom_cfg, **per_runner}
    argv_tpl = tuple(str(x) for x in (custom_cfg.get("argv_template") or []) if str(x))
    model_args = tuple(str(x) for x in (custom_cfg.get("model_args") or []) if str(x))
    resume_args = tuple(str(x) for x in (custom_cfg.get("resume_args") or []) if str(x))
    output_mode = str(custom_cfg.get("output_mode") or "auto").strip().lower() or "auto"
    j_text = tuple(str(x) for x in (custom_cfg.get("json_text_keys") or ("response", "result", "text", "message", "output")))
    j_sess = tuple(str(x) for x in (custom_cfg.get("json_session_keys") or ("conversation_id", "session_id", "thread_id")))

    planner_cfg = ar.get("planner_runner") if isinstance(ar.get("planner_runner"), Mapping) else {}
    planner_type = (
        str(env.get("ADVISOR_PLANNER_RUNNER") or "").strip().lower()
        or str(planner_cfg.get("type") or "auto").strip().lower()
        or "auto"
    )
    planner_model = (
        str(env.get("ADVISOR_PLANNER_MODEL") or "").strip()
        or str(planner_cfg.get("model") or "").strip()
    )

    return RunnerConfig(
        runner_type=effective_type,
        binary=eff_binary,
        model=eff_model,
        mode=eff_mode,
        extra_args=extra_args,
        base_url=base_url,
        api_key_env=api_key_env,
        allow_insecure_localhost=allow_local,
        max_history_turns=max_hist,
        argv_template=argv_tpl,
        model_args=model_args,
        resume_args=resume_args,
        output_mode=output_mode,
        json_text_keys=j_text,
        json_session_keys=j_sess,
        planner_type=planner_type,
        planner_model=planner_model,
        source=source,
    )


class AgentRunner:
    """Base interface implemented by all CLI and HTTP agent runners."""

    runner_type: str = "base"
    capabilities: RunnerCapabilities = RunnerCapabilities(
        supports_tools=False,
        supports_session_resume=False,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=False,
        transport="cli",
    )

    def __init__(self, config: RunnerConfig, *, env: Mapping[str, str] = os.environ) -> None:
        self.config = config
        self.env = env

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        raise NotImplementedError(f"{self.runner_type} does not use CLI subprocess commands")

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        return RunnerTurnResult(rc=rc, reply=(stdout or "").strip(), session_id=None, raw_stdout=stdout, stderr=stderr)

    def run_turn(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        timeout_seconds: float = 300.0,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
        exec_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> RunnerTurnResult:
        cmd = self.build_command(
            prompt,
            session_id=session_id,
            workspace=workspace,
            extra_dirs=extra_dirs,
            read_only=read_only,
            model_override=model_override,
            mode_override=mode_override,
        )
        cwd = str(Path(workspace).expanduser()) if workspace else str(Path.cwd())
        if exec_fn is not None:
            rc, out, err = exec_fn(cmd, cwd)
            return self.parse_output(out, err, rc)
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=max(5.0, float(timeout_seconds)),
                check=False,
            )
            return self.parse_output(proc.stdout or "", proc.stderr or "", int(proc.returncode))
        except subprocess.TimeoutExpired:
            return RunnerTurnResult(rc=-124, reply="", stderr="runner_timeout")
        except FileNotFoundError as exc:
            return RunnerTurnResult(rc=127, reply="", stderr=str(exc))

    def run_json(
        self,
        prompt: str,
        *,
        image_path: Path | None = None,
        workspace: Path | str | None = None,
        timeout_seconds: int = 35,
        model_override: str | None = None,
        exec_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> dict[str, Any] | None:
        if image_path is not None and not self.capabilities.supports_vision:
            return None
        json_prompt = (
            "【单步只读 JSON 推理：严禁执行命令或修改任何文件】\n"
            "请只输出一个合法 JSON 对象（不要 Markdown 代码块）：\n"
            + prompt
        )
        res = self.run_turn(
            json_prompt,
            workspace=workspace,
            timeout_seconds=max(5, min(90, int(timeout_seconds))),
            read_only=True,
            model_override=model_override,
            exec_fn=exec_fn,
            opener=opener,
        )
        if res.rc != 0:
            return None
        return _extract_json_dict(res.reply or res.raw_stdout)

    def check_health(self) -> dict[str, Any]:
        found = _which_binary(self.config.binary, self.env)
        ok = bool(found)
        return {
            "ok": ok,
            "runner_type": self.runner_type,
            "transport": self.capabilities.transport,
            "binary": found or self.config.binary,
            "model": self.config.model or "auto",
            "detail": "CLI 二进制就绪" if ok else f"未找到 {self.runner_type} 可执行文件：{self.config.binary}",
            "action": "" if ok else f"请安装 {self.runner_type} CLI 或切换 ADVISOR_AGENT_RUNNER=openai_compat",
        }


class AgyRunner(AgentRunner):
    runner_type = "agy"
    capabilities = RunnerCapabilities(
        supports_tools=True,
        supports_session_resume=True,
        supports_bwrap_sandbox=True,
        supports_transcript_stats=True,
        supports_vision=False,
        transport="cli",
    )

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        binary = self.config.binary or _default_binary_for("agy", self.env)
        cmd = [binary, "-p", prompt, "--output-format", "json"]
        eff_mode = (mode_override if mode_override is not None else self.config.mode) or ""
        if eff_mode and not read_only:
            cmd.extend(["--mode", eff_mode])
        if session_id and not read_only:
            cmd.extend(["--conversation", str(session_id)])
        eff_model = (model_override if model_override is not None else self.config.model) or ""
        if eff_model and eff_model.lower() != "auto":
            cmd.extend(["--model", eff_model])
        if read_only:
            settings_json = json.dumps(
                {
                    "permissions": {
                        "allow": [],
                        "deny": ["command(*)", "write_file(*)", "edit_file(*)", "mcp(*)"],
                    }
                },
                ensure_ascii=False,
            )
            cmd.extend(["--disable-slash-commands", "--settings", settings_json])
        else:
            for d in extra_dirs or ():
                cmd.extend(["--add-dir", str(d)])
        cmd.extend(self.config.extra_args)
        return cmd

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        obj = _extract_json_dict(stdout)
        reply = ""
        cid: str | None = None
        if isinstance(obj, dict):
            reply = _extract_json_value(obj, ("response", "text", "message", "output"))
            cid = _extract_json_value(obj, ("conversation_id", "session_id")) or None
        if not reply:
            reply = (stdout or "").strip()
        return RunnerTurnResult(rc=rc, reply=reply, session_id=cid, raw_stdout=stdout, stderr=stderr)


class ClaudeCodeRunner(AgentRunner):
    runner_type = "claude"
    capabilities = RunnerCapabilities(
        supports_tools=True,
        supports_session_resume=True,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=False,
        transport="cli",
    )

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        binary = self.config.binary or "claude"
        cmd = [binary, "-p", prompt, "--output-format", "json"]
        eff_model = (model_override if model_override is not None else self.config.model) or ""
        if eff_model and eff_model.lower() != "auto":
            cmd.extend(["--model", eff_model])
        if session_id and not read_only:
            cmd.extend(["--resume", str(session_id)])
        eff_mode = (mode_override if mode_override is not None else self.config.mode) or ""
        if read_only:
            cmd.extend(["--permission-mode", "plan", "--disallowedTools", "Bash,Edit,Write,MultiEdit,NotebookEdit"])
        elif eff_mode:
            cmd.extend(["--permission-mode", eff_mode])
        if not read_only:
            for d in extra_dirs or ():
                cmd.extend(["--add-dir", str(d)])
        cmd.extend(self.config.extra_args)
        return cmd

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        obj = _extract_json_dict(stdout)
        reply = ""
        cid: str | None = None
        if isinstance(obj, dict):
            reply = _extract_json_value(obj, ("result", "response", "text", "message"))
            cid = _extract_json_value(obj, ("session_id", "conversation_id")) or None
        if not reply:
            reply = (stdout or "").strip()
        return RunnerTurnResult(rc=rc, reply=reply, session_id=cid, raw_stdout=stdout, stderr=stderr)


class CodexRunner(AgentRunner):
    runner_type = "codex"
    capabilities = RunnerCapabilities(
        supports_tools=True,
        supports_session_resume=True,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=False,
        transport="cli",
    )

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        binary = self.config.binary or "codex"
        eff_model = (model_override if model_override is not None else self.config.model) or ""
        eff_mode = (mode_override if mode_override is not None else self.config.mode) or ""
        if session_id and not read_only:
            cmd = [binary, "exec", "resume", str(session_id), "--json"]
            if eff_model and eff_model.lower() != "auto":
                cmd.extend(["--model", eff_model])
            cmd.extend(self.config.extra_args)
            cmd.append(prompt)
            return cmd
        cmd = [binary, "exec", "--json"]
        if eff_model and eff_model.lower() != "auto":
            cmd.extend(["--model", eff_model])
        sandbox = "read-only" if read_only else (eff_mode or "workspace-write")
        cmd.extend(["--sandbox", sandbox])
        if workspace:
            cmd.extend(["-C", str(Path(workspace).expanduser())])
        cmd.extend(self.config.extra_args)
        cmd.append(prompt)
        return cmd

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        thread_id: str | None = None
        messages: list[str] = []
        for raw_ln in (stdout or "").splitlines():
            ln = raw_ln.strip()
            if not (ln.startswith("{") and ln.endswith("}")):
                continue
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if not thread_id:
                tid = _extract_json_value(ev, ("thread_id", "session_id", "conversation_id"))
                if tid:
                    thread_id = tid
            ev_type = str(ev.get("type") or "")
            if ev_type == "item.completed":
                item = ev.get("item")
                if isinstance(item, dict) and item.get("type") in {"agent_message", "message"}:
                    txt = str(item.get("text") or "").strip()
                    if txt:
                        messages.append(txt)
            elif ev_type in {"message", "turn.completed"}:
                txt = _extract_json_value(ev, ("text", "result", "response", "message"))
                if txt:
                    messages.append(txt)
        if messages:
            reply = messages[-1]
        else:
            obj = _extract_json_dict(stdout)
            reply = _extract_json_value(obj, ("result", "response", "text", "message")) if isinstance(obj, dict) else ""
            if not thread_id and isinstance(obj, dict):
                thread_id = _extract_json_value(obj, ("thread_id", "session_id", "conversation_id")) or None
        if not reply:
            reply = (stdout or "").strip()
        return RunnerTurnResult(rc=rc, reply=reply, session_id=thread_id, raw_stdout=stdout, stderr=stderr)


class GeminiCliRunner(AgentRunner):
    runner_type = "gemini"
    capabilities = RunnerCapabilities(
        supports_tools=True,
        supports_session_resume=True,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=False,
        transport="cli",
    )

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        binary = self.config.binary or "gemini"
        cmd = [binary, "-p", prompt, "--output-format", "json"]
        eff_model = (model_override if model_override is not None else self.config.model) or ""
        if eff_model and eff_model.lower() != "auto":
            cmd.extend(["--model", eff_model])
        if session_id and not read_only:
            cmd.extend(["--resume", str(session_id)])
        eff_mode = (mode_override if mode_override is not None else self.config.mode) or ""
        if read_only:
            cmd.extend(["--approval-mode", "plan"])
        elif eff_mode:
            cmd.extend(["--approval-mode", eff_mode])
        cmd.extend(self.config.extra_args)
        return cmd

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        obj = _extract_json_dict(stdout)
        reply = ""
        cid: str | None = None
        if isinstance(obj, dict):
            reply = _extract_json_value(obj, ("response", "result", "text", "message"))
            cid = _extract_json_value(obj, ("session_id", "conversation_id")) or None
        if not reply:
            reply = (stdout or "").strip()
        return RunnerTurnResult(rc=rc, reply=reply, session_id=cid, raw_stdout=stdout, stderr=stderr)


class OpenAICompatRunner(AgentRunner):
    """Zero-CLI OpenAI-compatible HTTP chat/vision runner with local 0600 session memory."""

    runner_type = "openai_compat"
    capabilities = RunnerCapabilities(
        supports_tools=False,
        supports_session_resume=True,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=True,
        transport="http",
    )

    def _session_path(self, session_id: str) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "default"))[:64] or "default"
        return personal_profile.config_dir(self.env) / "runner_sessions" / f"{safe_id}.json"

    def _load_history(self, session_id: str) -> list[dict[str, str]]:
        p = self._session_path(session_id)
        if not p.is_file():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            msgs = data.get("messages") if isinstance(data, dict) else []
            if isinstance(msgs, list):
                return [
                    {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
                    for m in msgs
                    if isinstance(m, dict) and m.get("role") in {"user", "assistant"} and m.get("content")
                ]
        except Exception:
            pass
        return []

    def _save_history(self, session_id: str, messages: list[dict[str, str]]) -> None:
        max_msgs = max(4, int(self.config.max_history_turns) * 2)
        trimmed = messages[-max_msgs:]
        p = self._session_path(session_id)
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(p):
            atomic_write_json(
                p,
                {
                    "session_id": session_id,
                    "updated_at": int(time.time()),
                    "messages": trimmed,
                },
                mode=0o600,
            )

    def _resolve_api_key(self) -> str:
        env_name = self.config.api_key_env or "OPENAI_API_KEY"
        return str(self.env.get(env_name) or "").strip()

    def _endpoint_url(self) -> str:
        base = validate_openai_base_url(
            self.config.base_url,
            allow_insecure_localhost=self.config.allow_insecure_localhost,
        )
        return base if base.endswith("/chat/completions") else f"{base}/chat/completions"

    def _post_chat(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: float,
        opener: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        url = self._endpoint_url()
        api_key = self._resolve_api_key()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        http_open = opener or urllib.request.urlopen
        with http_open(req, timeout=max(5.0, float(timeout_seconds))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("openai_compat 返回非 JSON 对象")
        return data

    @staticmethod
    def _extract_choice_text(data: Mapping[str, Any]) -> str:
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, Mapping):
                msg = first.get("message")
                if isinstance(msg, Mapping):
                    content = msg.get("content")
                    if isinstance(content, str):
                        return content.strip()
                    if isinstance(content, list):
                        parts = [
                            str(p.get("text") or "")
                            for p in content
                            if isinstance(p, Mapping) and p.get("type") == "text"
                        ]
                        return "\n".join(p for p in parts if p).strip()
        return ""

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        obj = _extract_json_dict(stdout)
        if isinstance(obj, dict) and any(k in obj for k in ("response", "conversation_id", "session_id")):
            raw_reply = obj.get("response")
            reply = (
                raw_reply.strip()
                if isinstance(raw_reply, str)
                else _extract_json_value(obj, ("result", "text", "message", "output"))
            )
            cid = _extract_json_value(obj, ("conversation_id", "session_id")) or None
            return RunnerTurnResult(rc=rc, reply=reply, session_id=cid, raw_stdout=stdout, stderr=stderr)
        return RunnerTurnResult(rc=rc, reply=(stdout or "").strip(), session_id=None, raw_stdout=stdout, stderr=stderr)

    def run_turn(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        timeout_seconds: float = 120.0,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
        exec_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> RunnerTurnResult:
        eff_model = (model_override or self.config.model or "gpt-4.1-mini").strip()
        if eff_model.lower() == "auto":
            eff_model = self.config.model or "gpt-4.1-mini"
        sid = None if read_only else (str(session_id).strip() if session_id else f"oai_{uuid.uuid4().hex[:12]}")

        messages: list[dict[str, Any]] = []
        if not read_only:
            sys_prompt = personal_profile.compose_prompt_overlays(
                workspace=workspace,
                env=self.env,
                include_base_docs=True,
                max_file_chars=6000,
            )
            if sys_prompt:
                messages.append({"role": "system", "content": sys_prompt})
            if sid:
                messages.extend(self._load_history(sid))
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": eff_model,
            "messages": messages,
            "temperature": 0.2 if read_only else 0.4,
        }
        try:
            data = self._post_chat(payload, timeout_seconds=timeout_seconds, opener=opener)
            reply = self._extract_choice_text(data)
            if not read_only and sid and reply:
                hist = self._load_history(sid)
                hist.append({"role": "user", "content": prompt})
                hist.append({"role": "assistant", "content": reply})
                self._save_history(sid, hist)
            return RunnerTurnResult(
                rc=0,
                reply=reply,
                session_id=sid,
                raw_stdout=json.dumps({"response": reply, "conversation_id": sid}, ensure_ascii=False),
            )
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            except Exception:
                pass
            qinfo = {"reason": "rate_limit", "http_status": exc.code} if exc.code == 429 else None
            return RunnerTurnResult(rc=1, reply="", session_id=sid, stderr=f"HTTP {exc.code}: {err_body}", quota_info=qinfo)
        except Exception as exc:
            return RunnerTurnResult(rc=1, reply="", session_id=sid, stderr=f"{type(exc).__name__}: {exc}")

    def run_json(
        self,
        prompt: str,
        *,
        image_path: Path | None = None,
        workspace: Path | str | None = None,
        timeout_seconds: int = 35,
        model_override: str | None = None,
        exec_fn: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> dict[str, Any] | None:
        eff_model = (model_override or self.config.model or "gpt-4.1-mini").strip()
        if eff_model.lower() == "auto":
            eff_model = self.config.model or "gpt-4.1-mini"
        user_content: Any = prompt
        if image_path is not None and Path(image_path).is_file():
            raw_bytes = Path(image_path).read_bytes()
            ext = Path(image_path).suffix.lower()
            mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else "image/png"
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            user_content = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]
        base_payload: dict[str, Any] = {
            "model": eff_model,
            "messages": [
                {
                    "role": "system",
                    "content": "只输出一个合法 JSON 对象，不要解释，不要 Markdown 代码块。",
                },
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        try:
            data = self._post_chat(base_payload, timeout_seconds=timeout_seconds, opener=opener)
            return _extract_json_dict(self._extract_choice_text(data))
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                fallback_payload = {k: v for k, v in base_payload.items() if k != "response_format"}
                try:
                    data = self._post_chat(fallback_payload, timeout_seconds=timeout_seconds, opener=opener)
                    return _extract_json_dict(self._extract_choice_text(data))
                except Exception:
                    return None
            return None
        except Exception:
            return None

    def check_health(self) -> dict[str, Any]:
        try:
            url = self._endpoint_url()
        except ValueError as exc:
            return {
                "ok": False,
                "runner_type": self.runner_type,
                "transport": "http",
                "binary": "",
                "model": self.config.model or "gpt-4.1-mini",
                "detail": str(exc),
                "action": "请检查 OPENAI_BASE_URL 或 profile.json -> agent_runner.openai_compat.base_url",
            }
        parsed = urllib.parse.urlsplit(url)
        is_local = (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
        has_key = bool(self._resolve_api_key())
        ok = has_key or is_local
        return {
            "ok": ok,
            "runner_type": self.runner_type,
            "transport": "http",
            "binary": "",
            "model": self.config.model or "gpt-4.1-mini",
            "base_url": self.config.base_url,
            "api_key_env": self.config.api_key_env,
            "detail": "OpenAI-compatible HTTP runner 配置就绪" if ok else f"缺少环境变量 {self.config.api_key_env}",
            "action": "" if ok else f"请设置环境变量 {self.config.api_key_env} 或切换本机 Ollama 地址",
        }


class CustomCliRunner(AgentRunner):
    """Safe argv-list template runner without `shell=True`."""

    runner_type = "custom"
    capabilities = RunnerCapabilities(
        supports_tools=True,
        supports_session_resume=True,
        supports_bwrap_sandbox=False,
        supports_transcript_stats=False,
        supports_vision=False,
        transport="cli",
    )

    _PLACEHOLDER_RE = re.compile(r"\{(prompt|workspace|model|session_id)\}")

    @classmethod
    def _render_tokens(cls, tokens: Sequence[str], subs: Mapping[str, str]) -> list[str]:
        return [cls._PLACEHOLDER_RE.sub(lambda m: subs[m.group(1)], tok) for tok in tokens]

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
        *,
        workspace: Path | str | None = None,
        extra_dirs: Sequence[Path] | None = None,
        read_only: bool = False,
        model_override: str | None = None,
        mode_override: str | None = None,
    ) -> list[str]:
        if not self.config.argv_template:
            raise ValueError("custom runner 缺少 argv_template（必须是安全的参数数组，不支持 shell 字符串）")
        if self._PLACEHOLDER_RE.search(self.config.argv_template[0]):
            raise ValueError("custom runner 的 argv_template[0] 必须是固定可执行文件路径，禁止使用占位符")
        eff_model = (model_override if model_override is not None else self.config.model) or ""
        subs = {
            "prompt": prompt,
            "workspace": str(Path(workspace).expanduser()) if workspace else str(Path.cwd()),
            "model": eff_model,
            "session_id": str(session_id or ""),
        }
        cmd = self._render_tokens(self.config.argv_template, subs)
        if eff_model and eff_model.lower() != "auto" and self.config.model_args:
            cmd.extend(self._render_tokens(self.config.model_args, subs))
        if session_id and not read_only and self.config.resume_args:
            cmd.extend(self._render_tokens(self.config.resume_args, subs))
        cmd.extend(self.config.extra_args)
        return cmd

    def parse_output(self, stdout: str, stderr: str = "", rc: int = 0) -> RunnerTurnResult:
        if self.config.output_mode != "text":
            obj = _extract_json_dict(stdout)
            if isinstance(obj, dict):
                reply = _extract_json_value(obj, self.config.json_text_keys)
                cid = _extract_json_value(obj, self.config.json_session_keys) or None
                if reply:
                    return RunnerTurnResult(rc=rc, reply=reply, session_id=cid, raw_stdout=stdout, stderr=stderr)
        return RunnerTurnResult(rc=rc, reply=(stdout or "").strip(), session_id=None, raw_stdout=stdout, stderr=stderr)

    def check_health(self) -> dict[str, Any]:
        if not self.config.argv_template:
            return {
                "ok": False,
                "runner_type": self.runner_type,
                "transport": "cli",
                "binary": "",
                "model": self.config.model or "auto",
                "detail": "custom runner 尚未配置 argv_template",
                "action": "请在 ~/.config/legal-advisor/custom/agent_runner.local.json 中配置 custom.argv_template",
            }
        head = self.config.argv_template[0]
        found = _which_binary(head, self.env)
        return {
            "ok": bool(found),
            "runner_type": self.runner_type,
            "transport": "cli",
            "binary": found or head,
            "model": self.config.model or "auto",
            "detail": "custom CLI 就绪" if found else f"未找到自定义可执行文件：{head}",
            "action": "" if found else f"请确认 {head} 已安装并在 PATH 中",
        }


_RUNNER_CLASSES: dict[str, type[AgentRunner]] = {
    "agy": AgyRunner,
    "claude": ClaudeCodeRunner,
    "codex": CodexRunner,
    "gemini": GeminiCliRunner,
    "openai_compat": OpenAICompatRunner,
    "custom": CustomCliRunner,
}


def create_runner(
    config: RunnerConfig | None = None,
    *,
    runner_type: str | None = None,
    binary: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    profile_dir: Path | str | None = None,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> AgentRunner:
    cfg = config or resolve_runner_config(
        runner_type=runner_type,
        binary=binary,
        model=model,
        mode=mode,
        profile_dir=profile_dir,
        workspace=workspace,
        env=env,
    )
    cls = _RUNNER_CLASSES.get(cfg.runner_type)
    if cls is None:
        raise ValueError(f"未知 runner 类型：{cfg.runner_type!r}")
    return cls(cfg, env=env)


def resolve_planner_runner(
    *,
    profile_dir: Path | str | None = None,
    workspace: Path | str | None = None,
    env: Mapping[str, str] = os.environ,
) -> AgentRunner | None:
    """Resolve optional non-agy read-only planner runner for structured JSON tasks.

    Returns `None` when the configured planner is `agy` or `off`, so existing `agy`
    call sites (`ai_service_client.call_agy_cli_json`) keep their exact fast path.
    """
    cfg = resolve_runner_config(profile_dir=profile_dir, workspace=workspace, env=env)
    ptype = cfg.planner_type
    if ptype in {"off", "none", "disabled"}:
        return None
    if ptype == "auto":
        # Only override the built-in agy fast path when a non-agy runner was explicitly configured
        if cfg.source not in {"arg", "env", "profile"} or cfg.runner_type == "agy":
            return None
        ptype = cfg.runner_type
    if ptype == "agy":
        return None
    if ptype not in SUPPORTED_RUNNERS:
        return None
    return create_runner(
        runner_type=ptype,
        model=cfg.planner_model or None,
        profile_dir=profile_dir,
        workspace=workspace,
        env=env,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect and check configured agent runner health")
    ap.add_argument("--runner", default="", help="Override runner type (auto/agy/claude/codex/gemini/openai_compat/custom)")
    ap.add_argument("--model", default="", help="Override model name")
    ap.add_argument("--profile-dir", default="", help="Override personal profile overlay directory")
    ap.add_argument("--check", action="store_true", help="Run non-network runner health check")
    args = ap.parse_args(argv)

    runner = create_runner(
        runner_type=args.runner.strip() or None,
        model=args.model.strip() or None,
        profile_dir=args.profile_dir.strip() or None,
    )
    info = {
        "runner_type": runner.runner_type,
        "source": runner.config.source,
        "capabilities": dataclasses.asdict(runner.capabilities),
        "health": runner.check_health(),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if info["health"]["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
