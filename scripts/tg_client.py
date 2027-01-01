#!/usr/bin/env python3
"""Single Telegram Bot API gateway with built-in transient SSL/network retry.

Eliminates duplicated urllib callers across bridge, ops CLI, deadline watcher, and watchdog.
"""
from __future__ import annotations

import html
import http.client
import json
import mimetypes
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MAX_TG_LEN = 3900


def _is_retryable_tg_error(exc: Exception) -> bool:
    """Return True for transient network/SSL/5xx/429 errors worth retrying."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            ssl.SSLError,
            http.client.HTTPException,
            OSError,
        ),
    )


def _note_refusal(method: str, exc: Exception) -> None:
    """Why Telegram refused a request, for the service log. The message itself is never written."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code == 429 or exc.code >= 500:
        return
    try:
        reason = str(json.loads(exc.read().decode("utf-8")).get("description") or "")
    except Exception:  # The reason is a help for the log only.
        reason = ""
    if "not modified" not in reason:
        print(f"[telegram] {method} refused: HTTP {exc.code} {reason[:160]}", file=sys.stderr, flush=True)


def split_telegram_chunks(text: str, max_len: int = MAX_TG_LEN) -> list[str]:
    """Split long Telegram text along paragraph/line boundaries instead of mid-sentence slices."""
    cleaned = (text or "").strip() or "（空回复）"
    if len(cleaned) <= max_len:
        return [cleaned]
    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        window = remaining[:max_len]
        cut = window.rfind("\n\n")
        if cut < max_len // 2:
            cut = window.rfind("\n")
        if cut < max_len // 2:
            cut = max_len
        part = remaining[:cut].strip()
        if part:
            chunks.append(part)
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or ["（空回复）"]


def markdown_to_telegram_html(text: str) -> str:
    """Safely convert common Markdown (**bold**, `code`, ### headings, bullets, links, fenced blocks) into Telegram HTML."""
    code_blocks: list[str] = []
    inline_codes: list[str] = []
    http_links: list[tuple[str, str]] = []

    def _stash_block(m: re.Match[str]) -> str:
        code_blocks.append(html.escape(m.group(1).strip("\n")))
        return f"\x00CODEBLOCK{len(code_blocks) - 1}\x00"

    def _stash_inline(m: re.Match[str]) -> str:
        inline_codes.append(html.escape(m.group(1)))
        return f"\x00INLINECODE{len(inline_codes) - 1}\x00"

    def _stash_http_link(m: re.Match[str]) -> str:
        label = html.escape(m.group(1).strip())
        href = html.escape(m.group(2).strip(), quote=True)
        http_links.append((href, label))
        return f"\x00HTTPLINK{len(http_links) - 1}\x00"

    s = re.sub(r"```(?:[A-Za-z0-9_+-]*)\n?(.*?)```", _stash_block, text, flags=re.S)
    s = re.sub(
        r"\[([^\]]+)\]\(file:///[^)\s]+\)",
        lambda m: m.group(1) if m.group(1).startswith(("《", "「")) else f"《{m.group(1)}》",
        s,
    )
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", _stash_http_link, s)
    s = re.sub(r"`([^`\n]+)`", _stash_inline, s)
    s = re.sub(r"(?m)^[ \t]*[-*][ \t]+", "• ", s)
    s = html.escape(s)
    # Headings: ### Title -> <b>Title</b>
    s = re.sub(r"(?m)^#{1,4}\s+(.+?)\s*$", r"<b>\1</b>", s)
    # Bold: **text** -> <b>text</b>
    s = re.sub(r"\*\*([^\n*]+?)\*\*", r"<b>\1</b>", s)

    for idx, (href, label) in enumerate(http_links):
        s = s.replace(f"\x00HTTPLINK{idx}\x00", f'<a href="{href}">{label}</a>')
    for idx, code in enumerate(inline_codes):
        s = s.replace(f"\x00INLINECODE{idx}\x00", f"<code>{code}</code>")
    for idx, block in enumerate(code_blocks):
        s = s.replace(f"\x00CODEBLOCK{idx}\x00", f"<pre>{block}</pre>")
    return re.sub(r"\n{3,}", "\n\n", s)


