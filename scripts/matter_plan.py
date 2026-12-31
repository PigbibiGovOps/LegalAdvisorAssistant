"""A single, deterministic assessment per connected matter, in China civil time."""
import re

import autonomy_policy as policy
import legal_deadlines as ld
import matter_checks as mc
import matter_records as records
import quiet_messages as quiet

REPEATED = re.compile(r"重复.{0,8}(?:信访|诉求|提交|反映|申请|受理|事项|投诉|登记)|"
                      r"(?:同一|相同|相似).{0,16}(?:不再|已|不予)|(?:不再|不予).{0,6}重复|已.{0,8}答复.{0,8}不再")
EVASIVE = re.compile(r"未(?:对|就).{0,16}(?:答复|回应|说明)|不作答复|不予回应|另行反映|请.{0,8}(?:耐心等待|咨询|联系|自行查询)|"
                     r"已(?:按规定|依法|依规|按程序)?(?:转交|转送|转办|处理|办结|收悉|登记|收件|受理)|正在办理|以.{0,8}为准")
EFFECT = re.compile(r"补正|补交|补充材料|领取|退款|退还|支付|赔付|撤销|更正|整改|已修复|立案|不予|驳回|决定|送达|附上|随附|已公开|查阅|复查|复议|起诉")
JUDICIAL = re.compile(r"法院|仲裁|律协|律师协会|检察院|政法委|司法厅|涉法涉诉|court_online|gdla_bar|administrative_review")
FORBIDDEN = re.compile("|".join(map(re.escape, policy.TIER1_FORBIDDEN_KEYWORDS)) +
                       r"|行政诉讼|提起诉讼|申请复议|提起复议|申请复查|申请复核|撤回申请|缴费|付款|撤回信访")
LABELS = dict(progress="查询办理进度", supervision="申请督办", disclosure="申请公开办理记录",
              review="信访复查", reconsider="行政复议", action="提起诉讼", decision="核对下一步")
EARLY = {"blank", "evasive", "repeat"}
CLOSED = re.compile(r"(?<![未待])(?:办结|结案|已完结)")
COMPLAINT = re.compile(r"监督|督办|督促|履职|查处|投诉|举报|整改|责令|违法行为")
REMEDIES = {"petition_review": "review", "admin_reconsideration": "reconsider",
            "admin_litigation": "action", "failure_to_act": "action", "reconsideration_to_litigation": "action"}


def relevant(request, text):
    words = set(re.findall(r"[\u3400-\u9fff]{2,}", request))
    return any(w[i:i+2] in text for w in words for i in range(len(w)-1)
               if w[i:i+2] not in {"请求", "申请", "处理", "办理", "答复", "关于"})


def compare(request, text, means=""):
    text = re.sub(r"\s+", "", text or "")
    req_compact = re.sub(r"\s+", "", request or "")
    if REPEATED.search(text):
        return "repeat"
    if not text:
        return "blank"
    if re.search(r"延期|延长办理|中止|暂停计算|征求第三方", text):
        return "extension"
    if re.search(r"答非所问|未(?:对|就).{0,16}(?:答复|回应|说明)|没有回答|未回应|不作答复", text):
        return "evasive"
    # Detect concept-substitution deflection (e.g. treating enforcement supervision/complaint as an info-disclosure form request)
    if (
        re.search(r"监督|查处|举报|投诉|履职", req_compact)
        and "信息公开" not in req_compact
        and re.search(r"信息公开申请.{0,40}(?:下载|申请表|专用邮箱)", text)
        and not re.search(r"经查|查明|立案|不予立案|处罚", text)
    ):
        return "evasive"
    # Detect jurisdictional pushback without automatic transfer ("please apply to X instead")
    if (
        re.search(r"请向.{2,24}(?:申请|反映|提出|投递)|不属于本(?:机关|单位|局)", text)
        and not re.search(r"已(?:按规定|依法)?(?:转办|转交|移送|转送)", text)
    ):
        return "evasive"
    overlap = relevant(request, text)
    if means == "disclosure" and re.search("公开|查阅|记录|不存在", text) and EFFECT.search(text):
        return "useful"
    if overlap and (EFFECT.search(text) or re.search(r"已.{1,10}(?:完成|解决|修好|交付)|经查|查明|核实为|具体如下", text)):
        return "useful"
    if re.search("附件|处理意见书|送达|补正|领取|不予受理|期限|延期", text):
        return "unclear"
    if EVASIVE.search(text) or re.fullmatch("已?办结[。！]?|收悉[。！]?|已阅[。！]?", text):
        return "evasive"
    return "unclear"


