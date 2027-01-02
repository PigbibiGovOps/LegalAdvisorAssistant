"""Private decisions, opt-in draft previews and read-only owner questions."""
import datetime as dt
import json
import re

import approval_store
import channel_adapters
import legal_deadlines as ld
import matter_checks as mc
import matter_plan as plan
import quiet_messages as quiet
from io_utils import atomic_write_json, file_lock

REASONS = dict(within_period="对方还在法定办理期内", owner_step="还有一步等你办完", pending="上一次提交还没有核实清楚",
               cooldown="上次自动提交还不到三十天", missing_period="还不能确定法定答复期限", resolved="这件事已经结束了",
               answered="对方已经答复了原请求", repeat="对方已按重复事项处理", extension="需要先核实延期情况",
               unverified="还要核对答复原文", missing_facts="原申请的记录还不全", no_route="没有核实合适的收件机关和渠道",
               no_model="这周没能起草一封可以核实的信", rejected="这周的草稿没通过核对", law_unverified="法条原文还没核实",
               owner_only="下一步需要你决定", child="已经问过一次了", exhausted="可以采用的方式都用过了",
               paused="你已暂停自动提交", anonymous="这是匿名事项", low_benefit="再催一次对你帮助不大",
               quota="当晚已有其他提交安排", policy="这一步不在授权范围内", deferred="当晚有更紧迫的事",
               baseline="正在核对以前的办理记录", failed="这次未能确认送达", stale="提交前记录有变化",
               silent="这周的草稿还没通过核对", judicial_channel="涉法涉诉事项需走专用司法/检察渠道并由你决定")
SENT = dict(progress="已经向承办单位询问办理情况", supervision="已经请有关机关督办", disclosure="已经申请公开办理记录")


def path(store):
    return store.store_dir / "matter-plans.json"


def read(store):
    p = path(store)
    return json.loads(p.read_text()) if p.is_file() else dict(log=[], plans={}, signals={}, proposals={}, history={})


def title(row):
    text = quiet.spoken(row.get("subject", ""))
    return quiet.phrase(re.split("[，。；！？]", text)[0][:26], quiet.phrase(row.get("organ"), "这件事"))


def record(state, info, reason, result="skipped"):
    key = info["key"]
    row = dict(matter=key, subject=info.get("subject", ""), organ=info.get("organ", ""),
               means=info.get("means", ""), date=info["date"], reason=reason, result=result)
    if state["plans"].get(key) != row:
        state["log"].append(row)
    state["plans"][key] = row


def recent(state):
    lines = []
    seen = set()
    for row in reversed(state["log"]):
        if row["result"] not in ("sent", "reply", "failed") or row["matter"] in seen:
            continue
        seen.add(row["matter"])
        result = SENT.get(row["means"], "已经提交") + "，还在等回复"
        if row["result"] == "reply":
            result = {"useful": "收到了针对原请求的答复", "repeat": "对方按重复事项处理了",
                      "blank": "显示办结了，但没看到书面答复", "evasive": "收到了回复，但还没有说清处理结果"}.get(
                          row["reason"], "收到了回复，还要核实内容")
        if row["result"] == "failed":
            result = REASONS["failed"]
        lines.append(f"关于{title(row)}，{result}。")
        if len(lines) == 2:
            break
    return "".join(lines) or "最近没有自动提交新的材料。"


def explain(state, words):
    matching = [r for r in state["plans"].values() if mc.normalize(words) in mc.normalize(r["subject"] + r["organ"])]
    if len(matching) > 1:
        return "有几件事都对得上，能再说一下是哪家单位或哪件事吗？"
    if not matching:
        return "还没找到这件事的办理记录，能告诉我原来的诉求吗？"
    row, = matching
    if row["result"] in ("sent", "reply"):
        return recent(dict(log=[row]))
    reason = REASONS.get(row["reason"], "目前还没有需要催办的新情况")
    return f"关于{title(row)}，{reason}，所以我没再催。"


def offer(notify, message, key):
    from petition_queue import _default_notify_telegram
    if notify is _default_notify_telegram:
        button = dict(text="看草稿", callback_data="control:draft:" + key)
        return notify(message, reply_markup=dict(inline_keyboard=[[button]]))
    return notify(message)


def offer_text(means, label, until, error):
    if means == "decision":
        if error == "judicial_channel":
            return "涉法涉诉事项不走自动催办，需要你定专用渠道。要看看处理建议吗？"
        return "下一步要你来定。要一起看看怎么办吗？"
    year, month, day = (until or "0-0-0").split("-")
    last = f"，最晚{year}年{int(month)}月{int(day)}日" if until else ""
    step = label if label.startswith(("申请", "提起")) else "申请" + label
    return f"可以{step}{last}。" + ("材料还没核对完，要一起看看吗？" if error else "要看草稿吗？")


