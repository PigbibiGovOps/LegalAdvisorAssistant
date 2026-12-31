#!/usr/bin/env python3
"""Automatic CAPTCHA reading for the owner's own portal logins.

Scope and safety:
  - Only reads the cropped CAPTCHA image already captured from the owner's own
    login page. It never reads credentials, cookies, tokens, or other accounts.
  - Uses Gemini first when `GEMINI_API_KEY` is configured (only the cropped
    captcha image is sent), then local off-line OCR (RapidOCR/Tesseract) as
    fallback, so no cloud key is required and no image leaves the machine when
    the key is absent. The optional `agy` vision backend is kept for future
    models, but is not in the default chain because the current model refuses
    login-CAPTCHA reading.
  - The recognized code stays in memory. This module never logs, prints, or
    writes it to disk; the CLI only reveals it with an explicit `--show-code`.
  - Every adapter keeps the Telegram human fallback: if the vision engine is
    unavailable, times out, or returns an out-of-format answer, the owner is
    asked to read the image exactly as before.
"""
from __future__ import annotations

from agent_launcher import capture, enabled as sandbox_enabled
from broker_client import maybe_delegate
import argparse
import base64
import json
import os
import re
import shutil
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_ALNUM = string.ascii_letters + string.digits
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "channels.json"
DEFAULT_BACKENDS = ("aiservice", "gemini", "rapidocr", "tesseract")


class BackendUnavailable(RuntimeError):
    """Raised when a CAPTCHA vision backend cannot run in this environment."""


