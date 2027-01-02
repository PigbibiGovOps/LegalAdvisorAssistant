#!/usr/bin/env python3
"""Configuration, target resolution, validation, and attachment helpers for gd_ysqgk."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .base import AdapterError

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
DEFAULT_GD_YSQGK_PORTAL_URL = "https://ysqgk.gd.gov.cn/200001/query"
DEFAULT_GD_YSQGK_APPLY_URL = "https://ysqgk.gd.gov.cn/200001/index"
UNIT_ID_RE = re.compile(r"^\d{4,12}$")
KNOWN_YSQGK_UNIT_IDS: tuple[tuple[str, str], ...] = (
    ("广州市公安局", "200019"),
    ("广州市政务服务和数据管理局", "200043"),
    ("广州市政数局", "200043"),
    ("广州市人民政府办公厅", "200001"),
    ("广州市人民政府", "200001"),
)

POSTCODE_RE = re.compile(r"^\d{6}$")
IDCARD_RE = re.compile(r"^(?:\d{15}|\d{17}[0-9Xx])$")
EMAIL_RE = re.compile(r"^[A-Za-z\d]+(?:[-_.][A-Za-z\d]+)*@(?:[A-Za-z\d]+[-.])+[A-Za-z\d]{2,16}$")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif"}
DEFAULT_MAX_UPLOAD_IMAGES = 5
DEFAULT_MAX_TITLE_CHARS = 200
DEFAULT_MAX_DOC_NO_CHARS = 100
DEFAULT_MAX_DESC_CHARS = 4000
ID_PROOF_NAMES = (
    "申请人身份证明材料.pdf",
    "申请人身份证明材料.jpg",
    "申请人身份证明材料.png",
    "有效身份证件.pdf",
)


def resolve_gd_ysqgk_phone(phone: str = "", env: Mapping[str, str] = os.environ) -> str:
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


def to_apply_url(url: str) -> str:
    """Convert a unit-scoped /query URL to its /index application route."""
    return re.sub(r"/query/?$", "/index", str(url or "").strip(), flags=re.I)


def to_apply_form_url(url: str) -> str:
    """Resolve a ysqgk.gd.gov.cn unit entry URL directly to the natural-person /apply?type=1 form."""
    cleaned = str(url or "").strip()
    m = re.match(r"^(https?://ysqgk\.gd\.gov\.cn/\d{4,12})(?:/(?:index|choice|tips|selecttype|query))?/?$", cleaned, re.I)
    return f"{m.group(1)}/apply?type=1" if m else cleaned


def load_ysqgk_channel_config(env: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """Load declarative gd_ysqgk config merged with personal channels.local.json overlay."""
    base_path = Path(__file__).resolve().parent.parent.parent / "config" / "channels.json"
    merged: dict[str, Any] = {}
    try:
        import personal_profile as pp

        merged = pp.load_merged_config("channels.json", base_path=base_path, env=env)
    except (ImportError, OSError, ValueError):
        try:
            merged = json.loads(base_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            merged = {}
    channels = merged.get("channels") if isinstance(merged, dict) else {}
    ch = channels.get("gd_ysqgk") if isinstance(channels, dict) else {}
    return dict(ch) if isinstance(ch, dict) else {}


def _merge_unit_entries(mapping: dict[str, str], entries: Any) -> None:
    if not isinstance(entries, dict):
        return
    for organ_kw, uid in entries.items():
        k = str(organ_kw or "").strip()
        v = str(uid or "").strip()
        if k and UNIT_ID_RE.fullmatch(v):
            mapping[k] = v


def ysqgk_unit_id_map(env: Mapping[str, str] = os.environ) -> list[tuple[str, str]]:
    """Merge built-in, channels.json/personal-overlay, and env JSON unit_id mappings."""
    mapping = dict(KNOWN_YSQGK_UNIT_IDS)
    _merge_unit_entries(mapping, load_ysqgk_channel_config(env).get("unit_ids"))
    raw_env_map = str(env.get("GD_YSQGK_UNIT_MAP_JSON") or "").strip()
    if raw_env_map:
        try:
            env_units = json.loads(raw_env_map)
        except ValueError:
            env_units = {}
        _merge_unit_entries(mapping, env_units)
    return sorted(mapping.items(), key=lambda kv: (-len(kv[0]), kv[0]))


def ysqgk_limits(env: Mapping[str, str] = os.environ) -> dict[str, int]:
    """Read declarative portal upload and text limits from merged channels config."""
    cfg = load_ysqgk_channel_config(env)

    def _pos_int(key: str, default: int) -> int:
        try:
            val = int(cfg.get(key))
            return val if val > 0 else default
        except (TypeError, ValueError):
            return default

    return {
        "max_images": _pos_int("max_attachments", DEFAULT_MAX_UPLOAD_IMAGES),
        "max_title_chars": _pos_int("max_title_chars", DEFAULT_MAX_TITLE_CHARS),
        "max_doc_no_chars": _pos_int("max_doc_no_chars", DEFAULT_MAX_DOC_NO_CHARS),
        "max_description_chars": _pos_int("max_body_chars", DEFAULT_MAX_DESC_CHARS),
    }


def _extract_organ_text(data: Mapping[str, Any]) -> str:
    field_vals = data.get("field_values") if isinstance(data.get("field_values"), Mapping) else {}
    parts = (data.get("target_organ"), data.get("organ"), field_vals.get("target_organ"))
    return " ".join(str(x).strip() for x in parts if x and str(x).strip())


def resolve_apply_target(
    payload: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
) -> tuple[str, bool, str]:
    """Resolve an apply-mode URL together with whether the recipient unit was explicitly verified."""
    data = payload if isinstance(payload, Mapping) else {}
    explicit = str(data.get("portal_url") or "").strip()
    if explicit.startswith(("https://", "http://")):
        url = to_apply_url(explicit)
        m_uid = re.match(r"^https?://ysqgk\.gd\.gov\.cn/(\d{4,12})/", url, re.I)
        return url, True, (m_uid.group(1) if m_uid else "")
    unit_id = str(data.get("unit_id") or data.get("ysqgk_unit_id") or "").strip()
    if UNIT_ID_RE.match(unit_id):
        return f"https://ysqgk.gd.gov.cn/{unit_id}/index", True, unit_id
    organ_txt = _extract_organ_text(data)
    for organ_kw, mapped_id in ysqgk_unit_id_map(env):
        if organ_kw in organ_txt:
            return f"https://ysqgk.gd.gov.cn/{mapped_id}/index", True, mapped_id
    env_url = str(env.get("GD_YSQGK_PORTAL_URL") or "").strip()
    if env_url.startswith(("https://", "http://")):
        return to_apply_url(env_url), False, ""
    return DEFAULT_GD_YSQGK_APPLY_URL, False, ""


def _personal_profile_paths(env: Mapping[str, str]) -> list[Path]:
    paths_out: list[Path] = []
    try:
        import personal_profile as pp

        prof = pp.load_profile(env=env)
        paths = prof.get("paths") if isinstance(prof, dict) else {}
        if isinstance(paths, dict):
            tpl = str(paths.get("templates_dir") or "").strip()
            if tpl:
                paths_out.append(Path(tpl).expanduser() / "当事人常用信息.md")
            cdir = str(paths.get("cases_dir") or "").strip()
            if cdir:
                paths_out.append(Path(cdir).expanduser() / "通用模板" / "当事人常用信息.md")
    except (ImportError, OSError, ValueError):
        return paths_out
    return paths_out


def ysqgk_profile_candidates(env: Mapping[str, str] = os.environ) -> list[Path]:
    """Return deduplicated candidate local real-name profile markdown paths."""
    raw: list[Path] = []
    try:
        import gov_portal_registrar as gpr

        raw.extend(Path(p) for p in gpr._profile_candidates())
    except ImportError:
        pass  # gov_portal_registrar is optional in slim test environments.
    raw.extend(_personal_profile_paths(env))
    if env.get("LEGAL_PROFILE_DIR"):
        raw.append(Path(env["LEGAL_PROFILE_DIR"]).expanduser() / "当事人常用信息.md")
    ws = Path(env.get("ADVISOR_WORKSPACE") or Path(__file__).resolve().parent.parent.parent)
    raw.append(ws / "private_profile" / "当事人常用信息.md")
    if env.get("LEGAL_TEMPLATE_DIR"):
        raw.append(Path(env["LEGAL_TEMPLATE_DIR"]).expanduser() / "当事人常用信息.md")
    if env.get("LEGAL_CASES_DIR"):
        raw.append(Path(env["LEGAL_CASES_DIR"]).expanduser() / "通用模板" / "当事人常用信息.md")
    raw.append(Path.home() / "LegalCases/通用模板/当事人常用信息.md")
    out: list[Path] = []
    seen: set[str] = set()
    for p in raw:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def load_local_owner_profile(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Load owner real-name fields via gov_portal_registrar with minimal env fallback."""
    try:
        import gov_portal_registrar as gpr

        info = dict(gpr.load_owner_realname_profile(dict(env)))
    except ImportError:
        info = {"name": "", "id_card": "", "phone": "", "email": "", "address": ""}
    if not info.get("phone"):
        info["phone"] = resolve_gd_ysqgk_phone("", env)
    if not info.get("email"):
        wm = str(env.get("WOMAIL_SMTP_USER") or "").strip()
        if "@" in wm:
            info["email"] = wm
    return info


