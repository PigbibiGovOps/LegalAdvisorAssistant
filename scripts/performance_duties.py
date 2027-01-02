"""Identify and track performance of operative orders separately from court fees."""
import datetime as dt
import re
from decimal import Decimal


def payment_amount(text):
    from legal_deadlines import _field
    amounts = re.findall(r"(?<![\d.])(\d+(?:[,，]\d{3})*(?:\.\d{1,2})?)元", text)
    total = _field(r"(?:合计|共计|应缴金额|实缴金额)[:：]?(?:人民币)?([\d,，.]+)元", text)
    amount = total or (amounts[0] if len(amounts) == 1 else "")
    if not amount:
        amount = _field(r"(?:￥|¥|应缴金额[:：]|缴费金额[:：])([\d,，]+(?:\.\d{1,2})?)", text)
    amount = amount.replace(",", "").replace("，", "")
    return amount if re.fullmatch(r"\d+(?:\.\d{1,2})?", amount) else ""


_ROLE = r"被申请人|申请人|被上诉人|上诉人|被告人?|原告|被处罚人|被执行人|债务人|债权人|甲方|乙方"
_NAMES = r"[一-龥A-Za-z·]{2,36}"
_OWNER = {"owner", "self", "me", "本人", "我方", "委托人", "owner_name", "complainant", "投诉人", "举报人"}
_OTHER = {"other", "opponent", "respondent", "counterparty", "对方", "被投诉人", "被举报人"}
_VERB = re.compile(r"支付|给付|偿还|返还|赔偿|清偿|交付|退还|腾退|迁出|拆除|归还|赔礼道歉|道歉|办理|"
                   r"履行(?!期|通知)|缴纳|缴清|交纳|交还|付清|赔付|归还|付款|停止侵害|消除影响|恢复原状|"
                   r"移交|过户|改正|整改|补发|退赔|退回|修复|修理|搬离|删除|更换|交出|腾空|补办|开具|重新作出")
_EXCLUDE = re.compile(r"如未|未按|迟延履行|加倍支付|诉讼请求|申请执行|强制执行|案件受理费|诉讼费|仲裁费|"
                      r"如不服|不予|无需|不必|已于|已经|曾于|查明|诉称|辩称|请求判令|约定曾|未履行|逾期不")
_DIRECT = re.compile(r"(?:^|[：:，,、。]|书|号)(?:现责令|责令|限|请)?[你您](?:方|单位|公司)?(?:应|须|于|在|自|支付|返还|缴)")


def _recipient(text):
    from ai_inbox_triage import _addressee
    address = re.search(rf"(?:受送达人|收件人|送达对象|致)[：:]?({_ROLE})?[：:]?({_NAMES})(?=[：:，,。；（(])|"
                        rf"(?:书|号|^|。)(?:致)?({_ROLE})?({_NAMES})[：:](?=你|您|本院|本委|请|现|判决如下|裁决如下)", text)
    name = (address[2] or address[4]) if address else _addressee(text)
    if name and not re.search(r"如下|判决|协议|裁决|原告|被告|申请人|处罚|决定", name):
        return name
    return ""


def _identity(text, case):
    parties = (case or {}).get("parties") or {}
    own = set(filter(None, (parties.get(k) for k in _OWNER)))
    other = set(filter(None, (parties.get(k) for k in _OTHER)))
    if not own:
        name = _recipient(text)
        if name and name not in other:
            own.add(name)
    own.update(filter(None, (parties.get("owner_role"), parties.get("我方角色"))))
    roles = re.findall(rf"(?<!被)({_ROLE})[：:]?({_NAMES}?)(?=[，,。；：:（(]|{_ROLE}|判决如下|裁决如下)", text)
    for name in own | other:
        suffix = re.search(rf"{re.escape(name)}[（(]({_ROLE})[）)]", text)
        if suffix:
            roles.append((suffix[1], name))
    roles.extend((k, v) for k, v in parties.items() if re.fullmatch(_ROLE, k))
    return _bind_roles(own, other, roles)


def _bind_roles(own, other, roles):
    # A bare role cannot distinguish two different people on the same side.
    for role, name in roles:
        if len({person for key, person in roles if key == role}) != 1:
            continue
        if name in own:
            own.add(role)
        if name in other:
            other.add(role)
    return own - other, other - own


