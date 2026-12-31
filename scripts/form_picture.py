"""Photograph the filled form large enough to read on a phone, instead of the whole web page."""
import base64
import os

_AREA = r"""focus => {
    const shown=n=>n.getClientRects().length && getComputedStyle(n).visibility!=='hidden';
    const fields=[...document.querySelectorAll('input:not([type=hidden]),select,textarea')]
        .filter(n=>shown(n) && !n.closest('header,nav,footer,[class*=header],[class*=footer]'));
    if (!fields.length) return null;
    let root=fields[0].parentElement;
    while (root.parentElement && !fields.every(n=>root.contains(n))) root=root.parentElement;
    if (fields.length===1) root=root.closest('form,fieldset,section,table') || document.body;
    const box=[Infinity,Infinity,0,0]; let at=null;
    const add=r=>{ if (!r.width || !r.height) return;
        box[0]=Math.min(box[0],r.left+scrollX); box[1]=Math.min(box[1],r.top+scrollY);
        box[2]=Math.max(box[2],r.right+scrollX); box[3]=Math.max(box[3],r.bottom+scrollY); };
    const plain=s=>s.replace(/[\s*：:]/g,'');
    const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const node=walker.currentNode, text=plain(node.data);
        if (!text || !shown(node.parentElement) || node.parentElement.closest('script,style,option')) continue;
        const range=document.createRange(); range.selectNodeContents(node);
        const r=range.getBoundingClientRect(); add(r);
        if (focus && at===null && text===plain(focus)) at=r.top+scrollY;
    }
    fields.forEach(n=>add(n.getBoundingClientRect()));
    return {box, at};
}"""
PAD, PARTS, SCALE = 16, 4, 1.5


def slices(area):
    """Near-square pieces, because Telegram shrinks a long picture until nobody can read it."""
    left, top, right, bottom = area["box"]
    left, top = max(0, left - PAD), max(0, top - PAD)
    width, height = max(320, right + PAD - left), bottom + PAD - top
    piece = max(480, width * 1.1)
    if area.get("at") is not None and height > piece:
        start = min(max(top, area["at"] - piece / 2), top + height - piece)
        return [(left, start, width, piece)]
    count = min(PARTS, max(1, -(-int(height) // int(piece))))
    piece = min(piece, height)
    step = (height - piece) / (count - 1) if count > 1 else 0
    if step > piece:  # Too long even in pieces: the end of the form counts most.
        return [(left, top + height - piece * (count - i), width, piece) for i in range(count)]
    return [(left, top + step * i, width, piece) for i in range(count)]


def shoot(page, path, focus=""):
    """Replace the screenshot at this path, with further pieces beside it. The old one stays if this fails."""
    try:
        area = page.evaluate(_AREA, focus or "")
        if not isinstance(area, dict) or not path.is_file():
            return path
        session = page.context.new_cdp_session(page)
        try:
            shots = [session.send("Page.captureScreenshot", dict(
                format="png", captureBeyondViewport=True,
                clip=dict(x=x, y=y, width=w, height=h, scale=SCALE)))["data"] for x, y, w, h in slices(area)]
        finally:
            session.detach()
        for number, data in enumerate(shots, 1):
            target = path if number == 1 else path.with_name(f"{path.stem}.part{number}.png")
            target.write_bytes(base64.b64decode(data))
            os.chmod(target, 0o600)
    except Exception:
        pass
    return path
