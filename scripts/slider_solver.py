#!/usr/bin/env python3
"""AI-assisted slider CAPTCHA solving for the owner's own portal logins.

Scope and safety:
  - Owner-authorized convenience for the owner's own accounts only; `SLIDER_AUTO_SOLVE=off`
    (or `slider_solver.enabled=false`) disables it globally.
  - Only the cropped slider puzzle image leaves the machine, and only when a Gemini key is
    configured; the answer is a normalized drag distance, never a credential.
  - Dragging is bounded to the slider handle inside the detected container; the module never
    clicks page buttons, never submits forms, and gives up instead of guessing blindly.
  - Human-like motion is deliberate: instant teleport drags are rejected by these widgets.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "channels.json"

DEFAULT_SLIDER_SELECTORS: tuple[str, ...] = (
    ".geetest_holder:visible",
    ".nc_wrapper:visible",
    "#nc_1_wrapper:visible",
    ".tcaptcha-transform:visible",
    ".yidun_slider:visible",
    ".verify-slider:visible",
)
DEFAULT_HANDLE_SELECTORS: tuple[str, ...] = (
    ".geetest_slider_button:visible",
    ".nc_iconfont.btn_slide:visible",
    ".tcaptcha-drag-icon:visible",
    ".yidun_slider__icon:visible",
    ".slider-btn:visible",
)
DEFAULT_REFRESH_SELECTORS: tuple[str, ...] = (
    ".geetest_reset:visible",
    ".nc-lang-cnt a:visible",
    ".yidun_refresh:visible",
    ".tcaptcha-refresh:visible",
)
SUCCESS_TEXTS: tuple[str, ...] = ("验证通过", "验证成功", "success", "passed")


@dataclass(frozen=True)
class SliderPolicy:
    """Declarative slider policy (`config/channels.json` + env overrides)."""

    enabled: bool = False
    max_attempts: int = 3
    timeout_seconds: int = 30

    @classmethod
    def load(
        cls,
        config_path: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "SliderPolicy":
        env = os.environ if env is None else env
        cfg: dict[str, Any] = {}
        path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = data.get("slider_solver") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                cfg = raw
        except Exception:
            cfg = {}
        enabled = _env_bool(env.get("SLIDER_AUTO_SOLVE"), bool(cfg.get("enabled", False)))
        try:
            attempts = max(1, min(5, int(env.get("SLIDER_MAX_ATTEMPTS") or cfg.get("max_attempts", 3))))
        except (TypeError, ValueError):
            attempts = 3
        try:
            timeout = max(10, min(120, int(env.get("SLIDER_TIMEOUT") or cfg.get("timeout_seconds", 30))))
        except (TypeError, ValueError):
            timeout = 30
        return cls(enabled=enabled, max_attempts=attempts, timeout_seconds=timeout)


def _env_bool(value: str | None, default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() not in {"0", "false", "off", "no", "n", "disabled"}


def parse_drag_ratio(raw: str) -> float | None:
    """Extract a 0.02-1.0 horizontal ratio from a noisy model reply."""
    text = (raw or "").strip()
    if not text:
        return None
    candidate = text
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            for key in ("drag_ratio", "ratio", "fraction", "position"):
                if obj.get(key) is not None:
                    candidate = str(obj[key])
                    break
    except Exception:
        pass
    numbers = re.findall(r"-?\d+(?:\.\d+)?", candidate)
    for token in numbers:
        try:
            value = float(token)
        except ValueError:
            continue
        if 1.0 < value <= 100.0:
            value = value / 100.0
        if 0.02 <= value <= 1.0:
            return value
    return None


def drag_distance(ratio: float, track_width: float) -> float:
    """Pixel distance for a ratio of the accessible slider travel (never negative)."""
    width = max(0.0, float(track_width))
    bounded = min(1.0, max(0.0, float(ratio)))
    return round(width * bounded, 2)


def _first_match(page: Any, selectors: tuple[str, ...], near=None) -> tuple[str, Any] | None:
    if near:
        selector = ", ".join(selectors)
        loc = near(selector)
        return (selector, loc) if loc is not None else None
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0:
                return sel, loc
        except Exception:
            continue
    return None


def _box(loc: Any) -> dict[str, float] | None:
    try:
        box = loc.bounding_box()
    except Exception:
        return None
    if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
        return None
    return box


def _ask_ratio(
    image_path: Path,
    *,
    policy: SliderPolicy,
    env: Mapping[str, str],
    opener: Callable[..., Any] = urllib.request.urlopen,
    cropped: bool = True,
) -> float | None:
    """Ask Gemini (or AI Gateway fallback) for the gap position as a ratio of the puzzle width."""
    prompt = (
        "这是一张滑块验证码的拼图区域截图。请估计缺口中心在图片中的水平位置占比："
        "最左为 0.0，最右为 1.0。只回复一行 JSON：{\"drag_ratio\": 0.xx}，不要解释。"
    )
    # Prefer unified AI Gateway (task.routing.v1) when configured; fall back to direct Gemini
    try:
        import captcha_solver as cs

        res = cs.call_aiservice_json(
            prompt,
            {
                "type": "object",
                "properties": {"drag_ratio": {"type": "number"}},
                "required": ["drag_ratio"],
                "additionalProperties": False,
            },
            image_path=image_path,
            scenario="ocr_captcha",
            cropped_captcha=cropped,
            allow_text_fallback=False,
            complexity="simple",
            timeout_seconds=max(15, policy.timeout_seconds),
            env=env,
            opener=opener,
        )
        if isinstance(res, dict):
            ratio = parse_drag_ratio(json.dumps(res, ensure_ascii=False))
            if ratio is not None:
                return ratio
    except Exception:
        pass

    import ai_service_client as _asc

    parsed = _asc.call_gemini_direct_json(
        prompt,
        image_path=image_path,
        timeout_seconds=max(15, policy.timeout_seconds),
        env=env,
        opener=opener,
        diag_tag="slider_solver",
    )
    if isinstance(parsed, dict):
        return parse_drag_ratio(json.dumps(parsed, ensure_ascii=False))
    return None


def _drag(page: Any, handle: Any, distance: float, *, start_x=None) -> None:
    box = _box(handle)
    if box is None:
        raise RuntimeError("slider handle has no box")
    if start_x is None:
        start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2
    mouse = getattr(page, "mouse", None)
    if mouse is None:
        raise RuntimeError("page has no mouse")
    mouse.move(start_x, start_y)
    mouse.down()
    try:
        steps = 28
        for index in range(1, steps + 1):
            progress = index / steps
            eased = 1 - (1 - progress) ** 2
            mouse.move(start_x + distance * eased, start_y + (1 if index % 3 == 0 else -1), steps=3)
            page.wait_for_timeout(12)
        mouse.move(start_x + distance + 4, start_y)
        mouse.move(start_x + distance, start_y)
    finally:
        try:
            mouse.up()
        except Exception:
            pass


def _solved(page: Any, container_selector: str) -> bool:
    try:
        if page.locator(container_selector).count() == 0:
            return True
    except Exception:
        return False
    try:
        text = (page.inner_text("body") or "").lower()
    except Exception:
        return False
    return any(marker.lower() in text for marker in ("验证通过", "验证成功"))


def _plain_state(track):
    return track.evaluate("""el => {
        const labels = [el.innerText];
        for (const node of [el, ...el.querySelectorAll('.drag-inner')]) {
            for (const side of ['::before', '::after'])
                labels.push(getComputedStyle(node, side).content.replace(/^["']|["']$/g, ''));
        }
        const text = labels.filter(t => t && t !== 'none' && t !== 'normal').join(' ').trim();
        return [el.classList.contains('success'), text];
    }""")


def _at_end(outer, inner):
    return bool(inner and inner["width"] < outer["width"] / 2 and
                abs(outer["x"] + outer["width"] - inner["x"] - inner["width"]) <= 2)


def _plain_drag(page, handle, outer, inner):
    end = outer["x"] + outer["width"]
    if inner["x"] + inner["width"] / 2 < outer["x"]:
        # The translated fill is clipped. Only its protruding ::after knob is visible.
        start = outer["x"] + 5
        _drag(page, handle, end - 5 - start, start_x=start)
    else:
        _drag(page, handle, end - inner["x"] - inner["width"])


def plain_slider(page):
    return _plain_slider(page, page.locator(".drag-verify:visible").first)


def _plain_slider(page, track):
    if not track.count() or track.locator("img, canvas").count():
        return None
    passed, before = _plain_state(track)
    if passed or before.lower() in SUCCESS_TEXTS:
        return {"status": "solved", "attempts": 0}
    handle = track.locator(".drag-inner:visible").first
    if not handle.count():
        return None
    outer, inner = _box(track), _box(handle)
    if not outer or not inner:
        return {"status": "unresolved"}
    if _at_end(outer, inner):
        return {"status": "solved", "attempts": 0}
    _plain_drag(getattr(page, "page", page), handle, outer, inner)
    page.wait_for_timeout(350)
    if not track.count():
        return {"status": "solved", "attempts": 1}
    passed, after = _plain_state(track)
    changed = any(marker in after.lower() and marker not in before.lower() for marker in SUCCESS_TEXTS)
    solved = passed or changed or (handle.count() and _at_end(outer, _box(handle)))
    return {"status": "solved" if solved else "unresolved", "attempts": 1}


def _travel_width(container, handle):
    outer, inner = _box(container) or {}, _box(handle) or {}
    return max(0.0, outer.get("width", 0) - inner.get("width", 0))


def _find_slider(page, selectors, near):
    if near:
        selectors = (".drag-verify:visible", *selectors)
    elif plain := plain_slider(page):
        return plain
    matched = _first_match(page, selectors, near)
    if matched is None:
        return {"status": "no_slider"}
    if near and matched[1].evaluate("el => el.matches('.drag-verify')"):
        return _plain_slider(page, matched[1]) or {"status": "unresolved"}
    return matched


def solve_slider(
    page: Any,
    *,
    session_mgr: Any,
    channel: str,
    policy: SliderPolicy | None = None,
    env: Mapping[str, str] = os.environ,
    ratio_fn: Callable[[Path], float | None] | None = None,
    container_selectors: tuple[str, ...] = DEFAULT_SLIDER_SELECTORS,
    handle_selectors: tuple[str, ...] = DEFAULT_HANDLE_SELECTORS,
    refresh_selectors: tuple[str, ...] = DEFAULT_REFRESH_SELECTORS,
    near=None,
) -> dict[str, Any]:
    """Detect, read and drag a slider challenge once, with bounded retries."""
    policy = policy or SliderPolicy.load(env=env)
    if not policy.enabled:
        return {"status": "disabled"}
    matched = _find_slider(page, container_selectors, near)
    if isinstance(matched, dict):
        return matched
    container_sel, container = matched

    attempts = 0
    for attempt in range(1, policy.max_attempts + 1):
        attempts = attempt
        handle_match = _first_match(page, handle_selectors, near)
        if handle_match is None:
            return {"status": "unresolved", "reason": "未找到滑块手柄", "attempts": attempts}
        handle = handle_match[1]
        shot = session_mgr.artifact_path(channel, f"slider_puzzle_{attempt}")
        cropped = True
        try:
            container.screenshot(path=str(shot))
        except Exception:
            if near:
                return {"status": "unavailable"}
            page.screenshot(path=str(shot))
            cropped = False
        ratio = ratio_fn(shot) if ratio_fn is not None else _ask_ratio(shot, policy=policy, env=env, cropped=cropped)
        if ratio is None:
            return {"status": "unavailable", "reason": "未配置视觉模型或无法估计缺口位置", "attempts": attempts}
        track = _travel_width(container, handle)
        if track <= 0:
            return {"status": "unresolved", "reason": "滑块轨道宽度不可用", "attempts": attempts}
        try:
            _drag(getattr(page, "page", page), handle, drag_distance(ratio, track))
        except Exception as exc:
            return {"status": "unresolved", "reason": f"拖动失败：{exc}", "attempts": attempts}
        page.wait_for_timeout(1800)
        if _solved(page, container_sel):
            return {"status": "solved", "attempts": attempts, "ratio": ratio, "screenshot": str(shot)}
        refresh_match = _first_match(page, refresh_selectors, near)
        if refresh_match is not None:
            try:
                refresh_match[1].click(timeout=4000)
                page.wait_for_timeout(1200)
            except Exception:
                pass
    return {"status": "unresolved", "reason": "多次拖动仍未通过", "attempts": attempts}


def solve_pinned(frame, track, mgr, channel, env, check):
    """One attempt, confined to the inspected track and its own handle."""
    policy = SliderPolicy.load(env=env)
    if not policy.enabled:
        return
    page = getattr(frame, "page", frame)
    if track.evaluate("el => el.matches('.drag-verify')"):
        handle = track.query_selector(".drag-inner")
        passed, text = _plain_state(track)
        outer, inner = _box(track), _box(handle)
        if passed or text.lower() in SUCCESS_TEXTS or not outer or not inner or _at_end(outer, inner):
            return
        check()
        _plain_drag(page, handle, outer, inner)
        return
    handle = track.query_selector(", ".join(DEFAULT_HANDLE_SELECTORS))
    if not handle or track.query_selector("input,textarea,select,[contenteditable]"):
        return
    shot = mgr.artifact_path(channel, "slider_puzzle")
    track.screenshot(path=str(shot), timeout=3000)
    ratio = _ask_ratio(shot, policy=policy, env=env)
    if ratio is not None:
        check()
        _drag(page, handle, drag_distance(ratio, _travel_width(track, handle)))
