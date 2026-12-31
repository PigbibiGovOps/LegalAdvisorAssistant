"""Mask sensitive viewport regions before passing a screenshot to the model."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from web_agent_targets import _FRAME_OFFSET


_MASK_GEOMETRY = """() => {
""" + _FRAME_OFFSET + r"""
    const rects = [];
    function scan(root, dx, dy, clip) {
        function add(r) {
            const left = Math.max(clip[0], dx+r.left), top = Math.max(clip[1], dy+r.top);
            const right = Math.min(clip[2], dx+r.right), bottom = Math.min(clip[3], dy+r.bottom);
            if (right > left && bottom > top) rects.push([left, top, right, bottom]);
        }
        for (const el of root.querySelectorAll("input,textarea,select")) {
            const filled = el.matches("select") ? Array.from(el.selectedOptions).some(option => option.value)
                : el.matches("input[type=checkbox],input[type=radio]") ? el.checked
                : !!el.value && !el.matches("input[type=submit],input[type=button],input[type=reset]");
            if (filled || /\d{17}[\dXx]|1[3-9]\d{9}/.test(el.placeholder || el.value || ""))
                add(el.getBoundingClientRect());
        }
        // Collect adjacent text runs so a mobile or ID split across inline spans is masked too.
        const doc = root.ownerDocument || root;
        const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const nodes = [];
        let text = "";
        while (walker.nextNode()) {
            const node = walker.currentNode;
            if (!node.data || node.parentElement?.closest("script,style,textarea,select")) continue;
            nodes.push([text.length, node]);
            text += node.data;
        }
        let idx = 0;
        for (const m of text.matchAll(/[0-9Xx]+/g)) {
            if (!/\d{17}[\dXx]|1[3-9]\d{9}/.test(m[0])) continue;
            const end = m.index + m[0].length;
            while (idx+1 < nodes.length && nodes[idx+1][0] <= m.index) idx++;
            for (let i=idx; i<nodes.length && nodes[i][0]<end; i++) {
                const [start, node] = nodes[i];
                const range = doc.createRange();
                range.setStart(node, Math.max(0, m.index-start));
                range.setEnd(node, Math.min(node.length, end-start));
                for (const r of range.getClientRects()) add(r);
            }
        }
        for (const el of root.querySelectorAll("*")) {
            if (el.shadowRoot) scan(el.shadowRoot, dx, dy, clip);
            if (!el.matches("iframe,frame")) continue;
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height) continue;
            if (!el.contentDocument) {
                add(r);
                continue;
            }
            const offset = frameOffset(el);
            if (!offset) throw new Error("Unmeasurable frame");
            const x = dx+offset[0], y = dy+offset[1];
            scan(el.contentDocument, x, y, [Math.max(clip[0], x), Math.max(clip[1], y),
                Math.min(clip[2], x+el.clientWidth), Math.min(clip[3], y+el.clientHeight)]);
        }
    }
    scan(document, 0, 0, [0, 0, innerWidth, innerHeight]);
    return {size: [innerWidth, innerHeight], rects};
}"""


def masked_screenshot(page: Any, elements: list, out_path: Path, annotate: Callable) -> Path | None:
    """Capture a CSS-pixel viewport between identical geometry samples, masking a private copy."""
    try:
        from io import BytesIO
        from math import ceil, floor
        from PIL import Image, ImageDraw

        geometry = page.evaluate(_MASK_GEOMETRY)
        if not isinstance(geometry, dict) or not isinstance(geometry.get("rects"), list):
            return None
        raw = page.screenshot(full_page=False, scale="css")
        if page.evaluate(_MASK_GEOMETRY) != geometry:
            return None
        img = Image.open(BytesIO(raw)).convert("RGB")
        if tuple(geometry["size"]) != img.size:
            return None
        draw = ImageDraw.Draw(img)
        for left, top, right, bottom in geometry["rects"]:
            draw.rectangle((floor(left)-1, floor(top)-1, ceil(right)+1, ceil(bottom)+1), fill="black")
        img.save(out_path, format="PNG")
        return annotate(out_path, elements, out_path)
    except Exception:
        return None
