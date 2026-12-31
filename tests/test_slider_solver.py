#!/usr/bin/env python3
"""Offline regression tests for the AI-assisted slider solver."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import slider_solver as ss  # noqa: E402


class _Mouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []
        self.down_count = 0
        self.up_count = 0

    def move(self, x, y, steps=None):
        self.moves.append((x, y))

    def down(self):
        self.down_count += 1

    def up(self):
        self.up_count += 1


class _Locator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self):
        if self.selector == self.page.container_selector and self.page.done:
            return 0
        return 1 if self.selector in self.page.present else 0

    def bounding_box(self):
        return self.page.boxes.get(self.selector)

    def screenshot(self, path=None, **kwargs):
        Path(path).write_bytes(b"png")

    def click(self, **kwargs):
        self.page.clicks.append(self.selector)


class _Page:
    def __init__(self, *, container="div.slider", handle="span.handle", done_after_drag=True):
        self.container_selector = container
        self.present = {container, handle}
        self.boxes = {
            container: {"x": 10.0, "y": 20.0, "width": 300.0, "height": 40.0},
            handle: {"x": 12.0, "y": 22.0, "width": 40.0, "height": 36.0},
        }
        self.mouse = _Mouse()
        self.clicks: list[str] = []
        self.done = False
        self._done_after_drag = done_after_drag

    def locator(self, selector):
        return _Locator(self, selector)

    def wait_for_timeout(self, ms):
        if self.mouse.up_count and self._done_after_drag:
            self.done = True

    def inner_text(self, selector):
        return ""


class _Session:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def artifact_path(self, channel, kind, ext="png"):
        return self.root / f"{channel}_{kind}.{ext}"


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []
    _td_obj = tempfile.TemporaryDirectory()
    tmp = Path(_td_obj.name)

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    # 1. Ratio parsing tolerates prose, JSON, percent and out-of-range answers
    check(
        "SLIDER-1 模型回复解析：JSON/纯小数/百分数/噪声文本均可提取0.02-1.0比例",
        ss.parse_drag_ratio('{"drag_ratio": 0.62}') == 0.62
        and ss.parse_drag_ratio("0.48") == 0.48
        and ss.parse_drag_ratio("约 62%") == 0.62
        and ss.parse_drag_ratio("gap at 0.35 from left") == 0.35
        and ss.parse_drag_ratio("no idea") is None
        and ss.parse_drag_ratio("1.4") is None,
        f"{ss.parse_drag_ratio('{\"drag_ratio\": 0.62}')} {ss.parse_drag_ratio('约 62%')}",
    )

    # 2. Drag math clamps and rounds
    check(
        "SLIDER-2 拖动距离按轨道可用宽度换算并夹取0-1",
        ss.drag_distance(0.5, 260) == 130.0
        and ss.drag_distance(-0.2, 260) == 0.0
        and ss.drag_distance(1.6, 260) == 260.0
        and ss.drag_distance(0.333, 100) == 33.3,
        f"{ss.drag_distance(0.5, 260)} {ss.drag_distance(1.6, 260)}",
    )

    # 3. Successful drag: handle moved by half the track, container disappears
    page = _Page()
    session = _Session(tmp)
    result = ss.solve_slider(
        page,
        session_mgr=session,
        channel="demo",
        policy=ss.SliderPolicy(enabled=True, max_attempts=1, timeout_seconds=10),
        ratio_fn=lambda path: 0.5,
        container_selectors=("div.slider",),
        handle_selectors=("span.handle",),
        refresh_selectors=("a.refresh",),
    )
    start_x = 12.0 + 40.0 / 2
    moved = max((x for x, _ in page.mouse.moves), default=0) - start_x
    check(
        "SLIDER-3 识别滑块后按比例拖动、按住鼠标分步移动并在成功后返回solved",
        result.get("status") == "solved"
        and result.get("ratio") == 0.5
        and page.mouse.down_count == 1
        and page.mouse.up_count == 1
        and len(page.mouse.moves) > 10
        and 130 <= moved <= 138,
        f"status={result.get('status')} moved={moved} moves={len(page.mouse.moves)}",
    )

    # 4. No vision answer -> unavailable, never blind-drags
    page2 = _Page()
    result2 = ss.solve_slider(
        page2,
        session_mgr=session,
        channel="demo",
        policy=ss.SliderPolicy(enabled=True, max_attempts=2, timeout_seconds=10),
        ratio_fn=lambda path: None,
        container_selectors=("div.slider",),
        handle_selectors=("span.handle",),
        refresh_selectors=("a.refresh",),
    )
    check(
        "SLIDER-4 无视觉结果时直接放弃且不产生任何拖动",
        result2.get("status") == "unavailable" and page2.mouse.down_count == 0,
        f"status={result2.get('status')} downs={page2.mouse.down_count}",
    )

    # 5. Kill switch and absent slider
    page3 = _Page()
    disabled = ss.solve_slider(
        page3,
        session_mgr=session,
        channel="demo",
        policy=ss.SliderPolicy(enabled=False),
        ratio_fn=lambda path: 0.5,
    )
    absent = ss.solve_slider(
        _Page(container=".none", handle=".none"),
        session_mgr=session,
        channel="demo",
        policy=ss.SliderPolicy(enabled=True),
        ratio_fn=lambda path: 0.5,
    )
    env_off = ss.SliderPolicy.load(env={"SLIDER_AUTO_SOLVE": "off"})
    check(
        "SLIDER-5 SLIDER_AUTO_SOLVE=off 全局关闭、无滑块时安全跳过",
        disabled.get("status") == "disabled"
        and absent.get("status") == "no_slider"
        and env_off.enabled is False,
        f"disabled={disabled.get('status')} absent={absent.get('status')} env={env_off.enabled}",
    )

    _td_obj.cleanup()
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nSLIDER_SOLVER SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