def extract_postcode_from_profile_files(env: Mapping[str, str] = os.environ) -> str:
    """Read a 6-digit postcode from local real-name profile docs if available."""
    for cand in ysqgk_profile_candidates(env):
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


def find_default_id_proof_file(env: Mapping[str, str] = os.environ) -> Path | None:
    """Locate a trusted-root owner ID proof file for prepare() when omitted from materials."""
    import trusted_files as tf

    cfg = load_ysqgk_channel_config(env)
    custom_names = cfg.get("id_proof_filenames")
    names = tuple(str(x).strip() for x in custom_names if str(x).strip()) if isinstance(custom_names, list) else ()
    names = names or ID_PROOF_NAMES

    dirs: list[Path] = []
    if env.get("LEGAL_TEMPLATE_DIR"):
        dirs.append(Path(env["LEGAL_TEMPLATE_DIR"]).expanduser())
    dirs.append(tf.cases_dir() / "通用模板")
    dirs.extend(cand.parent for cand in ysqgk_profile_candidates(env))

    seen: set[Path] = set()
    for parent in dirs:
        if parent in seen or not parent.is_dir():
            continue
        seen.add(parent)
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


def validate_ysqgk_text_limits(form: Mapping[str, str], *, env: Mapping[str, str] = os.environ) -> list[str]:
    """Check portal character limits so approved legal text is never silently truncated."""
    limits = ysqgk_limits(env)
    errors: list[str] = []
    checks = (
        ("information_name", "max_title_chars", "所需政府信息文件名称"),
        ("doc_no", "max_doc_no_chars", "文号"),
        ("description", "max_description_chars", "所需政府信息内容描述"),
    )
    for field_key, limit_key, label in checks:
        text = str(form.get(field_key) or "")
        if len(text) > limits[limit_key]:
            errors.append(f"{label}共 {len(text)} 字，超过平台上限（{limits[limit_key]} 字）")
    return errors


