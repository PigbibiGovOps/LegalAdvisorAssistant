"""Evening selection and final revalidation, shared by mail and petition follow-ups."""
import datetime as dt
import re

import approval_store
import autonomy_policy as policy
import channel_adapters
import legal_deadlines as ld
import matter_checks as mc
import matter_conversation as chat
import matter_letters as letters
import matter_plan as plan
import matter_records as records
from io_utils import file_lock, atomic_write_json


def assessments(store, queue, state, today, **inputs):
    rows = records.sources(store, queue, state, today, **inputs)
    known = state.setdefault("aliases", {})
    for group in records.clustered(rows):
        prior = {known[k] for k in group["aliases"] if k in known}
        if prior:
            group["key"] = min(prior)
        key = group["key"]
        for other in prior - {key}:
            state["plans"].pop(other, None)
            if other in state["proposals"]:
                state["proposals"][key] = state["proposals"].pop(other)
        known.update(dict.fromkeys(group["aliases"], key))
        group["verdicts"] = state.setdefault("verdicts", {})
        yield plan.choose(plan.assess(group, today))


def backfill(state, plans, today):
    if state.get("initialized"):
        return
    state["initialized"] = today.isoformat()
    for info in plans:
        for row in info["used"]:
            if row["automatic"]:
                chat.record(state, dict(info, means=row["means"], date=row["submitted_at"]), "historical", "sent")
    state["log"].sort(key=lambda r: r["date"])


def reading(info, text, means, verdicts):
    """What an answer says, and whether the model has read it. A blank closure needs no reading."""
    was_read = letters.judge(dict(info, answers=[dict(text=text)]), verdicts)
    result = plan.judged(info["request"], text, means, verdicts)
    return ("unclear" if result == "useful" and not was_read else result), was_read


def attach(info, signal, original, state, baseline):
    links = set(signal["links"]) | mc.aliases(signal)
    used = [r for r in info["used"] if r["automatic"] and links.intersection(
        set(r["links"]) | mc.aliases(r))]
    if not used:
        return
    latest = used[-1]
    result, was_read = reading(info, signal["answer"], latest["means"], state.setdefault("verdicts", {}))
    key = mc.digest((info["key"], signal["reply_date"], signal["answer"], result))
    seen = state.setdefault("answers", {})
    if key not in seen:
        seen[key] = dict(matter=info["key"], means=latest["means"], result=result, signal=signal)
        chat.record(state, dict(info, means=latest["means"]), result, "reply")
    if original.get("verified_duties") or original.get("review_period"):
        return
    if baseline or not was_read:
        return  # Not read yet, so the ordinary notice decides. An answer must never vanish.
    original["matter_reply"] = ""
    if result != "useful" or not plan.EFFECT.search(signal["answer"]):
        return
    content = next((s for s in re.split("[。！？\n]", signal["answer"]) if plan.EFFECT.search(s)), "")
    fact = plan.quiet.phrase(content, "办理结果有了变化，请看看原文")
    original["matter_reply"] = f"关于{chat.title(info)}，对方答复说{fact}。"


def observe(alerts, replies, today, *, store=None, queue_path=None, **inputs):
    import petition_queue
    store = store or approval_store.ApprovalStore()
    path = chat.path(store)
    with file_lock(path):
        state = chat.read(store)
        baseline = not state.get("initialized")
        signals = []
        for row in [*alerts, *replies]:
            s = records.signal(row)
            if s["answer"] or s["verified_blank"]:
                signals.append((s, row))
                state["signals"][mc.digest(s)] = s
        queue = petition_queue.list_queue(queue_path=queue_path, strict=True)
        plans = list(assessments(store, queue, state, today, **inputs))
        backfill(state, plans, today)
        for info in plans:
            if not info["score"] or info["key"] not in state["plans"]:
                chat.record(state, info, info["reason"] if not info["score"] else "deferred")
            for s, row in signals:
                if set(info["aliases"]).intersection(s["links"] + list(mc.aliases(s))):
                    attach(info, s, row, state, baseline)
        atomic_write_json(path, state)


