#!/usr/bin/env python3
"""Guangdong Government Information Disclosure (广东省政府信息公开依申请系统 ysqgk.gd.gov.cn) adapter."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from submission_evidence import adapter_receipt, submission_text_evidence
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
import private_trace as trace
import approval_store as aps
import legal_deadlines as ld
import session_manager as sm

from .base import (
    AdapterError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
)

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
DEFAULT_GD_YSQGK_PORTAL_URL = "https://ysqgk.gd.gov.cn/200001/query"
DEFAULT_GD_YSQGK_APPLY_URL = "https://ysqgk.gd.gov.cn/200001/index"
_UNIT_ID_RE = re.compile(r"^\d{4,12}$")
KNOWN_YSQGK_UNIT_IDS: tuple[tuple[str, str], ...] = (
    ("广州市公安局", "200019"),
    ("广州市政务服务和数据管理局", "200043"),
    ("广州市政数局", "200043"),
    ("广州市人民政府办公厅", "200001"),
    ("广州市人民政府", "200001"),
)


def resolve_gd_ysqgk_phone(phone: str = "", env: dict[str, str] | os._Environ[str] = os.environ) -> str:
    """Resolve the protected mobile phone number for ysqgk.gd.gov.cn SMS login."""
    candidates = (
        phone,
        env.get("GD_YSQGK_PHONE", ""),
        env.get("WOMAIL_PHONE", ""),
        env.get("PETITION_USER", ""),
        env.get("GD_SSO_USER", ""),
    )
    for raw in candidates:
        cleaned = str(raw or "").strip()
        if PHONE_RE.match(cleaned):
            return cleaned
    return ""


def _valid_list(received, rows):
    return received == {"list"} and all(_valid_application(row) for row in rows)


def _valid_application(row):
    def present(keys):
        value = next((row[k] for k in keys if row.get(k)), None)
        return type(value) in (str, int) and bool(str(value).strip())
    return isinstance(row, dict) and present(("applyNo", "sqbh", "code", "id")) and present(("statusName", "blzt", "full_status", "status"))


def _to_apply_url(url: str) -> str:
    """Convert a unit-scoped /query URL to its /index application route while preserving host and unit ID."""
    return re.sub(r"/query/?$", "/index", str(url or "").strip(), flags=re.I)


def _to_apply_form_url(url: str) -> str:
    """Resolve a ysqgk.gd.gov.cn unit entry URL directly to the natural-person /apply?type=1 form."""
    cleaned = str(url or "").strip()
    m = re.match(r"^(https?://ysqgk\.gd\.gov\.cn/\d{4,12})(?:/(?:index|choice|tips|selecttype|query))?/?$", cleaned, re.I)
    if m:
        return f"{m.group(1)}/apply?type=1"
    return cleaned


_POSTCODE_RE = re.compile(r"^\d{6}$")
_IDCARD_RE = re.compile(r"^(?:\d{15}|\d{17}[0-9Xx])$")
_EMAIL_RE = re.compile(r"^[A-Za-z\d]+(?:[-_.][A-Za-z\d]+)*@(?:[A-Za-z\d]+[-.])+[A-Za-z\d]{2,16}$")
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif"}
_DEFAULT_MAX_UPLOAD_IMAGES = 5
_DEFAULT_MAX_TITLE_CHARS = 200
_DEFAULT_MAX_DOC_NO_CHARS = 100
_DEFAULT_MAX_DESC_CHARS = 4000
_ID_PROOF_NAMES = (
    "申请人身份证明材料.pdf",
    "申请人身份证明材料.jpg",
    "申请人身份证明材料.png",
    "有效身份证件.pdf",
)


def _load_ysqgk_channel_config(env: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """Load declarative gd_ysqgk config merged with personal channels.local.json overlay."""
    base_path = Path(__file__).resolve().parent.parent.parent / "config" / "channels.json"
    merged: dict[str, Any] = {}
    try:
        import personal_profile as pp

        merged = pp.load_merged_config("channels.json", base_path=base_path, env=env)
    except Exception:
        try:
            merged = json.loads(base_path.read_text(encoding="utf-8"))
        except Exception:
            merged = {}
    channels = merged.get("channels") if isinstance(merged, dict) else {}
    ch = channels.get("gd_ysqgk") if isinstance(channels, dict) else {}
    return dict(ch) if isinstance(ch, dict) else {}


def _ysqgk_unit_id_map(env: Mapping[str, str] = os.environ) -> list[tuple[str, str]]:
    """Merge built-in, channels.json/personal-overlay, and env JSON unit_id mappings (longest key first)."""
    mapping: dict[str, str] = {k: v for k, v in KNOWN_YSQGK_UNIT_IDS}
    cfg = _load_ysqgk_channel_config(env)
    cfg_units = cfg.get("unit_ids")
    if isinstance(cfg_units, dict):
        for organ_kw, uid in cfg_units.items():
            k = str(organ_kw or "").strip()
            v = str(uid or "").strip()
            if k and _UNIT_ID_RE.fullmatch(v):
                mapping[k] = v
    raw_env_map = str(env.get("GD_YSQGK_UNIT_MAP_JSON") or "").strip()
    if raw_env_map:
        try:
            env_units = json.loads(raw_env_map)
        except Exception:
            env_units = {}
        if isinstance(env_units, dict):
            for organ_kw, uid in env_units.items():
                k = str(organ_kw or "").strip()
                v = str(uid or "").strip()
                if k and _UNIT_ID_RE.fullmatch(v):
                    mapping[k] = v
    return sorted(mapping.items(), key=lambda kv: (-len(kv[0]), kv[0]))


def _ysqgk_limits(env: Mapping[str, str] = os.environ) -> dict[str, int]:
    """Read declarative portal upload and text limits from merged channels config."""
    cfg = _load_ysqgk_channel_config(env)

    def _pos_int(key: str, default: int) -> int:
        try:
            val = int(cfg.get(key))
            return val if val > 0 else default
        except (TypeError, ValueError):
            return default

    return {
        "max_images": _pos_int("max_attachments", _DEFAULT_MAX_UPLOAD_IMAGES),
        "max_title_chars": _pos_int("max_title_chars", _DEFAULT_MAX_TITLE_CHARS),
        "max_doc_no_chars": _pos_int("max_doc_no_chars", _DEFAULT_MAX_DOC_NO_CHARS),
        "max_description_chars": _pos_int("max_body_chars", _DEFAULT_MAX_DESC_CHARS),
    }


def _ysqgk_profile_candidates(env: Mapping[str, str] = os.environ) -> list[Path]:
    """Return candidate local real-name profile markdown paths without requiring gov_portal_registrar."""
    out: list[Path] = []
    seen: set[str] = set()

    def _push(p: Path) -> None:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)

    try:
        import gov_portal_registrar as gpr

        for p in gpr._profile_candidates():
            _push(Path(p))
    except ImportError:
        pass
    try:
        import personal_profile as pp

        prof = pp.load_profile(env=env)
        paths = prof.get("paths") if isinstance(prof, dict) else {}
        if isinstance(paths, dict):
            tpl = str(paths.get("templates_dir") or "").strip()
            if tpl:
                _push(Path(tpl).expanduser() / "当事人常用信息.md")
            cdir = str(paths.get("cases_dir") or "").strip()
            if cdir:
                _push(Path(cdir).expanduser() / "通用模板" / "当事人常用信息.md")
    except Exception:
        pass
    if env.get("LEGAL_PROFILE_DIR"):
        _push(Path(env["LEGAL_PROFILE_DIR"]).expanduser() / "当事人常用信息.md")
    ws = Path(env.get("ADVISOR_WORKSPACE") or Path(__file__).resolve().parent.parent.parent)
    _push(ws / "private_profile" / "当事人常用信息.md")
    if env.get("LEGAL_TEMPLATE_DIR"):
        _push(Path(env["LEGAL_TEMPLATE_DIR"]).expanduser() / "当事人常用信息.md")
    if env.get("LEGAL_CASES_DIR"):
        _push(Path(env["LEGAL_CASES_DIR"]).expanduser() / "通用模板" / "当事人常用信息.md")
    _push(Path.home() / "LegalCases/通用模板/当事人常用信息.md")
    return out


def _load_local_owner_profile(env: Mapping[str, str]) -> dict[str, str]:
    """Load owner real-name fields from gov_portal_registrar or local profile markdown fallback."""
    try:
        import gov_portal_registrar as gpr
        return dict(gpr.load_owner_realname_profile(dict(env)))
    except ImportError:
        pass
    info = {"name": "", "id_card": "", "phone": "", "email": "", "address": ""}
    raw_md = ""
    for cand in _ysqgk_profile_candidates():
        if cand.is_file():
            try:
                raw_md = cand.read_text(encoding="utf-8")
                if raw_md.strip():
                    break
            except OSError:
                continue
    if raw_md:
        m_name = re.search(r"(?:姓名|当事人|申请人)[：:\s*`]+([\u4e00-\u9fff]{2,8})", raw_md)
        if m_name:
            info["name"] = m_name.group(1).strip()
        m_id = re.search(r"\b(\d{17}[0-9Xx])\b", raw_md)
        if m_id:
            info["id_card"] = m_id.group(1).upper()
        m_ph = re.search(r"\b(1[3-9]\d{9})\b", raw_md)
        if m_ph:
            info["phone"] = m_ph.group(1)
        m_em = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,16})", raw_md)
        if m_em:
            info["email"] = m_em.group(1)
        m_addr = re.search(r"(?:通讯地址|送达地址|经常居住地|住址)[：:\s*`]+([^\n|`]{6,80})", raw_md)
        if m_addr:
            info["address"] = m_addr.group(1).strip()
    if not info["phone"]:
        info["phone"] = resolve_gd_ysqgk_phone("", dict(env))
    if not info["email"]:
        wm = str(env.get("WOMAIL_SMTP_USER") or "").strip()
        if "@" in wm:
            info["email"] = wm
    return info


def _extract_postcode_from_profile_files() -> str:
    """Read a 6-digit postcode from local real-name profile docs if available."""
    for cand in _ysqgk_profile_candidates():
        if not cand.is_file():
            continue
        try:
            raw = cand.read_text(encoding="utf-8")
        except OSError:
            continue
        m = re.search(r"(?:邮政编码|邮编)[：:\s*`]*([0-9]{6})", raw)
        if m:
            return m.group(1)
    return ""


def _find_default_id_proof_file(env: Mapping[str, str] = os.environ) -> Path | None:
    """Locate a trusted-root owner ID proof file for prepare() when materials omit an explicit identity image."""
    import trusted_files as tf

    cfg = _load_ysqgk_channel_config(env)
    custom_names = cfg.get("id_proof_filenames")
    names = tuple(str(x).strip() for x in custom_names if str(x).strip()) if isinstance(custom_names, list) else ()
    names = names or _ID_PROOF_NAMES

    search_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def _add_dir(d: Path) -> None:
        if d not in seen_dirs and d.is_dir():
            seen_dirs.add(d)
            search_dirs.append(d)

    if env.get("LEGAL_TEMPLATE_DIR"):
        _add_dir(Path(env["LEGAL_TEMPLATE_DIR"]).expanduser())
    _add_dir(tf.cases_dir() / "通用模板")
    for cand in _ysqgk_profile_candidates(env):
        _add_dir(cand.parent)

    for parent in search_dirs:
        for name in names:
            fp = parent / name
            if not fp.is_file():
                continue
            try:
                with tf.open_below(fp):
                    return fp
            except (OSError, ValueError):
                continue
    return None


def _validate_ysqgk_text_limits(form: Mapping[str, str], *, env: Mapping[str, str] = os.environ) -> list[str]:
    """Check portal character limits so approved legal text is never silently truncated."""
    limits = _ysqgk_limits(env)
    errors: list[str] = []
    info_name = str(form.get("information_name") or "")
    doc_no = str(form.get("doc_no") or "")
    desc = str(form.get("description") or "")
    if len(info_name) > limits["max_title_chars"]:
        errors.append(f"所需政府信息文件名称共 {len(info_name)} 字，超过平台上限（{limits['max_title_chars']} 字）")
    if len(doc_no) > limits["max_doc_no_chars"]:
        errors.append(f"文号共 {len(doc_no)} 字，超过平台上限（{limits['max_doc_no_chars']} 字）")
    if len(desc) > limits["max_description_chars"]:
        errors.append(f"所需政府信息内容描述共 {len(desc)} 字，超过平台上限（{limits['max_description_chars']} 字）")
    return errors


def _load_ysqgk_form_values(payload: dict[str, Any], env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Merge local real-name applicant profile with explicit payload fields for apply?type=1."""
    prof = _load_local_owner_profile(env)
    fv = payload.get("field_values") if isinstance(payload.get("field_values"), dict) else {}

    def pick(*vals: Any) -> str:
        for v in vals:
            s = str(v or "").strip()
            if s:
                return s
        return ""

    summary = str(payload.get("summary") or "").strip()
    body_file_text = ""
    raw_bf = str(payload.get("body_file") or "").strip()
    if raw_bf:
        bf_path = Path(raw_bf).expanduser()
        if bf_path.is_file() and bf_path.suffix.lower() in {".txt", ".md"}:
            try:
                body_file_text = bf_path.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                body_file_text = ""
    phone = pick(
        fv.get("phone"),
        fv.get("mobile"),
        payload.get("phone"),
        prof.get("phone"),
        resolve_gd_ysqgk_phone("", dict(env)),
    )
    return {
        "name": pick(fv.get("name"), fv.get("applicant_name"), payload.get("applicant_name"), prof.get("name")),
        "company": pick(fv.get("company"), payload.get("company")),
        "idcard": pick(fv.get("idcard"), fv.get("id_card"), payload.get("idcard"), prof.get("id_card")).upper(),
        "postcode": pick(fv.get("postcode"), payload.get("postcode"), _extract_postcode_from_profile_files()),
        "address": pick(fv.get("address"), payload.get("address"), prof.get("address")),
        "phone": phone,
        "email": pick(fv.get("email"), payload.get("email"), prof.get("email")),
        "information_name": pick(
            fv.get("information_name"),
            fv.get("title"),
            payload.get("information_name"),
            payload.get("title"),
            summary,
        ),
        "doc_no": pick(fv.get("doc_no"), fv.get("business_license"), payload.get("doc_no")),
        "description": pick(
            fv.get("description"),
            fv.get("content"),
            payload.get("description"),
            payload.get("body"),
            payload.get("body_text"),
            body_file_text,
            summary,
        ),
        "way_of_providing": pick(fv.get("way_of_providing"), payload.get("way_of_providing"), "电子邮件"),
        "way_of_retrieving": pick(fv.get("way_of_retrieving"), payload.get("way_of_retrieving"), "网上获取"),
    }


