"""Narrow, whole-question lookups. Leave ambiguous intent and missing facts to the conversation."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import time

import case_state
import followup_store
from legal_deadlines import TZ
import login_router
import owner_intents
import quiet_messages as quiet
import trusted_files as files
import watch_progress

DAY = 86400
WHEN = r"(?:最近|近期|这几天|接下来|眼下|现在|目前)?"
WHAT = r"(?:哪些|什么|啥|哪几件)"
PATTERNS = {
    "due": rf"{WHEN}(?:我)?(?:还)?(?:有)?{WHAT}(?:事|事情|案子|案件|材料|期限)?(?:快|要|快要|即将)?(?:到期|截止)(?:的|了)?|"
           rf"{WHEN}(?:我)?(?:还)?(?:有)?{WHAT}(?:要办的期限|期限|截止日期|到期日)|"
           rf"{WHEN}(?:有)?(?:快|要|即将)?到期的(?:事|案子|期限)?有{WHAT}|{WHEN}(?:有)?(?:快到期的)?期限",
    "new": rf"{WHEN}(?:案子|案件|我这边)?(?:都|又)?(?:有|收到)?{WHAT}(?:新消息|新进展|新情况|新动态|新回复|新动静|新通知|更新|新的)(?:吗|没)?|"
           rf"{WHEN}(?:案子|案件)?有(?:没有)?新(?:消息|进展|情况|动态|回复|通知)(?:吗|没)?",
    "filed": rf"(?:你)?{WHEN}(?:你)?(?:都|又|已经|帮我|替我|给我){{0,3}}(?:提交|递交|交|报送|递上去|发出|寄出)(?:了|过|过了)"
             rf"(?:些)?{WHAT}(?:材料|文件|申请|东西|事|案子)?(?:了)?|"
             rf"{WHEN}{WHAT}材料(?:你)?(?:都|已经|已)?(?:提交|交|递交|报送)(?:了|过)",
    "watch": rf"(?:我让你|你|在|还|正|正在|帮我|替我|给我|都|现在|目前|最近){{0,6}}(?:盯着?|跟进着?|留意|关注|看着|记着)"
             rf"(?:的事有)?{WHAT}(?:事儿?|事情|事项|任务|案子|案件)?|{WHEN}(?:还)?有{WHAT}(?:正在|在)?(?:跟进|盯着)的(?:事|事项)?",
}
MATTER = re.compile(r"(.{2,44}?)(?:这件事|那件事|这个案子|那个案子|一案|的)?(?:最近|现在|目前)?"
                    r"(?:进展如何|进展怎么样|有什么进展|进度如何|什么进度|进度怎么样|办得怎么样了?|到哪一步了|"
                    r"进展到哪(?:一步)?了|怎么样了|有新进展吗|什么情况|有消息了吗|有结果了吗)")
LOGIN = re.compile(r"([一-龥A-Za-z0-9]{0,22}?)(?:登[录陆]?)(?:成功|好|上去|上|进去|成|进来)?"
                   r"(?:了(?:没(?:有)?|吗)|没(?:有)?|成功吗|上吗)")
STATUS = {"AUTH_OK": "上次登录成功了", "AUTH_REQUIRED": "上次查看时还需要登录"}


def question(raw):
    if len(raw) > 64 or not re.fullmatch(r"[一-龥a-zA-Z0-9· ]+[？?。！!]*", raw):
        return None
    body = re.sub(r"^(?:请问|麻烦你?|请你?)?(?:帮我|给我)?(?:看一下|看看|查一下|说说|告诉我)?", "", raw.rstrip("？?。！!"))
    body = body.removesuffix("呢").strip()
    if match := re.fullmatch(r"(今天|明天|后天|这周|本周)(.+)", body):
        if re.fullmatch(PATTERNS["due"], match[2]):
            return "due", match[1]
        return
    if re.fullmatch(r"(?:要|得|该|应该|可以|需要)?(?:跟进|关注|留意|交|提交|递交|寄出)(?:什么|哪些).*", body):
        return
    for key, pattern in PATTERNS.items():
        if re.fullmatch(pattern, body):
            return key, ""
    if found := MATTER.fullmatch(body):
        name = found[1].strip()
        if name in ("这个", "那个", "这件事", "那件事", "现在", "目前", "案件", "事情"):
            return
        return "matter", name
    if found := LOGIN.fullmatch(body):
        name = found[1].removeprefix("刚才").removeprefix("已经")
        return "login", name
    return None


def timestamp(value):
    if isinstance(value, (int, float)):
        return value
    if not value:
        return 0
    when = dt.datetime.fromisoformat(str(value))
    return (when if when.tzinfo else when.replace(tzinfo=TZ)).timestamp()


def dated(body, stamp, tail):
    if not stamp or stamp > time.time() + 60:
        return
    age = time.time() - stamp
    if age > DAY:
        tail = f"这条记录是{int(age // DAY)}天前的"
    return f"{body.rstrip('。')}。{tail}。"


def phrase(value):
    text = str(value or "").strip(" ，。")
    if not text or len(text) > 76 or re.search(r"[。！？!?：:；;\n]|\d{4,}|[a-zA-Z]{3,}|[#@_\[\]{}]", text):
        return ""
    return text if quiet.valid(text) else ""


def cases(directory):
    directory = directory or Path(os.getenv("LEGAL_CASE_STATE_DIR", case_state.DEFAULT_BASE))
    if not files.is_dir(directory):
        return []
    errors = []
    rows = list(case_state.CaseStateStore(directory).iter_cases(errors))
    if errors:
        raise ValueError("Incomplete case history")
    return rows


def event(case):
    entries = [e for e in watch_progress.verified_events(case) if e.get("type") != "case_created"]
    return max(entries, key=lambda e: timestamp(e.get("at")), default={})


def select_case(rows, name):
    if name:
        matches = [c for c in rows if name in (c["title"], (c.get("case_refs") or {}).get("case_no"))]
        if not matches:
            matches = [c for c in rows if c["title"] in (name + "案", name + "事项", name + "纠纷")
                       or name == c["title"] + "案"]
        if len(matches) != 1:
            return
        case = matches[0]
    else:
        updates = [c for c in rows if event(c)]
        if not updates:
            return
        case = max(updates, key=lambda c: timestamp(event(c).get("at")))
    return case


def progress(rows, name, labels):
    case = select_case(rows, name)
    if not case:
        return
    latest = event(case)
    title = phrase(case.get("title"))
    stage = labels.get(case.get("stage"))
    summary = phrase(latest.get("summary"))
    stamp = timestamp(latest.get("at") or case.get("updated_at"))
    if not title or latest and not summary:
        return
    if not summary and not stage:
        return
    body = f"{title}的最新记录是{summary or stage}"
    when = dt.datetime.fromtimestamp(stamp, TZ)
    tail = f"这是{when.month}月{when.day}日记下的"
    if stage and summary and stage not in summary:
        tail = f"目前记的进度是{stage}"
    return dated(body, stamp, tail), stamp


def due(rows, collect, ledger, period):
    _, deadlines = collect()
    if period:
        day = {"今天": 0, "明天": 1, "后天": 2}.get(period)
        days = [day] if day is not None else range(7 - dt.datetime.now(TZ).weekday())
        deadlines = [r for r in deadlines if r["days_left"] in days]
    if not deadlines:
        return
    row = deadlines[0]
    case = next((c for c in rows if c["case_id"] == row.get("case_id")), None)
    if case:
        stamp = timestamp(case.get("updated_at"))
    else:
        from deadline_watch import default_ledger_path
        stamp = files.file_stat(ledger or default_ledger_path()).st_mtime
    first = quiet.deadline(row)
    if not quiet.valid(first):
        return
    tail = "这是近期要先留意的一件事"
    if len(deadlines) > 1:
        tail = "另外，" + quiet.deadline(deadlines[1]).rstrip("。")
        if len(deadlines) > 2:
            tail += "，后面还有其他期限"
        if not quiet.valid(tail):
            return
    return dated(first, stamp, tail), stamp


def filed(store):
    from petition_queue import list_queue
    if not store:
        return
    records = store.list_records(status="SUBMITTED") + list_queue(status="DISPATCHED", strict=True)
    done = [(timestamp(r.get("committed_at") or r.get("dispatched_at")), r) for r in records
            if r.get("status") in ("SUBMITTED", "DISPATCHED")]
    if not done:
        return
    stamp, last = max(done, key=lambda pair: pair[0])
    title = phrase(last.get("summary") or (last.get("payload") or {}).get("subject"))
    if not title:
        return
    day = dt.datetime.fromtimestamp(stamp, TZ)
    body = f"最近一次是{day.month}月{day.day}日提交的《{title}》"
    tail = "这里只算已经提交的材料"
    if who := phrase(last.get("target_label") or last.get("target_organ")):
        tail = f"交给了{who}"
    return dated(body, stamp, tail), stamp


def watching():
    data = followup_store.read()
    active = [r for r in data["items"] if r["status"] in followup_store.OPEN and not quiet.internal(r)]
    # A blocked item needs its question or failure told, which the full list does.
    if not active or any(r["status"] != "active" for r in active):
        return
    current = min(active, key=lambda r: r["next_at"])
    goals = [phrase(r["goal"]) for r in active]
    if any(not g for g in goals) or len(goals) > 4:
        return
    stamp = min(r["updated_at"] for r in active)
    body = "我记着要" + "、".join(goals)
    tail = "其中最早安排的是" + followup_store.spoken_time(followup_store.start_time(current))
    if not data["enabled"] and any(r["kind"] == "work" for r in active):
        body = "主动跟进已经暂停，清单上还记着" + "、".join(goals)
    return dated(body, stamp, tail), stamp


def login(name, directory):
    root = directory or Path(os.getenv("ADVISOR_SESSION_DIR", Path.home() / ".config/legal-advisor/sessions"))
    records = []
    for path in root.glob("*.session.json"):
        row = json.loads(files.read_text(path))
        channel = row["channel"]
        label = phrase(row.get("display_name") or row.get("site_name") or login_router.channel_label(channel))
        if name and name not in (label, login_router.short(label), channel):
            continue
        records.append((row, label))
    if len(records) != 1:
        return
    row, label = records[0]
    stamp = timestamp(row.get("last_checked_at"))
    if not label or row.get("status") not in STATUS or row.get("auth_method") == "browser_mcp_or_profile":
        return
    when = dt.datetime.fromtimestamp(stamp, TZ)
    return dated(label + STATUS[row["status"]], stamp, f"这是{when.month}月{when.day}日的记录"), stamp


def lookup(kind, name, directory, ledger, sessions, store, collect, labels):
    if kind == "login":
        return login(name, sessions)
    if kind == "filed":
        return filed(store)
    if kind == "watch":
        return watching()
    rows = cases(directory)
    if kind == "due":
        return due(rows, collect, ledger, name)
    return progress(rows, name, labels)


def plain_text(messages):
    """The text of one message that carries nothing else."""
    if len(messages) != 1:
        return ""
    msg = messages[0]
    if owner_intents.quoted(msg) or msg.get("reply_to_message") or any(
            msg.get(k) for k in ("photo", "document", "caption", "video", "audio", "media_group_id")):
        return ""
    return (msg.get("voice_text") or msg.get("text") or "").strip()


def answer(messages, send, directory, ledger, sessions, store, collect, labels):
    request = question(plain_text(messages))
    if not request:
        return False
    try:
        result = lookup(*request, directory, ledger, sessions, store, collect, labels)
        if not result or not result[0]:
            return False
        text, stamp = result
        if request[0] in ("matter", "login") and time.time() - stamp > DAY:
            # The record may be outdated. The conversation can look it up.
            return False
    except Exception:
        return False
    send(text)
    return True