def rule_of(item):
    key = item.get("rule") or item.get("deadline_rule") or str(item.get("source", "")).removeprefix("rule:")
    if key in ld.RULES:
        return key
    candidates = [k for k, spec in ld.RULES.items() if spec["basis"] == item.get("basis")]
    if len(candidates) == 1:
        return candidates[0]
    return next((k for k in candidates if ld.RULES[k]["label"] == item.get("name")), "")


def statutory(item):
    rule = rule_of(item)
    if not rule or rule.startswith("procuratorate_") or item.get("calendar_warning") or item.get("provisional"):
        return None
    if start := records.day(item.get("start")):
        return compute(rule, start)
    due = records.day(item.get("due") or item.get("date"))
    if due and ld.parse_date(due).year in ld.Calendar.load().covered_years:
        return dict(ld.RULES[rule], rule=rule, due=due)


def compute(rule, start):
    if start and rule in ld.RULES:
        result = ld.deadline_for(rule, start)
        if not result.get("calendar_warning"):
            return result


def initial_period(r):
    rule = r.get("deadline_rule")
    accepted = records.day(r.get("accepted_at"))
    submitted = r["submitted_at"]
    if not rule and r.get("channel") in ("petition", "petition_national"):
        if accepted:
            rule = "petition_decide"
        elif "待受理" in r.get("status", ""):
            rule = "petition_accept"
        elif submitted:
            return latest_period(submitted)
    if not rule and r.get("channel") == "gd_ysqgk":
        rule = "info_disclosure"
    if not rule:
        rule = default_rule(r)
    if rule in ld.RULES and ld.RULES[rule]["who"] == "organ" and not rule.startswith("procuratorate_"):
        return compute(rule, accepted if rule == "petition_decide" else accepted or submitted)


def default_rule(r):
    """A conservative organ period for written channels that never recorded one."""
    channel = str(r.get("channel") or "")
    if channel not in ("womail", "12315", "web_portal") or JUDICIAL.search(f"{r.get('organ', '')} {channel}"):
        return ""
    text = f"{r.get('subject', '')} {r.get('request') or r.get('body') or ''}"
    if records.DISCLOSURE.search(text) or "信息公开" in str(r.get("subject") or ""):
        return "info_disclosure"
    if COMPLAINT.search(text):
        return "organ_performance"
    return ""


def latest_period(submitted):
    """Without a recorded acceptance the latest possible end counts. A letter must not state it as the due date."""
    acceptance = compute("petition_accept", submitted)
    period = acceptance and compute("petition_decide", acceptance["due"])
    return period and dict(period, estimated=True)


def wait_period(row):
    """Use the later documented start and allow the full acceptance window when no acceptance is recorded."""
    start = records.day(row.get("accepted_at")) or row["submitted_at"]
    if row["means"] == "disclosure":
        return compute("info_disclosure", start)
    if row["channel"] == "petition" and not row.get("accepted_at"):
        return latest_period(start)
    return compute("petition_decide", start)


def recorded_periods(rows):
    organ, owner = [], []
    unknown = False
    for row in rows:
        for item in row.get("deadlines", []):
            if item.get("status", "open") != "open":
                continue
            if period := statutory(item):
                (organ if period["who"] == "organ" else owner).append(period)
            elif item.get("who") == "organ":
                unknown = True
    return organ, owner, unknown


