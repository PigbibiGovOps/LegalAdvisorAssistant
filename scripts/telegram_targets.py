"""Bind mutable owner selections before applying a Telegram control."""
import os
from pathlib import Path

import case_state
import followup_store as store


def saved_tasks(bind, select):
    def resolve():
        return [{"number": item["number"], "revision": item["revision"]} for item in select(store.read())]
    return bind("task_targets", resolve) if bind else resolve()


def selected_task(bind, number):
    def select(data):
        return [item for item in data["items"] if item["number"] == number]
    targets = saved_tasks(bind, select)
    if not targets:
        raise store.Refusal("找不到这个跟进编号。")
    return targets[0]


def check_revision(data, target):
    item = store.find(data, target["number"])
    if item["revision"] != target["revision"]:
        raise store.Refusal("这件事的进度已更新，请先核对。")
    return item


def close_deadline(chosen, directory):
    directory = directory or Path(os.environ.get("LEGAL_CASE_STATE_DIR", case_state.DEFAULT_BASE)).expanduser()
    cases = case_state.CaseStateStore(directory)
    cid, key = chosen["case_id"], chosen["deadline_id"]
    row = next((r for r in cases.get(cid)["deadlines"] if r["deadline_id"] == key), None)
    if row and row["status"] == "open":
        cases.close_deadline(cid, deadline_id=key, note="委托人确认已办结")


def done(arg, bind, collect, directory):
    import deadline_watch as watch

    if not arg:
        return "你办完的是哪件事？告诉我案名和要办的事就好。"

    def resolve():
        row = watch.select_deadline(collect()[1], arg)
        if row:
            return {k: row[k] for k in ("case_id", "deadline_id", "summary", "date") if k in row}

    chosen = bind("deadline_target", resolve)
    if not chosen:
        return "你办完的是哪一件？可以先问我“最近有哪些期限”，再告诉我案名和要办的事。"
    path = watch.default_notify_state_path()
    with watch.file_lock(path.with_suffix(".watch")):
        state = watch.load_notify_state(path)
        if chosen.get("case_id"):
            close_deadline(chosen, directory)
        watch.dismiss_deadline(state, chosen["summary"], date=chosen["date"], deadline_id=chosen.get("deadline_id"))
        watch.save_notify_state(path, state)
    return f"这件事已标记完成，{chosen['date']} 的这项提醒我会停掉。"