def tg_call(
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 40,
    retries: int = 3,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    if payload is not None:
        encoded = {
            k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
            for k, v in payload.items()
            if v is not None
        }
        data = urllib.parse.urlencode(encoded).encode("utf-8")
    else:
        data = None
    last_exc: Exception | None = None
    total_attempts = max(1, retries)
    for attempt in range(total_attempts):
        try:
            req = urllib.request.Request(url, data=data, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < total_attempts and _is_retryable_tg_error(exc):
                time.sleep(0.8 * (attempt + 1))
                continue
            break
    assert last_exc is not None
    _note_refusal(method, last_exc)
    raise last_exc


def tg_send_text(
    token: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    retries: int = 3,
    *,
    parse_mode: str | None = "HTML",
    disable_notification: bool = False,
) -> None:
    chunks = split_telegram_chunks(text, max_len=MAX_TG_LEN)
    for idx, chunk in enumerate(chunks):
        use_html = parse_mode == "HTML"
        rendered = markdown_to_telegram_html(chunk) if use_html else chunk
        if use_html and len(rendered) > 4050:
            use_html = False
            rendered = chunk
        payload: dict[str, Any] = {"chat_id": chat_id, "text": rendered}
        if use_html or parse_mode not in (None, "", "HTML"):
            payload["parse_mode"] = parse_mode
        if disable_notification:
            payload["disable_notification"] = "true"
        if reply_markup is not None and idx == len(chunks) - 1:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        _send_text_chunk(token, payload, chunk, use_html, retries)


def _send_text_chunk(token, payload, chunk, use_html, retries):
    try:
        result = tg_call(token, "sendMessage", payload, timeout=30, retries=retries)
        if result.get("ok"):
            return
    except urllib.error.HTTPError as exc:
        if not use_html or exc.code != 400:
            raise
    except (urllib.error.URLError, TimeoutError, OSError):
        raise
    except Exception:
        if not use_html:
            raise
    if use_html:
        plain = {k: v for k, v in payload.items() if k != "parse_mode"}
        plain["text"] = chunk
        result = tg_call(token, "sendMessage", plain, timeout=30, retries=retries)
        if result.get("ok"):
            return
    raise RuntimeError("sendMessage failed")


def tg_edit_reply_markup(
    token: str,
    chat_id: str,
    message_id: int,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Clear or update inline buttons on an existing Telegram message (best-effort)."""
    try:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "reply_markup": json.dumps(reply_markup or {"inline_keyboard": []}, ensure_ascii=False),
        }
        res = tg_call(token, "editMessageReplyMarkup", payload, timeout=15, retries=1)
        return bool(res.get("ok"))
    except Exception:
        return False


def tg_send_text_id(token: str, chat_id: str, text: str, retries: int = 1) -> int | None:
    """Send a single short message and return its Telegram message_id for in-place progress edits."""
    try:
        res = tg_call(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": (text.strip() or "…")[:MAX_TG_LEN]},
            timeout=15,
            retries=retries,
        )
        if res.get("ok"):
            mid = (res.get("result") or {}).get("message_id")
            return int(mid) if mid is not None else None
    except Exception:
        pass
    return None


def tg_edit_text(token: str, chat_id: str, message_id: int, text: str) -> bool:
    """Edit an existing Telegram status message in place (best-effort, never raises)."""
    try:
        res = tg_call(
            token,
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": int(message_id),
                "text": (text.strip() or "…")[:MAX_TG_LEN],
            },
            timeout=15,
            retries=1,
        )
        return bool(res.get("ok"))
    except Exception:
        return False


def tg_delete_message(token: str, chat_id: str, message_id: int) -> bool:
    """Delete a temporary Telegram status message (best-effort, never raises)."""
    try:
        res = tg_call(
            token,
            "deleteMessage",
            {"chat_id": chat_id, "message_id": int(message_id)},
            timeout=15,
            retries=1,
        )
        return bool(res.get("ok"))
    except Exception:
        return False


def tg_set_my_commands(token: str, commands: list[dict[str, str]]) -> bool:
    """Register clickable slash command menu in Telegram client (best-effort)."""
    try:
        res = tg_call(token, "setMyCommands", {"commands": commands}, timeout=15, retries=1)
        return bool(res.get("ok"))
    except Exception:
        return False


def _tg_send_multipart(
    token: str,
    method: str,
    field_name: str,
    chat_id: str,
    file_path: Path,
    caption: str = "",
    retries: int = 3,
    *,
    filename: str = "",
) -> None:
    boundary = f"----LegalAdvisorBoundary{int(time.time() * 1000)}"
    upload_name = (
        re.sub(r'["\r\n\t]+', "", str(filename or "").strip()) or file_path.name
    )
    mime_type = mimetypes.guess_type(upload_name)[0] or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    from trusted_files import open_local
    with open_local(file_path) as src:
        file_bytes = src.read()
    parts: list[bytes] = []

    def add_field(name: str, val: str) -> None:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8")
        )

    add_field("chat_id", chat_id)
    if caption:
        add_field("caption", caption[:1000])
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{upload_name}\"\r\n"
        f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    last_exc: Exception | None = None
    total_attempts = max(1, retries)
    for attempt in range(total_attempts):
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}",
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if not res.get("ok"):
                    raise RuntimeError(f"{method} failed: {res}")
                return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < total_attempts and _is_retryable_tg_error(exc):
                time.sleep(1.0 * (attempt + 1))
                continue
            break
    assert last_exc is not None
    raise last_exc


def tg_send_document(
    token: str,
    chat_id: str,
    file_path: Path,
    caption: str = "",
    *,
    filename: str = "",
) -> None:
    _tg_send_multipart(token, "sendDocument", "document", chat_id, file_path, caption, filename=filename)


def tg_send_photo(token: str, chat_id: str, file_path: Path, caption: str = "") -> None:
    _tg_send_multipart(token, "sendPhoto", "photo", chat_id, file_path, caption)


def tg_download_file(
    token: str,
    file_id: str,
    dest_dir: Path,
    fallback_name: str,
    retries: int = 3,
) -> Path:
    info = tg_call(token, "getFile", {"file_id": file_id}, retries=retries)
    fpath = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{token}/{fpath}"
    from trusted_files import atomic_output
    fname = Path(fpath).name or Path(fallback_name).name
    suffix = re.sub(r"[^A-Za-z0-9_-]", "", file_id)[-6:] or "file"
    dest = dest_dir / f"{int(time.time() * 1000)}_{suffix}_{fname}"
    last_exc: Exception | None = None
    total_attempts = max(1, retries)
    for attempt in range(total_attempts):
        try:
            with urllib.request.urlopen(dl_url, timeout=60) as resp:
                payload = resp.read()
            with atomic_output(dest) as out:
                out.write(payload)
            return dest
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < total_attempts and _is_retryable_tg_error(exc):
                time.sleep(0.8 * (attempt + 1))
                continue
            break
    assert last_exc is not None
    raise last_exc


def tg_poll_updates(token, offset: int, timeout_s: int, retries: int = 1) -> list[dict]:
    resp = tg_call(
        token,
        "getUpdates",
        {
            "offset": offset,
            "timeout": timeout_s,
            "allowed_updates": ["message", "edited_message", "callback_query"],
        },
        timeout=timeout_s + 5,
        retries=retries,
    )
    return list(resp.get("result", []))


def best_effort(fn, *args):
    if fn:
        try:
            fn(*args)
        except Exception:
            pass


def clear_buttons(clear_markup_fn, chat_id, msg_id):
    if clear_markup_fn and msg_id is not None:
        try:
            clear_markup_fn(chat_id, int(msg_id))
        except Exception:
            pass