def periods(rows, originals, used):
    organ, owner, unknown = recorded_periods(rows)
    documented = bool(organ)
    for row in originals:
        if period := initial_period(row):
            organ.append(period)
        elif row.get("portal") and not row.get("closure") and not documented:
            unknown = True
    if not organ:
        return None, owner, "missing_period"
    # A conservative wait after an inquiry must never become a statutory claim in the next letter.
    period = dict(max(organ, key=lambda r: r["due"]))
    period["wait_until"] = period["due"]
    for row in used:
        wait = wait_for_filing(row, rows)
        if wait:
            period["wait_until"] = max(period["wait_until"], wait["due"])
        else:
            unknown = True
    return period, owner, "missing_period" if unknown else ""


def wait_for_filing(row, rows):
    accepted = [records.day(r.get("accepted_at")) for r in rows if set(row["own_codes"]).intersection(r.get("receipt_codes", []))]
    return wait_period(dict(row, accepted_at=max([records.day(row.get("accepted_at")), *accepted])))


def owner_open(row):
    if row.get("owner_task") or row.get("action") or row.get("pending"):
        return True
    for item in row.get("next_actions", []) + row.get("deadlines", []):
        if item.get("owner") == "advisor":
            continue
        if item.get("owner") == "owner" and item.get("status") == "open":
            return True
        if item.get("status", "open") != "open" or item.get("who") == "organ":
            continue
        if item.get("who") == "owner" or quiet.owner_date(item):
            return True
        if item in row.get("next_actions", []) and not quiet.checking(item.get("action")):
            return True
    return False


def answer_key(request, text):
    return mc.digest(("answer", request, text))


def judged(request, text, means, verdicts):
    """The model's reading counts. Wording rules only say what may be left alone without one."""
    return verdicts.get(answer_key(request, text)) or compare(request, text, means)


def unread(info):
    return [r["text"] for r in info["answers"]
            if r["text"] and answer_key(info["request"], r["text"]) not in info["verdicts"]]


def answers(rows, request, used, verdicts):
    found = {}
    for r in rows + [e for row in rows for e in records.answers_from_case(row)]:
        text = r.get("answer") or r.get("notice_text") or r.get("reply_text") or ""
        if not text and not r.get("verified_blank") and r.get("closure") != "reply":
            continue
        when = records.day(r.get("reply_date") or r.get("closed_at"))
        if not text and not r.get("verified_blank"):
            kind = "unclear"
        elif r.get("closure") in ("pseudo_closure", "procedural"):
            # The closure reader already found only procedural wording; a model verdict still wins.
            kind = verdicts.get(answer_key(request, text)) or "evasive"
        else:
            kind = judged(request, text, used[-1]["means"] if used else "", verdicts)
        found[(when, text)] = dict(date=when, text=text, kind=kind)
    return sorted(found.values(), key=lambda a: a["date"])


def original_rows(rows, used):
    child = {c for r in used for c in r["own_codes"]}
    originals = [r for r in rows if r.get("submitted_at") and r.get("organ") and r.get("subject")
                 and not (r.get("means") or r.get("pending") or child.intersection(r.get("receipt_codes", [])))]
    originals.sort(key=lambda r: (r["submitted_at"], not r.get("portal"), not r.get("filed")))
    return originals


def facts(group):
    rows = group["rows"]
    filed = [r for r in rows if r.get("filed")]
    used = sorted([r for r in filed if r["means"]], key=lambda r: r["submitted_at"])
    originals = original_rows(rows, used)
    root = originals[0] if originals else {}
    topic = root.get("subject") or next((r.get("matter_subject") or r["subject"] for r in used), "")
    request = root.get("request") or root.get("body") or topic
    period, owner, reason = periods(rows, originals, used)
    info = dict(group, root=root, used=used, subject=topic, request=request, organ=root.get("organ", ""),
                submitted=root.get("submitted_at"), period=period, owner=owner, reason=reason,
                verdicts=group.get("verdicts", {}), answers=answers(rows, request, used, group.get("verdicts", {})), case_id=next((r["case_id"] for r in rows if r.get("is_case")), ""),
                bodies=[r["body"] for r in filed if r.get("body")])
    info["routes"] = routes(originals + [r for r in rows if r.get("is_case") and r.get("organ") == info["organ"]])
    info["petitioned"] = {mc.normalize(r["organ"]) for r in originals + filed if r.get("channel") == "petition"}
    return info


