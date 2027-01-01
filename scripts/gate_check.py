#!/usr/bin/env python3
"""Deterministic pre-send, pre-submit & zero-PII guardrail checker for LegalAdvisorAssistant.

Reads declarative channel rules and dead endpoints from config/channels.json.
Exit code 0 = ALL GATES PASSED
Exit code 1 = ONE OR MORE HARD GATES FAILED (block send/submit)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_FITZ_UNSET = object()
_FITZ_MOD: object = _FITZ_UNSET


def _get_fitz():
    global _FITZ_MOD
    if _FITZ_MOD is _FITZ_UNSET:
        try:
            import pymupdf as _pymupdf  # noqa: PLC0415
            _FITZ_MOD = _pymupdf
        except ImportError:
            _FITZ_MOD = None
    return _FITZ_MOD

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "channels.json"

LITIGATION_PATTERNS = [
    r"行政诉讼",
    r"民事诉讼",
    r"再审",
    r"最高人民法院",
    r"最高法",
    r"受案范围",
    r"不干预.{0,6}裁判",
    r"（20\d{2}）.{1,8}[民行][初终申]\d+号",
    r"\(20\d{2}\).{1,8}[民行][初终申]\d+号",
]

AGENT_OPINION_PATTERNS = [
    r"代理意见",
    r"委托诉讼代理人意见",
    r"律师代理词",
]

INTERNAL_LAWYER_NOTE_KEYWORDS = (
    "会见笔录",
    "风险告知书",
    "内部备忘",
)

AUDIT_SCAN_SUFFIXES = {
    ".md", ".py", ".json", ".yml", ".yaml", ".sh",
    ".txt", ".toml", ".js", ".cjs", ".mjs", ".service", ".timer", ".html", ".css",
}


def load_channel_config(config_path: Path | None = None) -> dict:
    path = config_path or DEFAULT_CONFIG_PATH
    if path.is_file():
        if config_path is None:
            try:
                import personal_profile  # noqa: PLC0415

                return personal_profile.load_merged_config("channels", path)
            except Exception:
                pass
        return json.loads(path.read_text(encoding="utf-8"))
    # Minimal fallback if invoked outside repo root
    return {
        "dead_endpoints": {},
        "channels": {
            "email": {"max_total_bytes": int(1.55 * 1024 * 1024), "max_single_evidence_bytes": 920 * 1024},
            "womail": {"max_total_bytes": int(1.55 * 1024 * 1024), "max_single_evidence_bytes": 920 * 1024},
            "court_online": {
                "allowed_extensions": [".pdf", ".jpg", ".jpeg", ".png"],
                "max_single_file_bytes": 20 * 1024 * 1024,
                "max_total_bytes": 50 * 1024 * 1024,
                "forbid_agent_opinion_phrase": True,
                "forbid_internal_lawyer_notes": True,
                "forbid_underscore_or_digit_prefix": True,
            },
            "judicial": {
                "allowed_extensions": [".pdf", ".docx", ".jpg", ".jpeg", ".png"],
                "max_single_file_bytes": 20 * 1024 * 1024,
                "max_total_bytes": 50 * 1024 * 1024,
                "forbid_agent_opinion_phrase": True,
                "forbid_internal_lawyer_notes": True,
                "forbid_underscore_or_digit_prefix": True,
            },
            "12388": {
                "allowed_extensions": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".svg"],
                "max_attachments": 4,
                "max_single_file_bytes": 450 * 1024,
                "max_total_bytes": 1024 * 1024,
                "max_body_chars": 1000,
            },
            "12389": {"max_attachments": 0, "max_body_chars": 1500},
            "petition": {"max_filename_stem_chars": 19, "forbid_underscore_or_digit_prefix": True},
            "regulatory": {"max_total_bytes": 10 * 1024 * 1024},
            "web_portal": {"max_total_bytes": 20 * 1024 * 1024},
            "print": {},
        },
    }


def extract_docx_text(path: Path) -> str:
    """Extract body, header, footer, footnote, endnote & comment text from .docx using stdlib zipfile + XML."""
    xml_blobs: list[bytes] = []
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        ordered = [
            name
            for name in names
            if name == "word/document.xml"
            or re.fullmatch(r"word/(?:header\d*|footer\d*|footnotes|endnotes|comments)\.xml", name)
        ]
        for name in ordered:
            xml_blobs.append(zf.read(name))
    parts: list[str] = []
    for xml_bytes in xml_blobs:
        root = ET.fromstring(xml_bytes)
        for elem in root.iter():
            if elem.tag.endswith("}t") and elem.text:
                parts.append(elem.text)
            elif elem.tag.endswith("}p"):
                parts.append("\n")
        parts.append("\n")
    return "".join(parts)


def extract_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf in {".txt", ".md", ".json"}:
        return path.read_text(encoding="utf-8", errors="ignore")
    if suf == ".docx":
        return extract_docx_text(path)
    if suf == ".pdf":
        fitz = _get_fitz()
        if fitz is None:
            raise RuntimeError("pymupdf is required to inspect PDF files")
        doc = fitz.open(str(path))
        txt = "\n".join(pg.get_text("text") for pg in doc)
        doc.close()
        return txt
    return ""


def check_pdf_layout(path: Path) -> list[str]:
    issues: list[str] = []
    fitz = _get_fitz()
    if fitz is None:
        return ["pymupdf missing: cannot verify PDF page layout"]
    doc = fitz.open(str(path))
    n = len(doc)
    if n == 0:
        issues.append(f"{path.name}: PDF 页数为 0")
        doc.close()
        return issues
    for i, pg in enumerate(doc):
        t = pg.get_text("text").strip()
        if not t and len(pg.get_images()) == 0:
            issues.append(f"{path.name}: 第 {i + 1} 页为空白页")
    if n >= 2:
        last_txt = doc[-1].get_text("text")
        cleaned = re.sub(r"第\s*\d+\s*页", "", last_txt)
        cleaned = re.sub(r"\s+", "", cleaned)
        if 0 < len(cleaned) < 80 and ("此致" in cleaned or "202" in cleaned or "人：" in cleaned):
            issues.append(f"{path.name}: 末页（第 {n} 页）疑似孤行落款页（仅 {len(cleaned)} 字）")
    doc.close()
    return issues


def check_id_checksum(id18: str) -> bool:
    if not re.fullmatch(r"\d{17}[\dXx]", id18):
        return False
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    codes = "10X98765432"
    total = sum(int(id18[i]) * weights[i] for i in range(17))
    return codes[total % 11] == id18[-1].upper()


AUDIT_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", ".pytest_cache", "node_modules"}

SYNTHETIC_TEST_PHONES = {
    "13000000000",
    "13800138000",
    "13900139000",
    "13900001234",
    "13900008899",
    "13912345678",
    "18800001111",
}

SYNTHETIC_TEST_IDS = {
    "11010119900101001X",
    "11010119900101000X",
}

_REAL_COURT_CODE_RE = re.compile(
    r"[（(]20\d{2}[）)][粤京沪津渝冀晋蒙辽吉黑苏浙皖闽赣鲁豫鄂湘桂琼川贵云藏陕甘青宁新]\d{2,4}"
)
_PUSHPLUS_SHORT_RE = re.compile(r"pushplus\.plus/shortMessage/([0-9A-Za-z_-]{8,})", re.I)
_DELIVERY_TOKEN_RE = re.compile(r"(?:sdbh|qdbh|sdsin)=([0-9A-Za-z_-]{6,})", re.I)
_PERSONAL_EMAIL_RE = re.compile(
    r"\b([A-Za-z0-9._%+-]+)@(126\.com|163\.com|qq\.com|wo\.cn|gmail\.com|foxmail\.com)\b",
    re.I,
)
_LONG_GOV_ID_RE = re.compile(r"\b(?:WT\d{15,}|WT44\d{4,}|012\d{13,}|1[46]\d{20,})\b")
_PRIVATE_INFRA_RE = re.compile(
    r"(?:self-hosted|mac-mini|macmini|vps-checks|agentops|PersonalAIService|AiTaskService|PigbibiLegalOps|Pigbibi/\.github|[a-z0-9-]+\.workers\.dev)",
    re.I,
)
_NON_EXAMPLE_GOV_EMAIL_RE = re.compile(
    r"\b([A-Za-z0-9._%+-]+)@((?:[A-Za-z0-9-]+\.)*gov\.cn)\b",
    re.I,
)


def _is_synthetic_token(val: str) -> bool:
    low = val.lower()
    return low.startswith("demo") or low.startswith("test") or set(low) <= {"0", "1", "a", "b", "c", "x"}


def audit_directory_for_pii(sdir: Path, pii_tokens: list[str]) -> list[str]:
    errors: list[str] = []
    if not sdir.is_dir():
        return [f"Skill directory not found: {sdir}"]
    for fp in sorted(sdir.rglob("*")):
        if not fp.is_file() or fp.suffix.lower() not in AUDIT_SCAN_SUFFIXES:
            continue
        rel = fp.relative_to(sdir)
        parts = rel.parts
        if any(part in AUDIT_SKIP_DIRS for part in parts):
            continue
        if any(part.startswith(".") and part != ".github" for part in parts[:-1]):
            continue
        is_test_file = bool(parts and parts[0] == "tests") or sdir.name == "tests"
        txt = unicodedata.normalize("NFKC", fp.read_text(encoding="utf-8", errors="ignore"))
        for tok in pii_tokens:
            if tok and tok.lower() in txt.lower():
                errors.append(f"PII 泄漏拦截：{rel} 包含敏感词 [{tok[:4]}***]")
        for m in re.findall(r"(?<!\d)(1[3-9]\d{9})(?!\d)", txt):
            if (is_test_file or fp.name == "gate_check.py") and m in SYNTHETIC_TEST_PHONES:
                continue
            errors.append(f"PII 泄漏拦截：{rel} 含疑似 11 位手机号 ({m[:3]}****{m[-2:]})")
        for m in re.findall(r"(?<!\d)(\d{17}[\dXx])(?!\d)", txt):
            if (is_test_file or fp.name == "gate_check.py") and m.upper() in SYNTHETIC_TEST_IDS:
                continue
            if check_id_checksum(m):
                errors.append(f"PII 泄漏拦截：{rel} 含真实 18 位身份证号")
        for m in re.findall(r"/(?:home|Users)/([A-Za-z0-9._-]+)/", txt):
            if m.lower() not in {"user", "youruser", "example", "runner", "ubuntu"}:
                errors.append(f"PII 泄漏拦截：{rel} 含硬编码本机用户目录 (/{m}/)")
        for m in _REAL_COURT_CODE_RE.findall(txt):
            errors.append(f"案件指纹拦截：{rel} 含真实省市法院代字 ({m})，公开仓请统一使用虚拟代字「示」")
        for m in _PUSHPLUS_SHORT_RE.findall(txt):
            if not _is_synthetic_token(m):
                errors.append(f"外链凭证拦截：{rel} 含疑似真实 PushPlus 短链标识")
        for m in _DELIVERY_TOKEN_RE.findall(txt):
            if not _is_synthetic_token(m):
                errors.append(f"送达凭证拦截：{rel} 含疑似真实电子送达参数")
        for local_part, dom in _PERSONAL_EMAIL_RE.findall(txt):
            if dom.lower() == "wo.cn" and local_part.lower() in {
                "user", "demo", "demo_user", "test", "example", "noreply", "postmaster", "peer", "u", "msg77",
            }:
                continue
            if fp.name == "gate_check.py":
                continue
            errors.append(f"非示例邮箱拦截：{rel} 含非 example 邮箱域名 (@{dom})")
        for m in _LONG_GOV_ID_RE.findall(txt):
            errors.append(f"真实编号拦截：{rel} 含疑似真实长数字工单/信访/12315 编号 ({m[:6]}***)")
        if fp.name != "gate_check.py":
            for m in _NON_EXAMPLE_GOV_EMAIL_RE.finditer(txt):
                prefix = txt[max(0, m.start() - 8) : m.start()]
                if prefix.endswith("://"):
                    continue
                dom = m.group(2).lower()
                if dom in {"example.gov.cn", "sample.gov.cn"} or dom.endswith((".example.gov.cn", ".sample.gov.cn")):
                    continue
                errors.append(f"非示例政务邮箱拦截：{rel} 含真实政务邮箱域名 (@{dom})，公开仓请使用 example.gov.cn")
            for m in _PRIVATE_INFRA_RE.findall(txt):
                if m.lower().endswith(".workers.dev") and "example" in m.lower():
                    continue
                errors.append(f"私有运维标识拦截：{rel} 含私有宿主机或 Worker 标识 ({m})")
    return errors


def document_layout(path, rules, *, main=True):
    if path.suffix.lower() != ".pdf":
        return []
    issues = check_pdf_layout(path) if main else []
    fitz = _get_fitz() if rules.get("max_pages") else None
    if fitz and rules.get("max_pages"):
        with fitz.open(path) as pdf:
            if len(pdf) > int(rules["max_pages"]):
                issues.append(f"《{path.name}》超过规定的页数。")
    return issues


def check_proof(docs, attachments, rules, errors, warnings):
    import proof_review
    from approval_codes import ApprovalError
    try:
        for path in set(attachments) - set(docs):
            errors.extend(document_layout(path, rules, main=False))
        note = proof_review.inspect(docs + attachments)
        if note:
            warnings.append(note)
    except (ValueError, ApprovalError) as exc:
        errors.append(str(exc))


def evaluate_gates(
    *,
    channel: str,
    docs: list[Path] | None = None,
    attachments: list[Path] | None = None,
    recipients: list[str] | None = None,
    silent_litigation: bool = False,
    forbid_phones: list[str] | None = None,
    require_written_clause: bool = False,
    skill_dir: Path | None = None,
    pii_tokens: list[str] | None = None,
    identity_mode: str = "",
    config_path: Path | None = None,
) -> tuple[bool, list[str], list[str]]:
    cfg = load_channel_config(config_path)
    errors: list[str] = []
    warnings: list[str] = []

    if channel == "skill-audit":
        errors.extend(audit_directory_for_pii(skill_dir or Path("."), pii_tokens or []))
        return len(errors) == 0, errors, warnings

    if identity_mode and identity_mode not in {"real_name", "anonymous"}:
        return False, [f"非法 identity_mode：{identity_mode}"], warnings

    ch_rules = (cfg.get("channels") or {}).get(channel)
    if ch_rules is None:
        fallback_rules = (cfg.get("channels") or {}).get("web_portal")
        if fallback_rules is not None and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", str(channel or "")):
            ch_rules = fallback_rules
            warnings.append(f"渠道 {channel} 未单独配置规则，已自动继承通用 web_portal 硬门禁")
        else:
            return False, [f"未知渠道配置：{channel}"], warnings

    dead_emails = {k.lower(): v for k, v in (cfg.get("dead_endpoints") or {}).items()}
    all_doc_paths = list(docs or [])
    all_att_paths = list(attachments or [])

    for p in all_doc_paths + all_att_paths:
        if not p.exists():
            errors.append(f"文件不存在：{p}")
    if errors:
        return False, errors, warnings

    check_proof(all_doc_paths, all_att_paths, ch_rules, errors, warnings)
    combined_doc_text = ""
    for p in all_doc_paths:
        txt = unicodedata.normalize("NFKC", extract_text(p))
        combined_doc_text += "\n" + txt

        if p.suffix.lower() in {".pdf", ".txt", ".docx"}:
            if "`" in txt:
                errors.append(f"格式污染拦截：{p.name} 含有残留 Markdown 反引号 (`)")
            if "**" in txt:
                errors.append(f"格式污染拦截：{p.name} 含有未渲染的 ** 星号标记")

        errors.extend(document_layout(p, ch_rules))

        compact_txt = re.sub(r"\s+", "", txt)

        if silent_litigation:
            for pat in LITIGATION_PATTERNS:
                m = re.search(pat, compact_txt)
                if m:
                    errors.append(f"静默隔离拦截：{p.name} 出现涉诉关键词「{m.group(0)}」，可能触发“涉法涉诉不予受理”")

        if ch_rules.get("forbid_agent_opinion_phrase"):
            for pat in AGENT_OPINION_PATTERNS:
                m = re.search(pat, compact_txt)
                if m:
                    errors.append(f"称谓红线拦截：{p.name} 出现「{m.group(0)}」，自诉/本人提交文书严禁使用代理律师称谓")

        for ph in forbid_phones or []:
            if ph and ph in txt:
                errors.append(f"号码隔离拦截：{p.name} 误含应隔离的手机号（末四位 {ph[-4:]}）")

        for m in re.findall(r"(?<!\d)(\d{17}[\dXx])(?!\d)", txt):
            if not check_id_checksum(m):
                warnings.append(f"号码核对提示：{p.name} 含疑似 18 位数字 {m}（非标准身份证校验码，请确认是否为工单号缺位）")

    if require_written_clause and combined_doc_text:
        compact_combined = re.sub(r"\s+", "", combined_doc_text)
        if not re.search(r"(不便接听|不接听|书面|电子邮箱|邮件).{0,25}(反馈|回复|联系|答复)", compact_combined):
            errors.append("书面答复门禁拦截：正文缺少明确的书面或电子邮箱反馈联系方式声明")

    # Recipient hygiene gate
    for raw_to in recipients or []:
        for addr in re.split(r"[,;\s]+", raw_to.strip()):
            if not addr:
                continue
            low = addr.lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", low):
                errors.append(f"邮箱格式错误：{addr}")
                continue
            if low in dead_emails:
                errors.append(f"停用/退信邮箱拦截：{addr}（{dead_emails[low]}）")

    # Declarative channel constraints
    total_att_bytes = sum(p.stat().st_size for p in all_att_paths)

    if ch_rules.get("forbid_internal_lawyer_notes"):
        for p in all_doc_paths + all_att_paths:
            if any(kw in p.name for kw in INTERNAL_LAWYER_NOTE_KEYWORDS):
                errors.append(f"卷宗隔离拦截：{p.name} 疑似内部沟通/风险告知材料，严禁放入对外提交包")

    max_att = ch_rules.get("max_attachments")
    if max_att is not None and len(all_att_paths) > int(max_att):
        if int(max_att) == 0:
            errors.append(f"{channel} 门禁拦截：{channel} 线上仅支持纯文字，不能携带附件")
        else:
            errors.append(f"{channel} 门禁拦截：附件数 {len(all_att_paths)} 超过 {max_att} 个上限")

    allowed_exts = {e.lower() for e in ch_rules.get("allowed_extensions") or []}
    max_single = ch_rules.get("max_single_file_bytes")
    max_single_ev = ch_rules.get("max_single_evidence_bytes")
    max_stem = ch_rules.get("max_filename_stem_chars")
    forbid_prefix = bool(ch_rules.get("forbid_underscore_or_digit_prefix"))

    for p in all_att_paths:
        sz = p.stat().st_size
        if allowed_exts and p.suffix.lower() not in allowed_exts:
            if channel == "12388":
                errors.append(f"12388 格式拦截：{p.name} 非图片格式（12388 仅支持 jpg/png 等图片，不支持 PDF）")
            else:
                errors.append(f"{channel} 格式拦截：{p.name} 扩展名不在允许列表 {sorted(allowed_exts)}")
        if max_single is not None and sz > int(max_single):
            if channel == "12388":
                errors.append(f"12388 单图体积拦截：{p.name} 为 {sz/1024:.1f} KB，超过防断连单图 {int(max_single)/1024:.0f} KB 红线")
            else:
                errors.append(f"{channel} 单文件体积拦截：{p.name} ({sz/1024/1024:.2f} MB) 超过上限")
        if max_single_ev is not None and p.suffix.lower() == ".pdf" and sz > int(max_single_ev):
            if "证据" in p.name or "合订" in p.name or len(all_att_paths) > 1:
                errors.append(f"防退信拦截：{p.name} 体积 {sz/1024:.1f} KB 超过 {int(max_single_ev)/1024:.0f} KB 压缩证据红线")
        if max_stem is not None and len(p.stem) > int(max_stem):
            errors.append(f"{channel} 文件名拦截：{p.name} 主文件名 {len(p.stem)} 字超过 {max_stem} 字安全上限")
        if forbid_prefix and ("_" in p.stem or re.match(r"^\d{1,3}(?:[_\-. 、]|$)", p.stem)):
            errors.append(f"命名规范拦截：{p.name} 包含下划线或数字前缀")

    max_total = ch_rules.get("max_total_bytes")
    if max_total is not None and total_att_bytes > int(max_total):
        if channel in {"email", "womail"}:
            errors.append(
                f"防退信拦截：邮件总附件体积 {total_att_bytes/1024/1024:.2f} MB 超过 {int(max_total)/1024/1024:.2f} MB 政府邮箱安全红线"
            )
        elif channel == "12388":
            errors.append(
                f"12388 总提交体积拦截：图片总计 {total_att_bytes/1024:.1f} KB 超过 {int(max_total)/1024:.0f} KB 防 POST 断连红线"
            )
        else:
            errors.append(f"{channel} 总附件体积拦截：{total_att_bytes/1024/1024:.2f} MB 超过上限")

    # Optional channel-level exemption when hotline reports carry third-party contact leads.
    anonymous_pii_exempt = {"hotline12345"}
    if identity_mode == "anonymous" and channel not in anonymous_pii_exempt:
        anonymous_pii = [
            ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
            ("身份证号", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
            ("个人邮箱", re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")),
        ]
        if combined_doc_text.strip():
            for label, pattern in anonymous_pii:
                if pattern.search(combined_doc_text):
                    errors.append(f"匿名模式拦截：正文疑似包含{label}，请脱敏或改为实名模式")
        for att_p in all_att_paths:
            try:
                att_txt = unicodedata.normalize("NFKC", extract_text(att_p))
            except Exception:
                att_txt = ""
            if att_txt.strip():
                for label, pattern in anonymous_pii:
                    if pattern.search(att_txt):
                        errors.append(f"匿名模式拦截：附件《{att_p.name}》疑似包含{label}，请脱敏或改为实名模式")

    max_body = ch_rules.get("max_body_chars")
    if max_body is not None and combined_doc_text:
        body_len = len(combined_doc_text.strip())
        if body_len > int(max_body):
            errors.append(f"{channel} 字数拦截：正文 {body_len} 字超过 {max_body} 字上限")

    # 12309 slot readiness check: requires separate application & identity proof files for its form slots
    slot_paths_12309 = [p for p in (all_doc_paths + all_att_paths) if p.name != "inline_payload.md"]
    if channel == "12309" and slot_paths_12309:
        all_names = [p.name for p in slot_paths_12309]
        if not any(kw in n for n in all_names for kw in ("申请书", "申诉书", "控告")):
            errors.append("12309 槽位拦截：缺少独立的《监督申请书》/《申诉书》文件，请按 12309 上传栏位分件准备")
        if not any(kw in n for n in all_names for kw in ("身份证明", "身份证")):
            errors.append("12309 槽位拦截：缺少独立的《申请人身份证明》文件（12309 须单独上传身份证明栏位）")
        if any("合订" in n for n in all_names) and not any(
            kw in n for n in all_names for kw in ("判决", "裁定", "决定", "法律文书", "通知书")
        ):
            warnings.append(
                "12309 槽位提示：检测到证据合订本但未见独立原审裁判/行政决定文书文件，请确认已按 12309「相关法律文书」栏位单独拆出"
            )

    return len(errors) == 0, errors, warnings


def _finish(errors: list[str], warnings: list[str], as_json: bool) -> int:
    passed = len(errors) == 0
    if as_json:
        print(json.dumps({"passed": passed, "errors": errors, "warnings": warnings}, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if passed else "FAIL"
        print(f"[GATE_CHECK: {status}] errors={len(errors)}, warnings={len(warnings)}")
        for e in errors:
            print(f"  [ERROR] {e}")
        for w in warnings:
            print(f"  [WARN]  {w}")
    return 0 if passed else 1


def main() -> int:
    cfg = load_channel_config()
    valid_channels = sorted(set((cfg.get("channels") or {}).keys()) | {"skill-audit"})

    ap = argparse.ArgumentParser(description="Deterministic guardrail gate checker")
    ap.add_argument("--channel", required=True, choices=valid_channels)
    ap.add_argument("--config", default="", help="Optional path to channels.json")
    ap.add_argument("--doc", action="append", default=[], help="Main letter/body file(s) (.pdf/.docx/.txt/.md/.json)")
    ap.add_argument("--attachment", action="append", default=[], help="Attachment file(s) to upload/send")
    ap.add_argument("--to", action="append", default=[], help="Recipient email address(es)")
    ap.add_argument("--silent-litigation", action="store_true", help="Enforce zero mention of court litigation/case numbers")
    ap.add_argument("--forbid-phone", action="append", default=[], help="Phone number(s) forbidden in this channel")
    ap.add_argument("--require-written-clause", action="store_true", help="Require explicit written/email-only communication clause")
    ap.add_argument("--identity-mode", choices=["real_name", "anonymous"], default="", help="Anonymous mode rejects phone/ID/email in body")
    ap.add_argument("--skill-dir", default="", help="Directory to audit for PII leakage (with --channel skill-audit)")
    ap.add_argument("--pii-token", action="append", default=[], help="PII tokens forbidden in --skill-dir")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    args = ap.parse_args()

    _, errors, warnings = evaluate_gates(
        channel=args.channel,
        docs=[Path(p) for p in args.doc],
        attachments=[Path(p) for p in args.attachment],
        recipients=args.to,
        silent_litigation=args.silent_litigation,
        forbid_phones=args.forbid_phone,
        require_written_clause=args.require_written_clause,
        identity_mode=args.identity_mode,
        skill_dir=Path(args.skill_dir) if args.skill_dir else None,
        pii_tokens=args.pii_token,
        config_path=Path(args.config) if args.config else None,
    )
    return _finish(errors, warnings, args.as_json)


if __name__ == "__main__":
    sys.exit(main())
