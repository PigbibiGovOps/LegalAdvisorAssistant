"""Locked owner-side persistence and state transitions for follow-ups."""
import json
import os
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from io_utils import atomic_write_json, file_lock
from legal_deadlines import TZ as BEIJING

DAY = 86400
MAX_EPOCH = datetime.max.replace(tzinfo=BEIJING, microsecond=0).timestamp()
OPEN = {"active", "waiting_owner", "stuck"}
CLOSED = {"done", "cancelled"}
EXPIRED = "已到约定的结束日期"


class Refusal(ValueError):
    pass


def path():
    private = Path.home() / ".config/legal-advisor"
    target = Path(os.environ.get("FOLLOWUPS_FILE", private / "followups.json")).expanduser()
    if os.environ.get("ADVISOR_AGENT_SANDBOX") == "on":
        from agent_launcher import configured_state, workdir
        cases = Path(os.getenv("LEGAL_CASES_DIR", Path.home() / "LegalCases")).expanduser()
        shared = (workdir(), cases, configured_state(), private / "broker-socket", private / "sandbox-state")
        if any(target.resolve().is_relative_to(root.resolve()) for root in shared if root):
            raise Refusal("跟进记录须保存在隔离工作区和案件目录之外。")
    return target


def local_time(epoch):
    return datetime.fromtimestamp(epoch, BEIJING).strftime("%Y-%m-%d %H:%M 北京时间")


def spoken_time(epoch, now=None):
    """The way a person would say it, e.g. 明天上午10点."""
    at = datetime.fromtimestamp(epoch, BEIJING)
    today = datetime.fromtimestamp(time.time() if now is None else now, BEIJING).date()
    days = (at.date() - today).days
    if days in (0, 1, 2):
        day = ("今天", "明天", "后天")[days]
    elif 2 < days < 7:
        day = "周" + "一二三四五六日"[at.weekday()]
        day = f"{day}（{at.month}月{at.day}日）"
    else:
        day = ("" if at.year == today.year else f"{at.year}年") + f"{at.month}月{at.day}日"
    part = next(name for end, name in ((5, "凌晨"), (12, "上午"), (13, "中午"), (18, "下午"), (24, "晚上")) if at.hour < end)
    hour = at.hour - 12 if at.hour > 12 else at.hour
    return f"{day}{part}{hour}点" + (f"{at.minute:02d}分" if at.minute else "")


def spoken_repeat(r):
    days = r["every_days"]
    return "" if not days else "每天" if days == 1 else "每周" if days == 7 else f"每{days}天"


def parse_time(value):
    try:
        return int(datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING).timestamp())
    except ValueError:
        raise Refusal("请按北京时间填写日期和时间，例如 2027-01-15 10:00。") from None