def _open_pdf_module():
    try:
        import pymupdf as pdf_mod
        return pdf_mod
    except ImportError:
        try:
            import fitz as pdf_mod  # type: ignore[no-redef]
            return pdf_mod
        except ImportError:
            return None


def _collect_ysqgk_approved_paths(payload: Mapping[str, Any]) -> list[Path]:
    """Collect approved upload paths strictly from upload_map when present, else docs/attachments."""
    raw_paths: list[Path] = []
    seen: set[str] = set()

    def add_path(raw: Any) -> None:
        s = str(raw or "").strip()
        if not s:
            return
        p = Path(s).expanduser()
        key = str(p)
        if key not in seen:
            seen.add(key)
            raw_paths.append(p)

    umap = payload.get("upload_map")
    used_map = False
    if isinstance(umap, dict):
        for files in umap.values():
            if isinstance(files, list):
                for fp in files:
                    if str(fp or "").strip():
                        used_map = True
                        add_path(fp)
    if not used_map:
        for list_key in ("docs", "attachments"):
            items = payload.get(list_key)
            if isinstance(items, list):
                for fp in items:
                    add_path(fp)
    return raw_paths


def _count_ysqgk_upload_images(paths: list[Path]) -> tuple[int, list[str]]:
    """Calculate exact image count after PDF rendering and report unreadable/unsupported files."""
    total = 0
    errors: list[str] = []
    pdf_mod = None
    for p in paths:
        if not p.is_file():
            errors.append(f"附件文件不存在：{p.name}")
            continue
        ext = p.suffix.lower()
        if ext in _IMAGE_EXTS:
            total += 1
        elif ext == ".pdf":
            if pdf_mod is None:
                pdf_mod = _open_pdf_module()
            if pdf_mod is None:
                errors.append(f"当前环境缺少 PDF 转图依赖，无法转换附件：{p.name}")
                continue
            try:
                doc = pdf_mod.open(str(p))
            except Exception:
                errors.append(f"无法读取 PDF 附件：{p.name}")
                continue
            try:
                pages = len(doc)
            finally:
                doc.close()
            if pages <= 0:
                errors.append(f"PDF 附件无有效页面：{p.name}")
            else:
                total += pages
        else:
            errors.append(f"平台附件仅支持 jpg/jpeg/png/gif 图片或可转图 PDF，不支持：{p.name}")
    return total, errors