def action_for(info):
    if info["channel"] == "petition":
        return "evening_petition_dispatch"
    if info["channel"] in ("web_portal", "petition_national"):
        if info["means"] == "disclosure":
            return "info_disclosure_request"
        if info["means"] == "progress":
            return "routine_inquiry"
        return "admin_supervision_email"
    if info["means"] == "progress":
        return "blank_closure_inquiry" if info["outcome"] == "blank" else "routine_inquiry"
    return "document_request" if info["means"] == "disclosure" else "admin_supervision_email"


def blocked(info, state, today, pol):
    if not pol.get("enabled"):
        return "paused"
    if str(pol.get("trial_until", "")) < today.isoformat():
        return "policy"
    if info["reason"] in ("evasive", "repeat", "owner_only") and plan.unread(info):
        return "unverified"
    if not info["score"]:
        return info["reason"]
    if info["key"] in state["proposals"]:
        return "owner_only"
    if state.get("retry_after", {}).get(info["key"], "") > today.isoformat():
        return "silent"
    if info["channel"] not in pol.get("channels", []):
        return "policy"
    if plan.JUDICIAL.search(info["target"]) or plan.FORBIDDEN.search(info["target"]):
        return "policy"
    if info["channel"] == "womail":
        domains = pol.get("allowed_recipient_domains") or ["gov.cn"]
        domain_ok = policy._recipient_domain_ok(info["email"], domains)
        case_ok = bool(
            pol.get("allow_case_verified_mailboxes")
            and info.get("case_id")
            and policy._case_has_verified_email(
                policy._active_real_name_case({"case_id": info["case_id"]}),
                info["email"],
            )
        )
        if not (domain_ok or case_ok):
            return "no_route"
    if info["channel"] in ("web_portal", "petition_national"):
        from login_permissions import official, origin
        purl = info.get("portal_url") or ("https://wsxf.gjxfj.gov.cn/" if info["channel"] == "petition_national" else "")
        if not info.get("case_id") or not official(origin(purl)):
            return "no_route"
    return "" if action_for(info) in pol.get("actions", []) else "policy"


def read_answers(plans, state, today):
    """Let the model read a few answers an evening. Until one is read, nothing goes out on that matter."""
    waiting = [i for i in plans if i.get("outcome") and plan.unread(i)
               and 0 < (today - ld.parse_date(i["period"]["due"])).days <= 180]
    waiting.sort(key=lambda i: i["period"]["due"], reverse=True)
    before = len(state.setdefault("verdicts", {}))
    for info in waiting[:5]:
        if not letters.judge(info, state["verdicts"]):
            break
    return len(state["verdicts"]) > before


def queue_decision(row, plans, state, today, pol):
    candidate = records.filing(row)
    links = set(candidate["links"]) | mc.aliases(candidate)
    matches = [i for i in plans if links.intersection(i["aliases"])]
    if len(matches) != 1:
        return dict(key=mc.digest(row["queue_id"]), subject=row["summary"], organ=row["target_organ"],
                    date=today.isoformat(), means=candidate["means"]), "missing_facts"
    info, = matches
    if reason := blocked(info, state, today, pol):
        return info, reason
    if info["channel"] != "petition" or info["target"] != row["target_organ"] or candidate["means"] != info["means"]:
        return info, "stale"
    if policy._contains_tier1_keyword(row) or candidate.get("anonymous") or candidate.get("identity_mode") == "anonymous":
        return info, "policy"
    return info, ""


def screen_queue(path, plans, state, today, pol):
    import petition_queue as pq
    with file_lock(path):
        rows = pq._load_queue(path, strict=True)
        if pq._busy(rows, path, False):
            return False
        for row in rows:
            if row["status"] != "QUEUED":
                continue
            info, reason = queue_decision(row, plans, state, today, pol)
            if not reason and "queued" not in info:
                info["queued"] = row["queue_id"]
                continue
            row.update(status="DROPPED", note=reason or "duplicate")
            chat.record(state, info, row["note"], "dropped")
        pq._save_queue(path, rows)
    return True


