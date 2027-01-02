"""Owner-facing text policy shared by scheduled senders."""
import hashlib
import re

import court_sms
import watch_progress as progress
from legal_deadlines import reminder

_CHECK = re.compile(r"建议复核|建议复查|下次复核|跟进核实|跟进查看|查询办理|查看办理|再查|下次查看|后台复查|跟进检查|再次查看|回访核实|回查|继续跟进|^跟进$|^核查$|跟进(?:核查|查询|复核|受理|进展|进度|办理|答复|结果)|"
                    r"(?:受理|办理|进展|投诉|案件|回函|答复|结果)跟进|(?:核对|查看|(?<!补)查[看询]?|复核|检查|核查|跟踪|复查|确认)"
                    r"[^。，！？、；]{0,7}(?:进度|动态|情况|进展|状态|回复|答复|结果|受理|回执)|定期(?:查|跟进)|巡检")
_ACTION = re.compile(r"(?:申请)?(?:行政)?复议(?!机关|答复|决定|受理|办理)|申请复查|申请复核|信访复查|信访复核|上诉|举证|"
                     r"补正|补交|补充材料|开庭|出庭|听证|答辩|异议|起诉|再审|缴[纳费款]|交费|支付诉讼费|"
                     r"提交|寄送|递交|签收|申请执行|申请仲裁|申报|申诉|到庭|质证")
_BAD = re.compile(r"请(?:登录|到.{0,10}平台|去).{0,8}(?:看看|查看|查询|核查)|已检查|查了.{0,6}渠道|没查全|没有变化|暂未发现|没有发现|未能查询|没有更新|未查到|状态码|提交时间|提交于|提交日期|发件时间|[←-⇿]|"
                  r"[@＠·｜|→←↔⇒➜➡【】_\x60]|->|=>|回执|查询码|案号[：:]|单号|编号|https?[:：]|"
                  r"[a-z]{3,}|[A-Za-z]+[-]?\d+|\d{5,}|\d{1,2}:\d\d(?! (?:在.{1,10})?开庭)|(?:状态|代码|错误码)[：:]?\s*\d|"
                  r"[（(〔\[]20\d\d[）)〕\]].{1,20}号|(?:早上|上午|中午|下午|晚上|傍晚|你|您)好|早安|晚安|"
                  r"查全|状态[：:]|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}.{0,3}(?:提交过|已提交|提交于|发出)|巡检|查不到|查到进展|没能|查过|过了一遍|查了一遍|自行|自己去|顺手|建议你.{0,8}查看|"
                  r"我会再试|无法读取|本次查询|暂时无法|还没能|没有新|暂无|没.{0,4}新进展|检查了|核查了|登录态|"
                  r"我(?:刚|已)?.{0,5}(?:查了|看了|核对了)|^\s*(?:[-#*]|\d+[.、]|好的|以下|汇报)", re.I)
_MACHINE = re.compile(r"[@＠·｜|→←↔⇒➜➡【】_\x60]|->|=>|https?[:：]|[a-z]{3,}|\d{6,}|状态码|错误码|回执|查询码|登录态|巡检", re.I)
_DATE = re.compile(r"(?<!\d)20\d\d[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)")


def internal(record):
    return record.get("source") == "bot"


from ux_guards import silent_autonomous_record as silent_autonomous


def checking(value):
    return bool(_CHECK.search(str(value or "")))


def action(row):
    return str(row.get("name") or row.get("action") or row.get("summary", "").split("｜")[-1].split(" · ")[-1])


def open_owner_date(row):
    return row.get("status") == "open" and owner_date(row)


def owner_date(row):
    name = action(row)
    if row.get("who") == "organ" or checking(name):
        return False
    if not row.get("name") and checking(row.get("summary")):
        return False
    if row.get("who") == "owner" or row.get("source") in ("owner", "owner_set", "manual", "user"):
        return True
    if (name.startswith("台账节点") or row.get("source") == "ledger_md") and not designated(name):
        return False
    if re.search("已(?:经)?(?:递交|提交|寄出|寄送|起诉|申请)|对方.{0,5}(?:提交|举证|上诉)|已提交|已上诉|已举证|已缴费|已补正|机关答复|答复期限|受理期限|待办理|待受理|办理中|预计|建议查看|等待", name):
        return False
    return bool(_ACTION.search(name) or re.search("自定|约定提醒|委托人指定|^申请$", name))