def _render_pdf_pages_to_jpg(pdf_path: Path, out_dir: Path, *, max_pages: int, file_idx: int = 0) -> tuple[list[str], str]:
    """Render all pages of a PDF into JPEG images without truncating pages beyond max_pages."""
    if max_pages <= 0 or not pdf_path.is_file():
        return [], f"无法读取 PDF 附件：{pdf_path.name}"
    pdf_mod = _open_pdf_module()
    if pdf_mod is None:
        return [], f"当前环境缺少 PDF 转图依赖，无法转换附件：{pdf_path.name}"
    out: list[str] = []
    safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", pdf_path.stem)[:32] or "attachment"
    try:
        doc = pdf_mod.open(str(pdf_path))
    except Exception:
        return [], f"无法读取 PDF 附件：{pdf_path.name}"
    try:
        if len(doc) > max_pages:
            return [], f"PDF《{pdf_path.name}》共 {len(doc)} 页，超过剩余可用图片配额（{max_pages} 张）"
        for idx in range(len(doc)):
            pix = doc[idx].get_pixmap(dpi=150)
            dest = out_dir / f"f{file_idx}_{safe_stem}_p{idx + 1}.jpg"
            pix.save(str(dest))
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
            if not dest.is_file():
                return [], f"PDF《{pdf_path.name}》第 {idx + 1} 页转图失败"
            out.append(str(dest))
    finally:
        doc.close()
    return out, ""


def _prepare_ysqgk_upload_images(
    payload: Mapping[str, Any],
    out_dir: Path,
    *,
    max_files: int = _DEFAULT_MAX_UPLOAD_IMAGES,
) -> tuple[list[str], str]:
    """Convert approved upload files to image paths for #attachments without dropping pages or adding unapproved files."""
    raw_paths = _collect_ysqgk_approved_paths(payload)
    if not raw_paths:
        return [], ""
    total_images, count_errors = _count_ysqgk_upload_images(raw_paths)
    if count_errors:
        return [], "；".join(count_errors)
    if total_images > max_files:
        return (
            [],
            f"已批准附件共需上传 {total_images} 张图片，超过平台上限（最多 {max_files} 张），请精简附件页数后重新确认。",
        )

    images: list[str] = []
    for file_idx, p in enumerate(raw_paths):
        ext = p.suffix.lower()
        if ext in _IMAGE_EXTS:
            images.append(str(p))
        elif ext == ".pdf":
            rendered, err = _render_pdf_pages_to_jpg(
                p,
                out_dir,
                max_pages=max_files - len(images),
                file_idx=file_idx,
            )
            if err:
                return [], err
            images.extend(rendered)
    if len(images) != total_images:
        return [], "部分附件转图失败，已中止上传以防遗漏材料。"
    return images, ""