def routes(originals):
    result = {}
    for field in records.ROUTES:
        values = [r[field] for r in originals if r.get(field)]
        if values and all(v == values[0] for v in values):
            result[field] = values[0]
    return result


def child_blank(rows, used):
    codes = {c for row in used if row["automatic"] for c in row["own_codes"]}
    return any(r.get("verified_blank") and codes.intersection(r.get("receipt_codes", [])) for r in rows)


def restrictions(info):
    rows = info["rows"]
    if any(r.get("identity_mode") == "anonymous" or r.get("anonymous") for r in rows):
        return "anonymous"
    if info["owner_done"] or any(r.get("stage") == "closed" for r in rows):
        return "resolved"
    if any(r.get("pending") for r in rows):
        return "pending"
    if any(r.get("detail_pending") for r in rows):
        return "unverified"
    if not info["root"] or len(info["request"].strip()) < 4:
        return "missing_facts"
    if records.PROGRESS.search(info["subject"]) or child_blank(rows, info["used"]):
        return "child"
    if any(r.get("resolved") and not r.get("is_case") for r in rows):
        return "resolved"
    return ""


def outcome(info):
    kinds = {r["kind"] for r in info["answers"]}
    if "useful" in kinds:
        return "answered"
    if "extension" in kinds and info["period"]["rule"] not in ("petition_extend", "info_disclosure_extend"):
        return "extension"
    if "unclear" in kinds:
        return "unverified"
    if "repeat" in kinds:
        return "repeat"
    return info["answers"][-1]["kind"] if kinds else "expired"


def remedy(info, today):
    choices = [d for d in info["owner"] if d["rule"] in REMEDIES and d["due"] >= today]
    if choices:
        due = min(choices, key=lambda d: d["due"])
        return REMEDIES[due["rule"]], due["due"]
    return "", ""


def forbidden(info):
    text = info["request"] + info["subject"] + info["organ"]
    if JUDICIAL.search(info["organ"]) or any(r.get("is_judicial_litigation") for r in info["rows"]):
        return True
    return bool(
        FORBIDDEN.search(text)
        or any(FORBIDDEN.search(policy.strip_agency_remedy_boilerplate(r["text"])) for r in info["answers"])
    )


def assess(group, today):
    info = facts(group)
    info.update(means="", date=today.isoformat(), score=0)
    reason = restrictions(info) or info["reason"]
    if reason:
        return dict(info, reason=reason)
    due = ld.parse_date(info["period"]["due"])
    status = outcome(info)
    info["outcome"] = status
    if status in ("extension", "answered", "unverified"):
        return dict(info, reason=status)
    info["closed_early"] = closed_early(info)
    early = today <= due and info["closed_early"]
    if today <= due and not early:
        return dict(info, reason="within_period")
    info["early_closure"] = early
    option, until = remedy(info, info["date"])
    info["pressing"] = bool(until or info["case_id"] or (today - due).days <= 31)
    if option or forbidden(info):
        return dict(info, means=option or "decision", reason="owner_only", until=until)
    if any(owner_open(r) for r in info["rows"]):
        return dict(info, reason="owner_step")
    if cooling(info, today):
        return dict(info, reason="cooldown")
    if info["date"] <= info["period"]["wait_until"] and not fresh_closure(info):
        return dict(info, reason="within_period")
    score = value(info, max(0, (today - due).days))
    return dict(info, reason=status if score else "low_benefit", score=score)


def closure_date(info):
    """The latest recorded closure, or an empty string when nothing was closed."""
    dates = [records.day(r.get("reply_date") or r.get("closed_at")) or "" for r in info["rows"]
             if r.get("verified_blank") or r.get("closure") in ("blank", "pseudo_closure", "procedural")
             or CLOSED.search(str(r.get("status") or ""))]
    return max(dates, default="")