def _actor(clause):
    # Stop before the time expression or beneficiary, never match a name inside the object.
    prefix = re.sub(r"^[：:]?\d+[、.．]", "", _VERB.split(clause, 1)[0])
    prefix = re.sub(r"^[^应须于自在]{0,35}?(?:履行通知书?|决定书|裁决书|判决书|调解书|调解协议书?)(?:[（(].*?号)?", "", prefix)
    prefix = re.sub(r"^.*?如下[：:]?", "", prefix)
    prefix = re.split(r"应当?|必须|须|需|于|在|自|向|最迟|不迟|限期|本判决|本裁决|生效|收到|[0-9]", prefix, 1)[0]
    return re.split(r"书|号|[：:，,、]|责令|判令|限令|[）)]", prefix)[-1].removeprefix("由")


def _named(actor, names):
    return any(actor == name or re.fullmatch(rf"(?:{_ROLE}){re.escape(name)}", actor) for name in names)


def _who(clause, identities):
    own, other = identities
    actor = _actor(clause)
    if _named(actor, own):
        return "owner"
    if _named(actor, other):
        return "other"
    if _DIRECT.search(clause) or actor in ("你", "你方", "您", "你单位"):
        return "owner"
    if actor and own and re.fullmatch(_ROLE, actor):
        opposite = {"原告": "被告", "被告": "原告", "申请人": "被申请人", "被申请人": "申请人",
                    "上诉人": "被上诉人", "被上诉人": "上诉人", "甲方": "乙方", "乙方": "甲方"}
        if opposite.get(actor) in own:
            return "other"
    if actor and _beneficiary(clause, own):
        return "other"
    return "unknown"


def _beneficiary(clause, own):
    return any(re.search(rf"(?:向|给|支付|给付|退还|返还|偿还|赔偿|付给)(?:{_ROLE})?{re.escape(name)}", clause)
               for name in own | {"你", "您"})


def _effect(meta, text, service):
    import legal_deadlines as ld
    if meta.get("effective_date"):
        return meta["effective_date"]
    if match := next((m for m in ld.DATE.finditer(text) if re.match("起?(?:生效|发生法律效力)", text[m.end():])), None):
        return ld.exact_date(match, ld.document_year(text, service))
    if day := ld._field(r"生效(?:日期|时间)(?:为|是|[：:])?(.+)", text):
        match = ld.DATE.match(day)
        return ld.exact_date(match, ld.document_year(text, service)) if match else ""
    if re.search(r"(?:宣判|作出|签发|签收|公告|送达双方|双方.{0,5}送达|另行通知|本判决书?(?:自|于|一经|即日))[^。；]{0,15}(?:生效|发生法律效力)", text):
        return ""
    if meta["document"] != "判决":
        return ""
    if meta["final"]:
        return service
    appeal = next((r for r in meta["duties"] if r["duty"] == "appeal"), None)
    if appeal:
        return str(ld.parse_date(appeal["due"]) + dt.timedelta(days=1))
    return ""


def _dates(clause, year, effective, service):
    import legal_deadlines as ld
    date = ld.DATE.search(clause)
    period = ld.PERIOD.search(clause)
    if date and (not period or date.start() < period.start()):
        return ld.stated_date(date, service, year=year)
    if not period:
        return
    prefix = clause[:period.start()]
    if re.search("生效|发生法律效力", prefix):
        if effective and (result := ld.stated_date(period, effective)):
            return dict(result, start_event="effective", basis="从文书生效次日起算")
    elif ld._SERVICE.search(prefix) and re.search("本|送达|判决|裁决|调解|决定|通知|文书", prefix):
        return ld.stated_date(period, service, prefix)


def _clauses(order):
    import legal_deadlines as ld
    boundary = rf"[。；;！]|[，,](?=(?:{_ROLE})?[一-龥]{{2,16}}?(?:收到|(?:应|须|于|自|在)(?:当|本|收到|{ld._DIGITS})))"
    for part in re.split(boundary, order):
        clause = re.split("，(?:逾期|否则|如未|未按)", part)[0]
        if not _VERB.search(clause) or _EXCLUDE.search(clause):
            continue
        if ld.DATE.search(clause) or ld.PERIOD.search(clause) or re.search("应|须|责令|判令", clause):
            yield clause


def has_order(text):
    return any(_clauses(text))


def _obligor(clause, identities, text, penalty):
    if not penalty:
        return _who(clause, identities)
    if _actor(clause) in ("", "请", "应", "限", "你"):
        target = re.search(r"(?:决定对|被处罚人[：:])([一-龥]{2,30}?)(?:处以|罚款|处|，|。)", text)
        name = target[1] if target else _recipient(text)
        if name:
            return _who(name + "应缴纳", identities)
    return _who(clause, identities)


