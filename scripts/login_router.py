"""Resolve a whole owner login request using local public portal names and origins."""
import json
import os
import re
import time
from pathlib import Path

import case_state
import login_permissions
import login_sites
import owner_controls
from owner_intents import quoted
import portal_playbooks
import private_trace
from trusted_runtime import private_dir

_NAME = r"[\w.·（）()\-]{1,100}"
_REQUEST = re.compile(rf"(?:请你?|麻烦你?)?(?:帮我|给我|替我)?(?:再|重新)?"
                      rf"(?:(?:登[录陆]?(?:一下|下)?)({_NAME}?)|({_NAME}?)登[录陆](?:一下|下)?)"
                      r"(?:试试|一下|看看)?[吧。！!]*")
_MORE = re.compile(r"然后|再帮|顺便|提交|进度|查一下|查查|查看|查(?:案件|记录|结果|办件)|帮我|并且|之后|登录后|登完|接着|"
                   r"后(?:查|看|把|做|去|帮|发|再|给|打开|申请|填写|整理|起草)|并|顺手|同时|转发|下载|办理一下|发给|看看|查一查|查询|状态|怎么|不要|不用|取消|提醒|是否|能否|吗$|了吗|失败|不了|不上|问题")
BUILTIN = {"womail", "court_online", "12315", "gd_ysqgk", "petition", "hotline12345", "gdla_bar"}
_KEY = re.compile("[a-z0-9][a-z0-9_.-]{0,63}")


def only(text):
    raw = str(text or "").strip()
    if "\n" in raw or len(raw) > 128:
        return ""
    match = _REQUEST.fullmatch(re.sub(r"[ \t]+", "", raw))
    if match:
        name = match[1] or match[2]
        if not _MORE.search(name) and not name.startswith(("别", "不", "请问", "如何")):
            return name
    return ""


def owner(msg):
    sender, chat = msg.get("from") or {}, (msg.get("chat") or {}).get("id")
    return (owner_controls.owner_turn(msg) and not quoted(msg) and not sender.get("is_bot")
            and str(sender.get("id", chat)) == str(chat) and not msg.get("sender_chat"))


def recent(msg):
    return owner(msg) and (not msg.get("date") or time.time() - msg["date"] < 3600)


def candidate(msg):
    return (recent(msg) and not any(msg.get(k) for k in ("photo", "document", "audio", "voice", "video"))
            and only(msg.get("text")))


def compact(name):
    return re.sub(r"\s+|（.*?）|\(.*?\)", "", name).lower()


def short(name):
    return re.sub(r"全国|人民|网上|在线|省|市|服务平台|平台|系统|网站|官网", "", compact(name))


def safe_label(name):
    name = str(name or "").split("（")[0].strip()
    return name if re.fullmatch(r"[一-龥A-Za-z0-9 ·_-]{2,38}", name) and not re.search(r"\d{7}", name) else ""


def key_for(channel, host):
    if _KEY.fullmatch(channel) and ".." not in channel:
        return channel
    return host.replace(":", "-")[:64]


def add(rows, url, key="", name="", aliases=(), spec=""):
    value = login_permissions.origin(str(url))
    if not value and not spec:
        return
    host = value[8:]
    key = key_for(str(key).lower(), host)
    name = safe_label(name)
    row = rows.setdefault(host or spec, dict(spec=spec or f"web:{key}|{value}/", label=name or host,
                                           host=host, names=set()))
    if name and row["label"] == host:
        row["label"] = name
    for item in (name, key, channel_label(spec) if spec else "", *aliases):
        if isinstance(item, str) and item.strip():
            row["names"].add(compact(item))


def channel_label(channel_spec: str) -> str:
    spec = str(channel_spec or "").strip()
    low = spec.lower()
    if low.startswith("hotline12345"):
        return "政务服务热线"
    if low == "gdla_bar":
        return "广东省律师协会"
    if low == "court_online":
        return "人民法院在线服务"
    if low == "womail":
        return "联通沃邮箱"
    if low == "12315":
        return "全国 12315 平台"
    if low == "gd_ysqgk":
        return "广东省依申请公开"
    if low == "petition" or low == "petition:guangdong":
        return "广东省网上信访"
    if low.startswith("petition:"):
        region = spec.split(":", 1)[1].strip()
        return {"national": "国家网上信访", "sichuan": "四川省网上信访"}.get(region, "网上信访")
    if low.startswith("web:") and "|" in spec:
        return login_sites.site_name(spec.split("|", 1)[1])
    return "政务平台"