def closed_early(info):
    """The last word must itself be the closure: empty, evasive or a repeat, and no newer answer since."""
    if not info["answers"] or info["answers"][-1]["kind"] not in EARLY:
        return False
    closed = closure_date(info)
    return bool(closed) and closed >= (info["answers"][-1]["date"] or "")


def fresh_closure(info):
    """Only a closure newer than every follow-up skips the follow-up's own waiting time."""
    if not info.get("closed_early"):
        return False
    closed = closure_date(info)
    return all(u["submitted_at"] <= closed for u in info["used"])


def cooling(info, today):
    return any(r["automatic"] and (today - ld.parse_date(r["submitted_at"])).days < 30 for r in info["used"])


def value(info, days):
    """What an answer is still worth. After half a year another inquiry helps nobody."""
    if days > 180:
        return 0
    score = 1 + max(0, 31 - days) + 20 * bool(info["case_id"]) + 15 * (info["outcome"] != "expired")
    return score + 10 * bool(re.search("记录|书面|修复|退还|领取|退款|送达|答复|公开|补发|整改|支付|赔|工资|查处|检测|更换|恢复", info["request"]))


def _learned_route_option(info, means):
    try:
        import route_discovery
        found = route_discovery.find_routes(case_id=info.get("case_id", ""), organ=info.get("organ", ""), means=means)
    except Exception:
        found = []
    for item in found:
        target = item.get("organ") or info["organ"]
        if item.get("kind") == "email" and item.get("email"):
            return dict(info, means=means, channel="womail", target=target, email=item["email"])
        if item.get("kind") == "portal" and item.get("url"):
            ch = item.get("channel") or "web_portal"
            return dict(info, means=means, channel=ch, target=target, portal_url=item["url"])
    return None


def supervision(info, routes, used, repeat):
    higher = routes.get("superior_organ") or routes.get("higher_organ") or routes.get("petition_office")
    if higher and mc.normalize(higher) != mc.normalize(info["organ"]) and not used - {"progress"}:
        if routes.get("supervision_email"):
            return dict(info, means="supervision", channel="womail", target=higher, email=routes["supervision_email"])
        if not repeat and mc.normalize(higher) not in info["petitioned"] and petition_fields(routes):
            return dict(info, means="supervision", channel="petition", target=higher)
    if not used - {"progress"}:
        if learned := _learned_route_option(info, "supervision"):
            return learned


def inquiry(info, routes):
    if routes.get("official_email"):
        return dict(info, means="progress", channel="womail", target=info["organ"], email=routes["official_email"])
    if mc.normalize(info["organ"]) not in info["petitioned"] and petition_fields(routes):
        return dict(info, means="progress", channel="petition", target=info["organ"])
    if learned := _learned_route_option(info, "progress"):
        return learned


def choose(info):
    """Never infer an authority, location or address from a name."""
    if not info["score"]:
        return info
    used = {u["means"] for u in info["used"]}
    routes = info["routes"]
    repeat = info["outcome"] == "repeat"
    if not used and not repeat and (first := inquiry(info, routes)):
        return first
    if destination := supervision(info, routes, used, repeat):
        return destination
    if used.intersection({"review", "reconsider", "action"}):
        return dict(info, reason="exhausted", score=0)
    if "disclosure" in used:
        return dict(info, means="decision", reason="owner_only", score=0, until="")
    if (used or repeat) and routes.get("disclosure_email"):
        return dict(info, means="disclosure", channel="womail", target=info["organ"], email=routes["disclosure_email"])
    if used or repeat:
        if learned_disc := _learned_route_option(info, "disclosure"):
            return learned_disc
        return dict(info, means="disclosure", reason="owner_only", score=0, until="")
    if learned_any := (_learned_route_option(info, "disclosure") or _learned_route_option(info, "supervision")):
        return learned_any
    return dict(info, reason="no_route", score=0)


def petition_fields(routes):
    return all(routes.get(k) for k in ("city", "district", "category_path")) and routes.get("region", "guangdong") == "guangdong"