def _format_ysqgk_date(value: Any) -> str:
    """Format unix epoch seconds/milliseconds or ISO date strings to YYYY-MM-DD."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        if raw.isdigit() and len(raw) >= 9:
            ts = float(raw)
        else:
            return raw[:10]
    if ts <= 0:
        return ""
    if ts > 10_000_000_000:
        ts /= 1000.0
    try:
        return dt.datetime.fromtimestamp(ts, ld.TZ).date().isoformat()
    except Exception:
        return ""


def _collect_ysqgk_response(
    resp: Any,
    *,
    received: set[str],
    raw_rows: list[dict[str, Any]],
    api_state: dict[str, Any],
) -> None:
    """Parse live ysqgk.gd.gov.cn business list responses and legacy JSON payloads."""
    if getattr(resp, "status", 0) != 200:
        return
    url = str(getattr(resp, "url", "") or "").lower()
    is_businesses = "api/wechat/businesses" in url or "/businesses" in url
    if not is_businesses and not any(k in url for k in ("apply", "ysq", "list", "query", "search")):
        return
    try:
        body = resp.json()
    except Exception:
        return
    if isinstance(body, dict) and "errcode" in body:
        errcode = body.get("errcode")
        if errcode in (0, "0"):
            payload = body.get("data")
            rows: list[Any] | None = None
            if isinstance(payload, dict):
                rows = next((payload[k] for k in ("data", "list", "records", "rows") if isinstance(payload.get(k), list)), None)
                if rows is None and payload.get("total") in (0, "0"):
                    rows = []
            elif isinstance(payload, list):
                rows = payload
            if isinstance(rows, list):
                received.add("list")
                raw_rows.extend(r for r in rows if isinstance(r, dict))
                api_state["ok"] = True
                api_state["error"] = ""
                api_state["count"] = len(rows)
            else:
                received.add("invalid")
        else:
            api_state["ok"] = False
            api_state["error"] = str(body.get("errmessage") or body.get("msg") or f"errcode={errcode}")
        return
    data = body.get("data") if isinstance(body, dict) else body
    if isinstance(data, dict):
        data = next((data[k] for k in ("list", "records", "rows", "data") if isinstance(data.get(k), list)), None)
    if isinstance(data, list):
        received.add("list")
        raw_rows.extend(r for r in data if isinstance(r, dict))
    else:
        received.add("invalid")


class GdYsqgkAdapter(BaseChannelAdapter):
    """广东省政府信息公开依申请系统 (`ysqgk.gd.gov.cn`) 短信验证码登录、查件与审批提交通道."""

    channel_id = "gd_ysqgk"
    display_name = "广东省政府信息公开依申请系统"
    portal_url = DEFAULT_GD_YSQGK_PORTAL_URL
    requires_call_brief = False

    def _resolve_apply_target(
        self,
        payload: Mapping[str, Any] | None = None,
        *,
        env: Mapping[str, str] = os.environ,
    ) -> tuple[str, bool, str]:
        """Resolve an apply-mode URL together with whether the recipient unit was explicitly verified."""
        data = payload if isinstance(payload, Mapping) else {}
        explicit = str(data.get("portal_url") or "").strip()
        if explicit.startswith(("https://", "http://")):
            url = _to_apply_url(explicit)
            m_uid = re.match(r"^https?://ysqgk\.gd\.gov\.cn/(\d{4,12})/", url, re.I)
            return url, True, (m_uid.group(1) if m_uid else "")
        unit_id = str(data.get("unit_id") or data.get("ysqgk_unit_id") or "").strip()
        if _UNIT_ID_RE.match(unit_id):
            return f"https://ysqgk.gd.gov.cn/{unit_id}/index", True, unit_id
        field_vals = data.get("field_values") if isinstance(data.get("field_values"), Mapping) else {}
        organ_txt = " ".join(
            str(x or "").strip()
            for x in (data.get("target_organ"), data.get("organ"), field_vals.get("target_organ"))
            if str(x or "").strip()
        )
        for organ_kw, mapped_id in _ysqgk_unit_id_map(env):
            if organ_kw in organ_txt:
                return f"https://ysqgk.gd.gov.cn/{mapped_id}/index", True, mapped_id
        env_url = str(env.get("GD_YSQGK_PORTAL_URL") or "").strip()
        if env_url.startswith(("https://", "http://")):
            return _to_apply_url(env_url), False, ""
        return DEFAULT_GD_YSQGK_APPLY_URL, False, ""

    def _resolve_portal_url(self, payload: dict[str, Any] | None = None) -> str:
        """Resolve a live unit-scoped URL (`/<unit_id>/query` or `/<unit_id>/index`) since bare root returns 404/error."""
        data = payload if isinstance(payload, dict) else {}
        apply_mode = str(data.get("portal_mode") or "").strip().lower() == "apply"
        if apply_mode:
            url, _, _ = self._resolve_apply_target(data, env=os.environ)
            return url
        explicit = str(data.get("portal_url") or "").strip()
        if explicit.startswith(("https://", "http://")):
            return explicit
        unit_id = str(data.get("unit_id") or data.get("ysqgk_unit_id") or "").strip()
        if _UNIT_ID_RE.match(unit_id):
            return f"https://ysqgk.gd.gov.cn/{unit_id}/query"
        env_url = os.environ.get("GD_YSQGK_PORTAL_URL", "").strip()
        if env_url.startswith(("https://", "http://")):
            return env_url
        return self.portal_url

    @property
    def login_url(self) -> str:
        return self._resolve_portal_url()

    def _is_logged_in_page(self, page: Any) -> bool:
        if getattr(self, "_verified_query_page", None) is page:
            return True
        url = str(getattr(page, "url", "") or "").lower()
        on_query_page = "/query" in url
        try:
            box_cnt = page.locator("#result-box:visible").count()
            row_cnt = page.locator("#query-result-table tr").count()
            if isinstance(box_cnt, int) and isinstance(row_cnt, int) and box_cnt > 0 and row_cnt > 0:
                return True
        except Exception:
            pass
        if on_query_page:
            try:
                body_txt = page.inner_text("body", timeout=800)
                if isinstance(body_txt, str) and "未能查询到相关申请" in body_txt:
                    return True
            except Exception:
                pass
        on_login_page = (
            "login" in url
            or page.locator(
                "#phone:visible, #captcha:visible, #vericode-frame:visible, .vericode-frame:visible, "
                "input[placeholder*='短信验证码']:visible, input[placeholder*='手机验证码']:visible"
            ).count() > 0
            or page.locator("button:has-text('获取验证码'):visible").count() > 0
        )
        has_workspace_marker = (
            page.locator("text=退出登录 >> visible=true").count() > 0
            or page.locator("text=我的申请 >> visible=true").count() > 0
            or page.locator("text=申请记录 >> visible=true").count() > 0
            or ((not on_query_page) and page.locator("text=处理状态 >> visible=true").count() > 0)
            or page.locator("text=个人中心 >> visible=true").count() > 0
        )
        return (not on_login_page) and has_workspace_marker

    def _prepare_login_page(self, page: Any) -> None:
        for sel in (
            "a:has-text('登录'):visible",
            "button:has-text('登录'):visible",
            "text=我想查看处理状态 >> visible=true",
            "text=处理状态查询 >> visible=true",
            "text=我的申请 >> visible=true",
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                try:
                    loc.click()
                    page.wait_for_timeout(1500)
                    return
                except Exception:
                    pass

    authenticate_with_sms_code = channel_login.login

    def _quick_login(self, run):
        import ai_page_helper as aph
        import captcha_solver
        from quick_login import Incomplete

        page = run.page
        mobile = resolve_gd_ysqgk_phone(run.phone, run.site.env)
        api_state: dict[str, Any] = {"ok": False, "error": "", "count": 0}
        captcha_api: dict[str, Any] = {"done": False, "ok": False, "error": ""}
        received: set[str] = set()
        raw_rows: list[dict[str, Any]] = []

        def _on_resp(resp: Any) -> None:
            url = str(getattr(resp, "url", "") or "").lower()
            if "api/wechat/captcha" in url and getattr(resp, "status", 0) in (200, 400, 422):
                try:
                    body = resp.json()
                except Exception:
                    body = None
                if isinstance(body, dict) and "errcode" in body:
                    captcha_api["done"] = True
                    captcha_api["ok"] = body.get("errcode") in (0, "0")
                    captcha_api["error"] = str(body.get("errmessage") or body.get("msg") or "")
                    return
            _collect_ysqgk_response(resp, received=received, raw_rows=raw_rows, api_state=api_state)

        page.on("response", _on_resp)
        try:
            visited = run.visit(self._resolve_portal_url())
            if visited or api_state["ok"]:
                if api_state["ok"]:
                    self._verified_query_page = page
                    run.feedback.reset()
                return "persistent_profile"
            self._prepare_login_page(page)
            for tab_txt in ("短信登录", "验证码登录", "手机验证码登录", "短信验证码登录"):
                tab = page.locator(f"text={tab_txt} >> visible=true").first
                if tab.count() > 0:
                    try:
                        tab.click()
                        page.wait_for_timeout(600)
                        break
                    except Exception:
                        pass

            phone_inp = page.locator(
                "#phone:visible, input[placeholder*='手机']:visible, input[type='tel']:visible, "
                "input[name*='phone']:visible, input[name*='mobile']:visible"
            ).first
            run.fill(phone_inp, mobile, "phone")
            # Optional graphic captcha before sending SMS
            cap_code = ""
            cap_inp = page.locator(
                "#imageCaptcha:visible, input[placeholder*='图形']:visible, input[placeholder*='图片']:visible, "
                "input[name*='imageCaptcha']:visible, input[name*='picCode']:visible, input[name*='captcha']:visible"
            ).first

            def _solve_query_picture() -> str:
                if not cap_inp.count():
                    return ""
                image = aph.find_nearby_captcha_image(
                    page,
                    cap_inp,
                    extra_selectors=(".with-captcha-image:visible",),
                    trigger_focus=False,
                )
                run.picture(cap_inp, image, captcha_solver.CaptchaSpec(label="广东依申请公开图形验证码"))
                try:
                    val = cap_inp.input_value(timeout=1000)
                    return val.strip() if isinstance(val, str) else ""
                except Exception:
                    return ""

            cap_code = _solve_query_picture()
            send_btn = page.locator(
                "#vericode-frame:visible, .vericode-frame:visible, "
                "button:has-text('获取验证码'):visible, button:has-text('发送验证码'):visible, "
                "a:has-text('获取验证码'):visible, span:has-text('获取验证码'):visible, "
                "button:has-text('发送短信'):visible"
            ).first
            preset = run.site.env.get("GD_YSQGK_SMS_PRESET") or "guangdong-sso-auth"
            with run.lease(preset) as since:
                if not run.leased:
                    raise Incomplete("sms")
                max_attempts = 2 if cap_inp.count() else 1
                for attempt in range(max_attempts):
                    if attempt > 0:
                        if getattr(run.site, "remaining_sms", 0) <= 0:
                            raise Incomplete("picture_code")
                        try:
                            ok_btn = page.locator("#alert-modal:visible .okBtn").first
                            if ok_btn.count() > 0:
                                ok_btn.click(timeout=2000)
                        except Exception:
                            pass
                        page.wait_for_timeout(700)
                        run.feedback.reset()
                        cap_code = _solve_query_picture()
                    captcha_api.update(done=False, ok=False, error="")
                    run.click(send_btn, "send")
                    for _ in range(6):
                        if captcha_api["done"]:
                            break
                        page.wait_for_timeout(400)
                    if not captcha_api["done"] or captcha_api["ok"]:
                        break
                    if attempt + 1 >= max_attempts:
                        run.feedback.reset()
                        raise Incomplete("picture_code")
                otp = run.receive(since)
            otp_inp = page.locator(
                "input#captcha:visible, input[placeholder*='短信']:visible, "
                "input[name*='sms']:visible, input[name*='code']:visible, input[placeholder*='验证码']:visible"
            ).first
            if otp_inp.count() and cap_inp.count():
                # Avoid refilling #imageCaptcha if generic placeholder matched first
                try:
                    if otp_inp.get_attribute("id") == "imageCaptcha":
                        otp_inp = page.locator(
                            "input#captcha:visible, input[placeholder*='短信']:visible, input[placeholder*='验证码']:visible"
                        ).last
                except Exception:
                    pass
            run.fill(otp_inp, otp, "phone")
            # Clear any pre-submit response state before clicking submit
            api_state.update(ok=False, error="", count=0)
            submit_btn = page.locator(
                "#submit:visible, span#submit:visible, span.btn.ok:visible, .okBtn:visible, "
                "button:has-text('登录'):visible, button:has-text('查询'):visible, "
                "button:has-text('确定'):visible, button:has-text('确认'):visible, input[type='submit']:visible"
            ).first
            run.click(submit_btn, "confirm")
            for _ in range(24):
                page.wait_for_timeout(500)
                if api_state["ok"]:
                    self._verified_query_page = page
                    # Clear login_feedback so query.js empty-result alert title never triggers ambiguous failure
                    run.feedback.reset()
                    # query.js skips sessionStorage when total == 0; persist query-args so check_session replays live
                    try:
                        page.evaluate(
                            """(args) => {
                                try {
                                    if (!sessionStorage.getItem('query-args')) {
                                        sessionStorage.setItem('query-args', JSON.stringify(args));
                                    }
                                } catch (e) {}
                            }""",
                            {"phone": mobile, "captcha": otp, "imageCode": cap_code},
                        )
                    except Exception:
                        pass
                    return "sms"
                if api_state["error"]:
                    run.feedback.reset()
                    raise Incomplete("sms")
                if self._is_logged_in_page(page):
                    run.feedback.reset()
                    return "sms"
                run.inspect()
            raise Incomplete("timeout")
        finally:
            try:
                page.remove_listener("response", _on_resp)
            except Exception:
                pass

    def _wait_for_query_replay(self, page: Any, api_state: dict[str, Any]) -> None:
        """Wait briefly when restored sessionStorage triggers query.js auto-replay."""
        if api_state["ok"] or api_state["error"]:
            return
        try:
            has_saved = bool(page.evaluate("() => Boolean(sessionStorage.getItem('query-args'))"))
        except Exception:
            has_saved = False
        if not has_saved:
            return
        for _ in range(8):
            if api_state["ok"] or api_state["error"]:
                return
            page.wait_for_timeout(500)

    def check_session(self) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="playwright_missing",
                note="当前环境未安装 Playwright",
            )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            page = None
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                api_state: dict[str, Any] = {"ok": False, "error": "", "count": 0}
                received: set[str] = set()
                raw_rows: list[dict[str, Any]] = []
                page.on(
                    "response",
                    lambda r: _collect_ysqgk_response(r, received=received, raw_rows=raw_rows, api_state=api_state),
                )
                resp = page.goto(self._resolve_portal_url(), wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                self._wait_for_query_replay(page, api_state)
                if api_state["ok"] or self._is_logged_in_page(page):
                    self.sessions.persist_authenticated_context(self.channel_id, ctx, page)
                    return self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_OK",
                        auth_method="persistent_profile",
                        note=f"{self.display_name}持久会话有效",
                    )
                if api_state["error"]:
                    return self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_REQUIRED",
                        auth_method="sms_otp",
                        note=f"{self.display_name}需要手机短信验证码登录",
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.channel_id,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "note": f"{self.display_name}网站暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }
                return self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="sms_otp",
                    note=f"{self.display_name}需要手机短信验证码登录",
                )
            finally:
                if getattr(self, "_verified_query_page", None) is page:
                    self._verified_query_page = None
                ctx.close()

    @trace.reading("list")
    def fetch_applications(self, *, limit: int = 50) -> dict[str, Any]:
        """Read-only fetch of submitted Guangdong info disclosure applications & reply status."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询广东政府信息公开申请记录") from exc

        chrome_bin = sm.resolve_chromium_bin()
        raw_rows: list[dict[str, Any]] = []
        received: set[str] = set()
        api_state: dict[str, Any] = {"ok": False, "error": "", "count": 0}

        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            page = None
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                def _on_resp(resp: Any) -> None:
                    _collect_ysqgk_response(resp, received=received, raw_rows=raw_rows, api_state=api_state)

                page.on("response", _on_resp)
                resp = page.goto(self._resolve_portal_url(), wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                self._wait_for_query_replay(page, api_state)
                if api_state["error"]:
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": f"{self.display_name}未登录或会话已过期，请先短信验证码登录。",
                        "applications": [],
                    }
                if not api_state["ok"] and not self._is_logged_in_page(page):
                    if login_feedback.page_site_down(page, resp):
                        return {
                            "ok": False,
                            "status": "SITE_DOWN",
                            "reason": "site_down",
                            "channel": self.channel_id,
                            "detail": f"{self.display_name}网站暂时打不开，稍后自动重试",
                            "applications": [],
                        }
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": f"{self.display_name}未登录或会话已过期，请先短信验证码登录。",
                        "applications": [],
                    }
                if not api_state["ok"]:
                    for nav in ("我的申请", "申请记录", "处理状态"):
                        el = page.locator(f"text={nav} >> visible=true").first
                        if el.count() > 0:
                            try:
                                el.click()
                                page.wait_for_timeout(2000)
                                break
                            except Exception:
                                pass

                apps: list[dict[str, Any]] = []
                seen: set[str] = set()
                if not _valid_list(received, raw_rows):
                    return dict(trace.unreadable(self.channel_id), applications=[])
                for row in raw_rows:
                    aid = str(row.get("applyNo") or row.get("sqbh") or row.get("code") or row.get("id") or "").strip()
                    if aid in seen:
                        continue
                    seen.add(aid)
                    apps.append(
                        {
                            "apply_no": aid,
                            "organ": str(
                                row.get("organName")
                                or row.get("sljg")
                                or row.get("deptName")
                                or row.get("unit_name")
                                or ""
                            ).strip(),
                            "title": str(row.get("title") or row.get("sqnr") or row.get("content") or "").strip()[:100],
                            "status": str(
                                row.get("statusName")
                                or row.get("blzt")
                                or row.get("full_status")
                                or row.get("status")
                                or ""
                            ).strip(),
                            "submitted_at": _format_ysqgk_date(
                                row.get("applyTime")
                                or row.get("sqsj")
                                or row.get("createTime")
                                or row.get("applied_at")
                            ),
                            "replied_at": _format_ysqgk_date(
                                row.get("replyTime") or row.get("dfsj") or row.get("replied_at")
                            ),
                        }
                    )
                    if len(apps) >= limit:
                        break
                self.sessions.persist_authenticated_context(self.channel_id, ctx, page)
            finally:
                if getattr(self, "_verified_query_page", None) is page:
                    self._verified_query_page = None
                ctx.close()

        return {
            "ok": True,
            "status": "AUTH_OK",
            "channel": self.channel_id,
            "fetched_at": int(time.time()),
            "count": len(apps),
            "applications": apps,
        }

    @staticmethod
    def summarize_application_updates(
        snapshot: dict[str, Any],
        prev_snapshot: dict[str, Any] | None = None,
        *,
        today: dt.date | None = None,
    ) -> list[dict[str, str]]:
        """Detect new replies and 20-working-day statutory deadline alerts for Guangdong info disclosure."""
        ref_day = today or dt.datetime.now(ld.TZ).date()
        prev_map = {
            str(x.get("apply_no") or ""): str(x.get("status") or "")
            for x in ((prev_snapshot or {}).get("applications") or [])
        }
        prev_stage_map = {
            str(x.get("apply_no") or ""): str(x.get("deadline_alert_stage") or "")
            for x in ((prev_snapshot or {}).get("applications") or [])
            if x.get("apply_no")
        }
        alerts: list[dict[str, Any]] = []
        for item in snapshot.get("applications") or []:
            ano = str(item.get("apply_no") or "").strip()
            organ = str(item.get("organ") or "受理机关").strip()
            title = str(item.get("title") or "政府信息公开申请").strip()[:60]
            st = str(item.get("status") or "").strip()
            sub_at = str(item.get("submitted_at") or "").strip()
            rep_at = str(item.get("replied_at") or "").strip()
            replied = any(k in st for k in ("已答复", "已办结", "完成")) or bool(rep_at)
            base_meta = {
                "apply_no": ano,
                "case_ref": ano,
                "organ": organ,
                "title": title,
                "subject": f"{organ}：{title}",
                "date": (rep_at or sub_at)[:10],
            }

            if prev_snapshot is not None and ano and prev_map.get(ano) != st:
                tag = "信息公开收到答复" if replied else "信息公开进度变更"
                alerts.append({**base_meta, "tag": tag, "summary": f"{organ} · {ano}（{title} → {st or '更新'}）"})
                if replied:
                    continue

            if not replied and len(sub_at) >= 10:
                try:
                    dl = ld.deadline_for("info_disclosure", sub_at[:10])
                    due_day = dt.date.fromisoformat(ld.stored_dates(dl)["date"])
                    left = (due_day - ref_day).days
                    if left <= 3:
                        stage = "overdue" if left < 0 else "due_soon"
                        if ano:
                            item["deadline_alert_stage"] = stage
                        prev_stage = prev_stage_map.get(ano, "") if ano else ""
                        if prev_stage == stage or (prev_stage == "overdue" and stage == "due_soon"):
                            continue
                        tag = "信息公开超20工作日未答复" if left < 0 else "信息公开20工作日答复临期"
                        alerts.append(
                            {
                                **base_meta,
                                "tag": tag,
                                "due_date": due_day.isoformat(),
                                "deadline_hint": f"20工作日法定答复期至 {due_day.isoformat()}",
                                "summary": f"{organ} · {ano or title}（申请日 {sub_at[:10]}，20工作日法定答复期至 {due_day.isoformat()}）",
                            }
                        )
                except Exception:
                    pass
        return alerts

    @staticmethod
    def _default_ysqgk_agent_goal(organ: str, summary: str) -> str:
        return (
            f"在广东省政府信息公开公开申请入口（无需先到查询页登录）进入或选择目标受理机关「{organ}」，"
            f"点击公民申请入口，核对或填写实名申请人信息与所需政府信息描述（{summary[:80]}），"
            "上传已过门禁的申请附件材料，完成提交校验并点击最终提交以获取受理查询编号回执。"
        )

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        if channel_login.anonymous(payload):
            raise AdapterError("政府信息公开申请依法要求申请人实名身份信息，不支持匿名模式。")
        organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not organ:
            raise AdapterError("广东省政府信息公开预填失败：缺少目标受理机关 target_organ")
        if not summary:
            raise AdapterError("广东省政府信息公开预填失败：缺少公开内容摘要 summary")
        payload = dict(payload)
        if not payload.get("prefill_spec_json") and not str(payload.get("agent_goal") or "").strip():
            payload["agent_goal"] = self._default_ysqgk_agent_goal(organ, summary)
        if not payload.get("upload_map"):
            all_up = [str(p) for p in [*(payload.get("docs") or []), *(payload.get("attachments") or [])] if str(p).strip()]
            if all_up:
                payload["upload_map"] = {"attachment_files": all_up}
        if not payload.get("prefill_spec_json"):
            cur_paths = _collect_ysqgk_approved_paths(payload)
            has_id_proof = any(
                any(kw in p.name.lower() for kw in ("身份", "idcard", "id_card"))
                for p in cur_paths
            )
            if not has_id_proof:
                default_id = _find_default_id_proof_file()
                if default_id is not None:
                    import approval_files as _af

                    scope = _af._scope.get()
                    pinned = scope.copy(str(default_id)) if scope else str(default_id)
                    umap = {
                        str(k): list(v)
                        for k, v in (payload.get("upload_map") or {}).items()
                        if isinstance(v, list)
                    }
                    umap["identity_proof"] = [pinned]
                    payload["upload_map"] = umap

            form_vals = _load_ysqgk_form_values(payload)
            limit_errors = _validate_ysqgk_text_limits(form_vals)
            if limit_errors:
                raise AdapterError("广东省政府信息公开预填失败：" + "；".join(limit_errors) + "，请精简后再预填。")
            norm_fv = dict(payload.get("field_values") or {}) if isinstance(payload.get("field_values"), dict) else {}
            if form_vals["information_name"]:
                norm_fv["information_name"] = form_vals["information_name"]
            if form_vals["doc_no"]:
                norm_fv["doc_no"] = form_vals["doc_no"]
            if form_vals["description"]:
                norm_fv["description"] = form_vals["description"]
            if norm_fv:
                payload["field_values"] = norm_fv
            final_paths = _collect_ysqgk_approved_paths(payload)
            if final_paths:
                max_images = _ysqgk_limits()["max_images"]
                total_images, img_errors = _count_ysqgk_upload_images(final_paths)
                if img_errors:
                    raise AdapterError("广东省政府信息公开预填失败：" + "；".join(img_errors))
                if total_images > max_images:
                    raise AdapterError(
                        f"广东省政府信息公开预填失败：待上传附件共需 {total_images} 张图片，超过平台上限（最多 {max_images} 张），请精简页数后再预填。"
                    )
        gate_report = self._run_gate_check(payload)
        if not gate_report["passed"]:
            raise AdapterError("硬门禁拦截，拒绝生成信息公开待批单：\n- " + "\n- ".join(gate_report["errors"]))
        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"{self.display_name} → {organ}",
            summary=summary,
            payload=payload,
            gate_report=gate_report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record)

    def _submit_native_ysqgk_apply_form(
        self,
        page: Any,
        *,
        approval_id: str,
        payload: dict[str, Any],
        target_url: str,
        env: Mapping[str, str] = os.environ,
    ) -> dict[str, Any]:
        """Deterministically fill, verify via captcha+SMS, and submit ysqgk.gd.gov.cn/<unit_id>/apply?type=1."""
        from contextlib import ExitStack
        import captcha_solver
        import sms_relay as sr
        from adapters.base import resolve_captcha_code
        from submission_evidence import checked_execution

        form = _load_ysqgk_form_values(payload, env=env)
        missing: list[str] = []
        if not form["name"]:
            missing.append("申请人姓名")
        if not _IDCARD_RE.fullmatch(form["idcard"]):
            missing.append("有效身份证号码")
        if not _POSTCODE_RE.fullmatch(form["postcode"]):
            missing.append("6位邮政编码")
        if not form["address"]:
            missing.append("通信地址")
        if not PHONE_RE.fullmatch(form["phone"]):
            missing.append("有效联系人手机号")
        if not _EMAIL_RE.fullmatch(form["email"]):
            missing.append("有效联系人邮箱")
        if not form["information_name"]:
            missing.append("所需政府信息文件名称")
        if missing:
            return {
                "ok": False,
                "confirmed": False,
                "not_submitted": True,
                "status": "NEEDS_USER_INPUT",
                "note": "申请表必填实名信息或公开文件名称缺失/格式有误（确认尚未提交）：" + "、".join(missing),
            }
        limit_errors = _validate_ysqgk_text_limits(form, env=env)
        if limit_errors:
            return {
                "ok": False,
                "confirmed": False,
                "not_submitted": True,
                "status": "NEEDS_USER_INPUT",
                "note": "申请内容超过平台字数上限（确认尚未提交）：" + "；".join(limit_errors) + "，请精简正文并重新确认后再提交。",
            }

        expected_uid = ""
        m_uid = re.match(r"^https?://ysqgk\.gd\.gov\.cn/(\d{4,12})/", str(target_url or ""), re.I)
        if m_uid:
            expected_uid = m_uid.group(1)
        if expected_uid:
            cur_url = str(getattr(page, "url", "") or "")
            if cur_url and f"/{expected_uid}/" not in cur_url:
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": f"页面实际地址（{cur_url}）与目标单位编号（{expected_uid}）不一致，为防错发已确认尚未提交。",
                }
            try:
                uid_loc = page.locator("input[name='unit_id']").first
                if uid_loc.count() > 0 and callable(getattr(uid_loc, "input_value", None)):
                    page_uid = str(uid_loc.input_value(timeout=1000) or "").strip()
                    if page_uid and page_uid != expected_uid:
                        return {
                            "ok": False,
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": f"页面表单受理单位编号（{page_uid}）与目标单位编号（{expected_uid}）不一致，为防错发已确认尚未提交。",
                        }
            except Exception:
                pass

        def _fill(sel: str, value: str) -> None:
            loc = page.locator(sel).first
            if loc.count() > 0:
                loc.fill(value)

        _fill("#name", form["name"])
        if form["company"]:
            _fill("#company", form["company"])
        _fill("#idcard", form["idcard"])
        _fill("#postcode", form["postcode"])
        _fill("#address", form["address"])
        _fill("#phone", form["phone"])
        try:
            page.locator("#phone").first.dispatch_event("input")
            page.locator("#phone").first.dispatch_event("blur")
        except Exception:
            pass
        _fill("#email", form["email"])
        _fill("#information_name", form["information_name"])
        if form["doc_no"]:
            _fill("#business_license", form["doc_no"])
        if form["description"]:
            _fill("#content", form["description"])

        for radio_name, want in (
            ("way_of_providing", form["way_of_providing"]),
            ("way_of_retrieving", form["way_of_retrieving"]),
        ):
            radio = page.locator(f"input[name='{radio_name}'][value='{want}']").first
            if radio.count() > 0:
                try:
                    radio.check(timeout=2000)
                except Exception:
                    pass

        with tempfile.TemporaryDirectory(prefix="ysqgk_img_") as tmp_name:
            tmp_dir = Path(tmp_name)
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass
            max_images = _ysqgk_limits(env)["max_images"]
            image_paths, img_err = _prepare_ysqgk_upload_images(payload, tmp_dir, max_files=max_images)
            if img_err:
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": f"附件校验未通过（确认尚未提交）：{img_err}",
                }
            if not image_paths:
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": "审批单中未包含可上传的身份证明图片附件（确认尚未提交），请先重新预填确认后再提交。",
                }
            file_inp = page.locator("#attachments, input[type='file']").first
            if file_inp.count() <= 0:
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": "申请页面缺少身份证明上传控件（确认尚未提交）。",
                }
            file_inp.set_input_files(image_paths)
            page.wait_for_timeout(800)
            try:
                alert_vis = page.locator("#alert-modal:visible").count() > 0
            except Exception:
                alert_vis = False
            if alert_vis:
                alert_txt = ""
                try:
                    alert_txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=1000).strip()
                except Exception:
                    pass
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": f"身份证明附件上传被网站拦截（确认尚未提交）：{alert_txt or '文件格式或大小不符'}",
                }
            try:
                uploaded_cnt = page.locator(".file-msg:visible").count()
            except Exception:
                uploaded_cnt = 1
            if uploaded_cnt <= 0:
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": "身份证明附件未成功挂载到页面列表（确认尚未提交）。",
                }

            sms_send_state: dict[str, Any] = {"done": False, "ok": False, "error": ""}

            def _on_captcha_resp(resp: Any) -> None:
                url = str(getattr(resp, "url", "") or "").lower()
                if "api/wechat/captcha" not in url:
                    return
                try:
                    body = resp.json()
                except Exception:
                    return
                if isinstance(body, dict) and "errcode" in body:
                    sms_send_state["done"] = True
                    sms_send_state["ok"] = body.get("errcode") in (0, "0")
                    sms_send_state["error"] = str(body.get("errmessage") or body.get("msg") or "")

            page.on("response", _on_captcha_resp)
            try:
                if not sr.is_sms_relay_configured(dict(env), autonomous=True):
                    return {
                        "ok": False,
                        "confirmed": False,
                        "not_submitted": True,
                        "status": "NEEDS_USER_INPUT",
                        "note": "当前环境未配置静默短信中继，无法自动完成提交前短信验证（确认尚未提交）。",
                    }
                preset = str(env.get("GD_YSQGK_SMS_PRESET") or "guangdong-sso-auth").strip()
                words = sr.CHANNEL_SMS_DEFAULTS.get(self.channel_id, {}).get("keywords") or ("政务短信平台", "信息公开")
                with ExitStack() as stack:
                    leased = False
                    try:
                        info = stack.enter_context(
                            sr.silent_sms_lease(
                                self.channel_id,
                                preset=preset,
                                ttl_seconds=60,
                                autonomous=True,
                                env=dict(env),
                            )
                        )
                        leased = not (info or {}).get("skipped")
                    except sr.SmsRelayError:
                        hold = sr.Hold(words, env=dict(env))
                        if hold.lease:
                            stack.callback(hold.end, True)
                            leased = True
                    if not leased:
                        return {
                            "ok": False,
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": "静默短信拦截租约申请失败，未能进入提交验证（确认尚未提交）。",
                        }
                    since_ms = int(time.time() * 1000) - 2000
                    sms_dispatched = False
                    last_err = ""
                    for attempt in range(1, 4):
                        cap_img = page.locator("#with-captcha-image:visible").first
                        cap_inp = page.locator("#image-code:visible").first
                        send_btn = page.locator("#vericode-frame:visible").first
                        if cap_img.count() <= 0 or cap_inp.count() <= 0 or send_btn.count() <= 0:
                            last_err = "提交页缺少图形验证码或获取验证码控件"
                            break
                        shot = self.sessions.artifact_path(self.channel_id, "apply_captcha")
                        cap_img.screenshot(path=str(shot))
                        try:
                            cap_code, _ = resolve_captcha_code(
                                challenges=self.challenges,
                                image_path=shot,
                                spec=captcha_solver.CaptchaSpec(label="广东依申请公开提交图形验证码"),
                                channel=self.channel_id,
                                attempt=attempt,
                                first_caption="",
                                retry_caption="",
                                allow_human_fallback=False,
                            )
                        except AdapterError as exc:
                            last_err = str(exc)
                            try:
                                cap_img.click(timeout=2000)
                                page.wait_for_timeout(700)
                            except Exception:
                                pass
                            continue
                        cap_inp.fill(cap_code)
                        sms_send_state.update(done=False, ok=False, error="")
                        since_ms = int(time.time() * 1000) - 2000
                        send_btn.click(timeout=5000)
                        for _ in range(12):
                            if sms_send_state["done"]:
                                break
                            try:
                                if page.locator("#vericode-loading:visible").count() > 0:
                                    sms_send_state.update(done=True, ok=True, error="")
                                    break
                            except Exception:
                                pass
                            page.wait_for_timeout(500)
                        if sms_send_state["ok"]:
                            sms_dispatched = True
                            break
                        last_err = sms_send_state["error"] or "图形验证码未通过"
                        try:
                            ok_btn = page.locator("#alert-modal:visible .okBtn").first
                            if ok_btn.count() > 0:
                                ok_btn.click(timeout=2000)
                        except Exception:
                            pass
                        page.wait_for_timeout(800)

                    if not sms_dispatched:
                        return {
                            "ok": False,
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": f"提交前发送短信验证码失败（确认尚未提交）：{last_err}",
                        }

                    try:
                        otp = sr.poll_sms_otp(
                            self.channel_id,
                            since_ms=since_ms,
                            keywords=words,
                            timeout_seconds=45.0,
                            env=dict(env),
                            extract=sr.unique_login_code,
                        )
                    except sr.SmsRelayError as exc:
                        return {
                            "ok": False,
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": f"未能在规定时间内收到短信验证码（确认尚未提交）：{exc}",
                        }
                    if not otp:
                        return {
                            "ok": False,
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": "未读到有效的提交短信验证码（确认尚未提交）。",
                        }
                    _fill("#code", otp)
            finally:
                try:
                    page.remove_listener("response", _on_captcha_resp)
                except Exception:
                    pass

            try:
                before_body = page.inner_text("body")
            except Exception:
                before_body = ""

            page.locator("#submit-btn:visible").first.click(timeout=5000)
            confirm_ready = False
            alert_seen = False
            for _ in range(10):
                try:
                    if page.locator("#confirm-modal:visible").count() > 0:
                        confirm_ready = True
                        break
                    if page.locator("#alert-modal:visible").count() > 0:
                        alert_seen = True
                        break
                except Exception:
                    pass
                page.wait_for_timeout(300)

            if alert_seen or not confirm_ready:
                tips: list[str] = []
                try:
                    err_locs = page.locator(".error-tip:visible")
                    for idx in range(min(err_locs.count(), 5)):
                        t = err_locs.nth(idx).inner_text(timeout=500).strip()
                        if t:
                            tips.append(t)
                except Exception:
                    pass
                try:
                    m_txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=500).strip()
                    if m_txt:
                        tips.append(m_txt)
                except Exception:
                    pass
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "note": "表单前端校验未通过（确认尚未提交）：" + ("；".join(dict.fromkeys(tips)) or "未弹出确认提交窗口"),
                }

            # Single-shot final submission click inside #confirm-modal; wait for the actual POST navigation.
            expect_nav = getattr(page, "expect_navigation", None)
            if callable(expect_nav):
                try:
                    with expect_nav(wait_until="domcontentloaded", timeout=30000):
                        page.locator("#confirm-modal:visible .okBtn").first.click(timeout=5000)
                except Exception:
                    pass
            else:
                page.locator("#confirm-modal:visible .okBtn").first.click(timeout=5000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20000)
                except Exception:
                    pass
            page.wait_for_timeout(2000)

            shot = self.sessions.artifact_path(self.channel_id, "submit_receipt")
            try:
                page.screenshot(path=str(shot), full_page=True)
                os.chmod(shot, 0o600)
            except Exception:
                pass

            after_url = str(getattr(page, "url", "") or target_url)
            try:
                after_body = page.inner_text("body")
            except Exception:
                after_body = ""

            server_errors: list[str] = []
            try:
                raw_cfg_errs = page.evaluate(
                    "() => (window._CONFIG && window._CONFIG.errors) ? Object.values(window._CONFIG.errors).flat() : []"
                )
                if isinstance(raw_cfg_errs, list):
                    server_errors.extend(str(x).strip() for x in raw_cfg_errs if str(x).strip())
            except Exception:
                pass
            if "/apply" in after_url.lower():
                try:
                    if page.locator("#alert-modal:visible").count() > 0:
                        txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=1000).strip()
                        if txt:
                            server_errors.append(txt)
                except Exception:
                    pass
            if server_errors and "/apply" in after_url.lower():
                return {
                    "ok": False,
                    "confirmed": False,
                    "not_submitted": True,
                    "status": "NEEDS_USER_INPUT",
                    "portal_url": after_url,
                    "screenshot": str(shot) if shot.is_file() else "",
                    "note": "平台服务端校验驳回（确认尚未提交）：" + "；".join(dict.fromkeys(server_errors))[:220],
                }

            receipt_kws = ("查询编号", "受理编号", "申请编号", "查询码", "受理回执", "提交成功", "申请已提交", "您的申请已提交")
            evidence, code = submission_text_evidence(after_body, before_body, receipt_kws)
            if evidence or code:
                res = {
                    "ok": True,
                    "confirmed": True,
                    "status": "SUBMITTED",
                    "approval_id": approval_id,
                    "receipt_no": code,
                    "completed_by": f"receipt_keyword:{evidence or code}",
                    "portal_url": after_url,
                    "screenshot": str(shot) if shot.is_file() else "",
                    "detail": evidence or code,
                }
                return checked_execution({"channel": self.channel_id}, res)

            return {
                "ok": False,
                "confirmed": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "portal_url": after_url,
                "screenshot": str(shot) if shot.is_file() else "",
                "detail": "表单提交后未检测到明确受理编号或成功回执，已锁定防重。",
            }

    def _commit_live_ysqgk_submission(self, approval_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute live government information disclosure submission (native apply?type=1 form with WebAgent fallback)."""
        organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        agent_goal = str(payload.get("agent_goal") or "").strip() or self._default_ysqgk_agent_goal(organ, summary)
        resolved_entry, recipient_verified, _ = self._resolve_apply_target(payload)
        if not recipient_verified:
            return {
                "ok": False,
                "confirmed": False,
                "not_submitted": True,
                "status": "NEEDS_USER_INPUT",
                "note": (
                    f"未找到受理机关「{organ or '未指定'}」对应的广东政府信息公开平台单位编号（unit_id），"
                    "为防止错发至默认受理机关已确认尚未提交；请在请求中补充 unit_id / portal_url，"
                    "或在 channels.local.json / GD_YSQGK_UNIT_MAP_JSON 中配置该机关映射后重试。"
                ),
            }
        import auth_challenge as ac
        import web_agent_runner as war
        from playwright.sync_api import sync_playwright
        from submission_evidence import checked_execution

        target_url = _to_apply_form_url(resolved_entry)
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        if organ and "target_organ" not in field_values:
            field_values["target_organ"] = organ
        if summary and "summary" not in field_values:
            field_values["summary"] = summary
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
        send_photo = None
        send_text = None
        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_tok and tg_cid:
            try:
                import tg_client as _tg

                send_photo = lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap)
                send_text = lambda m: _tg.tg_send_text(tg_tok, tg_cid, m)
            except Exception:
                send_photo, send_text = None, None
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(30000)
                self.sessions.restore_browser(ctx, self.channel_id)
                resp = page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1800)
                if login_feedback.page_site_down(page, resp):
                    return {
                        "ok": False,
                        "confirmed": False,
                        "not_submitted": True,
                        "status": "NEEDS_USER_INPUT",
                        "note": f"{self.display_name}网站暂时打不开或正在维护，已确认尚未提交，请稍后重试。",
                    }
                if page.locator("#apply-form").count() > 0 and page.locator("#submit-btn").count() > 0:
                    return self._submit_native_ysqgk_apply_form(
                        page,
                        approval_id=approval_id,
                        payload=payload,
                        target_url=target_url,
                    )
                runner = war.WebAgentRunner(
                    session_mgr=self.sessions,
                    channel=self.channel_id,
                    artifact_dir=self.sessions.artifacts_dir,
                    challenge_store=ac.AuthChallengeStore(),
                    notify_photo_fn=send_photo,
                    notify_text_fn=send_text,
                )
                result = runner.run(
                    page,
                    goal=agent_goal,
                    portal_url=target_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=True,
                    approval_id=approval_id,
                    max_steps=int(payload.get("max_steps") or 18),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
                return checked_execution({"channel": self.channel_id}, result)
            finally:
                ctx.close()

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        rec = execution_record(self.approvals.claim_for_commit, approval_id)
        payload = rec["payload"]
        if channel_login.anonymous(payload):
            self.approvals.release_commit_claim(approval_id, reason="anonymous_not_supported")
            raise AdapterError("安全红线：政府信息公开不支持匿名模式，已拦截提交。")
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=payload)
            else:
                receipt = self._commit_live_ysqgk_submission(approval_id, payload)
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"政府信息公开提交过程中断或超时，结果待人工核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "提交结果未获平台明确回执，已锁定防止重复提交，请先登录依申请公开平台核查。",
            }
        if isinstance(receipt, dict) and receipt.get("status") == "NEEDS_USER_INPUT":
            detail = str(receipt.get("note") or "提交前网站校验未通过或弹出待确认项（确认尚未提交）")
            self.approvals.mark_needs_input(approval_id, detail, receipt=receipt)
            return {"ok": False, "status": "NEEDS_USER_INPUT", "approval_id": approval_id, "detail": detail, "receipt": receipt}
        if not adapter_receipt(receipt, submit_fn):
            self.approvals.mark_unknown(approval_id, f"未检测到明确受理编号回执：{receipt}")
            return {"ok": False, "status": "SUBMISSION_UNKNOWN", "approval_id": approval_id}
        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}