def designated(text):
    return bool(re.search(r"截止|到期|届满|期限|红线|开庭|听证|出庭|前|须|必须|最后|定于|通知|自定|约定|指定", text))


def ledger_action(line):
    cells = [s.strip(" *`") for s in re.split(r"[|｜]", line.strip("| "))]
    if checking(line) or "回执：" in line and "在办" in cells:
        return ""
    tail = cells[-1] if len(cells) >= 5 else " ".join(cells[1:] or cells)
    if not owner_date({"action": tail}) or not _DATE.search(tail):
        return ""
    if not designated(tail):
        return ""
    return tail


def valid(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 180 or _BAD.search(text) or checking(text):
        return False
    return not re.search(r"[\r\n]|[。！？!?].*[。！？!?].+[。！？!?]", text) and len(re.findall(r"[。！？!?]+", text.rstrip("。！？!?"))) <= 1


def phrase(value, default="这件事"):
    value = str(value or "").strip(" ，。；：")
    return value if valid(value) and not _DATE.search(value) and len(value) <= 64 else default


def digest_lines(lines):
    return progress.message(line for line in lines if not checking(line))


def reviewable(case):
    import matter_checks
    if case.get("stage") == "closed":
        return False
    if any(d.get("status") == "open" and owner_date(d) for d in case.get("deadlines", [])):
        return True
    if matter_checks.resolved(case):
        return False
    latest = next((e for e in reversed(case.get("events", [])) if e.get("source") == "owner_chat"), None)
    return not latest or latest.get("type") == "reopen"


def review(row):
    text = spoken(row["message"])
    if checking(text) or re.search("查全|过了一遍|没有新|暂无|我会再试|没有变化", text):
        return ""
    idea = phrase(row["idea"], "")
    fallback = ""
    if idea and row["outcome"] == "question":
        fallback = f"关于{idea}，你希望我接着办吗？"
    if idea and row["outcome"] == "done":
        fallback = f"之前说的{idea}，我办好了。"
    # The model wrote this for him. Only machine text is a reason to say something else.
    return text if len(text) <= 180 and not _MACHINE.search(text) else gate(fallback)


def gate(text, fallback=""):
    return text if valid(text) else fallback if valid(fallback) else ""


def batch(lines):
    lines = list(lines)
    if len(lines) >= 4 and lines[3].startswith("还有") and all(valid(s) for s in lines[:3]) and valid_extra(lines[3]):
        return "\n".join(lines[:4])
    return "\n".join(list(dict.fromkeys(s for s in lines if valid(s)))[:3])


def valid_extra(line):
    return line.endswith("。") and all(valid(part) and re.search("今天|明天|后天", part)
                                      for part in line[:-1].split("，"))


def topic(row):
    own = row.get("own") or row
    title = phrase(own.get("subject") or own.get("title") or row.get("matched_case"), "")
    if not title and own.get("title"):
        title = phrase(str(own["title"]).split(" · ")[-1], "")
    organ = phrase(own.get("organ") or own.get("target_organ") or own.get("court"), "")
    if title and organ and organ not in title:
        return f"{organ}的{title}"
    return title or organ or "这件事"


_STATUS = re.compile(r"已受理|准备中|在办|已立案|办理中|待受理|待答复|已办结|待处理|进行中|.*已判决|待开庭|已提交|审理中|待审理|待立案")
_KINDS = (("开庭|出庭|到庭", "出庭"), ("诉讼费|案件受理费|缴费|预交|预缴|补缴|交费通知", "交诉讼费"), ("补正|补交|补充材料", "补交材料"),
          ("举证|提交证据", "提交证据"), ("上诉", "提交上诉状"), ("行政复议|申请复议", "递交行政复议申请"))


def ledger_matter(line):
    cells = [c.strip(" *`") for c in line.strip("| ").split("|")]
    if len(cells) >= 5:
        return cells[-3]
    return ""


def matter(row):
    head, sep, _ = row.get("summary", "").partition("｜")
    parts = head.split(" · ")
    candidates = [row.get(k) for k in ("subject", "title", "case_title")]
    if not row.get("ledger_key") or not sep:
        candidates += list(reversed(parts if sep else parts[:-1]))
    candidates += [row.get(k) for k in ("court", "organ", "target_organ")]
    for item in candidates:
        name = phrase(item, "")
        if name and not _STATUS.match(name) and name not in ("民事", "行政", "刑事", "行政复议"):
            return name
    organ = re.search(r"(?:到|向|至)([一-龥]{1,15}(?:法院|中院|局|委员会))", action(row))
    return organ[1] if organ else "这件事"


def milestone(row, horizon):
    left = int(row.get("days_left", 999))
    if row.get("duty") == "hearing":
        return {3: "hearing_3", 1: "hearing_1", 0: "hearing_today"}.get(left)
    if left < 0 and row.get("due") and row["due"] > row["date"]:
        import datetime as dt
        left += (dt.date.fromisoformat(row["due"]) - dt.date.fromisoformat(row["date"])).days
        if left > 0:
            return None
    if left > horizon:
        return None
    if row.get("act_by") and row["date"] > row["act_by"]:
        if left > 0:
            return None
        if not left:
            return "legal_last"
    if left > 0:
        return "soon"
    return {0: "today", -1: "overdue_1"}.get(left, "overdue_seen")


def instruction_excerpt(text):
    import legal_deadlines as ld
    anchor = ld.DATE.search(text) or ld.PERIOD.search(text)
    if anchor:
        tail = re.split("[。，；、！？]", text[anchor.end():])[0][:10]
        return phrase(anchor[0] + tail, anchor[0])
    return phrase(text[-18:], "办理期限")


def quoted_source(row):
    if not row.get("second_reader"):
        return ""
    quote = row["quote"]
    excerpt = instruction_excerpt(quote)
    if row["label"] not in excerpt and row["label"] in quote:
        excerpt = row["label"]
    return f"原文写着“{excerpt}”，"


def _clean_action(value):
    # Never turn a truncated slice, heading or salutation into an instruction.
    if not re.fullmatch(r"[一-龥]{2,16}", value):
        return "按通知办理"
    if re.search(r"通知书?|告知书|申请人|被告|原告|本院|本机关|先生|女士|你好|您好|[于在的和或并至到定前后]$", value):
        return "按通知办理"
    if not re.match(r"提交|提供|反馈|补交|携带|办理|递交|领取|申报|报到|报送|上传|签收|回复|申请|提出|"
                    r"确认|核实|交还|返还|报告|到场|到案|选定|指定|选择|参加|请求|寄送|质证|听证申请", value):
        return "按通知办理"
    return value


def _other_label(part, text, suggested):
    import legal_deadlines as ld
    if "代理意见" in part:
        return "提交代理意见"
    if incoming := ld.incoming_label(part):
        return incoming
    if "领取" in part:
        kind = ld._field(r"(判决书|裁定书|调解书|决定书|裁决书)", part)
        return "领取" + (kind or ld._field(r"(判决书|裁定书|调解书|决定书|裁决书)", text) or "文书")
    if confirm := ld._field(r"((?:确认|核实)[^，。；]{0,6}?事实)", part):
        return _clean_action(confirm)
    if "听证申请" in part:
        return "听证申请"
    if suggested:
        return _clean_action(suggested)
    body = re.split(r"[：:](?!\d)", part)[-1]
    phrase = ld._field(r"((?:" + ld._ACTIONS["other"] + r"|请求延期)[^，,。；、]*)", body)
    return _clean_action(phrase)


def instruction_label(action, part, text, suggested=""):
    import legal_deadlines as ld
    from case_watch_updates import appointment_label
    if action == "hearing":
        return appointment_label(part) or "出庭"
    if action == "review" and (kind := ld._field(r"(复[核查])(?:申请|$|[，。])", part)):
        return "申请" + kind
    if action == "payment" and re.search("欠租|租金|房租", part):
        return "支付租金"
    if action == "payment" and "罚款" in part:
        return "缴纳罚款"
    return ld.LABELS.get(action) or _other_label(part, text, suggested)


def duty(row):
    if row.get("duty") == "payment":
        if row.get("label") in ("缴纳罚款", "支付租金"):
            return row["label"]
        amount = row.get("amount")
        if amount and re.fullmatch(r"\d+(?:\.\d{1,2})?", amount):
            from decimal import Decimal
            return f"交诉讼费 {Decimal(amount):,} 元"
        return "交诉讼费"
    if row.get("duty") and row.get("label"):
        return phrase(row["label"], "按通知办理")
    raw = action(row).removeprefix("台账节点：").split("；关联")[0]
    if "免交" in raw or "减免" in raw:
        return phrase(_DATE.sub("", raw).strip().removeprefix("前"), "提交费用减免申请")
    if "材料提交" in raw:
        return "提交材料"
    for pattern, verb in _KINDS:
        if re.search(pattern, raw):
            return verb
    match = _ACTION.search(raw)
    return phrase(raw.removesuffix("截止"), match[0] if match else "办好约定的事")


def day(row, full=True):
    _, month, date = map(int, row["date"].split("-"))
    name = {0:"今天", 1:"明天", 2:"后天"}.get(row["days_left"])
    value = f"{month} 月 {date} 日"
    return f"{name}（{value}）" if full and name else name or value


def hearing(row, head):
    raw = action(row) + " " + str(row.get("time", "")) + " " + str(row.get("courtroom", ""))
    clock = re.search(r"(上午|下午|晚上)?\s*([01]?\d|2[0-3])[:：]([0-5]\d)", raw)
    room = re.search(r"第?[一二三四五六七八九十百0-9]+(?:号)?法庭", raw)
    when = day(row, False)
    if clock:
        hour = int(clock[2])
        prefix = clock[1] or ("上午" if hour < 12 else "下午" if hour < 18 else "晚上")
        when += f"{prefix} {hour % 12 or 12}:{clock[3]} "
    if row.get("duty") == "hearing":
        return _scheduled_hearing(row, head, clock)
    where = f"在{room[0]}" if room else ""
    return f"{head}{when}{where}开庭" + ("。" if clock else "，请按通知出庭。")


def _scheduled_hearing(row, head, clock):
    venue = phrase(row.get("court"), "") + phrase(row.get("courtroom"), "")
    when = day(row) + (f" {row['time'].replace(':', '时')}分" if row.get("time") else "")
    if head == venue or venue.startswith(head) or head == "这件事":
        head = ""
    if row.get("online"):
        return f"{head}{when}请在线上{duty(row)}。"
    if row.get("label", "").startswith("参加"):
        return f"{head}{when}在{venue or '通知指定地点'}{duty(row)}。"
    return f"{head}{when}在{venue or '通知指定地点'}开庭" + ("。" if clock and venue else "，请核对传票里的时间和地点。")


def _condition(row):
    match = re.match(r"(如需|如无法|如不能|若需|若无法|如选择)[一-龥]{1,16}[，,]", row.get("quote") or "")
    return match[0] if match else ""


def _collection_choice(row):
    return row.get("alternative", "") if row.get("duty") == "other" else ""


def deadline(row):
    if not owner_date(row):
        return ""
    head, verb = matter(row), duty(row)
    if row.get("duty") == "performance":
        return gate(reminder(row), short_deadline(row, verb))
    return _deadline_text(row, head, verb)


def _deadline_text(row, head, verb):
    if row.get("time") and row.get("duty") not in (None, "hearing"):
        verb = f"在{row['time'].replace(':', '时')}分前{verb}"
    if row.get("duty") == "hearing":
        text = hearing(row, head)
    elif row.get("act_by") and row["date"] > row["act_by"] and row["days_left"] == 0:
        text = f"关于{head}，今天（{row['date']}）是{verb}的法定最后一天，请尽快办理。" + row.get("calendar_warning", "")
    elif row.get("provisional"):
        text = reminder(dict(row, summary=f"按发出日估算，{head}要{verb}"))
    elif (row.get("due") or row["date"]) != row["date"] or row.get("calendar_warning"):
        text = reminder(dict(row, summary=f"关于{head}，请留意{verb}的时间"))
    elif row["days_left"] < 0:
        text = f"{head}的{verb}期限是 {day(row)}，如果还没办，请尽快告诉我。"
    elif verb == "出庭":
        text = hearing(row, head)
    elif verb == "提交证据":
        text = f"{head}的证据{day(row)}截止，要尽快交。"
    else:
        text = f"{head}{day(row)}截止，记得{verb}。"
    source = quoted_source(row) + _condition(row)
    return gate(source + text, source + short_deadline(row, verb)) + _collection_choice(row)


def priority(rows):
    def rank(row):
        n = row["days_left"]
        return (n != 0, not (0 <= n <= 2 and not row.get("provisional")), n)
    return sorted(rows, key=rank)


def partition(rows):
    rows = priority(rows)
    size = max(3, sum(0 <= r["days_left"] <= 2 and not r.get("provisional") for r in rows))
    return rows[:size], rows[size:]


def brief_duty(row):
    name = matter(row).replace("，", "、")
    if duty(row) == "出庭":
        return hearing(row, name).split("，")[0].rstrip("。")
    return name + day(row, False) + "要" + duty(row).replace("，", "、")


def duty_lines(rows):
    chosen, _ = partition([r for r in rows if owner_date(r)])
    lines = [deadline(row) for row in chosen[:3]]
    if chosen[3:]:
        lines.append("还有" + "，".join(map(brief_duty, chosen[3:])) + "。")
    return lines


def short_deadline(row, verb):
    date, due = row["date"], row.get("due") or row["date"]
    extra = f"，法定最后一天是 {due}" if due != date else ""
    cal_note = "，当年放假安排待核对" if row.get("calendar_warning") else ""
    if row.get("provisional"):
        return f"按发出日估算，请先留意 {date} 的{verb}安排{extra}{cal_note}。请告诉我实际送达日期。"
    return f"请留意 {date} 的{verb}安排{extra}{cal_note}。"


def sms_fallback(row):
    return court_sms.sentence(row, phrase, about(topic(row)))


def news(row, kind):
    if progress.routine(row) and not progress.court_sms(row):
        return False
    if kind in ("sms", "petition", "consumer", "ysqgk"):
        return progress.important(row)
    if kind == "court" and row.get("tag") in ("立案进度变更", "案件状态变更"):
        return progress.important(row) or bool(re.search("立案审核通过|已经立案", row.get("plain") or ""))
    return True


def about(name):
    """"This matter" would point at whatever the owner is talking about."""
    return f"关于{name}" if name != "这件事" else "有一条新通知没写明是哪件事"


def _named(plain, what):
    return plain.rstrip("。") + ("，" + what if what else "") + "。"


def update(row, kind, text):
    if not news(row, kind):
        return ""
    name = topic(row)
    what = {"mail": "对方发来了回复", "bounce": "邮件被退回了，请告诉我正确的收件地址",
            "court": "法院有新通知，可能要签收，打开看一下", "sms": "收到一条新短信通知，我已记录跟进",
            "petition": "对方有了答复", "consumer": "对方有了回复", "ysqgk": "政府信息公开有了进展",
            "triage": "能告诉我这是哪件事吗"}[kind]
    if found := re.search(r"补正|补交|补充材料|上诉|开庭|举证|出庭|缴费|签收", text):
        what = "里面提到" + found[0] + "，要看一下原文"
    due = row.get("due_date") or (row.get("deadline") or {}).get("due")
    if due and _DATE.fullmatch(str(due)):
        what += f"，期限是 {due}"
    if kind == "triage":
        what = "这份通知对应哪件事，能告诉我吗" + (f"，请留意 {due} 的期限" if due else "")
    fallback = f"{about(name)}，{what}" + ("？" if kind == "triage" else "。")
    if row.get("plain"):
        fallback = _named(row["plain"], what if found or due else "")
    if kind == "court":
        return _court_message(text, fallback)
    return sms(row, text) if kind == "sms" else gate(text, fallback)


def _court_message(text, fallback):
    # A quoted clock is part of the document, not the watcher's scan timestamp.
    if "“" in text and text.endswith("？") and not valid(text):
        text = re.sub(r"(?<=\d):(?=\d{2})", "：", re.sub(r"\s+", " ", text))
    return gate(text, fallback)


_NOISE = re.compile(
    r"https?://\S+|\S+@\S+|(?:回执号?|查询码|工单|单号|编号)[：: ]*[A-Za-z0-9_-]{5,}|[A-Za-z_-]*\d[A-Za-z0-9_-]{9,}"
)


def spoken(text):
    """Take machine text out of an answer the owner asked for. Never drop the answer."""
    text = re.sub(r"\*\*([^\n*]+)\*\*|`([^`\n]+)`", lambda m: m[1] or m[2], str(text or ""))
    text = re.sub(r"([（(])\s*[，、；,]\s*|\s*[，、；,]\s*(?=[）)])", r"\1", _NOISE.sub("", text))
    return re.sub(r"[ \t]{2,}|（\s*）", lambda m: " " if m[0].isspace() else "", text).strip()


def followup(r, text):
    """The owner asked for this one, so it is always said. Only machine text is taken out."""
    if internal(r):
        result = r.get("result", "")
        return gate(result) if r.get("status") == "done" and progress.important({"summary": result}) else ""
    return spoken(text)


def sms(row, text):
    summary = row.get("summary", "") or row.get("preview", "")
    if not summary or checking(summary) or re.search("没能查|没有新|暂无|没有变化|查全|我会再试|过了一遍", summary):
        return ""
    return gate(text) or gate(spoken(text), sms_fallback(row))


def notices(kind, rows):
    for row in rows or []:
        if row.get("overdue") or row.get("who") == "organ" or (row.get("deadline") or {}).get("who") == "organ":
            continue
        text = event_text(kind, row)
        if text and (line := update(row, kind, text)):
            yield line


def source_text(row):
    return " ".join(str(row[k]) for k in ("notice_text", "detail", "body", "snippet", "preview", "summary") if row.get(k))[:1200]


def leave_to_model(state, **sources):
    """News the fixed words pass over is kept for the model to judge. Waiting states and own routine work are not."""
    seen, unsure = state.setdefault("judged_news", []), state.setdefault("unsure_news", [])
    for kind, rows in sources.items():
        for row in rows or []:
            text = source_text(row)
            if not text or row.get("auto_handled") or news(row, kind) or progress.silent_digest(row) or checking(text):
                continue
            key = hashlib.sha256(f"{kind} {text}".encode()).hexdigest()[:24]
            if key not in seen:
                seen.append(key)
                unsure.append(text)
    del unsure[:-20], seen[:-400]
    kept = state.get("pending_details", {})
    for line in [s for s in state.get("pending_lines", []) if s not in kept][:20 - len(unsure)]:
        state["pending_lines"].remove(line)
        unsure.append(line)
    return unsure


def collect(kind, rows, state):
    """The lines of one source. The source's own words stay beside them for the final wording."""
    for row in rows or []:
        for line in notices(kind, [row]):
            if state is not None:
                state.setdefault("_details", {})[line] = source_text(row)
            yield line


def _received_duty(row):
    cal_note = "（当年放假安排待核对）" if row.get("calendar_warning") else ""
    if row.get("duty") == "performance":
        return reminder(row).rstrip("。")
    if row.get("online"):
        clock = row["time"].replace(":", "时") + "分" if row.get("time") else ""
        return f"请在 {row['due']} {clock}在线上{duty(row)}{cal_note}"
    day = row["act_by"] if (row.get("start_event") == "hearing" or (row.get("calendar_warning") and row.get("act_by"))) else row["due"]
    if _collection_choice(row):
        return f"请在 {day} 前{duty(row)}{cal_note}，" + row["alternative"].rstrip("。")
    if row.get("alternative"):
        return f"你可以在 {row['act_by']} 前提出书面异议{cal_note}，" + row["alternative"].rstrip("。")
    return f"{quoted_source(row)}{_condition(row)}请留意 {day} {duty(row)}{cal_note}"


def event_text(kind, row):
    if row.get("review_message"):
        return row["review_message"]
    if row.get("service_duties"):
        return "收到法院文书，" + "，".join(map(_received_duty, row["service_duties"])) + "。"
    if row.get("service_deadline"):
        dates = row["service_deadline"]
        verb = phrase(dates.get("label"), "办理")
        return short_deadline(dates, verb)
    if kind == "bounce":
        return f"《{row.get('subject') or '邮件'}》没有寄到，被退回来了。你有没有别的收件地址？"
    if kind == "mail":
        if row.get("review_period"):
            return f"收到了《{topic(row)}》，里面提到了办理期限，请留意原文要求。"
        if row.get("verified_duties"):
            return "收到来信，请留意" + "，".join(f"{quoted_source(d)}{d['due']} {duty(d)}" + _collection_choice(d).rstrip("。") for d in row["verified_duties"]) + "。"
        return f"收到邮件《{row.get('subject') or '官方回复'}》。"
    if kind == "sms":
        return f"收到短信，{row.get('preview', '')}"
    if kind == "petition":
        from petition_closures import owner_summary
        return owner_summary(row)
    if kind in ("consumer", "ysqgk"):
        from watch_notices import clean_notice
        return clean_notice(row["summary"]) + "。"
    return row["summary"]


NAMELESS = re.compile("关于这件事，|没写明是哪件事|已经给这件案子分配了案号")


def _queue(state, lines):
    """What waits, with its source. A line from before sources were kept is only a phrase: the model judges it."""
    details = {**state.get("pending_details", {}), **state.get("_details", {})}
    waiting = [s for s in state.get("pending_lines", []) if s not in lines]
    bare = [s for s in waiting if s not in details]
    return [s for s in waiting if s in details], [s for s in bare if not NAMELESS.search(s)], details


def assemble(deadlines, events, triage, state):
    lines = list(deadlines)
    waiting, bare, details = _queue(state, lines)
    queue = [s for s in dict.fromkeys(waiting + events) if valid(s) and s not in lines]
    count = max(0, 3 - len(lines))
    lines += queue[:count]
    state["pending_lines"] = bare + queue[count:]
    state["pending_details"] = {s: details[s] for s in queue[count:] if s in details}
    state["_details"] = {s: details[s] for s in queue[:count] if s in details}
    from rollout_limit import deferred
    deferred(len(state["pending_lines"]))
    if triage and len(lines) < 3:
        cap = 1 if len(progress.subject(triage[0])) >= 16 else min(2, 3 - len(lines))
        selected = triage[:cap]
        q_text = progress.question(selected)
        text = update(selected[0], "triage", q_text)
        if text:
            lines.append(text)
            state["_triage_sent"] = selected if text == q_text else selected[:1]
    return batch(lines) or None


def finish(raw, state, questions, today):
    from matter_checks import question
    from watch_polling import due_gaps
    lines = (raw or "").splitlines()
    slots = max(0, 3 - len(lines) - max(0, len(state.get("_triage_sent", [])) - 1))
    keyboard = due_gaps(state, lines, slots)
    if not state.get("_triage_sent"):
        lines.append(question(questions, state, today, max(0, 3 - len(lines))))
    return batch(lines) or None, keyboard