def bounded(value, label, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Refusal(f"{label}须为 1 至 {limit} 个字符。")
    return value.strip()


def valid_epochs(values):
    return all(type(v) in (int, float) and 0 <= v <= MAX_EPOCH for v in values)


def valid_record(r):
    strings = {"goal": 500, "next_step": 500, "case_id": 128, "question": 500, "result": 500}
    epochs = ("created_at", "updated_at", "next_at", "until", "lease_until", "slot_at")
    counters = ("number", "revision", "announced_revision", "failures", "lease_revision")
    return (isinstance(r, dict) and r.get("kind") in ("work", "remind") and isinstance(r.get("status"), str)
            and r["status"] in OPEN | CLOSED
            and all(isinstance(r.get(k), str) and len(r[k]) <= limit for k, limit in strings.items())
            and bool(r["goal"].strip()) and bool(r["next_step"].strip())
            and valid_epochs(r.get(k) for k in epochs)
            and all(type(r.get(k)) is int and r[k] >= 0 for k in counters)
            and r.get("source", "owner") in ("owner", "bot", "continuation")
            and valid_schedule(r))


def valid_schedule(r):
    return (valid_notices(r) and type(r.get("every_days")) is int and 0 <= r["every_days"] <= 90
            and isinstance(r.get("silent", False), bool)
            and isinstance(r.get("runs"), list) and valid_epochs(r["runs"])
            and isinstance(r.get("notes"), list) and len(r["notes"]) <= 5
            and all(isinstance(n, str) and len(n) <= 200 for n in r["notes"])
            and type(r.get("nudged")) is bool and r["revision"] > 0
            and r["announced_revision"] <= r["revision"] and r["number"] > 0)


def valid_notices(r):
    events = r.get("pending_notices")
    if not isinstance(events, list):
        return False
    last = r["announced_revision"]
    for event in events:
        if not isinstance(event, dict) or type(event.get("revision")) is not int:
            return False
        if not last < event["revision"] <= r["revision"] or event.get("status") not in (*OPEN, *CLOSED):
            return False
        if not valid_epochs([event.get("next_at")]):
            return False
        if not all(isinstance(event.get(k), str) and len(event[k]) <= 500 for k in ("question", "result")):
            return False
        last = event["revision"]
    return True


def _load(p):
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if p.is_symlink():
            raise ValueError("跟进记录无法读取。") from None
        return {"enabled": True, "items": []}
    if not isinstance(data, dict) or type(data.get("enabled")) is not bool or not isinstance(data.get("items"), list):
        raise ValueError("跟进记录格式有误。")
    items = data["items"]
    if not all(valid_record(r) for r in items) or len({r["number"] for r in items}) != len(items):
        raise ValueError("跟进记录损坏。")
    return data


def read():
    return _load(path())


@contextmanager
def transaction():
    p = path()
    with file_lock(p):
        data = _load(p)
        before = deepcopy(data)
        yield data
        if data != before:
            atomic_write_json(p, data, mode=0o600)


def find(data, number):
    for r in data["items"]:
        if r["number"] == number:
            return r
    raise Refusal("找不到这个跟进编号。")


def enqueue_notice(r):
    r["pending_notices"].append({k: r[k] for k in ("revision", "status", "next_at", "result", "question")})


def touch(r, now, *, announce=False):
    """Silent changes advance the revision but never erase a pending notice."""
    r.pop("login_buttons", None)
    r.update(revision=r["revision"] + 1, updated_at=now)
    # Provisional worker outcomes become visible only after a successful completion.
    if r["lease_until"]:
        return
    if announce:
        enqueue_notice(r)
    elif not r["pending_notices"]:
        r["announced_revision"] = r["revision"]


def work_hours(now):
    local = datetime.fromtimestamp(now, BEIJING)
    return 510 <= local.hour * 60 + local.minute < 1320


def start_time(r):
    """When the item will really begin: work waits for the morning, reminders do not."""
    at = r["next_at"]
    if r["kind"] == "remind" or work_hours(at):
        return at
    local = datetime.fromtimestamp(at, BEIJING)
    morning = local.replace(hour=8, minute=30, second=0, microsecond=0).timestamp()
    return morning if at < morning else morning + DAY


def check_slot(kind, at, end):
    if start_time(dict(kind=kind, next_at=at)) >= end:
        raise Refusal("最早能办的时间已经赶不上了，请把时间提前或把结束时间往后推。")


def check_at(at, now):
    if not now + 60 <= at <= now + 366 * DAY:
        raise Refusal("下次时间须在一分钟后至未来 366 天内（北京时间）。")
    return at


def check_until(until, created, now):
    if not now < until <= created + 366 * DAY:
        raise Refusal("结束时间须在未来，且在创建后的 366 天内（北京时间）。")
    return until


def check_interval(days):
    if type(days) is not int or not 1 <= days <= 90:
        raise Refusal("重复间隔须为 1 至 90 天。单次提醒请省略重复间隔。")
    return days


def _find_existing_open(opened, *, source, kind, goal, at, case_id, next_step, interval, until, silent_flag):
    for r in opened:
        end = r["created_at"] + 90 * DAY if until is None else until
        if r.get("source", "owner") != source:
            continue
        if (r["kind"], r["goal"], r["next_at"], r["case_id"], r["next_step"], r["every_days"], r["until"]) == (
                kind, goal, at, case_id, next_step, interval, end):
            if silent_flag and not r.get("silent"):
                r["silent"] = True
            return dict(r, existing=True)
    return None


def add(data, *, kind, goal, at, next=None, every_days=None, until=None, case_id="", source="owner", silent=False, now):
    if source not in ("owner", "bot", "continuation"):
        raise Refusal("请说明是谁提出的跟进。")
    goal = bounded(goal, "目标")
    if kind not in {"work", "remind"}:
        raise Refusal("请选择提醒或跟进工作。")
    next_step = bounded(goal if next is None else next, "下一步")
    interval = 0 if every_days is None else check_interval(every_days)
    case_id = bounded(case_id, "案件标识", 128) if case_id else ""
    silent_flag = bool(silent)
    opened = [r for r in data["items"] if r["status"] in OPEN]
    existing = _find_existing_open(
        opened, source=source, kind=kind, goal=goal, at=at,
        case_id=case_id, next_step=next_step, interval=interval, until=until, silent_flag=silent_flag,
    )
    if existing is not None:
        return existing
    if len(opened) >= 30:
        raise Refusal("最多可保留 30 个未结束的跟进。")
    check_at(at, now)
    end = check_until(now + 90 * DAY if until is None else until, now, now)
    check_slot(kind, at, end)
    number = max((r["number"] for r in data["items"]), default=0) + 1
    record = dict(number=number, source=source, kind=kind, goal=goal, next_step=next_step,
                  status="active", next_at=at, slot_at=at, every_days=interval, until=end,
                  case_id=case_id, question="", result="", notes=[],
                  revision=1, failures=0, lease_until=0, lease_revision=0, runs=[], created_at=now, updated_at=now,
                  announced_revision=0, pending_notices=[], nudged=False)
    if silent_flag:
        record["silent"] = True
    enqueue_notice(record)
    data["items"].append(record)
    return record


def next_slot(r, now):
    step = r["every_days"] * DAY
    return r["slot_at"] + max(1, (now - r["slot_at"]) // step + 1) * step


def update(r, args, now):
    if "every_days" in args:
        r["every_days"] = check_interval(args["every_days"])
    if "until" in args:
        r["until"] = check_until(args["until"], r["created_at"], now)
    if "at" in args:
        at = check_at(args["at"], now)
        if at > r["until"]:
            raise Refusal("下次时间晚于结束时间，请调整结束时间。")
        r.update(next_at=at, slot_at=at)
    elif r["every_days"] and (r["lease_until"] or r["next_at"] <= now):
        r["next_at"] = r["slot_at"] = next_slot(r, now)
    elif r["lease_until"]:
        raise Refusal("单次跟进要继续办理，请填写下次时间（北京时间），或选择等待答复、办结。")
    check_slot(r["kind"], max(now, r["next_at"]), r["until"])
    if "next" in args:
        r["next_step"] = bounded(args["next"], "下一步")
    if "note" in args:
        r["notes"] = (r["notes"] + [bounded(args["note"], "备注", 200)])[-5:]
    if "silent" in args and args["silent"]:
        r["silent"] = True
    if not r["lease_until"]:
        r["failures"] = 0
    r.update(status="active", question="", nudged=False)


def change(data, action, number, now, **args):
    r = find(data, number)
    previous = r["status"]
    if previous in CLOSED:
        raise Refusal("这个跟进已经结束。")
    if action == "update":
        changed = deepcopy(r)
        update(changed, args, now)
        r.update(changed)
    elif action == "wait":
        r.update(status="waiting_owner", question=bounded(args["question"], "问题"), nudged=False)
    elif action == "done":
        r.update(status="done", result=bounded(args["result"], "结果"))
    elif action == "cancel":
        reason = args.get("reason")
        r.update(status="cancelled", result=bounded(reason, "取消原因") if reason else "", lease_until=0)
    else:
        raise Refusal("未知跟进操作。")
    touch(r, now, announce=not args.get("told") and (action != "update" or previous != "active"))
    return r


def execute(action, number=None, **args):
    now = int(time.time())
    with transaction() as data:
        if action == "add":
            return add(data, now=now, **args)
        return change(data, action, number, now, **args)


def wake_for_cases(case_ids, *, now=None, reason=""):
    """Pull matching active owner work follow-ups forward when a watch event lands."""
    ids = {str(cid).strip() for cid in (case_ids or ()) if str(cid or "").strip()}
    if not ids:
        return []
    now = int(time.time()) if now is None else int(now)
    target = now + 60
    note = reason.strip()[:200] if isinstance(reason, str) and reason.strip() else ""
    woken = []
    with transaction() as data:
        if not data.get("enabled", True):
            return []
        for r in data["items"]:
            if (
                r["status"] != "active"
                or r.get("source", "owner") != "owner"
                or r["kind"] != "work"
                or r["lease_until"]
                or r["next_at"] <= target
                or r["until"] <= target
            ):
                continue
            cid = (r.get("case_id") or "").strip()
            haystack = f"{r.get('goal', '')}\n{r.get('next_step', '')}"
            if cid not in ids and not any(x in haystack for x in ids):
                continue
            r["next_at"] = target
            if note and (not r["notes"] or r["notes"][-1] != note):
                r["notes"] = (r["notes"] + [note])[-5:]
            touch(r, now, announce=False)
            woken.append(r["number"])
    return woken