def payload(info, body):
    subject = "关于" + info["subject"][:45] + "的" + dict(progress="办理进展", supervision="督办请求", disclosure="办理记录公开申请")[info["means"]]
    data = dict(target_organ=info["target"], matter_subject=info["subject"], matter_organ=info["organ"],
                matter_means=info["means"], case_id=info["case_id"], identity_mode="real_name",
                receipt_codes=info["root"].get("receipt_codes", []))
    if info["channel"] == "womail":
        return dict(data, to=[info["email"]], action_class=action_for(info), subject=subject, body=body)
    if info["channel"] in ("web_portal", "petition_national"):
        purl = info.get("portal_url") or ("https://wsxf.gjxfj.gov.cn/" if info["channel"] == "petition_national" else "")
        return dict(data, portal_url=purl, action_class=action_for(info), summary=subject, body_text=body)
    for field in ("city", "district", "category_path"):
        data[field] = info["routes"][field]
    blank = next((r for r in info["rows"] if r.get("verified_blank") and r.get("record_id")), None)
    if blank:
        data.update(blank_record_id=blank["record_id"], blank_case_ref=blank.get("case_ref", ""))
    return dict(data, action_class="evening_petition_dispatch", summary=subject, body_text=body)


def enqueue(info, data, path):
    import petition_queue as pq
    if not info.get("queued"):
        return pq.enqueue_petition(region="guangdong", target_organ=info["target"], summary=data["summary"],
                                   payload=data, queue_path=path)["queue_id"]
    with file_lock(path):
        rows = pq._load_queue(path, strict=True)
        row, = [r for r in rows if r["queue_id"] == info["queued"] and r["status"] == "QUEUED"]
        row.update(region="guangdong", payload=data, summary=data["summary"], target_organ=info["target"])
        pq._save_queue(path, rows)
        return row["queue_id"]


def send(info, body, store, path, pol, now, factory, notify):
    import petition_queue as pq
    data = payload(info, body)
    if info["channel"] == "petition":
        qid = enqueue(info, data, path)
        return pq._dispatch_prepared(store=store, policy=pol, now=now, queue_path=path, only=qid,
                                     adapter_factory=factory, notify_fn=notify)
    ch_name = "web_portal" if info["channel"] in ("web_portal", "petition_national") else "womail"
    adapter = factory(ch_name) if factory else channel_adapters.get_adapter(ch_name, approval_store=store)
    aid = adapter.prepare(data)["approval_id"]
    result = policy.maybe_auto_commit(aid, store, adapter.commit, policy=pol, now=now)
    if not result.get("allowed"):
        store.cancel(aid)
        return dict(ok=True, dispatched=False, reason="approval_denied")
    ok = result.get("ok") and store.get(aid)["status"] == "SUBMITTED"
    return dict(ok=bool(ok), dispatched=bool(ok), approval_id=aid, auto=result)


def same_plan(info, store, path, state, now, pol, current=None):
    import petition_queue as pq
    queue = pq.list_queue(queue_path=path, strict=True)
    for fresh in assessments(store, queue, state, now.date(), current=current):
        if fresh["key"] != info["key"]:
            continue
        if blocked(fresh, state, now.date(), pol):
            return False
        return all(fresh.get(k) == info.get(k) for k in ("period", "request", "answers", "target", "email", "portal_url",
                                                           "means", "channel", "submitted", "routes", "bodies", "used"))
    return False


def matches(record, info, body):
    data = record["payload"]
    expected = payload(info, body)
    extra = set(data) - expected.keys() - {"portal_key", "portal_url", "portal_level"}
    expected_ch = "web_portal" if info["channel"] in ("web_portal", "petition_national") else info["channel"]
    return (not extra and record["channel"] == expected_ch
            and all(data.get(k) == value for k, value in expected.items()))


