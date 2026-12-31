#!/usr/bin/env python3
"""Deterministic SAMR (市场监督管理部门 / 12315) jurisdiction classifier & external compliance-leads repo lead router.

Hard legal boundary:
  - ONLY leads falling within Market Supervision (市场监管) statutory jurisdiction
    are admitted to the national 12315 real-name report pipeline (`kind="report"`).
  - Non-SAMR hotel/travel violations (public security / fire safety / public health /
    culture & tourism licensing / environment) are hard-blocked from 12315 and routed
    explicitly to the competent authority to prevent "不属于本部门职责范围" bounces.
  - Ops-alert issues and already-reported leads (`reported-12315`) are rejected.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from io_utils import atomic_write_json, file_lock

REPORTED_12315_LABEL = "reported-12315"
DEFAULT_TRAVEL_REPO = os.environ.get("TRAVEL_LEADS_REPO", "").strip()
DEFAULT_REPORTED_LEADS_PATH = Path(
    os.environ.get("REPORTED_LEADS_FILE", str(Path.home() / ".config/legal-advisor/reported_leads.json"))
).expanduser()


def record_local_reported_lead(
    lead_key: str,
    receipt_no: str,
    *,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """Record reported lead locally for decoupled deduplication without writing to external repos."""
    target = Path(path) if path else DEFAULT_REPORTED_LEADS_PATH
    with file_lock(target):
        data: dict[str, Any] = {}
        if target.is_file():
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        data[str(lead_key)] = {"receipt_ref": str(receipt_no or "已提交").strip()[:64]}
        atomic_write_json(target, data)
    return {"ok": True, "lead_key": str(lead_key), "path": str(target)}


def is_local_lead_reported(lead_key: str, *, path: Path | str | None = None) -> bool:
    """Check whether a lead has already been recorded as reported locally."""
    target = Path(path) if path else DEFAULT_REPORTED_LEADS_PATH
    if not target.is_file():
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return isinstance(data, dict) and any(key.casefold() == lead_key.casefold() for key in data)
    except Exception:
        return False

SAMR_RULES: list[dict[str, Any]] = [
    {
        "code": "unfair_competition_false_ad",
        "label": "虚假宣传 / 广告违法 / 冒充星级或资质",
        "law": "《反不正当竞争法》《广告法》",
        "keywords": (
            "虚假宣传", "夸大宣传", "引人误解", "虚假广告", "绝对化用语",
            "冒充星级", "虚假星级", "挂牌星级不符", "伪造星级", "刷单", "虚假好评",
            "宣传与实际不符", "页面宣称", "虚假标注", "虚假承诺", "误导消费者",
        ),
    },
    {
        "code": "price_and_contract",
        "label": "价格违法 / 消费欺诈 / 霸王格式条款",
        "law": "《价格法》《明码标价和禁止价格欺诈规定》《消费者权益保护法》",
        "keywords": (
            "价格欺诈", "未明码标价", "标价外加价", "隐形收费", "强制消费",
            "霸王条款", "格式条款", "概不退改", "不可取消", "不退不改",
            "单方毁约", "临时涨价", "大数据杀熟", "消费欺诈", "拒绝退款",
        ),
    },
    {
        "code": "business_license",
        "label": "无照经营 / 未亮证亮照 / 超范围经营",
        "law": "《市场主体登记管理条例》《电子商务法》",
        "keywords": (
            "无营业执照", "无照经营", "营业执照过期", "吊销营业执照", "未公示营业执照",
            "未亮证亮照", "超范围经营", "冒用营业执照", "主体信息不符", "未公示经营者信息",
        ),
    },
    {
        "code": "food_safety",
        "label": "食品安全 / 无食品经营许可提供餐饮",
        "law": "《食品安全法》",
        "keywords": (
            "无食品经营许可", "食品经营许可证", "过期食品", "变质食品", "食品安全",
            "餐饮卫生", "早餐变质", "无证餐饮", "后厨食安",
        ),
    },
    {
        "code": "special_equipment_quality",
        "label": "特种设备（电梯）超期未检 / 伪劣产品 / 计量违法",
        "law": "《特种设备安全法》《产品质量法》",
        "keywords": (
            "电梯超期未检", "特种设备", "无检验合格标志", "假冒伪劣", "三无产品", "计量作弊",
        ),
    },
]

NON_SAMR_RULES: list[dict[str, Any]] = [
    {
        "code": "public_security",
        "authority": "公安机关（治安管理部门）",
        "label": "特种行业许可 / 实名登记治安管理",
        "keywords": ("特种行业许可证", "特行证", "旅馆业治安", "未实名登记", "未如实登记旅客", "无特行证"),
    },
    {
        "code": "public_health",
        "authority": "卫生健康委员会 / 疾控卫生监督机构",
        "label": "公共场所卫生许可 / 客房布草消毒",
        "keywords": ("公共场所卫生许可证", "卫生许可证", "床单未换", "布草消毒", "公共用品用具消毒", "客房卫生监督"),
    },
    {
        "code": "fire_safety",
        "authority": "消防救援机构（96119 / 12345 转消防）",
        "label": "消防验收 / 消防安全检查 / 疏散通道",
        "keywords": ("消防安全检查合格证", "消防验收", "无消防许可", "消防通道", "灭火器过期", "消防设施"),
    },
    {
        "code": "culture_tourism",
        "authority": "文化和旅游局（全国文旅市场网上举报投诉系统 https://jbts.mct.gov.cn / 12345 / 属地网上信访）",
        "label": "旅行社业务经营许可 / 导游 / 景区文旅专项",
        "keywords": ("旅行社业务经营许可证", "无旅行社资质", "黑导游", "无证导游", "研学资质", "文旅专项"),
    },
    {
        "code": "environment",
        "authority": "生态环境局",
        "label": "噪声 / 油烟 / 污水环保违规",
        "keywords": ("噪音超标", "噪声扰民", "油烟排放", "污水直排", "环评"),
    },
]


def report_facts(payload: dict[str, Any]) -> str:
    return str(payload.get("fact_content") or payload.get("body_text") or payload.get("body")
               or payload.get("summary") or "").strip()


def classify_report_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return classify_12315_jurisdiction(
        str(payload.get("summary") or ""), report_facts(payload), list(payload.get("source_labels") or []),
    )


def classify_12315_jurisdiction(
    title: str,
    body: str,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    """Classify whether a travel/hotel lead falls within SAMR (12315) statutory jurisdiction."""
    norm_labels = {str(lb or "").strip().lower() for lb in (labels or []) if str(lb or "").strip()}
    if "ops-alert" in norm_labels or "compliance-watchdog" in norm_labels or "[运维告警]" in title:
        return {
            "samr_eligible": False,
            "blocked_reason": "该 Issue 属于系统运维告警（非真实商户违法线索），禁止向 12315 举报。",
            "samr_categories": [],
            "non_samr_categories": [],
            "recommended_authorities": [],
            "mixed_jurisdiction": False,
        }
    if REPORTED_12315_LABEL in norm_labels:
        return {
            "samr_eligible": False,
            "blocked_reason": f"该线索已带有 `{REPORTED_12315_LABEL}` 标签，避免向 12315 重复举报。",
            "samr_categories": [],
            "non_samr_categories": [],
            "recommended_authorities": [],
            "mixed_jurisdiction": False,
        }

    haystack = f"{title}\n{body}"
    samr_hits: list[dict[str, Any]] = []
    for rule in SAMR_RULES:
        matched = [kw for kw in rule["keywords"] if kw in haystack]
        if matched:
            samr_hits.append(
                {
                    "code": rule["code"],
                    "label": rule["label"],
                    "law": rule["law"],
                    "matched_keywords": matched,
                }
            )

    non_samr_hits: list[dict[str, Any]] = []
    for rule in NON_SAMR_RULES:
        matched = [kw for kw in rule["keywords"] if kw in haystack]
        if matched:
            non_samr_hits.append(
                {
                    "code": rule["code"],
                    "authority": rule["authority"],
                    "label": rule["label"],
                    "matched_keywords": matched,
                }
            )

    recommended = list(dict.fromkeys(item["authority"] for item in non_samr_hits))
    if not samr_hits:
        if non_samr_hits:
            auth_text = "、".join(recommended)
            reason = f"该线索属于非市场监管管辖事项（{auth_text}），送 12315 会因无管辖权被不予受理，已硬拦截并建议改走对应主管部门。"
        else:
            reason = "未命中市场监督管理部门明确法定管辖情形（虚假宣传/价格欺诈/霸王条款/无照经营/食品安全/特种设备），按防误报原则拒绝自动送 12315。"
        return {
            "samr_eligible": False,
            "blocked_reason": reason,
            "samr_categories": [],
            "non_samr_categories": non_samr_hits,
            "recommended_authorities": recommended,
            "mixed_jurisdiction": False,
        }

    return {
        "samr_eligible": True,
        "blocked_reason": "",
        "samr_categories": samr_hits,
        "non_samr_categories": non_samr_hits,
        "recommended_authorities": recommended,
        "mixed_jurisdiction": bool(non_samr_hits),
    }


def extract_complete_urls(text: str) -> list[str]:
    """Extract complete, untruncated HTTP(S) URLs cleanly without trailing punctuation."""
    raw_urls = re.findall(r"https?://[^\s<>\"'\]\)]+", text or "")
    cleaned: list[str] = []
    for u in raw_urls:
        trimmed = u.rstrip(".,;。，；、!！?？")
        if trimmed and trimmed not in cleaned:
            cleaned.append(trimmed)
    return cleaned


def extract_lead_metadata(issue: dict[str, Any]) -> dict[str, Any]:
    """Extract enterprise name, address, concise fact snippet, and complete URLs from a lead Issue."""
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or "").strip()
    enterprise = ""
    for pat in (
        r"(?:被举报主体|被投诉企业|企业名称|经营主体|酒店名称|涉事酒店|涉事主体)[：:]\s*([^\n]+)",
        r"\*\*(?:酒店名称|企业名称|经营主体|涉事酒店)\*\*[：:]\s*([^\n]+)",
    ):
        m = re.search(pat, body)
        if m:
            enterprise = m.group(1).strip().strip("*` ")
            break
    if not enterprise:
        cleaned = re.sub(r"^\[[^\]]+\]\s*", "", title).strip()
        enterprise = re.split(r"[：:—\-|（(]", cleaned)[0].strip() or cleaned[:40]

    address = ""
    for pat in (
        r"(?:经营地址|酒店地址|地址)[：:]\s*([^\n]+)",
        r"\*\*(?:经营地址|酒店地址|地址)\*\*[：:]\s*([^\n]+)",
    ):
        m = re.search(pat, body)
        if m:
            address = m.group(1).strip().strip("*` ")
            break

    all_urls = extract_complete_urls(body)
    non_gh_urls = [u for u in all_urls if "github.com/" not in u.lower()]
    evidence_urls = (non_gh_urls or all_urls)[:3]

    # Build a crisp, concise fact summary (strip URLs and markdown noise so URLs are never duplicated/cut).
    fact_line = ""
    for pat in (
        r"(?:核心事实|违规事实|违法事实|问题描述|核查结论|摘要)[：:]\s*([^\n]+)",
        r"\*\*(?:核心事实|违规事实|违法事实|问题描述|核查结论|摘要)\*\*[：:]\s*([^\n]+)",
    ):
        m = re.search(pat, body)
        if m:
            fact_line = m.group(1).strip()
            break
    if not fact_line:
        body_no_urls = re.sub(r"https?://\S+", "", body)
        fact_line = re.sub(r"[`*_#>\-\|]+", " ", body_no_urls)
        fact_line = re.sub(r"\s+", " ", fact_line).strip()
    fact_line = re.sub(r"[`*_#]+", "", fact_line).strip()[:160]

    return {
        "enterprise": enterprise[:80],
        "address": address[:120],
        "concise_fact": fact_line,
        "evidence_urls": evidence_urls,
    }


def build_12315_report_payload(
    issue: dict[str, Any],
    *,
    source_repo: str = DEFAULT_TRAVEL_REPO,
    staging_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate SAMR jurisdiction and build a concise, full-URL Consumer12315Adapter report payload."""
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or "").strip()
    raw_labels = issue.get("labels") or []
    labels = [
        str(lb.get("name") or "") if isinstance(lb, dict) else str(lb or "")
        for lb in raw_labels
    ]
    classification = classify_12315_jurisdiction(title, body, labels)
    if not classification["samr_eligible"]:
        raise ValueError(classification["blocked_reason"])

    meta = extract_lead_metadata(issue)
    issue_num = issue.get("number")
    samr_labels = "、".join(c["label"] for c in classification["samr_categories"])
    laws = "、".join(dict.fromkeys(c["law"] for c in classification["samr_categories"]))

    header_lines = [f"被举报主体：{meta['enterprise']}"]
    if meta["address"]:
        header_lines.append(f"经营地址：{meta['address']}")
    header_lines.append(f"违法类型：{samr_labels}（{laws}）")
    url_lines = [f"完整涉事链接：{u}" for u in meta["evidence_urls"]]
    tail_lines: list[str] = []
    if classification["mixed_jurisdiction"]:
        excluded = "、".join(c["label"] for c in classification["non_samr_categories"])
        tail_lines.append(f"管辖范围说明：仅就市场监管事项举报，不含{excluded}。")
    tail_lines.append("请依法核查立案并依法告知办理结果。")

    # Budget body fact text AFTER reserving full untruncated URLs + header + tail (never slice URLs!).
    reserved = "\n".join(header_lines + url_lines + tail_lines)
    fact_budget = max(60, 960 - len(reserved) - 10)
    fact_snippet = (meta["concise_fact"] or title)[:fact_budget]
    report_text = "\n".join(header_lines + [f"简要事实：{fact_snippet}"] + url_lines + tail_lines)

    out_dir = staging_dir or (Path.home() / ".config/legal-advisor/artifacts/lead_12315")
    out_dir.mkdir(parents=True, exist_ok=True)
    draft_path = out_dir / f"12315举报稿_issue_{issue_num or 'draft'}.txt"
    draft_path.write_text(report_text, encoding="utf-8")

    return {
        "kind": "report",
        "action_class": "samr_12315_report",
        "target_enterprise": meta["enterprise"],
        "enterprise_address": meta["address"],
        "summary": f"{meta['enterprise']}涉嫌{samr_labels}实名举报",
        "fact_content": report_text,
        "docs": [str(draft_path)],
        "evidence_urls": meta["evidence_urls"],
        "require_written_clause": False,
        "enforce_samr_jurisdiction": True,
        "samr_jurisdiction": classification,
        "source_repo": source_repo,
        "source_issue_number": int(issue_num) if issue_num is not None else None,
        "source_issue_url": str(issue.get("url") or ""),
    }


