#!/usr/bin/env python3
"""Regression tests for automatic CAPTCHA reading and its human fallback."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import captcha_solver as cs  # noqa: E402
import channel_adapters as ca  # noqa: E402


class _FakeChallengeStore:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.codes: list[str] = []

    def create_challenge(self, *, channel: str, kind: str = "captcha", ttl_seconds: int = 300, initial_status: str = "WAITING_USER_CODE"):
        rec = {"challenge_id": f"chl_{len(self.created)}", "channel": channel, "kind": kind}
        self.created.append(rec)
        return rec

    def wait_for_code(self, challenge_id: str, *, timeout_seconds: float = 300.0) -> str:
        self.codes.append(challenge_id)
        return "WXYZ"


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    # 1. Noisy model answers are reduced to the exact captcha characters.
    check(
        "CAP-1 图形验证码噪声清洗（Markdown/前后说明/空格）",
        cs.normalize_captcha("The CAPTCHA is **AB12**.", cs.COURT_ONLINE_SPEC) == "AB12"
        and cs.normalize_captcha("A B 1 2", cs.COURT_ONLINE_SPEC) == "AB12"
        and cs.normalize_captcha("验证码：g7mD", cs.WOMAIL_SPEC) == "g7mD",
        str(cs.normalize_captcha("The CAPTCHA is **AB12**.", cs.COURT_ONLINE_SPEC)),
    )

    # 2. Out-of-format answers are rejected so the caller can fall back to the human.
    check(
        "CAP-2 非4位或非字母数字答案拒绝采用",
        cs.normalize_captcha("AB1", cs.COURT_ONLINE_SPEC) is None
        and cs.normalize_captcha("AB12345", cs.COURT_ONLINE_SPEC) is None
        and cs.normalize_captcha("其实没有识别出来", cs.COURT_ONLINE_SPEC) is None,
        "",
    )

    # 3. Arithmetic captcha is computed, not copied as an expression.
    check(
        "CAP-3 算式验证码自动计算（含全角符号与等号）",
        cs.normalize_captcha("7 + 8 = ?", cs.PETITION_ARITHMETIC_SPEC) == "15"
        and cs.normalize_captcha("8×3", cs.PETITION_ARITHMETIC_SPEC) == "24"
        and cs.normalize_captcha("结果是 15", cs.PETITION_ARITHMETIC_SPEC) == "15"
        and cs.normalize_captcha("7758", cs.PETITION_ARITHMETIC_SPEC) == "7758",
        str(cs.normalize_captcha("7 + 8 = ?", cs.PETITION_ARITHMETIC_SPEC)),
    )

    # 4. Ambiguous arithmetic text without a computable expression is not guessed.
    check(
        "CAP-4 无法确定的算式不猜答案",
        cs.normalize_captcha("7 和 8", cs.PETITION_ARITHMETIC_SPEC) is None,
        "",
    )

    # 4b. Refusal prose must never be mistaken for a 4-letter captcha.
    check(
        "CAP-4b 模型拒答/说明性英文不被误当成验证码",
        cs.normalize_captcha("I cannot read this image", cs.COURT_ONLINE_SPEC) is None
        and cs.normalize_captcha("Sorry, unable to read the text", cs.COURT_ONLINE_SPEC) is None
        and cs.normalize_captcha("The image shows 4 letters", cs.COURT_ONLINE_SPEC) is None,
        "",
    )

    check(
        "CAP-4d 负数或除不尽算式不拿操作数冒充答案",
        cs.normalize_captcha("3-8", cs.PETITION_ARITHMETIC_SPEC) is None
        and cs.normalize_captcha("7/2", cs.PETITION_ARITHMETIC_SPEC) is None,
        "",
    )

    # 4c. The explicit CAPTCHA=<code> contract is parsed first.
    check(
        "CAP-4c 严格CAPTCHA=格式直接取答案",
        cs.normalize_captcha("CAPTCHA=AB12", cs.COURT_ONLINE_SPEC) == "AB12"
        and cs.normalize_captcha("CAPTCHA: 15", cs.PETITION_ARITHMETIC_SPEC) == "15",
        "",
    )

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        image = tmp / "captcha.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        env = {
            "AGY_BIN": str(tmp / "agy-fake"),
            "ADVISOR_MODEL": "gemini-4-neon-high",
        }

        # 5. Backend chain skips malformed output and accepts the next valid backend.
        def bad_backend(path, spec, policy, environ):
            return "not a captcha"

        def good_backend(path, spec, policy, environ):
            return "Answer: 9KD2"

        policy = cs.CaptchaPolicy(enabled=True, backends=("bad", "good"), max_auto_attempts=2)
        result = cs.solve_captcha(
            image,
            cs.COURT_ONLINE_SPEC,
            policy=policy,
            backends={"bad": bad_backend, "good": good_backend},
        )
        check(
            "CAP-5 多后端链跳过无效结果并采用首个合法识码",
            result is not None and result.code == "9KD2" and result.backend == "good",
            repr(result),
        )

        # 6. Solving never echoes the code to stdout (no accidental log leakage).
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cs.solve_captcha(
                image,
                cs.COURT_ONLINE_SPEC,
                policy=policy,
                backends={"only": good_backend},
            )
        check("CAP-6 识码过程不向stdout打印验证码", "9KD2" not in buf.getvalue(), buf.getvalue())

        # 7. Disabled policy hard-stops automatic recognition.
        off = cs.CaptchaPolicy(enabled=False, backends=("only",))
        check(
            "CAP-7 CAPTCHA_AUTO_SOLVE=off时完全关闭自动识码",
            cs.solve_captcha(image, cs.COURT_ONLINE_SPEC, policy=off, backends={"only": good_backend}) is None,
            "",
        )

        # 8. agy command carries the image path, add-dir and model, and parses JSON output.
        agy = tmp / "agy-fake"
        agy.write_text("#!/bin/sh\n", encoding="utf-8")
        agy.chmod(0o755)
        captured: dict[str, list[str]] = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"response": "**M7Q2**"}), stderr="")

        with mock.patch.object(cs.subprocess, "run", side_effect=fake_run):
            agy_result = cs.solve_captcha(
                image,
                cs.COURT_ONLINE_SPEC,
                policy=cs.CaptchaPolicy(enabled=True, backends=("agy",)),
                env=env,
            )
        cmd = captured.get("cmd", [])
        check(
            "CAP-8 agy视觉后端命令含图片路径/add-dir/模型并能解析JSON",
            agy_result is not None
            and agy_result.code == "M7Q2"
            and "--output-format" in cmd
            and "--add-dir" in cmd
            and "gemini-4-neon-high" in cmd
            and str(image) in " ".join(cmd),
            str([c for c in cmd if c.startswith("--")]),
        )

        # 9. Missing agy binary degrades cleanly instead of raising.
        missing_env = {"AGY_BIN": str(tmp / "does-not-exist")}
        check(
            "CAP-9 agy缺失时静默降级返回None",
            cs.solve_captcha(image, cs.COURT_ONLINE_SPEC, policy=cs.CaptchaPolicy(enabled=True, backends=("agy",)), env=missing_env) is None,
            "",
        )

        # 9a. Local OCR backends: Tesseract only handles digits; RapidOCR honors confidence.
        try:
            cs._tesseract_backend(image, cs.COURT_ONLINE_SPEC, cs.CaptchaPolicy(), env)
        except cs.BackendUnavailable:
            tess_skipped = True
        else:
            tess_skipped = False
        with mock.patch.object(cs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="7758\n", stderr="")):
            tess_digits = cs._tesseract_backend(image, cs.PETITION_ARITHMETIC_SPEC, cs.CaptchaPolicy(), {"TESSERACT_BIN": str(agy)})
        check(
            "CAP-9a 本地Tesseract只接数字码且能读出4位数字",
            tess_skipped and tess_digits.strip() == "7758",
            f"skipped={tess_skipped} digits={tess_digits!r}",
        )

        class _FakeEngine:
            def __call__(self, path):
                return [[[[0, 0], [1, 1]], "03a1", 0.98], [[[0, 0], [1, 1]], "junk", 0.40]], None

        fake_module = type("FakeRapid", (), {"RapidOCR": lambda: _FakeEngine()})
        cs._RAPIDOCR_ENGINE = None
        with mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": fake_module}):
            rapid_text = cs._rapidocr_backend(image, cs.COURT_ONLINE_SPEC, cs.CaptchaPolicy(), {"CAPTCHA_OCR_MIN_CONFIDENCE": "0.90"})
        cs._RAPIDOCR_ENGINE = None
        check(
            "CAP-9c RapidOCR按置信度阈值过滤低分噪声",
            rapid_text == "03a1",
            rapid_text,
        )

        # 9d. Gemini backend reuses the hotline/medical GEMINI_API_KEY via header, never URL.
        captured_gemini: dict[str, object] = {}

        class _FakeGeminiResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "candidates": [{"content": {"parts": [{"text": "CAPTCHA=AB12"}]}}]
                }).encode("utf-8")

        def fake_gemini_urlopen(request, timeout=0):
            captured_gemini["request"] = request
            captured_gemini["timeout"] = timeout
            return _FakeGeminiResponse()

        with mock.patch.object(cs.urllib.request, "urlopen", side_effect=fake_gemini_urlopen):
            gemini_text = cs._gemini_backend(
                image,
                cs.COURT_ONLINE_SPEC,
                cs.CaptchaPolicy(timeout_seconds=30),
                {"GEMINI_API_KEY": "synthetic-key", "CAPTCHA_GEMINI_MODEL": "gemini-3.5-flash-lite"},
            )
        req = captured_gemini.get("request")
        headers = {k.lower(): v for k, v in (req.header_items() if req is not None else [])}
        check(
            "CAP-9d Gemini后端用请求头携带密钥并解析CAPTCHA=结果",
            gemini_text == "CAPTCHA=AB12"
            and headers.get("x-goog-api-key") == "synthetic-key"
            and "synthetic-key" not in str(req.full_url),
            f"headers_ok={headers.get('x-goog-api-key') == 'synthetic-key'}",
        )
        try:
            cs._gemini_backend(image, cs.COURT_ONLINE_SPEC, cs.CaptchaPolicy(), {})
        except cs.BackendUnavailable:
            gemini_missing_key = True
        else:
            gemini_missing_key = False
        check("CAP-9e 未配置Gemini密钥时安全跳过", gemini_missing_key, "")

        # 9f. AI Gateway V2 backend submits inline image material and polls until completed.
        ai_calls: list[tuple[str, str]] = []

        class _FakeJsonResp:
            def __init__(self, payload: dict):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

        def fake_aiservice_urlopen(request, timeout=0):
            ai_calls.append((request.get_method(), str(request.full_url)))
            if request.get_method() == "POST":
                body = json.loads(request.data.decode("utf-8"))
                assert body["mode"] == "api"
                assert body["materials"][0]["type"] == "image"
                assert body["materials"][0]["mime_type"] == "image/png"
                return _FakeJsonResp({"id": "tsk_123", "status": "queued"})
            return _FakeJsonResp({"id": "tsk_123", "status": "completed", "result": {"code": "K9M2"}})

        with mock.patch.object(cs.urllib.request, "urlopen", side_effect=fake_aiservice_urlopen), mock.patch.object(
            cs.time, "sleep", return_value=None
        ):
            ai_res = cs.solve_captcha(
                image,
                cs.COURT_ONLINE_SPEC,
                policy=cs.CaptchaPolicy(enabled=True, backends=("gemini", "aiservice")),
                env={
                    "AI_SERVICE_URL": "https://ai.example.test",
                    "AI_SERVICE_TOKEN": "tok-synthetic",
                    "AI_SERVICE_CAPTCHA_SCENARIO": "captcha-vision",
                },
            )
        check(
            "CAP-9f AI Gateway后端支持提交inline图片并轮询获取结果",
            ai_res is not None
            and ai_res.backend == "aiservice"
            and ai_res.code == "K9M2"
            and ai_calls == [
                ("POST", "https://ai.example.test/v1/tasks"),
                ("GET", "https://ai.example.test/v1/tasks/tsk_123"),
            ],
            f"res={ai_res!r} calls={ai_calls!r}",
        )
        try:
            cs._aiservice_backend(image, cs.COURT_ONLINE_SPEC, cs.CaptchaPolicy(), {})
        except cs.BackendUnavailable:
            ai_missing_cfg = True
        else:
            ai_missing_cfg = False
        check("CAP-9g 未配置AI_SERVICE时安全跳过", ai_missing_cfg, "")

        # 9h. OAuth refresh-token auto-rotation persists rotated refresh token and reuses cached access token.
        import ai_service_client as asc

        oauth_file = tmp / "ai_oauth.json"
        oauth_calls: list[tuple[str, str]] = []

        def fake_oauth_open(request, timeout=0):
            oauth_calls.append((request.get_method(), str(request.full_url)))
            if str(request.full_url).endswith("/oauth/token"):
                return _FakeJsonResp({"access_token": "acc-fresh-1", "refresh_token": "ref-rotated-2", "expires_in": 3600})
            return _FakeJsonResp({"id": "tsk_oauth", "status": "completed", "result": {"code": "Z8Q4"}})

        oauth_env = {
            "AI_SERVICE_URL": "https://ai.example.test",
            "AI_SERVICE_CLIENT_ID": "cli-example",
            "AI_SERVICE_REFRESH_TOKEN": "ref-initial-1",
            "AI_SERVICE_OAUTH_PATH": str(oauth_file),
            "AI_SERVICE_VISION_SCENARIO": "vision-fast",
        }
        r1 = asc.call_task_json("read", {"type": "object"}, image_path=image, env=oauth_env, opener=fake_oauth_open)
        r2 = asc.call_task_json("read", {"type": "object"}, image_path=image, env=oauth_env, opener=fake_oauth_open)
        persisted = json.loads(oauth_file.read_text(encoding="utf-8"))
        check(
            "CAP-9h OAuth自动刷新轮转refresh_token并在有效期内复用access_token",
            r1 == {"code": "Z8Q4"}
            and r2 == {"code": "Z8Q4"}
            and persisted.get("refresh_token") == "ref-rotated-2"
            and oauth_calls.count(("POST", "https://ai.example.test/oauth/token")) == 1
            and oauth_calls.count(("POST", "https://ai.example.test/v1/tasks")) == 2,
            f"calls={oauth_calls}",
        )

        # 9i. Centralized AI Gateway (`AI_GATEWAY_URL` /v1/chat/completions) handles vision + strict json_schema.
        gw_seen: dict[str, object] = {}

        def fake_gw_open(request, timeout=0):
            gw_seen["url"] = str(request.full_url)
            gw_seen["body"] = json.loads(request.data.decode("utf-8"))
            return _FakeJsonResp({"choices": [{"message": {"content": "{\"code\": \"Q4W8\"}"}, "finish_reason": "stop"}]})

        with mock.patch.object(cs.urllib.request, "urlopen", side_effect=fake_gw_open):
            gw_res = cs.solve_captcha(
                image,
                cs.COURT_ONLINE_SPEC,
                policy=cs.CaptchaPolicy(enabled=True, backends=("aiservice",)),
                env={"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "gw-tok"},
            )
        gw_body = gw_seen.get("body") if isinstance(gw_seen.get("body"), dict) else {}
        check(
            "CAP-9i 中央统一AI Gateway通过/v1/chat/completions(vision+json_schema)一步识码",
            gw_res is not None
            and gw_res.backend == "aiservice"
            and gw_res.code == "Q4W8"
            and gw_seen.get("url") == "https://gw.example.test/v1/chat/completions"
            and gw_body.get("model") == "vision"
            and (gw_body.get("response_format") or {}).get("type") == "json_schema",
            f"url={gw_seen.get('url')} model={gw_body.get('model')} code={getattr(gw_res, 'code', None)}",
        )

        # 9j. AI_GATEWAY_SECRET mints a 1h JWT via /v1/token/machine and reuses the cached JWT on subsequent calls.
        gw_cache = tmp / "gw_tok.json"
        gw_seq: list[str] = []

        def fake_machine_gw(request, timeout=0):
            url_s = str(request.full_url)
            gw_seq.append(url_s)
            if url_s.endswith("/v1/token/machine"):
                return _FakeJsonResp({"token": "jwt-1h-synthetic", "expires_at": "2099-01-01T00:00:00Z"})
            return _FakeJsonResp({"choices": [{"message": {"content": "{\"code\": \"R5T6\"}"}, "finish_reason": "stop"}]})

        m_env = {
            "AI_GATEWAY_URL": "https://gw.example.test",
            "AI_GATEWAY_SECRET": "s" * 40,
            "AI_GATEWAY_TOKEN_CACHE_PATH": str(gw_cache),
        }
        m1 = asc.call_task_json("read", {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"], "additionalProperties": False}, image_path=image, scenario="ocr_captcha", env=m_env, opener=fake_machine_gw)
        m2 = asc.call_task_json("read", {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"], "additionalProperties": False}, image_path=image, scenario="ocr_captcha", env=m_env, opener=fake_machine_gw)
        check(
            "CAP-9j AI_GATEWAY_SECRET通过/v1/token/machine换1小时JWT并缓存复用",
            m1 == {"code": "R5T6"}
            and m2 == {"code": "R5T6"}
            and gw_seq == [
                "https://gw.example.test/v1/token/machine",
                "https://gw.example.test/v1/chat/completions",
                "https://gw.example.test/v1/chat/completions",
            ],
            f"seq={gw_seq}",
        )

        # 9k. Free captcha channel routing, 403 policy_denied fallback to vision, and full-page crop guard.
        import io as _io9k
        import struct as _struct9k
        import slider_solver as _slider9k

        def _make_png_stub(w: int, h: int) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + _struct9k.pack(">I", 13) + b"IHDR" + _struct9k.pack(">II", w, h) + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"

        class _HeaderJsonResp(_FakeJsonResp):
            def __init__(self, payload: dict, hdrs: dict[str, str]):
                super().__init__(payload)
                self.headers = hdrs

        cropped_png = tmp / "captcha_crop.png"
        cropped_png.write_bytes(_make_png_stub(120, 40))
        fullpage_png = tmp / "screen_1280.png"
        fullpage_png.write_bytes(_make_png_stub(1280, 720))

        models_free: list[str] = []
        models_403: list[str] = []
        models_full: list[str] = []
        models_slider_uncropped: list[str] = []
        agy_invocations_9k: list[object] = []

        def _opener_free(request, timeout=0):
            url_s = str(request.full_url)
            if url_s.endswith("/v1/quota"):
                return _HeaderJsonResp({"monthly_budget_remaining_usd": 0.25, "sufficient": True}, {})
            body = json.loads(request.data.decode("utf-8"))
            models_free.append(body.get("model", ""))
            return _HeaderJsonResp(
                {"choices": [{"message": {"content": '{"code":"M7K2"}'}}], "gateway": {"vendor": "free_ocr"}},
                {"x-gateway-vendor": "free_ocr", "x-gateway-model": "captcha-free"},
            )

        def _opener_403(request, timeout=0):
            body = json.loads(request.data.decode("utf-8"))
            m_name = body.get("model", "")
            models_403.append(m_name)
            if m_name == "captcha":
                raise cs.urllib.error.HTTPError(
                    str(request.full_url),
                    403,
                    "Forbidden",
                    {},
                    _io9k.BytesIO(b'{"error":{"type":"policy_denied"}}'),
                )
            return _HeaderJsonResp(
                {"choices": [{"message": {"content": '{"code":"V9P4"}'}}], "gateway": {"vendor": "gemini"}},
                {"x-gateway-vendor": "gemini", "x-gateway-model": "gemini-vision"},
            )

        def _opener_full(target_list: list[str], answer_json: str):
            def _op(request, timeout=0):
                body = json.loads(request.data.decode("utf-8"))
                target_list.append(body.get("model", ""))
                return _HeaderJsonResp(
                    {"choices": [{"message": {"content": answer_json}}]},
                    {"x-gateway-vendor": "gemini"},
                )

            return _op

        gw_env_9k = {
            "AI_GATEWAY_URL": "https://gw.example.test",
            "AI_GATEWAY_TOKEN": "gw-tok-9k",
            "AI_AGY_PLANNER": "force",
            "AGY_BIN": "/usr/local/bin/agy",
        }
        with mock.patch("agent_launcher.run", side_effect=lambda *a, **k: agy_invocations_9k.append(a) or (0, "", "")):
            with mock.patch.object(cs.urllib.request, "urlopen", side_effect=_opener_free):
                res_free = cs.solve_captcha(cropped_png, cs.COURT_ONLINE_SPEC, policy=cs.CaptchaPolicy(enabled=True, backends=("aiservice",)), env=gw_env_9k)
                meta_free = asc.get_last_gateway_meta()
            with mock.patch.object(cs.urllib.request, "urlopen", side_effect=_opener_403):
                res_403 = cs.solve_captcha(cropped_png, cs.COURT_ONLINE_SPEC, policy=cs.CaptchaPolicy(enabled=True, backends=("aiservice",)), env=gw_env_9k)
                meta_403 = asc.get_last_gateway_meta()
            with mock.patch.object(cs.urllib.request, "urlopen", side_effect=_opener_full(models_full, '{"code":"F8N3"}')):
                res_full = cs.solve_captcha(fullpage_png, cs.COURT_ONLINE_SPEC, policy=cs.CaptchaPolicy(enabled=True, backends=("aiservice",)), env=gw_env_9k)
            ratio_uncropped = _slider9k._ask_ratio(
                cropped_png,
                policy=_slider9k.SliderPolicy(),
                env=gw_env_9k,
                opener=_opener_full(models_slider_uncropped, '{"drag_ratio": 0.42}'),
                cropped=False,
            )

        check(
            "CAP-9k 验证码优先走captcha免费通道、403 policy_denied退回vision、整页/未裁剪图禁发captcha且始终不走agy",
            res_free is not None
            and res_free.code == "M7K2"
            and models_free == ["captcha"]
            and meta_free.get("vendor") == "free_ocr"
            and res_403 is not None
            and res_403.code == "V9P4"
            and models_403 == ["captcha", "vision"]
            and meta_403.get("vendor") == "gemini"
            and res_full is not None
            and res_full.code == "F8N3"
            and models_full == ["vision"]
            and ratio_uncropped == 0.42
            and models_slider_uncropped == ["vision"]
            and not agy_invocations_9k,
            f"free={models_free}/{meta_free} f403={models_403}/{meta_403} full={models_full} slider={models_slider_uncropped} agy={agy_invocations_9k}",
        )

        # 9b. A denied_actions JSON envelope must not leak field names as a fake code.
        def denied_run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({"denied_actions": [{"action": "read_file", "display_name": "Read"}]}),
                stderr="",
            )

        with mock.patch.object(cs.subprocess, "run", side_effect=denied_run):
            denied_result = cs.solve_captcha(
                image,
                cs.COURT_ONLINE_SPEC,
                policy=cs.CaptchaPolicy(enabled=True, backends=("agy",)),
                env=env,
            )
        check("CAP-9b 权限拒绝JSON不被误解析成验证码", denied_result is None, repr(denied_result))

        # 10. Default config keeps auto-solving off; when explicitly opted in, auto path skips Telegram challenge.
        default_disabled = cs.CaptchaPolicy.load(env={}).enabled is False
        store = _FakeChallengeStore()
        photos: list[tuple[Path, str]] = []
        with mock.patch.object(cs, "solve_captcha", return_value=cs.CaptchaResult("AB12", "agy", cs.COURT_ONLINE_SPEC)):
            code, auto = ca.resolve_captcha_code(
                challenges=store,
                image_path=image,
                spec=cs.COURT_ONLINE_SPEC,
                channel="court_online",
                attempt=1,
                first_caption="first",
                retry_caption="retry",
                notify_photo_fn=lambda p, c: photos.append((p, c)),
                policy=cs.CaptchaPolicy(enabled=True),
            )
        check(
            "CAP-10 自动识码默认关闭，显式开启且成功时不打扰委托人（无挑战单、无照片）",
            default_disabled and code == "AB12" and auto is True and not store.created and not photos,
            f"default_disabled={default_disabled} auto={auto} challenges={len(store.created)} photos={len(photos)}",
        )

        # 11. Failed auto recognition falls back to the existing Telegram human flow.
        store2 = _FakeChallengeStore()
        photos2: list[tuple[Path, str]] = []
        with mock.patch.object(cs, "solve_captcha", return_value=None):
            code2, auto2 = ca.resolve_captcha_code(
                challenges=store2,
                image_path=image,
                spec=cs.COURT_ONLINE_SPEC,
                channel="court_online",
                attempt=1,
                first_caption="first-caption",
                retry_caption="retry-caption",
                notify_photo_fn=lambda p, c: photos2.append((p, c)),
            )
        check(
            "CAP-11 识码失败自动回落Telegram人工过码",
            code2 == "WXYZ"
            and auto2 is False
            and len(store2.created) == 1
            and len(photos2) == 1
            and photos2[0][1] == "first-caption",
            f"code={code2} auto={auto2}",
        )

        # 12. Auto attempts are bounded; later attempts go straight to the human.
        store3 = _FakeChallengeStore()
        policy = cs.CaptchaPolicy(enabled=True, backends=("agy",), max_auto_attempts=1)
        with mock.patch.object(cs, "solve_captcha", return_value=None) as mocked:
            ca.resolve_captcha_code(
                challenges=store3,
                image_path=image,
                spec=cs.COURT_ONLINE_SPEC,
                channel="court_online",
                attempt=2,
                first_caption="first",
                retry_caption="retry",
                notify_photo_fn=lambda p, c: None,
                policy=policy,
            )
        check(
            "CAP-12 超过自动识码次数上限后不再调用视觉引擎",
            mocked.call_count == 0 and len(store3.created) == 1,
            f"calls={mocked.call_count}",
        )

        # 13. Result repr and config policy never carry secrets in plain sight.
        check(
            "CAP-13 识码结果repr不泄露验证码明文",
            "AB12" not in repr(cs.CaptchaResult("AB12", "agy", cs.COURT_ONLINE_SPEC)),
            repr(cs.CaptchaResult("AB12", "agy", cs.COURT_ONLINE_SPEC)),
        )

        cfg = tmp / "channels.json"
        cfg.write_text(json.dumps({"captcha_solver": {"enabled": True, "backends": ["agy"], "max_auto_attempts": 3, "timeout_seconds": 30}}), encoding="utf-8")
        loaded = cs.CaptchaPolicy.load(config_path=cfg, env={})
        disabled = cs.CaptchaPolicy.load(config_path=cfg, env={"CAPTCHA_AUTO_SOLVE": "0"})
        check(
            "CAP-14 声明式策略可配置且环境变量可关闭/覆盖",
            loaded.backends == ("agy",)
            and loaded.max_auto_attempts == 3
            and loaded.timeout_seconds == 30
            and disabled.enabled is False
            and cs.CaptchaPolicy.load(env={"CAPTCHA_SOLVER_BACKENDS": "agy, tesseract"}).backends == ("agy", "tesseract")
            and cs.CaptchaPolicy.load(config_path=tmp / "missing.json", env={}).backends
            == ("aiservice", "gemini", "rapidocr", "tesseract"),
            f"{loaded} disabled={disabled.enabled}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nCAPTCHA_SOLVER SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