def _details(clause, text, penalty):
    verb = _VERB.search(clause)
    amount = payment_amount(clause)
    if penalty and not amount and "罚款" in clause:
        amount = payment_amount(text)
    money = bool(amount or re.search("支付|给付|偿还|付款|赔偿|清偿|退赔|缴纳|金钱|款项", clause))
    if "价值" in clause and verb[0] in ("交还", "返还", "退还", "归还", "交付"):
        money, amount = False, ""
    action = verb[0]
    if money and amount:
        action = ("缴纳罚款" if penalty else action) + f" {Decimal(amount):,} 元"
    else:
        thing = re.search(r"(?:将|把)([一-龥]{1,16}(?:\d{1,3}[台个件套份])?)$", clause[:verb.start()])
        detail = re.match(r"[一-龥]{1,12}(?:\d{1,3}[台个件套份])?(?=[，,。；]|$)", clause[verb.end():])
        if thing:
            action = f"把{thing[1]}{action}"
        if detail:
            action += detail[0]
    if penalty:
        consequence = "逾期可能被强制执行"
    elif money:
        consequence = "逾期要加倍支付迟延履行期间的债务利息，对方还可以申请强制执行"
    else:
        consequence = "逾期可能要付迟延履行金，对方还可以申请强制执行"
    return dict(amount=amount, action=action, consequence=consequence, money=money)


def _track(meta, clause, dates, identities, details, conditional, who):
    item = dict(obligation=clause, end_date=dates["due"] if dates else "", who=who,
                conditional=conditional, **details)
    meta.setdefault("performance", []).append(item)
    if who == "unknown":
        meta["side_question"] = "你是哪一方，文书里怎么称呼你？"
    elif who == "other":
        item["receivable"] = details["money"] and _beneficiary(clause, identities[0])
    elif dates:
        meta["duties"].append(dict(dates, duty="performance", label="履行", time="", quote=clause,
                                   conditional=conditional, **details))
    else:
        meta["unresolved"].append(clause)
        if "生效" in clause:
            meta["missing_event"] = "文书生效"


def _remove_generic(meta, clause):
    def related(quote):
        return quote and (quote in clause or clause in quote)
    meta["duties"] = [r for r in meta["duties"] if not related(r.get("quote"))]
    meta["unresolved"] = [u for u in meta["unresolved"] if not related(u)]


def apply(meta, text, order, service, case):
    """Isolate operative clauses from generic notices and preserve independent remedies."""
    import legal_deadlines as ld
    penalty = "处罚决定书" in text
    if meta["document"] not in ("判决", "调解", "裁决") and not penalty and "履行通知" not in text:
        return order
    identities = _identity(text, case)
    effective = _effect(meta, text, service)
    year = ld.document_year(text, service)
    conditional = meta["document"] == "判决" and not meta["final"]
    for clause in _clauses(order):
        if penalty and case is None and not any(identities) and any(r["duty"] == "payment" for r in meta["duties"]):
            continue
        dates = _dates(clause, year, effective, service)
        clause_actor = _obligor(clause, identities, text, penalty)
        _remove_generic(meta, clause)
        _track(meta, clause, dates, identities, _details(clause, text, penalty), conditional, clause_actor)
        order = order.replace(clause, "")
    return order


def reminder_text(row):
    prefix = "如果不上诉，对方也没上诉，" if row.get("conditional") else ""
    early = f"建议在 {row['act_by']} 办妥，" if row["act_by"] != row["due"] else ""
    return f"{prefix}{early}请在 {row['due']} 前{row['action']}，{row['consequence']}。" + row.get("calendar_warning", "")


def receipts(case, seen, today):
    yesterday = str(today - dt.timedelta(days=1))
    for service in case.get("court_services", {}).values():
        for item in service.get("analysis", {}).get("performance", []):
            if not item.get("receivable") or item["end_date"] != yesterday:
                continue
            amount = item["amount"]
            token = f"receipt:{case['case_id']}:{yesterday}:{amount}"
            if token in seen:
                continue
            seen[token] = True
            cash = f"{Decimal(amount):,} 元" if amount else "款项"
            condition = "如果双方都没有上诉，" if item["conditional"] else ""
            base = (
                f"{condition}对方应付的{cash}昨天应该到账了，请核对一下。"
                "如果没收到，有生效执行依据时可以向法院申请强制执行，申请期限通常为两年。"
            )
            summary = base
            try:
                import quiet_messages as quiet
                title = quiet.phrase(case.get("title"), "")
                if title and len(title) <= 28:
                    named = f"「{title}」中，{base}"
                    if quiet.valid(named):
                        summary = named
            except (ImportError, ValueError, TypeError):
                # Title prefix is best-effort enrichment; fall back to the verified base notice.
                pass
            yield dict(tag="法院文书", summary=summary)