def _read_optional_body_file(payload: Mapping[str, Any]) -> str:
    raw_bf = str(payload.get("body_file") or "").strip()
    if not raw_bf:
        return ""
    bf_path = Path(raw_bf).expanduser()
    if not bf_path.is_file() or bf_path.suffix.lower() not in {".txt", ".md"}:
        return ""
    try:
        return bf_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _pick_first(*vals: Any) -> str:
    for v in vals:
        s = str(v or "").strip()
        if s:
            return s
    return ""


def load_ysqgk_form_values(payload: Mapping[str, Any], env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Merge local real-name applicant profile with explicit payload fields for apply?type=1."""
    prof = load_local_owner_profile(env)
    fv = payload.get("field_values") if isinstance(payload.get("field_values"), Mapping) else {}
    summary = str(payload.get("summary") or "").strip()
    body_file_text = _read_optional_body_file(payload)
    phone = _pick_first(fv.get("phone"), fv.get("mobile"), payload.get("phone"), prof.get("phone"), resolve_gd_ysqgk_phone("", env))
    return {
        "name": _pick_first(fv.get("name"), fv.get("applicant_name"), payload.get("applicant_name"), prof.get("name")),
        "company": _pick_first(fv.get("company"), payload.get("company")),
        "idcard": _pick_first(fv.get("idcard"), fv.get("id_card"), payload.get("idcard"), prof.get("id_card")).upper(),
        "postcode": _pick_first(fv.get("postcode"), payload.get("postcode"), extract_postcode_from_profile_files(env)),
        "address": _pick_first(fv.get("address"), payload.get("address"), prof.get("address")),
        "phone": phone,
        "email": _pick_first(fv.get("email"), payload.get("email"), prof.get("email")),
        "information_name": _pick_first(fv.get("information_name"), fv.get("title"), payload.get("information_name"), payload.get("title"), summary),
        "doc_no": _pick_first(fv.get("doc_no"), fv.get("business_license"), payload.get("doc_no")),
        "description": _pick_first(fv.get("description"), fv.get("content"), payload.get("description"), payload.get("body"), payload.get("body_text"), body_file_text, summary),
        "way_of_providing": _pick_first(fv.get("way_of_providing"), payload.get("way_of_providing"), "电子邮件"),
        "way_of_retrieving": _pick_first(fv.get("way_of_retrieving"), payload.get("way_of_retrieving"), "网上获取"),
    }


def open_pdf_module():
    try:
        import pymupdf as pdf_mod

        return pdf_mod
    except ImportError:
        try:
            import fitz as pdf_mod  # type: ignore[no-redef]

            return pdf_mod
        except ImportError:
            return None


def collect_ysqgk_approved_paths(payload: Mapping[str, Any]) -> list[Path]:
    """Collect approved upload paths strictly from upload_map when present, else docs/attachments."""
    raw_items: list[Any] = []
    umap = payload.get("upload_map")
    if isinstance(umap, Mapping):
        for files in umap.values():
            if isinstance(files, list):
                raw_items.extend(fp for fp in files if str(fp or "").strip())
    if not raw_items:
        for list_key in ("docs", "attachments"):
            items = payload.get(list_key)
            if isinstance(items, list):
                raw_items.extend(items)
    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_items:
        s = str(raw or "").strip()
        if not s:
            continue
        p = Path(s).expanduser()
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _count_single_pdf_pages(pdf_path: Path, pdf_mod: Any) -> tuple[int, str]:
    if pdf_mod is None:
        return 0, f"当前环境缺少 PDF 转图依赖，无法转换附件：{pdf_path.name}"
    try:
        doc = pdf_mod.open(str(pdf_path))
    except (OSError, RuntimeError, ValueError):
        return 0, f"无法读取 PDF 附件：{pdf_path.name}"
    try:
        pages = len(doc)
    finally:
        doc.close()
    if pages <= 0:
        return 0, f"PDF 附件无有效页面：{pdf_path.name}"
    return pages, ""


def count_ysqgk_upload_images(paths: list[Path]) -> tuple[int, list[str]]:
    """Calculate exact image count after PDF rendering and report unreadable/unsupported files."""
    total = 0
    errors: list[str] = []
    pdf_mod = None
    for p in paths:
        if not p.is_file():
            errors.append(f"附件文件不存在：{p.name}")
            continue
        ext = p.suffix.lower()
        if ext in IMAGE_EXTS:
            total += 1
        elif ext == ".pdf":
            pdf_mod = pdf_mod or open_pdf_module()
            pages, err = _count_single_pdf_pages(p, pdf_mod)
            if err:
                errors.append(err)
            else:
                total += pages
        else:
            errors.append(f"平台附件仅支持 jpg/jpeg/png/gif 图片或可转图 PDF，不支持：{p.name}")
    return total, errors


def render_pdf_pages_to_jpg(pdf_path: Path, out_dir: Path, *, max_pages: int, file_idx: int = 0) -> tuple[list[str], str]:
    """Render all pages of a PDF into JPEG images without truncating pages beyond max_pages."""
    if max_pages <= 0 or not pdf_path.is_file():
        return [], f"无法读取 PDF 附件：{pdf_path.name}"
    pdf_mod = open_pdf_module()
    if pdf_mod is None:
        return [], f"当前环境缺少 PDF 转图依赖，无法转换附件：{pdf_path.name}"
    safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", pdf_path.stem)[:32] or "attachment"
    try:
        doc = pdf_mod.open(str(pdf_path))
    except (OSError, RuntimeError, ValueError):
        return [], f"无法读取 PDF 附件：{pdf_path.name}"
    out: list[str] = []
    try:
        if len(doc) > max_pages:
            return [], f"PDF《{pdf_path.name}》共 {len(doc)} 页，超过剩余可用图片配额（{max_pages} 张）"
        for idx in range(len(doc)):
            dest = out_dir / f"f{file_idx}_{safe_stem}_p{idx + 1}.jpg"
            doc[idx].get_pixmap(dpi=150).save(str(dest))
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass  # Restricting mode on temp file is best-effort on non-POSIX mounts.
            if not dest.is_file():
                return [], f"PDF《{pdf_path.name}》第 {idx + 1} 页转图失败"
            out.append(str(dest))
    finally:
        doc.close()
    return out, ""


def prepare_ysqgk_upload_images(
    payload: Mapping[str, Any],
    out_dir: Path,
    *,
    max_files: int = DEFAULT_MAX_UPLOAD_IMAGES,
) -> tuple[list[str], str]:
    """Convert approved upload files to image paths without dropping pages or adding unapproved files."""
    raw_paths = collect_ysqgk_approved_paths(payload)
    if not raw_paths:
        return [], ""
    total_images, count_errors = count_ysqgk_upload_images(raw_paths)
    if count_errors:
        return [], "；".join(count_errors)
    if total_images > max_files:
        return [], f"已批准附件共需上传 {total_images} 张图片，超过平台上限（最多 {max_files} 张），请精简附件页数后重新确认。"
    images: list[str] = []
    for file_idx, p in enumerate(raw_paths):
        ext = p.suffix.lower()
        if ext in IMAGE_EXTS:
            images.append(str(p))
        elif ext == ".pdf":
            rendered, err = render_pdf_pages_to_jpg(p, out_dir, max_pages=max_files - len(images), file_idx=file_idx)
            if err:
                return [], err
            images.extend(rendered)
    if len(images) != total_images:
        return [], "部分附件转图失败，已中止上传以防遗漏材料。"
    return images, ""


def _pin_default_id_proof(payload: dict[str, Any], env: Mapping[str, str]) -> None:
    cur_paths = collect_ysqgk_approved_paths(payload)
    if any(any(kw in p.name.lower() for kw in ("身份", "idcard", "id_card")) for p in cur_paths):
        return
    default_id = find_default_id_proof_file(env)
    if default_id is None:
        return
    import approval_files as _af

    scope = _af._scope.get()
    pinned = scope.copy(str(default_id)) if scope else str(default_id)
    if isinstance(payload.get("upload_map"), Mapping) and payload.get("upload_map"):
        umap = {str(k): list(v) for k, v in payload["upload_map"].items() if isinstance(v, list)}
        umap["identity_proof"] = [pinned]
        payload["upload_map"] = umap
    else:
        atts = [str(p) for p in (payload.get("attachments") or []) if str(p).strip()]
        atts.append(pinned)
        payload["attachments"] = atts


def prepare_ysqgk_payload(payload: dict[str, Any], *, env: Mapping[str, str] = os.environ) -> None:
    """Pin trusted ID proof, normalize text fields for gate checks, and validate portal limits."""
    if payload.get("prefill_spec_json"):
        return
    _pin_default_id_proof(payload, env)
    form_vals = load_ysqgk_form_values(payload, env=env)
    limit_errors = validate_ysqgk_text_limits(form_vals, env=env)
    if limit_errors:
        raise AdapterError("广东省政府信息公开预填失败：" + "；".join(limit_errors) + "，请精简后再预填。")
    if isinstance(payload.get("field_values"), Mapping):
        norm_fv = dict(payload["field_values"])
        for key in ("information_name", "doc_no", "description"):
            if form_vals[key]:
                norm_fv[key] = form_vals[key]
        payload["field_values"] = norm_fv
    else:
        for key in ("information_name", "doc_no", "description"):
            if form_vals[key]:
                payload[key] = form_vals[key]
    final_paths = collect_ysqgk_approved_paths(payload)
    if not final_paths:
        return
    max_images = ysqgk_limits(env)["max_images"]
    total_images, img_errors = count_ysqgk_upload_images(final_paths)
    if img_errors:
        raise AdapterError("广东省政府信息公开预填失败：" + "；".join(img_errors))
    if total_images > max_images:
        raise AdapterError(
            f"广东省政府信息公开预填失败：待上传附件共需 {total_images} 张图片，超过平台上限（最多 {max_images} 张），请精简页数后再预填。"
        )


def build_ysqgk_web_agent_inputs(
    payload: Mapping[str, Any],
    organ: str,
    summary: str,
    env: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Synthesize WebAgentRunner field_values and upload_map from reviewed business payload."""
    form_vals = load_ysqgk_form_values(payload, env=env)
    field_values = {
        k: form_vals[k]
        for k in ("information_name", "doc_no", "description", "way_of_providing", "way_of_retrieving")
        if form_vals.get(k)
    }
    field_values.update({str(k): str(v) for k, v in (payload.get("field_values") or {}).items()})
    if organ:
        field_values.setdefault("target_organ", organ)
    if summary:
        field_values.setdefault("summary", summary)
    raw_umap = payload.get("upload_map") or {}
    upload_map = {str(k): [str(p) for p in v] for k, v in raw_umap.items() if isinstance(v, list)}
    if not upload_map:
        approved_paths = [str(p) for p in collect_ysqgk_approved_paths(payload)]
        if approved_paths:
            upload_map = {"attachment_files": approved_paths}
    return field_values, upload_map
