"""Claim and settle timed work under the follow-up store lock."""
from copy import deepcopy
import re

import daily_review
import followup_store as store
from followup_store import start_time, work_hours
from quiet_messages import internal, silent_autonomous

LONG = 2800  # The whole time of an owner's request, see turn_guard.TOTAL_SECONDS.


def quota_wait(state, model, now):
    quota = state.get("quota_wait") or {}
    if quota.get("model") != (model or "当前默认模型"):
        return False
    reset = quota.get("reset_at") or (quota.get("exhausted_at", 0) + 3600)
    return now < reset


def retry(r, now, at):
    r.update(status="active", next_at=at, question="", result="", nudged=False)
    r["failures"] += 1
    if r["failures"] >= 3:
        r["status"] = "stuck"
    store.touch(r, now, announce=r["status"] == "stuck")


def accept_outcome(r):
    """A change recorded during the run stands, whoever made it and however the worker ended."""
    if r["revision"] == r["lease_revision"]:
        return False
    r["failures"] = 0
    r.pop("asked", None)
    if r["status"] in ("waiting_owner", "done"):
        store.enqueue_notice(r)
    elif not r["pending_notices"]:
        r["announced_revision"] = r["revision"]
    return True


# Only for records from before the field existed: what was silent then must stay silent.
_LOOK_AGAIN = re.compile("建议复核|建议复查|下次复核|下次查看|后台复查|台账节点")


def assign_sources():
    # The former CLI created owner tasks. Automatic continuations already carried a payload.
    # Do not bump revisions or dispatch old notices during the migration tick.
    migrated = False
    with store.transaction() as data:
        for r in data["items"]:
            if "source" not in r:
                r["source"] = "continuation" if r.get("continuation") else "bot" if _LOOK_AGAIN.search(r["goal"]) else "owner"
                migrated = True
    return migrated


def maintain(now):
    with store.transaction() as data:
        for r in data["items"]:
            r["runs"] = [at for at in r["runs"] if at > now - store.DAY]
            if 0 < r["lease_until"] <= now:
                r["lease_until"] = 0
                if not accept_outcome(r):
                    retry(r, now, now)
            if r["kind"] == "remind" and not internal(r) and r["status"] == "active" and r["next_at"] <= r["until"]:
                continue
            if r["status"] in store.OPEN and r["until"] < now:
                r.update(status="done", result=store.EXPIRED, lease_until=0)
                store.touch(r, now, announce=True)
        return data["items"]


AUTO_CLOSED_LOOP_PREFIX = "【新来件自动闭环】"


def _due(r, now):
    goal = str(r.get("goal") or "")
    eligible = (
        not internal(r)
        or bool(r.get("silent"))
        or goal.startswith(AUTO_CLOSED_LOOP_PREFIX)
        or "[送达闭环:" in goal
    )
    return r["kind"] == "work" and eligible and r["status"] == "active" and r["next_at"] <= now <= r["until"]


def claim(now, timeout, *, review=False):
    with store.transaction() as data:
        items = data["items"]
        if not data["enabled"] or any(r["lease_until"] for r in items):
            return None
        if data.get("review_until", 0) > now:
            return None
        if "review_runs" in data:
            data["review_runs"] = [at for at in data["review_runs"] if at > now - store.DAY]
        full = sum(len(r["runs"]) for r in items) + len(data.get("review_runs", [])) >= 20
        due = (r for r in items if _due(r, now) and (r.get("asked") or not full and len(r["runs"]) < 6))
        r = min(due, key=lambda item: (item["next_at"], item["number"]), default=None)
        if r is not None:
            work = LONG if r.get("source") == "continuation" else timeout
            r.update(lease_until=now + work + 300, lease_revision=r["revision"])
            r["runs"].append(now)
            return deepcopy(r)
        if review and not full:
            return daily_review.reserve(data, now, timeout)


def settle(claimed, rc, now, *, quota=None, rejected=False, login_specs=()):
    with store.transaction() as data:
        r = store.find(data, claimed["number"])
        if r["lease_until"] != claimed["lease_until"]:
            return False
        r["lease_until"] = 0
        if rejected:
            r["runs"].pop()
            return False
        if accept_outcome(r):
            if r["status"] == "waiting_owner" and login_specs and (claimed.get("asked") or not silent_autonomous(r)):
                import followup_login
                on_notice = followup_login.notice_will_deliver(r)
                for spec in login_specs:
                    followup_login.register_on_record(r, spec, on_notice=on_notice)
            return rc == 0
        if quota is None:
            # Interrupted work of a request that is still open goes on soon.
            retry(r, now, now + (180 if r.get("source") == "continuation" else 3600))
        else:
            r["next_at"] = quota.get("reset_at") or now + 3600
            store.touch(r, now)
        return False