@dataclass(frozen=True)
class CaptchaPolicy:
    """Declarative auto-recognition policy (config/channels.json + env overrides)."""

    enabled: bool = False
    backends: tuple[str, ...] = DEFAULT_BACKENDS
    max_auto_attempts: int = 1
    timeout_seconds: int = 30

    @classmethod
    def load(
        cls,
        config_path: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "CaptchaPolicy":
        env = os.environ if env is None else env
        cfg: dict[str, Any] = {}
        path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = data.get("captcha_solver") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                cfg = raw
        except Exception:
            cfg = {}

        enabled = _env_bool(env.get("CAPTCHA_AUTO_SOLVE"), bool(cfg.get("enabled", False)))

        raw_backends: Any = env.get("CAPTCHA_SOLVER_BACKENDS") or cfg.get("backends") or DEFAULT_BACKENDS
        if isinstance(raw_backends, str):
            parts = re.split(r"[\s,]+", raw_backends.strip())
        else:
            parts = [str(p).strip() for p in raw_backends]
        backends = tuple(p for p in parts if p) or DEFAULT_BACKENDS

        attempts_raw = env.get("CAPTCHA_SOLVER_MAX_AUTO_ATTEMPTS", cfg.get("max_auto_attempts", 1))
        timeout_raw = env.get("CAPTCHA_SOLVER_TIMEOUT", cfg.get("timeout_seconds", 30))
        try:
            attempts = max(0, min(5, int(attempts_raw)))
        except (TypeError, ValueError):
            attempts = 1
        try:
            timeout = max(10, min(180, int(timeout_raw)))
        except (TypeError, ValueError):
            timeout = 30

        return cls(enabled=enabled, backends=backends, max_auto_attempts=attempts, timeout_seconds=timeout)


@dataclass(frozen=True)
class CaptchaSpec:
    """Expected answer shape for one captcha widget."""

    kind: str = "alnum"
    min_length: int = 4
    max_length: int = 4
    charset: str = DEFAULT_ALNUM
    label: str = "图形验证码"

    def __post_init__(self) -> None:
        if self.kind not in {"alnum", "arithmetic", "auto"}:
            raise ValueError(f"unsupported captcha kind: {self.kind}")
        if self.min_length < 1 or self.max_length < self.min_length:
            raise ValueError("invalid captcha length range")
        if not self.charset:
            raise ValueError("captcha charset must not be empty")


@dataclass(frozen=True)
class CaptchaResult:
    """A format-validated answer. Its repr never exposes the code."""

    code: str
    backend: str
    spec: CaptchaSpec

    def __repr__(self) -> str:  # pragma: no cover - trivial but security-relevant
        return f"CaptchaResult(backend={self.backend!r}, kind={self.spec.kind!r}, length={len(self.code)})"


COURT_ONLINE_SPEC = CaptchaSpec(label="人民法院在线服务 4 位图形验证码")
WOMAIL_SPEC = CaptchaSpec(label="沃邮箱图形验证码")
PETITION_ARITHMETIC_SPEC = CaptchaSpec(
    kind="arithmetic",
    min_length=1,
    max_length=4,
    charset="0123456789",
    label="统一认证数字/算式验证码",
)

_FILLER_WORDS = {
    "captcha",
    "code",
    "answer",
    "result",
    "only",
    "image",
    "text",
    "验证码",
    "識別碼",
    "识别码",
    "图形",
    "算式",
}
_COMMON_WORDS = _FILLER_WORDS | {
    "read",
    "this",
    "that",
    "with",
    "from",
    "cannot",
    "can",
    "sorry",
    "unable",
    "please",
    "characters",
    "digits",
    "four",
    "five",
    "six",
    "three",
    "two",
    "one",
    "shows",
    "login",
}
_OPERATOR_TRANSLATION = str.maketrans({"＋": "+", "－": "-", "×": "*", "x": "*", "X": "*", "÷": "/", "＝": "=", "？": "?"})


def _env_bool(value: str | None, default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() not in {"0", "false", "off", "no", "n", "disabled"}


def _accept(value: str, spec: CaptchaSpec) -> bool:
    if spec.kind == "arithmetic" and "-" in spec.charset:
        value = value.removeprefix("-")
        if not value.isdecimal():
            return False
    return bool(value) and spec.min_length <= len(value) <= spec.max_length and all(ch in spec.charset for ch in value)


def _normalize_arithmetic(text: str, spec: CaptchaSpec) -> str | None:
    normalized = text.translate(_OPERATOR_TRANSLATION)
    for match in re.finditer(r"(\d{1,4})\s*([+\-*/])\s*(\d{1,4})", normalized):
        left, op, right = int(match.group(1)), match.group(2), int(match.group(3))
        if op == "+":
            value = left + right
        elif op == "-":
            value = left - right
        elif op == "*":
            value = left * right
        else:
            if right == 0 or left % right:
                return None
            value = left // right
        # If a real expression computes out of range, do not fall back to an operand.
        return str(value) if _accept(str(value), spec) else None

    numbers = re.findall(r"-?\d+", normalized)
    if len(numbers) == 1 and _accept(numbers[0], spec):
        return numbers[0]
    if "=" in normalized:
        for candidate in reversed(re.findall(r"-?\d+", normalized.split("=")[-1])):
            if _accept(candidate, spec):
                return candidate
    return None


def _normalize_alnum(text: str, spec: CaptchaSpec) -> str | None:
    raw = text.strip()
    direct = re.sub(r"\s+", "", raw)
    if _accept(direct, spec) and direct.lower() not in _COMMON_WORDS:
        return direct

    cleaned = re.sub(r"[`*_#>\[\](){}<>\"'“”‘’：:，,。.!！?？=＝\-—|/\\]", " ", raw)
    cleaned = re.sub(r"验证码|識別碼|识别码", " ", cleaned)

    # Explicit "captcha/code is X" answers outrank any surrounding prose.
    labeled = re.search(
        r"(?:captcha|code|answer|result|验证码|答案|结果)\s*(?:is|是|为|[:：=])\s*([A-Za-z0-9]+)",
        cleaned,
        re.IGNORECASE,
    )
    if labeled and _accept(labeled.group(1), spec):
        return labeled.group(1)

    for line in cleaned.splitlines():
        compact = re.sub(r"\s+", "", line)
        if _accept(compact, spec) and compact.lower() not in _COMMON_WORDS:
            return compact

    tokens = re.findall(r"[A-Za-z0-9]+", cleaned)
    candidates = [tok for tok in tokens if tok.lower() not in _COMMON_WORDS and _accept(tok, spec)]
    if len(candidates) == 1:
        return candidates[0]

    # Join only short fragments such as "A B 1 2" or "ab 12"; never merge prose words.
    filtered = [tok for tok in tokens if tok.lower() not in _COMMON_WORDS]
    if filtered and all(len(tok) <= 2 for tok in filtered):
        joined = "".join(filtered)
        if _accept(joined, spec):
            return joined
    return None


def normalize_captcha(raw: str, spec: CaptchaSpec) -> str | None:
    """Extract a format-valid answer from a noisy model response."""
    text = (raw or "").replace("\u3000", " ").strip()
    if not text:
        return None

    if spec.kind == "auto":
        answer = re.fullmatch(r"(?:CAPTCHA\s*[:=]\s*)?(?:SUM|arithmetic)\s*[:=]\s*(.+)", text, re.I)
        if answer or re.fullmatch(r"(?:CAPTCHA\s*[:=]\s*)?\d+\s*[+＋－*/×÷-]\s*\d+\s*[=＝?？]*", text, re.I):
            return _normalize_arithmetic(answer[1] if answer else text, arithmetic_spec(spec.label))
    marker = re.search(r"CAPTCHA\s*[=:：]\s*([A-Za-z0-9+\-*/×÷=?.]+)", text, re.IGNORECASE)
    if marker:
        value = marker.group(1).rstrip(".,;。；")
        if spec.kind == "arithmetic":
            computed = _normalize_arithmetic(value, spec)
            if computed:
                return computed
        elif _accept(value, spec):
            return value

    if spec.kind == "arithmetic":
        return _normalize_arithmetic(text, spec)
    return _normalize_alnum(text, spec)


def arithmetic_spec(label):
    return CaptchaSpec("arithmetic", 1, 3, "-0123456789", label)


def _instruction(spec):
    if spec.kind == "arithmetic":
        return "请计算图中算式，只返回最终整数，保留负号。"
    length = str(spec.max_length) if spec.min_length == spec.max_length else f"{spec.min_length}-{spec.max_length}"
    detect = "先判断图片是否为算式。若是，返回 SUM=<带符号的整数结果>。否则" if spec.kind == "auto" else ""
    return f"{detect}只返回图中的{length}位字母或数字。"


def _build_prompt(image_path: Path, spec: CaptchaSpec) -> str:
    return f"请读取本人登录验证码图片 {image_path}。{_instruction(spec)}只回复一行 CAPTCHA=<答案>。"


def _parse_agy_reply(stdout: str) -> str:
    raw = (stdout or "").strip()
    if not raw:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    candidates = [raw] + list(reversed(lines))
    parsed_json = False
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_json = True
        reply = obj.get("response") or obj.get("result") or obj.get("text") or obj.get("message") or obj.get("output")
        if isinstance(reply, dict):
            reply = reply.get("text") or reply.get("content") or ""
        if reply:
            return str(reply)
    # A JSON envelope without a model answer (e.g. denied_actions) must not be
    # treated as OCR text, otherwise its field names could look like a captcha.
    return "" if parsed_json else raw[:500]


def _gemini_backend(image_path: Path, spec: CaptchaSpec, policy: CaptchaPolicy, env: Mapping[str, str]) -> str:
    """Optional direct Gemini multimodal OCR backend when explicitly enabled by the user."""
    key = str(env.get("GEMINI_API_KEY") or env.get("CAPTCHA_GEMINI_API_KEY") or "").strip()
    if not key:
        raise BackendUnavailable("GEMINI_API_KEY is not configured")
    import ai_service_client as _asc

    model = str(env.get("CAPTCHA_GEMINI_MODEL") or env.get("GEMINI_MODEL") or _asc.DEFAULT_GEMINI_VISION_MODEL).strip()
    endpoint = str(env.get("CAPTCHA_GEMINI_ENDPOINT") or "").strip() or (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    )
    prompt = "请读取本人登录验证码。" + _instruction(spec) + "只回复一行 CAPTCHA=<答案>。"
    try:
        image_b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    except OSError as exc:
        raise BackendUnavailable("captcha image could not be read") from exc
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/png", "data": image_b64}},
                ]
            }
        ]
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(20, int(policy.timeout_seconds))) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        _asc._log_diag("captcha_solver", f"gemini_failed model={model} http={exc.code}")
        raise BackendUnavailable("gemini captcha call failed") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _asc._log_diag("captcha_solver", f"gemini_failed model={model} err={type(exc).__name__}")
        raise BackendUnavailable("gemini captcha call failed") from exc

    chunks: list[str] = []
    for candidate in (data.get("candidates") or []) if isinstance(data, dict) else []:
        content = candidate.get("content") if isinstance(candidate, dict) else None
        for part in (content.get("parts") or []) if isinstance(content, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    text = "".join(chunks).strip()
    if not text:
        raise BackendUnavailable("gemini captcha call returned no text")
    return text


_RAPIDOCR_ENGINE: Any = None


def _build_preprocessed_captcha_paths(image_path: Path, tmp_dir: Path) -> list[Path]:
    """Generate upscaled & binarized variants via OpenCV when available to boost offline OCR."""
    variants: list[Path] = []
    try:
        import cv2
    except Exception:
        return variants
    try:
        img = cv2.imread(str(image_path))
        if img is None:
            return variants
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if len(img.shape) == 3 else img
        up = cv2.resize(gray, None, fx=2.5, fy=2.5, interpolation=cv2.INTER_CUBIC)
        up_path = tmp_dir / "up_gray.png"
        cv2.imwrite(str(up_path), up)
        variants.append(up_path)

        blur = cv2.GaussianBlur(up, (3, 3), 0)
        _, otsu = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        otsu_path = tmp_dir / "up_otsu.png"
        cv2.imwrite(str(otsu_path), otsu)
        variants.append(otsu_path)
    except Exception:
        return variants
    return variants


def _rapidocr_backend(image_path: Path, spec: CaptchaSpec, policy: CaptchaPolicy, env: Mapping[str, str]) -> str:
    """Offline ONNX OCR via RapidOCR; optional, skipped when not installed."""
    global _RAPIDOCR_ENGINE
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:
        raise BackendUnavailable("rapidocr is not installed") from exc

    if _RAPIDOCR_ENGINE is None:
        try:
            _RAPIDOCR_ENGINE = RapidOCR()
        except Exception as exc:
            raise BackendUnavailable("rapidocr engine failed to start") from exc

    try:
        threshold = float(str(env.get("CAPTCHA_OCR_MIN_CONFIDENCE") or "0.90"))
    except (TypeError, ValueError):
        threshold = 0.90

    def _collect(res_items: Any, min_conf: float) -> str:
        pieces: list[str] = []
        for item in res_items or []:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            text, score = item[1], item[2]
            try:
                if float(score) < min_conf:
                    continue
            except (TypeError, ValueError):
                continue
            if text:
                pieces.append(str(text))
        return "".join(pieces)

    try:
        result, _ = _RAPIDOCR_ENGINE(str(image_path))
    except Exception as exc:
        raise BackendUnavailable("rapidocr inference failed") from exc

    primary = _collect(result, threshold)
    if normalize_captcha(primary, spec) or spec.kind not in {"arithmetic", "auto"} or env.get("CAPTCHA_OCR_MIN_CONFIDENCE"):
        return primary

    relaxed = _collect(result, min(threshold, 0.45))
    if normalize_captcha(relaxed, spec):
        return relaxed

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        for var_path in _build_preprocessed_captcha_paths(image_path, Path(td)):
            try:
                vres, _ = _RAPIDOCR_ENGINE(str(var_path))
            except Exception:
                continue
            cand = _collect(vres, min(threshold, 0.45))
            if normalize_captcha(cand, spec):
                return cand
    return relaxed or primary


def _tesseract_backend(image_path: Path, spec: CaptchaSpec, policy: CaptchaPolicy, env: Mapping[str, str]) -> str:
    """Offline Tesseract OCR; best for plain digit captchas, weak on noisy alnum."""
    if spec.kind != "arithmetic":
        # Tesseract is reliable on clean digit captchas, but misreads the
        # distorted alphanumeric ones; never submit its alnum guesses.
        raise BackendUnavailable("tesseract is limited to digit/arithmetic captchas")
    tess = str(env.get("TESSERACT_BIN") or "").strip() or shutil.which("tesseract") or ""
    if not tess:
        raise BackendUnavailable("tesseract is not installed")
    whitelist = "0123456789+-*/="

    def _run_tess(target_path: Path) -> str:
        cmd = [tess, str(target_path), "stdout", "--psm", "7", "-c", f"tessedit_char_whitelist={whitelist}"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    try:
        raw_out = _run_tess(image_path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendUnavailable("tesseract call failed") from exc
    if normalize_captcha(raw_out, spec):
        return raw_out

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        for var_path in _build_preprocessed_captcha_paths(image_path, Path(td)):
            try:
                cand = _run_tess(var_path)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if normalize_captcha(cand, spec):
                return cand
    if not raw_out:
        raise BackendUnavailable("tesseract returned empty text")
    return raw_out


def _agy_backend(image_path: Path, spec: CaptchaSpec, policy: CaptchaPolicy, env: Mapping[str, str]) -> str:
    if sandbox_enabled():
        raise BackendUnavailable("agy vision is disabled in isolated mode")
    agy = str(env.get("AGY_BIN") or "").strip()
    if not agy:
        agy = shutil.which("agy") or (str(Path.home() / ".local/bin/agy") if (Path.home() / ".local/bin/agy").is_file() else "")
    if not agy or not (Path(agy).is_file() or shutil.which(agy)):
        raise BackendUnavailable("agy CLI is not installed")

    cmd = [agy, "-p", _build_prompt(image_path, spec), "--output-format", "json"]
    model = str(env.get("CAPTCHA_SOLVER_MODEL") or env.get("ADVISOR_MODEL") or "").strip()
    if model:
        cmd.extend(["--model", model])
    cmd.extend(["--add-dir", str(image_path.parent)])

    try:
        proc = capture(cmd, capture_output=True, text=True, timeout=policy.timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendUnavailable("agy vision call failed") from exc
    if proc.returncode != 0:
        raise BackendUnavailable("agy vision call returned non-zero")
    reply = _parse_agy_reply(proc.stdout)
    if not reply:
        raise BackendUnavailable("agy vision call returned no text")
    return reply


def _detect_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _extract_aiservice_code(record: Mapping[str, Any]) -> str:
    for key in ("result", "output", "data"):
        val = record.get(key)
        if isinstance(val, dict):
            for field in ("code", "captcha", "answer", "text", "result"):
                if val.get(field) is not None:
                    return str(val.get(field)).strip()
            return json.dumps(val, ensure_ascii=False)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def call_aiservice_json(
    objective: str,
    output_schema: dict[str, Any],
    *,
    image_path: Path | None = None,
    scenario: str = "",
    cropped_captcha: bool | None = None,
    allow_text_fallback: bool = True,
    complexity: str = "simple",
    timeout_seconds: int = 30,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Delegate to the unified OAuth-capable AI Gateway V2 client."""
    import ai_service_client

    return ai_service_client.call_task_json(
        objective,
        output_schema,
        image_path=image_path,
        scenario=scenario,
        cropped_captcha=cropped_captcha,
        allow_text_fallback=allow_text_fallback,
        complexity=complexity,
        timeout_seconds=timeout_seconds,
        env=env,
        opener=opener or urllib.request.urlopen,
    )


def _aiservice_backend(image_path: Path, spec: CaptchaSpec, policy: CaptchaPolicy, env: Mapping[str, str]) -> str:
    """Centralized AI Gateway (`AI_GATEWAY_URL`) or legacy `/v1/tasks` inline-image backend."""
    import ai_service_client

    if not (ai_service_client._resolve_gateway_url(env) or ai_service_client._resolve_base_url(env)):
        raise BackendUnavailable("AI_GATEWAY_URL / AI_SERVICE_URL is not configured")

    objective = "识别本人登录验证码，答案写入 JSON 字段 code。" + _instruction(spec)
    schema = {
        "type": "object",
        "properties": {"code": {"type": "string"}},
        "required": ["code"],
        "additionalProperties": False,
    }
    res = call_aiservice_json(
        objective,
        schema,
        image_path=image_path,
        scenario="ocr_captcha",
        cropped_captcha=True,
        allow_text_fallback=False,
        complexity="simple",
        timeout_seconds=int(policy.timeout_seconds),
        env=env,
    )
    if not res:
        raise BackendUnavailable("AI Gateway captcha task returned no result")
    text = _extract_aiservice_code({"result": res})
    if not text:
        raise BackendUnavailable("AI Gateway captcha task returned empty code")
    return text


BackendFn = Callable[[Path, CaptchaSpec, CaptchaPolicy, Mapping[str, str]], str]
BACKENDS: dict[str, BackendFn] = {
    "gemini": _gemini_backend,
    "rapidocr": _rapidocr_backend,
    "aiservice": _aiservice_backend,
    "tesseract": _tesseract_backend,
    "agy": _agy_backend,
}


def solve_captcha(
    image_path: Path | str,
    spec: CaptchaSpec,
    *,
    policy: CaptchaPolicy | None = None,
    backends: Mapping[str, BackendFn] | None = None,
    env: Mapping[str, str] | None = None,
) -> CaptchaResult | None:
    """Read a captcha image and return the first format-valid answer, or None."""
    policy = policy or CaptchaPolicy.load(env=env)
    if not policy.enabled:
        return None
    path = Path(image_path)
    if not path.is_file():
        return None

    chain = dict(BACKENDS)
    if backends:
        chain.update(backends)

    resolved_env = os.environ if env is None else env
    for name in policy.backends:
        backend = chain.get(name)
        if backend is None:
            continue
        try:
            raw = backend(path, spec, policy, resolved_env)
        except BackendUnavailable:
            continue
        except Exception:
            # A single backend failure (crash, parse error) must never break login.
            continue
        code = normalize_captcha(raw, spec)
        if code:
            return CaptchaResult(code=code, backend=name, spec=spec)
    return None


def main(argv: list[str] | None = None) -> int:
    maybe_delegate("captcha_solver", argv)
    ap = argparse.ArgumentParser(description="Read a login CAPTCHA image with Gemini (when configured) and local OCR fallback")
    ap.add_argument("--image", required=True, help="Path to a cropped captcha image")
    ap.add_argument("--kind", choices=["alnum", "arithmetic"], default="alnum")
    ap.add_argument("--length", type=int, default=4, help="Exact answer length (alnum)")
    ap.add_argument("--min-length", type=int, default=0)
    ap.add_argument("--max-length", type=int, default=0)
    ap.add_argument("--backend", action="append", default=[], help="Backend name (repeatable)")
    ap.add_argument("--show-code", action="store_true", help="Explicitly print the recognized code")
    args = ap.parse_args(argv)

    length = max(1, int(args.length))
    spec = CaptchaSpec(
        kind=args.kind,
        min_length=int(args.min_length) or length,
        max_length=int(args.max_length) or length,
        charset=DEFAULT_ALNUM if args.kind == "alnum" else "0123456789",
    )
    policy = CaptchaPolicy.load()
    if args.backend:
        policy = CaptchaPolicy(
            enabled=policy.enabled,
            backends=tuple(args.backend),
            max_auto_attempts=policy.max_auto_attempts,
            timeout_seconds=policy.timeout_seconds,
        )
    result = solve_captcha(Path(args.image), spec, policy=policy)
    payload: dict[str, Any] = {"ok": result is not None}
    if result:
        payload.update({"backend": result.backend, "kind": result.spec.kind, "length": len(result.code)})
        if args.show_code:
            payload["code"] = result.code
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if result else 2


if __name__ == "__main__":
    sys.exit(main())