def builtins(rows):
    cfg = login_sites._config()
    channels = json.loads(login_sites.CONFIG.with_name("channels.json").read_text())
    for region, rule in channels["petition_portals"].items():
        key = rule["session_group"]
        add(rows, rule["portal_url"], key, rule["display_name"], [cfg["account_names"].get(key)], "petition:" + region)
    for key, rule in cfg["credential_sites"].items():
        info = channels["channels"].get(key, {})
        login = cfg["sites"].get(key, {})
        name = login.get("display_name") or info.get("display_name") or cfg["account_names"].get(key)
        alias = [cfg["account_names"].get(key), info.get("display_name")]
        url = login.get("login_url") or info.get("portal_url") or rule["origins"][0]
        spec = key if key in BUILTIN else ""
        if key.startswith("hotline12345_"):
            spec = key.replace("_", ":", 1)
        add(rows, url, key, name, alias, spec)
        if login.get("login_url") and key not in BUILTIN:
            rows[login_permissions.origin(url)[8:]]["spec"] = f"web:{key}|{url}"
    for host, rule in cfg["known_hosts"].items():
        add(rows, "https://" + host, name=rule["name"], aliases=rule.get("keywords", []))


def record(rows, item):
    name = next((item[k] for k in ("site_name", "portal_name", "display_name", "platform", "name", "site", "label")
                 if isinstance(item.get(k), str)), "")
    for key in ("portal_url", "login_url", "site_url", "url", "landing_url", "origin"):
        if url := item.get(key):
            add(rows, url, item.get("channel", ""), name, [item.get("short_name")])


def matter(rows, item):
    if isinstance(item, dict):
        record(rows, item)
        for child in item.values():
            matter(rows, child)
    elif isinstance(item, list):
        for child in item:
            matter(rows, child)
    elif isinstance(item, str) and "https://" in item:
        for m in re.finditer(r"([一-龥]{2,30}(?:平台|系统|网站|大厅|网))?[ ：:（(]*"
                             r"(https://[a-zA-Z0-9.-]+)(?=[/\s）),，。]|$)", item):
            add(rows, m[2], name=m[1])


def history(rows, directory):
    import trusted_files
    root = Path(directory or os.getenv("ADVISOR_SESSION_DIR", private_dir() / "sessions")).expanduser()
    for path in [*root.glob("*.session.json"), *(root / "states").glob("*.state.json")]:
        try:
            if trusted_files.file_stat(path).st_size < 1024 * 1024:
                item = json.loads(trusted_files.read_text(path))
                record(rows, item)
                host = login_permissions.origin(item.get("landing_url") or item.get("portal_url") or "")[8:]
                stamp = item.get("saved_at")
                if host in rows and isinstance(stamp, (float, int)):
                    rows[host]["saved_at"] = max(rows[host].get("saved_at", 0), stamp)
        except (ValueError, OSError, AttributeError):
            continue
    for index, entry in enumerate(private_trace.read("login"), 1):
        if isinstance(entry, dict):
            host = str(entry.get("host", ""))
            add(rows, "https://" + host)
            if host in rows and entry.get("reason") == "ok":
                rows[host]["last"] = index
                rows[host]["uses"] = rows[host].get("uses", 0) + 1
    for value in login_permissions._read()["grants"]:
        add(rows, value)


def catalog(directory=None, cases=None):
    rows = {}
    builtins(rows)
    for entry in portal_playbooks._load_entries(portal_playbooks.resolve_store_path()):
        record(rows, entry)
    history(rows, directory)
    for case in case_state.CaseStateStore(cases or os.getenv("LEGAL_CASE_STATE_DIR")).iter_cases():
        if case.get("stage") not in ("closed", "archived") and case.get("status") != "closed":
            matter(rows, case)
    return rows


def score(row, name):
    if name in (row["host"], row["host"].removeprefix("www.")):
        return 4
    if row["spec"].startswith("petition:") and name in ("信访", "网上信访"):
        return 3
    if name in row["names"]:
        return 3
    hint = short(name)
    if len(hint) < 2 or "." in hint:
        return 0
    if any(short(alias) == hint for alias in row["names"]):
        return 2
    return int(any(hint in short(alias) for alias in row["names"]))


def resolve(name, directory=None, cases=None):
    ranked = [(score(r, compact(name)), r) for r in catalog(directory, cases).values()]
    best = max((s for s, _ in ranked), default=0)
    tied = [row for s, row in ranked if s and s == best]
    tied.sort(key=preference, reverse=True)
    if len(tied) > 1 and preference(tied[0]) > preference(tied[1]):
        return tied[:1]
    return tied


def preference(row):
    account = login_sites.configured("https://" + row["host"])
    rules = login_sites._rules(account)
    saved = bool(account and all(any(os.getenv(k) for k in login_sites._site_aliases(account, kind, rules))
                                 for kind in ("user_env", "pwd_env")))
    return row.get("last", 0), row.get("uses", 0), row.get("saved_at", 0), saved


def question(rows):
    labels = [r["label"] for r in rows]
    if len(set(labels)) != len(labels):
        labels = [r["host"] for r in rows]
    return "你想登录" + "、".join(labels[:-1]) + "还是" + labels[-1] + "？"