def _allowed_travel_repos() -> set[str]:
    configured = os.environ.get("TRAVEL_LEADS_REPO", "").strip()
    allowed = {r for r in (DEFAULT_TRAVEL_REPO, os.environ.get("TRAVEL_LEADS_REPO", "").strip()) if r}
    if configured:
        allowed.add(configured)
    return {r for r in allowed if r}


def fetch_travel_issue(issue_number: int, *, repo: str = DEFAULT_TRAVEL_REPO) -> dict[str, Any]:
    """Read-only fetch of a single external compliance-leads repo issue via local JSON or short-lived GitHub App token."""
    clean_repo = str(repo or DEFAULT_TRAVEL_REPO).strip()
    if clean_repo not in _allowed_travel_repos():
        raise ValueError(f"安全红线：12315 线索源仓库不在受信任白名单内：{clean_repo!r}")
    repo = clean_repo
    import gh_auth_cli as ghc

    local_res = ghc.load_local_leads(limit=200)
    if local_res is not None:
        items, _ = local_res
        for it in items:
            if str(it.get("number") or "") == str(int(issue_number)) and it.get("body"):
                return it
    proc = ghc.run_gh_command(
        [
            "issue",
            "view",
            str(int(issue_number)),
            "--repo",
            repo,
            "--json",
            "number,title,body,url,state,labels",
        ],
        timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(ghc.format_gh_auth_hint(proc.stderr or proc.stdout or f"gh issue view failed (rc={proc.returncode})"))
    data = json.loads(proc.stdout or "{}")
    if not isinstance(data, dict) or not data.get("number"):
        raise RuntimeError(f"未能读取 {repo}#{issue_number}")
    return data


def writeback_reported_lead(
    repo: str,
    issue_number: int,
    receipt_no: str,
    *,
    gh_run_fn=None,
) -> dict[str, Any]:
    """Attach `reported-12315` dedup label & sanitized receipt comment on source lead issue."""
    import gh_auth_cli as ghc

    def _default_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        gh_args = args[1:] if args and args[0] == "gh" else args
        return ghc.run_gh_command(gh_args, timeout=20)

    runner = gh_run_fn or _default_runner
    safe_ref = str(receipt_no or "已提交").strip()[:64]
    # Ensure label exists (ignore error if already present)
    try:
        runner(
            [
                "gh", "label", "create", REPORTED_12315_LABEL,
                "--repo", repo,
                "--description", "Reported to national 12315 platform via LegalAdvisorAssistant",
                "--color", "0E8A16",
                "--force",
            ]
        )
    except Exception:
        pass
    p_lbl = runner(["gh", "issue", "edit", str(int(issue_number)), "--repo", repo, "--add-label", REPORTED_12315_LABEL])
    comment_body = (
        f"已通过 LegalAdvisorAssistant（经委托人编号文字确认）向全国 12315 平台实名举报市场监管管辖事项。\n"
        f"- 受理/回执参考：`{safe_ref}`\n"
        f"- 已自动标记 `{REPORTED_12315_LABEL}` 防止重复举报。"
    )
    p_cmt = runner(["gh", "issue", "comment", str(int(issue_number)), "--repo", repo, "--body", comment_body])
    ok = getattr(p_lbl, "returncode", 1) == 0 and getattr(p_cmt, "returncode", 1) == 0
    return {
        "ok": ok,
        "repo": repo,
        "issue_number": int(issue_number),
        "label": REPORTED_12315_LABEL,
        "receipt_ref": safe_ref,
    }
