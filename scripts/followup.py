#!/usr/bin/env python3
"""Brokered CLI for the owner's persistent reminders and work items."""
import argparse
import json

from broker_client import maybe_delegate
import followup_store as store


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise store.Refusal("命令或参数有误，请检查操作、编号和重复天数。")


def parser():
    ap = Parser()
    sub = ap.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add")
    add.add_argument("--kind", required=True, choices=("remind", "work"))
    add.add_argument("--source", choices=("owner", "bot"), default="owner")
    add.add_argument("--silent", action="store_true", default=None)
    add.add_argument("--goal", required=True)
    add.add_argument("--case-id")
    sub.add_parser("list").add_argument("--all", action="store_true")
    update = sub.add_parser("update")
    update.add_argument("--note")
    update.add_argument("--silent", action="store_true", default=None)
    for cmd in (add, update):
        cmd.add_argument("--at", required=cmd is add)
        cmd.add_argument("--next")
        cmd.add_argument("--every-days", type=int)
        cmd.add_argument("--until")
    wait = sub.add_parser("wait")
    wait.add_argument("--question", required=True)
    done = sub.add_parser("done")
    done.add_argument("--result", required=True)
    cancel = sub.add_parser("cancel")
    cancel.add_argument("--reason")
    for cmd in (update, wait, done, cancel):
        cmd.add_argument("--number", required=True, type=int)
    return ap


def view(r):
    out = {"source": r.get("source", "owner"), **{k: r[k] for k in ("number", "kind", "goal", "next_step", "status", "every_days",
                                  "case_id", "question", "result", "notes")},
           "next_at": store.local_time(r["next_at"]), "until": store.local_time(r["until"])}
    if r.get("silent"):
        out["silent"] = True
    return out


def addressed(action, args):
    """What he reads is said to him. A follow-up closed in the talk is told by the answer, not a second time."""
    if "委托人" in (args.get("result") or args.get("question") or ""):
        raise store.Refusal("这句话会原样发给他。请直接对他说，用“你”，不要写成记录。")
    if action == "done":
        args["told"] = True  # A timed run still reports its result.


def main():
    maybe_delegate("followup")
    try:
        args = {k: v for k, v in vars(parser().parse_args()).items() if v is not None}
        action = args.pop("action")
        for key in ("at", "until"):
            if key in args:
                args[key] = store.parse_time(args[key])
        addressed(action, args)
        if action == "list":
            result = {"items": [view(r) for r in store.read()["items"] if args["all"] or r["status"] in store.OPEN]}
        else:
            record = store.execute(action, **args)
            result = view(record)
            if record.get("existing"):
                result.update(existing=True, reply_hint="这件事已经记下了，不会重复安排。")
            elif action == "add":
                result["reply_hint"] = "系统会马上用一句话把时间告诉委托人，回复里不要重复时间和编号。"
    except store.Refusal as exc:
        result = {"error": str(exc)}
    except (OSError, ValueError):
        result = {"error": "跟进记录无法读写，请检查文件。"}
    ok = "error" not in result
    print(json.dumps({"ok": ok, **result}, ensure_ascii=False))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
