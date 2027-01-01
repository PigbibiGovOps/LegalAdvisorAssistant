#!/usr/bin/env python3
"""Offline unit tests for pluggable agent runners (`scripts/agent_runners.py` & `scripts/telegram_bot_bridge.py`)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import agent_runners as ar  # noqa: E402
import personal_profile as pp  # noqa: E402
import telegram_bot_bridge as tbb  # noqa: E402


results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}" + (f" :: {detail}" if detail and not ok else ""))


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def _make_fake_bin(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def run_tests() -> None:
    with tempfile.TemporaryDirectory(prefix="test-agent-runners-") as tmp:
        tmp_path = Path(tmp)
        empty_cfg = tmp_path / "cfg_empty"
        empty_bin = tmp_path / "bin_empty"
        empty_bin.mkdir()

        # AR-01: Auto-detect prefers agy -> claude -> codex -> gemini -> openai_compat -> agy fallback
        bin_agy = tmp_path / "bin_agy"
        bin_agy.mkdir()
        _make_fake_bin(bin_agy, "agy")
        _make_fake_bin(bin_agy, "claude")
        with patch.object(ar, "_which_binary", side_effect=lambda name, env=None: str(bin_agy / name) if (bin_agy / name).is_file() else ""):
            detected_agy = ar.detect_available_runner(env={"PATH": str(bin_agy)})
        check("AR-01a auto-detect 优先选择 agy（保持向后兼容）", detected_agy == "agy", f"got={detected_agy}")

        bin_claude = tmp_path / "bin_claude"
        bin_claude.mkdir()
        _make_fake_bin(bin_claude, "claude")
        _make_fake_bin(bin_claude, "codex")
        with patch.object(ar, "_which_binary", side_effect=lambda name, env=None: str(bin_claude / name) if (bin_claude / name).is_file() else ""):
            detected_claude = ar.detect_available_runner(env={"PATH": str(bin_claude)})
        check("AR-01b 无 agy 时 auto-detect 优先 claude", detected_claude == "claude", f"got={detected_claude}")

        bin_codex = tmp_path / "bin_codex"
        bin_codex.mkdir()
        _make_fake_bin(bin_codex, "codex")
        with patch.object(ar, "_which_binary", side_effect=lambda name, env=None: str(bin_codex / name) if (bin_codex / name).is_file() else ""):
            detected_codex = ar.detect_available_runner(env={"PATH": str(bin_codex)})
        check("AR-01c 仅有 codex 时 auto-detect 返回 codex", detected_codex == "codex", f"got={detected_codex}")

        bin_gemini = tmp_path / "bin_gemini"
        bin_gemini.mkdir()
        _make_fake_bin(bin_gemini, "gemini")
        with patch.object(ar, "_which_binary", side_effect=lambda name, env=None: str(bin_gemini / name) if (bin_gemini / name).is_file() else ""):
            detected_gemini = ar.detect_available_runner(env={"PATH": str(bin_gemini)})
        check("AR-01d 仅有 gemini 时 auto-detect 返回 gemini", detected_gemini == "gemini", f"got={detected_gemini}")

        with patch.object(ar, "_which_binary", return_value=""):
            detected_oai = ar.detect_available_runner(env={"OPENAI_API_KEY": "sk-test-placeholder"})
            detected_fallback = ar.detect_available_runner(env={})
        check(
            "AR-01e 无 CLI 有 OPENAI_API_KEY 时自动选 openai_compat，全空时回落 agy",
            detected_oai == "openai_compat" and detected_fallback == "agy",
            f"oai={detected_oai} fb={detected_fallback}",
        )

        # AR-02: Precedence arg > env > profile.json > auto
        prof_dir = tmp_path / "custom_prec"
        prof_dir.mkdir(parents=True)
        (prof_dir / "profile.json").write_text(
            json.dumps({"agent_runner": {"type": "gemini", "model": "gemini-2.5-pro"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        base_env = {"ADVISOR_CONFIG_DIR": str(empty_cfg), "LEGAL_ADVISOR_PROFILE_DIR": str(prof_dir)}
        cfg_prof = ar.resolve_runner_config(env=base_env)
        cfg_env = ar.resolve_runner_config(env={**base_env, "ADVISOR_AGENT_RUNNER": "codex", "ADVISOR_MODEL": "o3"})
        cfg_arg = ar.resolve_runner_config(
            runner_type="claude",
            model="sonnet",
            env={**base_env, "ADVISOR_AGENT_RUNNER": "codex"},
        )
        check(
            "AR-02 配置优先级 arg > env > profile.json 生效",
            cfg_prof.runner_type == "gemini"
            and cfg_prof.source == "profile"
            and cfg_env.runner_type == "codex"
            and cfg_env.model == "o3"
            and cfg_env.source == "env"
            and cfg_arg.runner_type == "claude"
            and cfg_arg.model == "sonnet"
            and cfg_arg.source == "arg",
            f"prof={cfg_prof} env={cfg_env} arg={cfg_arg}",
        )

        # AR-03: AgyRunner command & read_only hardening
        agy_runner = ar.create_runner(runner_type="agy", binary="/usr/local/bin/agy", model="test-m", mode="agent", env=base_env)
        cmd_agy = agy_runner.build_command("hello", session_id="conv-1", extra_dirs=[Path("/tmp/cases")])
        cmd_agy_ro = agy_runner.build_command("plan", session_id="conv-1", read_only=True)
        parsed_agy = agy_runner.parse_output(json.dumps({"response": "收到", "conversation_id": "conv-2"}))
        check(
            "AR-03 AgyRunner 命令构建、read_only 权限禁用与 JSON 解析",
            cmd_agy[:4] == ["/usr/local/bin/agy", "-p", "hello", "--output-format"]
            and "--conversation" in cmd_agy
            and "--add-dir" in cmd_agy
            and "--disable-slash-commands" in cmd_agy_ro
            and "--conversation" not in cmd_agy_ro
            and "--settings" in cmd_agy_ro
            and parsed_agy.reply == "收到"
            and parsed_agy.session_id == "conv-2",
            f"cmd={cmd_agy} ro={cmd_agy_ro} parsed={parsed_agy}",
        )

        # AR-04: ClaudeCodeRunner command & parse_output
        claude_runner = ar.create_runner(runner_type="claude", binary="/usr/local/bin/claude", model="claude-sonnet", env=base_env)
        cmd_cl = claude_runner.build_command("起草说明", session_id="sess-cl", extra_dirs=[Path("/tmp/cases")])
        cmd_cl_ro = claude_runner.build_command("只读分析", session_id="sess-cl", read_only=True)
        parsed_cl = claude_runner.parse_output(json.dumps({"result": "已完成分析", "session_id": "sess-cl-2"}))
        check(
            "AR-04 ClaudeCodeRunner 参数构造、read_only 禁写工具与输出解析",
            "--resume" in cmd_cl
            and "sess-cl" in cmd_cl
            and "--add-dir" in cmd_cl
            and "--permission-mode" in cmd_cl_ro
            and "plan" in cmd_cl_ro
            and "--disallowedTools" in cmd_cl_ro
            and "--resume" not in cmd_cl_ro
            and parsed_cl.reply == "已完成分析"
            and parsed_cl.session_id == "sess-cl-2",
            f"cmd={cmd_cl} ro={cmd_cl_ro} parsed={parsed_cl}",
        )

        # AR-05: CodexRunner new exec, exec resume, and JSONL stream parsing
        codex_runner = ar.create_runner(runner_type="codex", binary="/usr/local/bin/codex", model="gpt-5-codex", env=base_env)
        cmd_cx = codex_runner.build_command("核查案件", workspace=tmp_path)
        cmd_cx_ro = codex_runner.build_command("只读规划", read_only=True, workspace=tmp_path)
        cmd_cx_res = codex_runner.build_command("继续", session_id="thr_001")
        jsonl_out = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_999"}),
                json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "最终答复正文"}}),
            ]
        )
        parsed_cx = codex_runner.parse_output(jsonl_out)
        check(
            "AR-05 CodexRunner exec/resume 命令与 JSONL item.completed 解析",
            cmd_cx[:3] == ["/usr/local/bin/codex", "exec", "--json"]
            and "workspace-write" in cmd_cx
            and "read-only" in cmd_cx_ro
            and cmd_cx_res[:5] == ["/usr/local/bin/codex", "exec", "resume", "thr_001", "--json"]
            and parsed_cx.reply == "最终答复正文"
            and parsed_cx.session_id == "thr_999",
            f"cx={cmd_cx} res={cmd_cx_res} parsed={parsed_cx}",
        )

        # AR-06: GeminiCliRunner command & parse_output
        gem_runner = ar.create_runner(runner_type="gemini", binary="/usr/local/bin/gemini", model="gemini-2.5-pro", env=base_env)
        cmd_gm = gem_runner.build_command("分析要点", session_id="g-1")
        cmd_gm_ro = gem_runner.build_command("分析要点", session_id="g-1", read_only=True)
        parsed_gm = gem_runner.parse_output(json.dumps({"response": "要点如下", "session_id": "g-2"}))
        check(
            "AR-06 GeminiCliRunner 命令构建、read_only approval-mode 与解析",
            "--resume" in cmd_gm
            and "--approval-mode" in cmd_gm_ro
            and "plan" in cmd_gm_ro
            and "--resume" not in cmd_gm_ro
            and parsed_gm.reply == "要点如下"
            and parsed_gm.session_id == "g-2",
            f"gm={cmd_gm} ro={cmd_gm_ro} parsed={parsed_gm}",
        )

        # AR-07: CustomCliRunner single-pass substitution + fixed argv[0] + no shell=True
        custom_prof = tmp_path / "custom_cli_prof"
        custom_prof.mkdir()
        (custom_prof / "agent_runner.local.json").write_text(
            json.dumps(
                {
                    "type": "custom",
                    "custom": {
                        "argv_template": ["/usr/bin/my-agent", "--ws", "{workspace}", "--prompt", "{prompt}"],
                        "model_args": ["--model", "{model}"],
                        "resume_args": ["--sid", "{session_id}"],
                        "output_mode": "auto",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cust_runner = ar.create_runner(profile_dir=custom_prof, model="custom-v1", env={"ADVISOR_CONFIG_DIR": str(empty_cfg)})
        prompt_with_braces = "用户输入包含 {workspace} 和 {session_id} 原文"
        cmd_cust = cust_runner.build_command(prompt_with_braces, session_id="cs-1", workspace=tmp_path)
        bad_cfg = ar.RunnerConfig(runner_type="custom", argv_template=("{prompt}", "--flag"))
        bad_rejected = False
        try:
            ar.CustomCliRunner(bad_cfg).build_command("hi")
        except ValueError:
            bad_rejected = True
        check(
            "AR-07 CustomCliRunner 单趟安全替换（不二次展开用户 prompt 中的占位符）且禁止 argv[0] 占位符",
            cmd_cust[0] == "/usr/bin/my-agent"
            and cmd_cust[2] == str(tmp_path)
            and cmd_cust[4] == prompt_with_braces
            and cmd_cust[-4:] == ["--model", "custom-v1", "--sid", "cs-1"]
            and bad_rejected,
            f"cmd={cmd_cust} bad_rejected={bad_rejected}",
        )

        # AR-08: Base AgentRunner.run_json returns None when image_path is given to non-vision CLI runner
        dummy_img = tmp_path / "page.png"
        dummy_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        called_exec = False

        def _should_not_run(cmd, cwd):
            nonlocal called_exec
            called_exec = True
            return (0, '{"ok": true}', "")

        no_vis = claude_runner.run_json("识图任务", image_path=dummy_img, exec_fn=_should_not_run)
        text_ok = claude_runner.run_json("文本规划", exec_fn=lambda cmd, cwd: (0, json.dumps({"result": '{"action":"click"}'}), ""))
        check(
            "AR-08 非视觉 CLI runner 在传入 image_path 时返回 None 以便回退视觉网关，纯文本则正常返回 JSON",
            no_vis is None and not called_exec and text_ok == {"action": "click"},
            f"no_vis={no_vis} called={called_exec} text_ok={text_ok}",
        )

        # AR-09: OpenAICompatRunner URL validation (HTTPS required, localhost opt-in, reject creds)
        url_ok = ar.validate_openai_base_url("https://api.example.com/v1/") == "https://api.example.com/v1"
        url_local_ok = ar.validate_openai_base_url("http://127.0.0.1:11434/v1", allow_insecure_localhost=True) == "http://127.0.0.1:11434/v1"
        url_rejects = []
        for bad_u, allow_loc in [
            ("http://api.example.com/v1", True),
            ("http://127.0.0.1:11434/v1", False),
            ("https://user:pass@api.example.com/v1", False),
        ]:
            try:
                ar.validate_openai_base_url(bad_u, allow_insecure_localhost=allow_loc)
                url_rejects.append(False)
            except ValueError:
                url_rejects.append(True)
        check(
            "AR-09 OpenAICompatRunner URL 校验（强制 HTTPS、仅显式开启允许本机 HTTP、禁内嵌凭据）",
            url_ok and url_local_ok and all(url_rejects),
            f"ok={url_ok} loc={url_local_ok} rejects={url_rejects}",
        )

        # AR-10: OpenAICompatRunner run_turn session persistence (0600 + max_history_turns) & run_json 400 fallback + image data-URI
        oai_cfg_dir = tmp_path / "oai_cfg"
        oai_env = {
            "ADVISOR_CONFIG_DIR": str(oai_cfg_dir),
            "OPENAI_BASE_URL": "https://llm.example.invalid/v1",
            "OPENAI_API_KEY": "sk-unit-test-only",
            "OPENAI_MODEL": "gpt-4.1-mini",
        }
        oai_runner = ar.create_runner(runner_type="openai_compat", env=oai_env)
        oai_runner.config = ar.dataclasses.replace(oai_runner.config, max_history_turns=2)
        seen_payloads: list[dict] = []

        def _fake_open_turn(req, timeout=30):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            return _FakeHttpResponse({"choices": [{"message": {"content": f"回复#{len(seen_payloads)}"}}]})

        r1 = oai_runner.run_turn("第一轮", session_id="s_hist", workspace=tmp_path, opener=_fake_open_turn)
        r2 = oai_runner.run_turn("第二轮", session_id="s_hist", workspace=tmp_path, opener=_fake_open_turn)
        r3 = oai_runner.run_turn("第三轮", session_id="s_hist", workspace=tmp_path, opener=_fake_open_turn)
        sess_file = oai_cfg_dir / "runner_sessions" / "s_hist.json"
        saved_hist = json.loads(sess_file.read_text(encoding="utf-8"))["messages"]
        file_mode = os.stat(sess_file).st_mode & 0o777

        json_calls: list[dict] = []

        def _fake_open_json(req, timeout=30):
            body = json.loads(req.data.decode("utf-8"))
            json_calls.append(body)
            if "response_format" in body:
                raise urllib.error.HTTPError(req.full_url, 400, "unsupported", hdrs=None, fp=io.BytesIO(b"bad"))
            return _FakeHttpResponse({"choices": [{"message": {"content": '{"step": "next", "ok": true}'}}]})

        jres = oai_runner.run_json("识别按钮", image_path=dummy_img, opener=_fake_open_json)
        health_oai = oai_runner.check_health()
        check(
            "AR-10 OpenAICompatRunner 会话持久化(0600+裁剪)、视觉 data-URI、HTTP 400 降级与健康检查",
            r1.rc == 0
            and r3.rc == 0
            and len(saved_hist) == 4  # max_history_turns=2 -> 4 messages
            and file_mode == 0o600
            and jres == {"step": "next", "ok": True}
            and len(json_calls) == 2
            and isinstance(json_calls[0]["messages"][1]["content"], list)
            and json_calls[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
            and health_oai["ok"] is True,
            f"hist_len={len(saved_hist)} mode={oct(file_mode)} jres={jres} calls={len(json_calls)} health={health_oai}",
        )

        # AR-11: resolve_planner_runner returns None for agy/off, returns configured non-agy runner otherwise
        with patch.object(ar, "_which_binary", return_value="/usr/local/bin/agy"):
            pl_default_agy = ar.resolve_planner_runner(env={"ADVISOR_CONFIG_DIR": str(empty_cfg)})
        pl_off = ar.resolve_planner_runner(
            env={"ADVISOR_CONFIG_DIR": str(empty_cfg), "ADVISOR_AGENT_RUNNER": "claude", "ADVISOR_PLANNER_RUNNER": "off"}
        )
        pl_claude = ar.resolve_planner_runner(
            env={"ADVISOR_CONFIG_DIR": str(empty_cfg), "ADVISOR_AGENT_RUNNER": "claude"}
        )
        pl_explicit_oai = ar.resolve_planner_runner(
            env={
                "ADVISOR_CONFIG_DIR": str(empty_cfg),
                "ADVISOR_AGENT_RUNNER": "agy",
                "ADVISOR_PLANNER_RUNNER": "openai_compat",
                "OPENAI_BASE_URL": "https://llm.example.invalid/v1",
            }
        )
        check(
            "AR-11 resolve_planner_runner 在 agy/off 时返回 None（保留快速路径），非 agy 时返回对应 runner",
            pl_default_agy is None
            and pl_off is None
            and isinstance(pl_claude, ar.ClaudeCodeRunner)
            and isinstance(pl_explicit_oai, ar.OpenAICompatRunner),
            f"agy={pl_default_agy} off={pl_off} cl={pl_claude} oai={pl_explicit_oai}",
        )

        # AR-12: telegram_bot_bridge._extract_wrapper_flags parses all documented CLI flags
        flags12, rest12 = tbb._extract_wrapper_flags(
            [
                "--runner",
                "claude",
                "--profile-dir=/tmp/my-prof",
                "--workspace",
                "/tmp/ws",
                "--model=o4-mini",
                "--mode",
                "agent",
                "--runner=codex",
                "--extra",
                "1",
            ]
        )
        check(
            "AR-12 telegram_bot_bridge 参数提取正确分离 --runner/--profile-dir/--model/--workspace/--mode 并透传其余参数",
            flags12["runner"] == "codex"
            and flags12["profile_dir"] == "/tmp/my-prof"
            and flags12["workspace"] == "/tmp/ws"
            and flags12["model"] == "o4-mini"
            and flags12["mode"] == "agent"
            and rest12 == ["--extra", "1"],
            f"flags={flags12} rest={rest12}",
        )

        # AR-13: End-to-end wiring — telegram_agy_bridge uses ClaudeCodeRunner + injects SOUL.local.md overlay
        import telegram_agy_bridge as br  # noqa: PLC0415

        ws13 = tmp_path / "ws_13"
        ws13.mkdir()
        prof13 = tmp_path / "prof_13"
        prof13.mkdir()
        (prof13 / "SOUL.local.md").write_text("个人规则：所有结论必须分点列出。", encoding="utf-8")
        captured_cmds: list[list[str]] = []
        sent13: list[tuple[str, str]] = []

        def _fake_claude_exec(cmd, cwd):
            captured_cmds.append(list(cmd))
            return 0, json.dumps({"result": "1. 已按个人规则整理完毕。", "session_id": "cl-sess-77"}, ensure_ascii=False), ""

        env13 = {
            "ADVISOR_AGENT_RUNNER": "claude",
            "ADVISOR_RUNNER_BIN": "/usr/local/bin/claude",
            "LEGAL_ADVISOR_PROFILE_DIR": str(prof13),
            "ADVISOR_CONFIG_DIR": str(tmp_path / "cfg_13"),
        }
        with patch.dict(os.environ, env13, clear=False):
            st13 = br.handle_message_batch(
                messages=[{"chat": {"id": 9001}, "text": "帮我看看案情进展", "message_id": 10}],
                allowed_chat_id="9001",
                state={},
                workspace=ws13,
                agy_bin="/fake/agy",
                model="sonnet",
                mode=None,
                send_text_fn=lambda cid, txt: sent13.append((cid, txt)),
                exec_agy_fn=_fake_claude_exec,
                extra_dirs=[],
            )
        check(
            "AR-13 telegram_agy_bridge 端到端切换 claude runner 并注入 SOUL.local.md 个人覆盖层",
            len(captured_cmds) == 1
            and captured_cmds[0][0] == "/usr/local/bin/claude"
            and "--model" in captured_cmds[0]
            and "个人规则：所有结论必须分点列出。" in captured_cmds[0][2]
            and st13.get("conversation_id") == "cl-sess-77"
            and any("已按个人规则整理完毕" in t for _, t in sent13),
            f"cmds={captured_cmds} state={st13} sent={sent13}",
        )

        # AR-14: End-to-end wiring — ai_service_client.call_unified_json routes non-captcha to planner runner, keeps captcha on gateway
        import ai_service_client as asc  # noqa: PLC0415

        planner_hits: list[str] = []

        def _fake_oai_planner(req, timeout=30):
            planner_hits.append(req.full_url)
            return _FakeHttpResponse({"choices": [{"message": {"content": '{"action": "click", "target": "submit"}'}}]})

        asc_env = {
            "ADVISOR_CONFIG_DIR": str(tmp_path / "cfg_14"),
            "ADVISOR_PLANNER_RUNNER": "openai_compat",
            "OPENAI_BASE_URL": "https://planner.example.invalid/v1",
            "OPENAI_API_KEY": "sk-planner-test",
            "OPENAI_MODEL": "gpt-4.1-mini",
        }
        plan_res = asc.call_unified_json(
            "请规划下一步",
            {"type": "object"},
            scenario="web_agent",
            env=asc_env,
            opener=_fake_oai_planner,
        )
        captcha_hits_before = len(planner_hits)
        with patch.object(asc, "call_task_json", return_value={"code": "1234"}) as mock_gw:
            cap_res = asc.call_unified_json(
                "识别验证码",
                {"type": "object"},
                scenario="ocr_captcha",
                env=asc_env,
                opener=_fake_oai_planner,
            )
        check(
            "AR-14 ai_service_client 非验证码规划走可插拔 planner runner，验证码场景仍强制走网关",
            plan_res == {"action": "click", "target": "submit"}
            and len(planner_hits) == 1
            and captcha_hits_before == 1
            and cap_res == {"code": "1234"}
            and mock_gw.called,
            f"plan={plan_res} hits={planner_hits} cap={cap_res}",
        )

        # AR-15: End-to-end HTTP runner (openai_compat) through telegram_agy_bridge decodes JSON envelope & preserves session across turns
        ws15 = tmp_path / "ws_15"
        ws15.mkdir()
        cfg15 = tmp_path / "cfg_15"
        sent15: list[tuple[str, str]] = []
        oai_payloads15: list[dict] = []

        def _fake_oai_bridge_open(req, timeout=30):
            body = json.loads(req.data.decode("utf-8"))
            oai_payloads15.append(body)
            return _FakeHttpResponse(
                {"choices": [{"message": {"content": f"纯文本答复第{len(oai_payloads15)}轮"}}]}
            )

        env15 = {
            "ADVISOR_AGENT_RUNNER": "openai_compat",
            "ADVISOR_CONFIG_DIR": str(cfg15),
            "OPENAI_BASE_URL": "https://bridge-oai.example.invalid/v1",
            "OPENAI_API_KEY": "sk-bridge-test",
            "OPENAI_MODEL": "gpt-4.1-mini",
        }
        with patch.dict(os.environ, env15, clear=False), patch.object(
            ar.urllib.request, "urlopen", side_effect=_fake_oai_bridge_open
        ):
            st15 = br.handle_message_batch(
                messages=[{"chat": {"id": 9002}, "text": "第一轮案情咨询", "message_id": 21}],
                allowed_chat_id="9002",
                state={},
                workspace=ws15,
                agy_bin="/fake/agy",
                model="gpt-4.1-mini",
                mode=None,
                send_text_fn=lambda cid, txt: sent15.append((cid, txt)),
                extra_dirs=[],
            )
            cid_turn1 = st15.get("conversation_id")
            st15 = br.handle_message_batch(
                messages=[{"chat": {"id": 9002}, "text": "第二轮继续追问", "message_id": 22}],
                allowed_chat_id="9002",
                state=st15,
                workspace=ws15,
                agy_bin="/fake/agy",
                model="gpt-4.1-mini",
                mode=None,
                send_text_fn=lambda cid, txt: sent15.append((cid, txt)),
                extra_dirs=[],
            )
        turn2_roles = [m.get("role") for m in oai_payloads15[1]["messages"]] if len(oai_payloads15) == 2 else []
        check(
            "AR-15 telegram_agy_bridge + OpenAICompatRunner 正确解包回复纯文本（非原始 JSON）并跨轮持久化 conversation_id 与历史",
            len(sent15) == 2
            and sent15[0][1] == "纯文本答复第1轮"
            and sent15[1][1] == "纯文本答复第2轮"
            and not sent15[0][1].lstrip().startswith("{")
            and bool(cid_turn1)
            and st15.get("conversation_id") == cid_turn1
            and "assistant" in turn2_roles,
            f"sent={sent15} cid1={cid_turn1} cid2={st15.get('conversation_id')} roles2={turn2_roles}",
        )

        # AR-16: telegram_bot_bridge.main exports --runner/--profile-dir/--model/--workspace/--mode before bridge.main()
        captured_env16: dict[str, str] = {}
        captured_argv16: list[str] = []

        def _fake_bridge_main() -> int:
            for k in (
                "ADVISOR_AGENT_RUNNER",
                "LEGAL_ADVISOR_PROFILE_DIR",
                "ADVISOR_MODEL",
                "ADVISOR_WORKSPACE",
                "ADVISOR_MODE",
                "ADVISOR_AGY_MODE",
            ):
                captured_env16[k] = os.environ.get(k, "")
            captured_argv16.extend(sys.argv[1:])
            return 0

        with patch.dict(os.environ, {}, clear=False):
            for k in (
                "ADVISOR_AGENT_RUNNER",
                "LEGAL_ADVISOR_PROFILE_DIR",
                "ADVISOR_MODEL",
                "ADVISOR_WORKSPACE",
                "ADVISOR_MODE",
                "ADVISOR_AGY_MODE",
            ):
                os.environ.pop(k, None)
            with patch.object(br, "main", side_effect=_fake_bridge_main):
                rc16 = tbb.main(
                    [
                        "--runner",
                        "codex",
                        "--profile-dir",
                        "/tmp/p16",
                        "--model",
                        "o4-mini",
                        "--workspace",
                        "/tmp/ws16",
                        "--mode",
                        "plan",
                    ]
                )
        check(
            "AR-16 telegram_bot_bridge.main 将 --runner/--profile-dir/--model/--workspace/--mode 导出为环境变量再启动 bridge",
            rc16 == 0
            and captured_env16 == {
                "ADVISOR_AGENT_RUNNER": "codex",
                "LEGAL_ADVISOR_PROFILE_DIR": "/tmp/p16",
                "ADVISOR_MODEL": "o4-mini",
                "ADVISOR_WORKSPACE": "/tmp/ws16",
                "ADVISOR_MODE": "plan",
                "ADVISOR_AGY_MODE": "plan",
            }
            and captured_argv16 == [],
            f"rc={rc16} env={captured_env16} argv={captured_argv16}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nAGENT_RUNNERS SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
