"""Offline send collectors. Only the private disposable HOME may be changed."""
import datetime as dt
import hashlib
import json
import sys
from unittest.mock import patch


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def milestone(row):
    import quiet_messages as quiet
    if named := getattr(quiet, "milestone", lambda *_: None)(row, 3):
        return named
    days = row["days_left"]
    return "soon" if days > 0 else "today" if not days else "overdue_1" if days == -1 else "overdue_seen"


def identity(row):
    return digest(row["date"], row.get("case_id"), row.get("name") or row["summary"], milestone(row))


def scan(incomplete=()):
    import deadline_watch as watch
    import quiet_messages as quiet
    result = dict(messages=[], duties=[], seen=[], displayed=[], grouped=0)
    original = watch.filter_new_urgent_deadlines
    build = watch.build_notification
    finish = quiet.finish

    def select(rows, state, **kw):
        seen = dict(state["deadlines"])
        watch.migrate_seen(rows, seen)
        for row in rows:
            if seen.get(watch.deadline_key(row)) == milestone(row):
                result["seen"].append(identity(row))
        fresh = original(rows, state, **kw)
        result["duties"] = list(map(identity, fresh))
        return fresh

    def collect(**kw):
        result["displayed"] = list(map(identity, kw["deadlines"]))
        return build(**kw)

    def final(text, state, questions, today):
        prior = {key for key, rec in state.get("checks", {}).items() if rec.get("asked")}
        answer = finish(text, state, questions, today)
        result["grouped"] += max(0, len(state.get("_triage_sent", [])) - 1)
        asked = [key for key, rec in state.get("checks", {}).items()
                 if key not in prior and rec.get("asked") == today.isoformat()]
        result["grouped"] += max(0, len(asked) - 1)
        return answer

    def deliver(token, chat, text, **kw):
        result["messages"].append(text)
        return True

    notes = list(incomplete) or ["", "", ""]
    args = ["deadline_watch", "--force", "--check-court", "--check-petition"]
    stubs = dict(send_telegram=deliver, filter_new_urgent_deadlines=select, build_notification=collect,
                 fetch_court_alerts=lambda **kw: ([], 0, " ".join(notes[:2])),
                 fetch_petition_alerts=lambda **kw: ([], 0, notes[2]),
                 polish_notification_with_agy=lambda raw, **kw: (raw, {"used_ai": False, "reason": "offline"}),
                 run_daily_autonomous_planner=lambda *a, **kw: None)
    with patch.object(sys, "argv", args), patch.multiple(watch, **stubs), patch.object(quiet, "finish", final):
        if watch.main() != 0:
            raise ValueError("scan")
    return result


def review(now):
    """Use the next eligible review slot and a deterministic proposal from its actual prompt."""
    import daily_review as daily
    import followup_store as store
    from trusted_files import workspace_dir
    messages = []
    today = daily.local(now)
    for offset in range(15):
        slot = (today + dt.timedelta(days=offset)).replace(hour=9, minute=40)
        if slot.timestamp() < now:
            continue
        when = int(slot.timestamp())
        with store.transaction() as data:
            claim = daily.reserve(data, when, 60) if data["enabled"] else None
        if claim:
            material = json.loads(daily.prompt(claim, workspace_dir(), None))
            proposal = proposal_for(material)
            daily.complete(claim, when, 0, json.dumps(proposal), None, lambda m: messages.append(m) or True)
            break
    return messages


def proposal_for(material):
    for case in material["案件状态"]:
        if case.get("deadlines"):
            name = case["deadlines"][0]["name"]
            return dict(case=case["case_id"], idea=f"整理{name}材料", outcome="question",
                        message=f"关于{case.get('title') or '这件事'}，需要我整理{name}的材料吗？")
    for note in material["最近通知"]:
        if note.get("case_id"):
            return dict(case=note["case_id"], idea="整理新通知", outcome="question",
                        message="需要我把新通知里的要求整理出来吗？")
    return None


def trial(now):
    import case_state
    import daily_review as daily
    import followup_runner as runner
    import quiet_messages as quiet
    import followup_store as store
    failures = []
    list(case_state.CaseStateStore().iter_cases(failures))
    if failures:
        raise ValueError("unreadable cases")
    with daily.transaction() as state:
        history = [digest(row["message"]) for row in state["history"] if row["outcome"] != "undelivered"]
    for row in store.read()["items"]:
        if row["announced_revision"] == row["revision"] and row["status"] in store.CLOSED:
            history.append(digest(quiet.followup(row, runner.notice(row))))
    data = scan()
    follow = []
    runner.Runner(None, lambda m, kb: follow.append(m), None, {}, lambda: True, lambda: now).tick()
    reviews = review(now)
    messages = data["messages"] + follow + reviews
    lines = [line for text in messages for line in text.splitlines()]
    bad = sum(not quiet.valid(s) and not (s.startswith("还有") and quiet.valid_extra(s)) for s in lines)
    # Include deferred duties: a key migration can hide a flood behind the normal digest cap.
    other = [s for text in data["messages"] for s in text.splitlines()][min(4, len(data["displayed"])):]
    extra = list(map(digest, other + follow + reviews))
    return dict(keys=data["duties"] + extra, seen=data["seen"] + history, invalid=bad,
                grouped=data["grouped"], lines=list(map(digest, lines)), messages=len(messages),
                followups=len(follow), reviews=len(reviews))


def repeats(result, seen):
    shown = result["keys"] + result.get("lines", [])
    again = [key for key in dict.fromkeys(shown) if key in seen]
    return len(again) + len(result["keys"]) - len(set(result["keys"]))


def compare(old, new):
    """Reject what the candidate makes worse. A fault the live version shares must not block its repair."""
    base = old or dict(keys=[], seen=[], grouped=0)
    keys = new["keys"]
    delta = len(set(keys) - set(base["keys"])) + max(0, new["grouped"] - base["grouped"])
    print(f"trial live={len(base['keys'])} candidate={len(keys)} new={delta} "
          f"followups={new['followups']} reviews={new['reviews']}", flush=True)
    if new["invalid"] > base.get("invalid", 0):
        return "message gate"
    if repeats(new, {*base["seen"], *new["seen"]}) > repeats(base, set(base["seen"])):
        return "previously announced or duplicate matter"
    if old is not None and delta > 3:
        return "too many new matters"
    return ""