def attempt(info, state, store, path, pol, now, factory, notify, reload_policy):
    body, error = letters.draft(info)
    if error:
        tomorrow = now.date() + dt.timedelta(days=7 - now.weekday())
        state.setdefault("retry_after", {})[info["key"]] = tomorrow.isoformat()
        chat.record(state, info, error)
        return dict(ok=True, dispatched=False, reason=error)
    if reload_policy:
        pol = policy.load_policy()
    if not same_plan(info, store, path, state, now, pol):
        chat.record(state, info, "stale")
        return dict(ok=True, dispatched=False, reason="stale")
    def recheck(rec):
        latest = policy.load_policy() if reload_policy else pol
        if latest != pol or not matches(rec, info, body):
            return False
        return same_plan(info, store, path, state, now, latest, rec["approval_id"])

    from autonomy_submission import MATTER_RECHECK
    token = MATTER_RECHECK.set(recheck)
    try:
        result = send(info, body, store, path, pol, now, factory, notify)
    except Exception:
        result = dict(ok=False, dispatched=False)
    finally:
        MATTER_RECHECK.reset(token)
    if result.get("reason") == "approval_denied":
        chat.record(state, info, "policy", "dropped")
    elif result.get("dispatched"):
        state["last_sent"] = info["date"]
        chat.record(state, info, info["outcome"], "sent")
    else:
        chat.record(state, info, "failed", "failed")
    return result


def unavailable(info, state, today, pol, store):
    reason = blocked(info, state, today, pol)
    if not reason and info["channel"] == "womail" and not policy._prior_recipient(info["email"], store, pol):
        return "no_route"
    return reason


def select(plans, state, now, pol, store, notify):
    today = now.date()
    quota = (state.get("last_sent") == today.isoformat()
             or policy._petition_slot_busy_today(store, "", today)
             or policy._sent_today(store, policy.ALL_ALLOWED_B_ACTIONS, today) >= pol.get("max_per_day", 0))
    candidates = []
    asked = False
    for info in plans:
        reason = blocked(info, state, today, pol) if quota else unavailable(info, state, today, pol, store)
        if reason == "owner_only" and info.get("pressing") and not asked and info["key"] not in state["proposals"]:
            chat.proposal(info, notify, state)
            asked = True
        elif reason or quota:
            chat.record(state, info, reason or "quota")
        else:
            candidates.append(info)
    candidates.sort(key=lambda i: (-i["score"], i["key"]))
    for other in candidates[1:]:
        chat.record(state, other, "deferred")
    return candidates[0] if candidates else None


def evening(store, pol, path, now, factory, notify, dry_run, reload_policy):
    import petition_queue as pq
    private = chat.path(store)
    with file_lock(private):
        state = chat.read(store)
        today = now.astimezone(ld.TZ).date()
        queue = pq.list_queue(queue_path=path, strict=True)
        plans = list(assessments(store, queue, state, today))
        backfill(state, plans, today)
        if not dry_run and state["initialized"] != today.isoformat() and pol.get("enabled") and read_answers(plans, state, today):
            plans = list(assessments(store, queue, state, today))
        if dry_run:
            return dict(ok=True, dispatched=False, dry_run=True)
        if not screen_queue(path, plans, state, today, pol):
            return dict(ok=True, dispatched=False, reason="busy")
        if state["initialized"] == today.isoformat():
            for info in plans:
                chat.record(state, info, info["reason"] if not info["score"] else "baseline")
            atomic_write_json(private, state)
            return dict(ok=True, dispatched=False, reason="baseline")
        pq._pending_review(path, store, now, notify)
        chosen = select(plans, state, now, pol, store, notify)
        atomic_write_json(private, state)
        if not chosen:
            return dict(ok=True, dispatched=False, reason="none")
        result = attempt(chosen, state, store, path, pol, now, factory, notify, reload_policy)
        if result.get("reason") in ("rejected", "no_model", "law_unverified", "stale") and chosen.get("queued"):
            drop_one(path, chosen, result["reason"])
        atomic_write_json(private, state)
        return result


def drop_one(path, info, reason):
    import petition_queue as pq
    with file_lock(path):
        rows = pq._load_queue(path, strict=True)
        for row in rows:
            if row["status"] == "QUEUED" and row["queue_id"] == info["queued"]:
                row.update(status="DROPPED", note=reason)
        pq._save_queue(path, rows)
