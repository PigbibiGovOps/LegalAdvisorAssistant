"""Format and protect triage and incomplete-scan sections in watcher notifications."""
from collections import Counter
import re
import time

import watch_progress as progress


UNMATCHED = "还没对上是哪件案子"


def case_scan_notices(result: dict, state: dict) -> list[str]:
    last_sent = state.setdefault("case_alert_times", {})
    now = int(time.time())
    notices = []

    def due(key):
        if key in last_sent and now - last_sent[key] < 72 * 3600:
            return False
        last_sent[key] = now
        return True

    files = result["unreadable_files"]
    if files and due("files"):
        names = "、".join(" ".join(name.split())[:48] for name in files[:3])
        notices.append(f"这些案件文件没能读取，请帮我核对一下。{names}")
    retries = [e for e in result["repeated_retries"] if not progress.waiting(e.get("summary", ""))]
    if retries and due("retry"):
        summaries = "、".join(progress.subject(ev) for ev in retries[:3])
        notices.append(f"这些动态还没能归卷，我会再试。{summaries}")
    return notices


def clean_notice(summary):
    text = re.sub(r"（单号 [^）]+）", "", summary)
    text = re.sub(r"(?:\b[0-9a-f]{32}\b|\bWT\d{10,}\b)\s*[·：，]?\s*", "", text)
    text = re.sub(r" 状态：\d+\b", "有了新进展", text)
    return text.replace(" 状态：", "，").replace(" · 反馈：", "。对方说，").rstrip("。")


def append_watch_notices(lines, triage_entries, sess_list):
    if triage_entries:
        lines.append(progress.question(triage_entries))
    if sess_list:
        lines.append("这次巡检没能查全，我会再试。")
        lines.extend(sess_list)


def covers_notices(text, raw_msg):
    return bool(text) and not (Counter(raw_msg.splitlines()) - Counter(text.splitlines()))