def proposal(info, notify, state):
    key = info["key"]
    if key in state["proposals"]:
        return
    label = plan.LABELS[info["means"]]
    until = info.get("until")
    why = {"evasive": "回复没说清处理结果", "blank": "办结后仍没看到书面答复",
           "repeat": "对方按重复事项处理了"}.get(info["outcome"], "答复期限已经过了")
    subject = title(info)
    routes = info["routes"]
    target = routes.get("review_organ") if info["means"] == "review" else routes.get("remedy_organ")
    if info["means"] == "disclosure":
        target = info["organ"]
    email = routes.get("review_email") if info["means"] == "review" else routes.get("remedy_email")
    body, error = owner_draft(info, target)
    draft = dict(subject=subject, label=label, target=target, email=email, case_id=info["case_id"], until=until,
                 means=info["means"], body=body, error=error)
    message = f"关于{subject}，{why}，{offer_text(info['means'], label, until, error)}"
    if offer(notify, message, key):
        state["proposals"][key] = draft
        record(state, info, "owner_only", "asked")


def _judicial_guidance(info, excerpt):
    organ = str(info.get("organ") or "")
    probe = f"{organ} {info.get('subject', '')} {info.get('request', '')}"
    is_blank = info.get("outcome") == "blank" or any(r.get("verified_blank") for r in info.get("rows", []))
    closed = plan.closure_date(info)
    status_note = (
        f"该件在{closed}显示办结但详情未见书面答复或附件（空白办结）。" if is_blank and closed
        else "该件办结后仍未见书面答复（空白办结）。" if is_blank
        else {"evasive": "对方回复未说清实质处理结果。", "repeat": "对方按重复事项处理。"}.get(info.get("outcome"), "")
    )
    head = f"你在{info['submitted']}向{organ}提出的原请求是“{excerpt}”。{status_note}"
    if "检察" in probe:
        return (
            head + "检察机关不适用行政复议或《政府信息公开条例》，系统不会自动提交催办或公开申请。"
            "建议由你定夺：1）通过「12309 中国检察网」或向上一级人民检察院控告申诉检察部门正式提交对应监督申请材料；"
            "2）一并附上空白办结记录，要求依法出具书面受理或处理告知。需要我按人工确认流程准备材料时直接告诉我。"
        )
    if "法院" in probe:
        return (
            head + "人民法院不适用行政复议或政府信息公开，系统不会自动提交。"
            "建议由你定夺：1）通过「人民法院在线服务」或上级法院立案/审判监督窗口正式递交材料；"
            "2）如涉程序拖延或空白办结，可留存记录并通过上级法院审务督察渠道反映。需要我按人工确认流程准备确认卡时直接告诉我。"
        )
    return (
        head + "该事项属于涉法涉诉或专项监督渠道，不适用普通行政自动催办，系统不会自行提交。"
        "请结合对应法定监督渠道决定下一步，确定渠道后告诉我，我再按人工确认流程准备材料。"
    )


def owner_draft(info, target):
    import matter_letters as letters

    if info["means"] != "decision":
        basis = next((d["basis"] for d in info["owner"] if plan.REMEDIES.get(d["rule"]) == info["means"]), "")
        body, error = letters.draft(dict(info, target=target or info["organ"], channel="owner", remedy_basis=basis))
        if body:
            return body, ""
    elif plan.JUDICIAL.search(info.get("organ", "")) or any(r.get("is_judicial_litigation") for r in info.get("rows", [])):
        return _judicial_guidance(info, letters.request_excerpt(info)), "judicial_channel"
    else:
        error = "no_route"
    # An outline remains private and cannot be prepared as a submission.
    return (f"你在{info['submitted']}向{info['organ']}提出的原请求是“{letters.request_excerpt(info)}”。"
            "还要核实递交材料和适用程序，我先不提交。"), error


def prepare(draft, store):
    if draft.get("error"):
        return draft["body"]
    if draft.get("approval"):
        aid = draft["approval"]
    else:
        target = draft["target"]
        if draft["means"] == "disclosure":
            channel, payload = "gd_ysqgk", dict(body_text=draft["body"])
        elif draft["means"] == "action" and target and "法院" in target:
            channel, payload = "court_online", dict(court_name=target, body_text=draft["body"])
        elif target and draft["email"] and draft["means"] in ("review", "reconsider"):
            channel = "womail"
            payload = dict(to=[draft["email"]], body=draft["body"], subject=draft["label"] + "申请")
        else:
            return draft["body"] + "\n请先告诉我受理机关和递交方式，我再准备确认卡。"
        payload.update(case_id=draft["case_id"], target_organ=target, summary=draft["label"] + "申请",
                       identity_mode="real_name", matter_means=draft["means"])
        adapter = channel_adapters.get_adapter(channel, approval_store=store)
        aid = adapter.prepare(payload)["approval_id"]
        draft["approval"] = aid
    group = store.card_records(aid)
    return approval_store.format_batch_telegram_card(group)


def answer(arg, store=None, *, key=None):
    store = store or approval_store.ApprovalStore()
    try:
        state = read(store)
        if arg != "draft":
            return explain(state, arg) if arg else recent(state)
        with file_lock(path(store)):
            state = read(store)
            pending = [d for k, d in state["proposals"].items() if not d.get("approval") and (not key or k == key)]
            if not pending:
                return "目前没有等你看的自动跟进草稿。"
            if len(pending) > 1:
                return "有几份草稿等你看，请点对应消息里的“看草稿”。"
            draft = pending[-1]
            if draft["until"] and draft["until"] < dt.datetime.now(ld.TZ).date().isoformat():
                return "原先记录的期限已过，请先核对送达日期和可用的办理方式。"
            result = prepare(draft, store)
            atomic_write_json(path(store), state)
            return result
    except Exception:
        return "我还没核实完整的办理记录，先不提交。"
