"""Bound one chat turn across retries. Never echo raw plan, tool or error text."""
from collections import Counter, deque
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import tempfile
import time

import agent_launcher
import sandbox_transcript as transcript

NEUTRAL = "我在处理，好了告诉你"
STAGES = {"build_pleading": "正在帮你排版文书", "web-agent": "正在帮你操作网页",
          "web_agent": "正在帮你操作网页", "web_agent_runner": "正在帮你操作网页",
          "portal-read": "正在帮你读取平台答复", "muse_portal_reader": "正在帮你读取平台答复",
          "login": "正在帮你登录", "web-login": "正在帮你登录", "check-cases": "正在帮你查询",
          "check-inbox": "正在帮你查邮件", "case_search_index": "正在帮你查案卷"}
DONE = {"build_pleading": "文书已排好版", "check-inbox": "查过了收件箱", "check-cases": "已查到办件记录",
        "portal-read": "已读取平台答复", "muse_portal_reader": "已读取平台答复",
        "case_search_index": "已查过案卷", "login": "已经登好了", "web-login": "已经登好了"}
RESULTS = {"TOOL_RESULT", "TOOL_RESPONSE", "TOOL_OUTPUT", "FUNCTION_RESPONSE", "COMMAND_RESULT"}

_CONT_HEADER_RE = re.compile(r"^\[系统自动续跑\]\s*已登录\s+([a-zA-Z0-9_.-]+)(?:（([^）]*)）)?[^\n]*\n?(.*)", re.S)
_ORGAN_ARG_RE = re.compile(r"""--organ\s+(?:"([^"\n]+)"|'([^'\n]+)'|([^\s"']+))""")
_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:请|麻烦|劳驾|辛苦|帮我|帮忙|先帮我|再帮我|顺便帮我|顺便|另外|再|先)\s*)*"
    r"(?:看下|看看|查下|查一下|查查|查询|查看|核对下|核对一下|核对|核查|处理下|处理一下|处理|跟进下|跟进一下|跟进|办下|办一下)?[，,：:\s]*"
)
_GENERIC_BARE_REQUEST_RE = re.compile(
    r"^(?:你好|您好|在吗|嗨|测试|继续|好的|收到|"
    r"(?:帮我|请)?(?:查一下|查询|看看|查看|核查|核对)?(?:法院|信访|邮箱|沃邮箱|案件|立案|办件|材料|事项)?(?:的)?(?:立案)?(?:进度|进展|状态|情况|结果|记录)?|"
    r"(?:帮我|请)?(?:起草|拟写|写一份|代写)(?:一份)?(?:诉状|起诉状|上诉状|答辩状|申请书|文书|材料))$"
)
_SPECIFIC_MATTER_CUE_RE = re.compile(
    r"[（(〔\[](?:19|20)\d{2}[）)〕\]]|"
    r"(?:省|市|区|县|州|盟|旗|铁路)|"
    r"(?:市监|市场监管|医保|医疗保障|司法|文旅|公安|人社|住建|卫健|税务|应急|律协|检察|仲裁)|"
    r"(?:邮箱|12315|12368|12309|餐饮|酒店|银行|律师|商户|门店)|"
    r"(?:今天|昨天|前天|刚才|那封|这份|那份|那条|这条).{0,12}(?:回复|答复|邮件|来信|意见|裁定|判决|通知|短信|文书)"
)


def _unwrap_owner_lines(text: str) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    m_cont = _CONT_HEADER_RE.match(raw)
    if m_cont:
        raw = m_cont.group(3).strip()
    import phone_messages as pm
    if pm.is_envelope(raw):
        out = [str(msg_txt).strip() for _, msg_txt in pm.assertions(raw) if str(msg_txt or "").strip()]
        if out:
            return out
    return [seg.strip() for seg in re.split(r"\n{2,}", raw) if seg.strip()]


def extract_continuation_context(text: str) -> tuple[str, str]:
    """Return (platform_label_zh, specific_task_qualifier) from a [系统自动续跑] prompt."""
    raw = str(text or "").strip()
    m = _CONT_HEADER_RE.match(raw)
    if not m:
        return "", ""
    ch, region, body = m.group(1).strip(), (m.group(2) or "").strip(), m.group(3).strip()
    site_label = ""
    try:
        import login_router
        if region.startswith(("http://", "https://")):
            spec = f"web:{ch}|{region}"
        elif region:
            spec = f"{ch}:{region}"
        else:
            spec = ch
        site_label = login_router.channel_label(spec)
    except Exception:
        site_label = ch
    return site_label, extract_task_qualifier(body)


_DOCKET_RE = re.compile(r"[（(〔\[](?:19|20)\d{2}[）)〕\]][^，。；、\s]{1,18}号")


def _truncate_preserving_docket(text: str, max_len: int) -> str:
    """Truncate a qualifier without ever slicing a legal case docket number mid-digits."""
    if len(text) <= max_len:
        return text
    m = _DOCKET_RE.search(text)
    if m and m.start() < max_len < m.end():
        if m.end() <= max(max_len, 28):
            return text[: m.end()]
        docket = m.group(0)
        if len(docket) <= max(max_len, 28):
            return docket
    return text[: max_len - 1] + "…"


def extract_task_qualifier(text: str, *, max_len: int = 18) -> str:
    """Extract a short, secret-free Chinese attributive qualifier naming a specific matter/organ/case."""
    lines = _unwrap_owner_lines(text)
    if not lines:
        return ""
    candidate = lines[0]
    m_org = _ORGAN_ARG_RE.search(candidate)
    if m_org:
        raw_org = next((g for g in m_org.groups() if g), "")
        organ = re.sub(r"\s+", "", raw_org).strip("，,。；;：:")
        if organ and not secret(organ):
            label = f"{organ}答复" if not organ.endswith(("答复", "意见", "通知")) else organ
            return _truncate_preserving_docket(label, max_len)
    if candidate.startswith("/") or secret(candidate):
        return ""
    if "python3 " in candidate or "scripts/" in candidate:
        return ""
    cleaned = re.sub(r"https?://\S+", "", candidate)
    cleaned = re.sub(r"\b[a-zA-Z_]+=[a-zA-Z0-9_./:-]+", "", cleaned)
    cleaned = re.sub(r"\d{7,}", "", cleaned)
    clauses = [c.strip(" ，,、：:；;“”\"'「」") for c in re.split(r"[。！？!?；;\n]", cleaned)]
    picked = ""
    for clause in clauses[:4]:
        if not clause or _GENERIC_BARE_REQUEST_RE.fullmatch(clause):
            continue
        stripped = _POLITE_PREFIX_RE.sub("", clause).strip(" ，,、：:；;")
        if not stripped or _GENERIC_BARE_REQUEST_RE.fullmatch(stripped):
            continue
        if not _SPECIFIC_MATTER_CUE_RE.search(stripped):
            continue
        stripped = re.sub(r"^(?:关于|针对|把|将|给)\s*", "", stripped).strip()
        if len(re.findall(r"[\u4e00-\u9fff]", stripped)) < 3:
            continue
        picked = stripped
        break
    if not picked:
        return ""
    return _truncate_preserving_docket(picked, max_len)


def extract_task_qualifiers(text: str, *, max_items: int = 3, max_len: int = 16) -> list[str]:
    """Extract distinct specific matter qualifiers across a multi-message batch."""
    seen: list[str] = []
    for seg in _unwrap_owner_lines(text):
        q = extract_task_qualifier(seg, max_len=max_len)
        if q and q not in seen:
            seen.append(q)
            if len(seen) >= max_items:
                break
    return seen


AGAIN = "again"
TOTAL_SECONDS = 2800  # The watchdog and the deployment take a turn of 50 minutes for dead.
RESUME = ("上一段停在一半，现在接着把同一个请求办完。先核对已经做到哪一步，已有的草稿和文件接着用，"
          "不重复办理或提交，刚才卡住的那一步换一种做法。正式提交仍须审批。办完再回复，不要说稍后再办。")


def finish(execute, cmd, budget):
    """Work until the request is done. A part that was stopped goes on at once, the owner is not told."""
    if budget.end == float("inf"):  # A correction calls this again within the same turn.
        budget.rounds, budget.end = 2, budget.started + TOTAL_SECONDS
    else:
        budget.started = budget.active = budget.clock()
    while True:
        result = execute(cmd)
        if result[0] != -124 or result[2] != AGAIN:
            return result
        cmd = budget.again(cmd)


def command(call):
    name = str(call.get("name", ""))
    if name not in ("run_command", "Bash", "bash", "command"):
        return name
    args = call.get("args", {})
    if not isinstance(args, dict):
        return ""
    try:
        words = shlex.split(str(args.get("CommandLine") or args.get("cmd") or args.get("command") or ""))
    except ValueError:
        return ""
    if words and re.fullmatch(r"python[.0-9]*", Path(words[0]).name):
        words.pop(0)
    if not words:
        return ""
    script = Path(words[0]).name.removesuffix(".py")
    return words[1] if script == "advisor_ops" and len(words) > 1 else script


def events(raw):
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            yield entry


def live_stage(raw, fallback):
    latest = next(iter(reversed(list(events(raw)))), {})
    calls = latest.get("tool_calls")
    if (latest.get("type") in (None, "PLANNER_RESPONSE") and latest.get("role") != "tool"
            and isinstance(calls, list) and calls and isinstance(calls[-1], dict)):
        return STAGES.get(command(calls[-1]), fallback)
    return fallback or NEUTRAL


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def result_data(entry):
    value = entry.get("content", entry.get("result", entry.get("output", {})))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return entry | {"output": value}
    return entry | value if isinstance(value, dict) else entry


def failure(data):
    if isinstance(data.get("stdout"), str):
        data = result_data(dict(data, content=data["stdout"]))
    error = data.get("error") or ""
    status = data.get("status", "")
    rc = data.get("exit_code", data.get("returncode", data.get("rc")))
    if (error or rc not in (None, 0, "0") or data.get("is_error") or data.get("ok") is False
            or data.get("success") is False or status in ("error", "failed", "ERROR", "FAILED", "AUTH_REQUIRED")):
        return digest([rc, status, error or data.get("errors") or data.get("message")
                       or data.get("stderr") or data.get("output")])
    if re.match(r"^(?:Error:|Failed:|Exit code: [1-9]|错误：)", str(data.get("output", "")), re.I):
        return digest(data["output"])
    return ""


def summary(action, data):
    if data.get("ok") is not True and data.get("exit_code") != 0 and data.get("status") != "AUTH_OK":
        return ""
    for key in ("total", "count", "records", "items", "cases"):
        n = data.get(key)
        if isinstance(n, list):
            n = len(n)
        if type(n) is int and 0 <= n < 10000 and action in ("check-inbox", "check-cases", "case_search_index"):
            return f"查到{n}条记录"
    return DONE.get(action, "")


class RepeatedCall(ValueError):
    pass


def scope_env(msg):
    if not msg.get("automatic") or not msg.get("scope"):
        return {}
    from login_permissions import origin
    region = msg.get("region", "")
    site = origin(region)
    return {"ADVISOR_SCOPE": json.dumps([msg["scope"], site or region, msg.get("profile", ""), msg.get("job")])}


class Turn:
    def __init__(self, msg=None, root=None, clock=None):
        self.msg = msg or {}
        self.root = root
        self.clock = clock or time.monotonic
        self.started = self.begun = self.clock()
        self.cid = ""
        self.offset = 0
        self.pending = {}
        self.failures = Counter()
        self.window = deque(maxlen=6)
        self.seen = set()
        self.active = self.started
        self.done = []
        self.attachments = []
        self.form = False
        self.running = False
        self.kinds = Counter()
        self.stage_label = NEUTRAL
        self.temp = None
        self.created = time.time()
        self.next_search = 0
        self.rounds = 0
        self.end = float("inf")
        self.mark = f"[turn {secrets.token_hex(6)}]"
        self.near = self.heard = 0

    def observe(self, cmd):
        self.prompt = cmd[cmd.index("-p") + 1] if "-p" in cmd else ""
        self.cid = cmd[cmd.index("--conversation") + 1] if "--conversation" in cmd else ""
        self.offset = transcript.bounded(self.cid, self.root, "size") or 0
        self.pending.clear()
        self.stage_label = NEUTRAL

    def marked(self, cmd):
        """A new conversation is found again by this mark. The log of the CLI may shorten a long request."""
        if "-p" not in cmd or self.cid:
            return cmd
        at = cmd.index("-p") + 1
        return [*cmd[:at], f"{self.mark}（程序对照用，不要提到）\n{cmd[at]}", *cmd[at + 1:]]

    def launch(self, cmd, cwd, background):
        cmd = self.marked(cmd)
        launch = agent_launcher.build_launch(cmd, cwd, background=background)
        env = scope_env(self.msg)
        if self.temp is None:
            self.temp = tempfile.TemporaryDirectory(prefix="agy-turn-")
        if agent_launcher.enabled():
            args = launch["args"]
            index = args.index("--chdir")
            args[index:index] = ["--bind", self.temp.name, "/tmp/chat-turn"]
            env["ADVISOR_TURN_DIR"] = "/tmp/chat-turn"
            for k, v in env.items():
                args[index:index] = ["--setenv", k, v]
        else:
            env["ADVISOR_TURN_DIR"] = self.temp.name
            launch["env"] = dict(launch.get("env", os.environ), **env)
        return launch

    def discover(self):
        # New/isolated CLI runs have no conversation id until the final JSON.
        if not self.prompt or self.clock() < self.next_search:
            return
        self.next_search = self.clock() + (1 if self.clock() - self.started < 60 else 10)
        root = self.root or transcript.brain_path()
        try:
            candidates = []
            for d in root.iterdir():
                if d.is_symlink():
                    continue
                changed = transcript.bounded(d.name, root, "changed") or 0
                mtime = max(d.stat().st_mtime, changed)
                if mtime >= self.created - 5.0:
                    candidates.append((mtime, changed, d))
            candidates.sort(key=lambda item: item[0], reverse=True)
            recent = candidates[:12]
        except OSError:
            return
        self.near = len(recent)
        self.listen([changed for _, changed, _ in recent])
        for _, _, path in recent:
            head_raw = transcript.bounded(path.name, root, "head") or ""
            _, tail_raw = transcript.bounded(path.name, root, "events", 0) or (0, "")
            raw = head_raw if head_raw == tail_raw else (head_raw + "\n" + tail_raw)
            # The CLI may wrap the request in its own tags.
            if any(e.get("type") == "USER_INPUT" and any(sign in str(e.get("content")) for sign in (self.mark, self.prompt.strip()))
                   for e in events(raw)):
                self.cid = path.name
                return

    def listen(self, times):
        """While the own log is not recognised, a log that still grows shows that the CLI is at work."""
        newest = max(times, default=0)
        if newest > self.heard:
            self.heard = newest
            self.active = self.clock()

    def advance(self, value):
        if value not in self.seen:
            self.active = self.clock()
            self.seen.add(value)

    def calls(self, event):
        for call in event.get("tool_calls") or []:
            if isinstance(call, dict):
                key = call.get("id") or call.get("tool_call_id") or len(self.pending)
                self.pending[str(key)] = call
                self.advance(("tool", command(call)))
                self.form |= command(call) in ("web-agent", "web_agent_runner")

    def alive(self, event):
        """Any new step counts, whatever the CLI calls it. An exact repetition does not."""
        self.kinds[str(event.get("type"))[:24]] += 1
        self.running = bool(event.get("tool_calls")) and event.get("type") not in RESULTS
        self.advance(digest([event.get(k) for k in ("type", "role", "content", "output", "result", "error")]
                            + [[c.get("name"), c.get("args", c.get("arguments"))] for c in event.get("tool_calls") or []
                               if isinstance(c, dict)]))

    def record(self, event):
        if event.get("type") in ("FILE_WRITTEN", "FILE_EDIT", "PAGE_CHANGED"):
            self.advance(digest([event.get(k) for k in ("type", "path", "step", "content")]))
        if event.get("type") in (None, "PLANNER_RESPONSE") and event.get("role") != "tool":
            return self.calls(event)
        if event.get("type") not in RESULTS and event.get("role") != "tool":
            return
        key = event.get("tool_call_id") or event.get("call_id")
        if not key and self.pending:
            key = next(iter(self.pending))
        call = self.pending.pop(str(key), None)
        if not call:
            return
        result = result_data(event)
        reason = failure(result)
        if reason:
            key = digest([call.get("name"), call.get("args", call.get("arguments")), reason])
            self.window.append(bool(self.failures[key]))
            self.failures[key] += 1
            return
        self.window.append(False)
        value = {k: result[k] for k in ("content", "output", "result", "stdout", "count", "ok", "step") if k in result}
        self.advance(digest([command(call), value]))
        line = summary(command(call), result)
        if command(call) in ("write_to_file", "write_file", "Write", "Edit", "replace_file_content"):
            self.advance(digest(call.get("args", call.get("arguments"))))
            line = "已保存改动"
        if line and line not in self.done:
            self.done.append(line)

    def pages(self):
        if not self.temp:
            return
        path = Path(self.temp.name) / "pages"
        try:
            size = path.lstat().st_size
        except OSError:
            return
        if size:
            self.advance(("page", size))
            self.form = True
            if "已填好部分内容" not in self.done:
                self.done.append("已填好部分内容")

    def poll(self):
        if not self.cid:
            self.discover()
        chunk = transcript.bounded(self.cid, self.root, "events", self.offset)
        if chunk:
            self.offset, raw = chunk
            for event in events(raw):
                self.alive(event)
                self.record(event)
            if raw:
                self.stage_label = live_stage(raw, NEUTRAL)

    def stop(self):
        try:
            self.poll()
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            self.stage_label = NEUTRAL
        self.pages()
        return self.expired() or len(self.window) == 6 and sum(self.window) >= 5

    def expired(self):
        import login_router
        # The part after a login is still the owner's request and needs as long as any other.
        limit = 300 if login_router.only(self.msg.get("text")) else 900 if self.brief() else 1500
        now = self.clock()
        return now >= self.end or now - self.started >= limit or now - self.active >= self.patience()

    def brief(self):
        """A planned check is short. Work left over from a request of the owner gets the time of a request."""
        return self.msg.get("scheduled") and not self.msg.get("unfinished")

    def patience(self):
        # Without a readable transcript silence proves nothing. A running tool may take long, too.
        return 1500 if not self.kinds else 600 if self.running else 300

    def stage(self):
        from telegram_agy_bridge import _infer_initial_stage_from_prompt
        raw_text = str(self.msg.get("text") or "")
        prompt_source = raw_text if raw_text.startswith("[系统自动续跑]") else (self.msg.get("original") or raw_text)
        topic = extract_task_qualifier(prompt_source)
        label = self.stage_label
        if label == NEUTRAL:
            label = _infer_initial_stage_from_prompt(prompt_source)
        elif topic and f"「{topic}」" not in label:
            action = label.removeprefix("正在帮你").removeprefix("正在")
            label = f"正在为「{topic}」{action}"
        minutes = int((self.clock() - self.begun) // 60)
        if minutes < 2:
            return label
        if label == NEUTRAL:
            head = f"还在处理「{topic}」" if topic else "我还在处理"
        else:
            head = label
        return f"{head}，已经 {minutes} 分钟"

    def partial(self):
        return partial_text(self.msg, self.done, self.form, False)

    def continue_later(self):
        import login_router
        text = self.msg.get("original") or self.msg.get("text") or ""
        if not self.msg or login_router.only(text):
            return self.partial()
        self.trace()
        if self.brief():
            return self.partial()
        if not self.attachments and not self.msg.get("scheduled") and only_later(text) and saved_wish(text, self.created):
            return "好，记下了。"  # The follow-up itself says when and what.
        if self.rounds and self.active > self.started and self.clock() < self.end - 120:
            return AGAIN  # Something was done. A part without any sign of life is reported instead.
        if self.msg.get("scheduled"):
            return self.partial()  # The follow-up store tries again.
        queued = schedule_work(self.msg, text, self.done, self.attachments)
        said = partial_text(self.msg, self.done, self.form, queued)
        return said if queued else said + "回我「继续」，我就接着办。"

    def again(self, cmd):
        """The next part of the same request in the same conversation, with a fresh clock."""
        self.rounds -= 1
        self.started = self.active = self.clock()
        self.created = time.time()
        self.window.clear()
        self.failures.clear()
        self.running = False
        original, rest = cmd[2], cmd[3:]
        if self.cid:
            if "--conversation" in rest:
                at = rest.index("--conversation")
                del rest[at:at + 2]
            return [*cmd[:2], RESUME, "--conversation", self.cid, *rest]
        return [*cmd[:2], original if original.startswith(RESUME) else RESUME + "\n" + original, *rest]

    def trace(self):
        """Why a turn was cut, for the host only: durations and event names, never content."""
        import private_trace
        now = self.clock()
        private_trace.save_turn(dict(seconds=round(now - self.started), silent=round(now - self.active), running=self.running,
                                     found=bool(self.cid), near=self.near, repeated=sum(self.window), kinds=dict(self.kinds.most_common(12))))


def saved_wish(text, since):
    """The owner's wish was stored during this turn. Compare words, a parallel turn may store another one."""
    import followup_store as store
    pairs = {text[i:i + 2] for i in range(len(text) - 1)}
    try:
        rows = store.read()["items"]
    except (OSError, ValueError):
        return False
    return any(r.get("source", "owner") == "owner" and r["status"] == "active" and r["created_at"] >= int(since)
               and sum(pair in r["goal"] for pair in pairs) >= 2 for r in rows)


def only_later(text):
    """A wish that is fulfilled by a saved follow-up. Anything to do now is continued as before."""
    return len(text) <= 60 and not re.search(r"[和及、]|还有|分别|先|顺便|另外|同时|然后|现在|马上|立即|今天|[查写填发改传？?\n]|起草|整理|登录|看看|核对|提交", text)


def page_progress():
    folder = os.getenv("ADVISOR_TURN_DIR")
    if folder:
        try:
            with (Path(folder) / "pages").open("ab") as output:
                output.write(b".")
        except OSError:
            pass


def partial_text(msg, done, form, queued):
    from telegram_agy_bridge import _infer_initial_stage_from_prompt
    prompt = msg.get("original") or msg.get("text") or ""
    topic = extract_task_qualifier(prompt, max_len=20)
    stage = _infer_initial_stage_from_prompt(prompt)
    task, missing = {
        "正在帮你起草文书": ("你要的文书", "还没写完"),
        "正在帮你登录": ("你要登录的平台", "还没确认登录成功"),
        "正在帮你查询": ("你让我查的事", "结果还没确认"),
        "正在核查法院在线平台": ("你让我查的案件", "法院的记录还没查全"),
    }.get(stage, ("你交代的事", "还没办完"))
    if form or re.search("填.{0,6}表", prompt):
        task, missing = (f"「{topic}」要填的表" if topic else "你要填的表"), "还没填完"
    elif match := re.search(r"(行政复议申请书|上诉状|起诉状|答辩状|证据目录|申请书|补正材料|证据材料)", prompt):
        task, missing = (f"「{topic}」的{match[1]}" if topic else "你要的" + match[1]), "还没整理完"
    elif topic:
        task = f"关于「{topic}」：{task}"
    elif re.fullmatch(r"[一-龥]{3,24}[。]?", prompt) and not re.search("密码|验证码|确认码", prompt):
        task = "你说的「" + prompt.rstrip("。") + "」"
    finished = "、".join(done[-2:]) or ("已登录" if msg.get("scope") else "")
    suffix = "，已排入后台 2 分钟内自动续跑，不用重发" if queued else ""
    return task + "，" + (finished + "，" if finished else "") + missing + suffix + "。"


def secret(text):
    """A code itself, not a request that only mentions one."""
    return re.search(r"^\s*\d{4,8}\s*$|(?:验证码|确认码|动态码|校验码|口令|密码)[^，。；\n]{0,6}?[零〇一二三四五六七八九幺\dA-Za-z]{3,}"
                     r"|(?:验证码|确认码|动态码|校验码|口令|密码)\s*(?:是|为|[:：=])\s*\S|\d{4,8}.{0,6}(?:验证码|确认码|动态码|校验码|口令|密码)", text)


def schedule_work(msg, text, done, files):
    import followup_store as store
    if not text and (not files or msg.get("phone_input")):
        return False
    if secret(text):
        return False
    now = int(time.time())
    unwrapped = _unwrap_owner_lines(text)
    goal = ("；".join(unwrapped) if unwrapped else text.strip()) or "处理刚发来的材料"
    step = "只继续原请求，先核对已有文件和进度，不重复办理或提交，正式提交仍须审批。"
    step += "、".join(done[-2:]) + " " + " ".join(map(str, files))
    try:
        with store.transaction() as data:
            r = store.add(data, source="continuation", kind="work", goal=goal[:500], next=step[:500], at=now + 120, now=now)
            if not r.get("existing"):
                r.update(announced_revision=1, pending_notices=[], continuation=[msg.get("phone_input") or goal, step], resume={
                    key: msg[key] for key in ("scope", "region", "profile") if key in msg})
        return True
    except (OSError, ValueError):
        return False


def scoped_update(argv, job):
    return bool(job and job[0] and argv and argv[0] in ("update", "done", "wait")
                and dict(zip(argv, argv[1:])).get("--number") == str(job[0]))


def permitted(tool, argv, scope):
    from login_permissions import origin
    channel, region, profile, *job = json.loads(scope)
    if tool == "followup":
        return scoped_update(argv, job)
    if tool != "advisor_ops" or not argv:
        return False
    args = dict(zip(argv, argv[1:]))
    if argv[0] == "check-inbox":
        return channel == "womail"
    if argv[0] == "court-drafts":
        return channel == "court_online" and args.get("--action") == "list"
    if argv[0] == "sign-court-delivery":
        return channel == "court_online"
    if argv[0] == "petition-detail":
        return channel == "petition" and args.get("--region", "") == region
    if argv[0] == "portal-read":
        from login_sites import profile as url_profile
        url = args.get("--url", "")
        if not url:
            return False
        target_prof = args.get("--channel") or url_profile(url)
        if region.startswith("https://"):
            return origin(url) == region and target_prof in ("", channel, profile or channel)
        expected_profs = {p for p in (channel, profile, f"{channel}_{region}" if region else "") if p}
        return target_prof in expected_profs
    if argv[0] not in ("prepare", "prepare-web", "web-agent", "plan-web-form", "check-session", "check-cases"):
        return False
    if args.get("--channel") not in (channel, profile or channel):
        return False
    if region.startswith("https://"):
        return origin(args.get("--url", "")) == region
    return "--url" not in args and args.get("--region", "") == region


@contextmanager
def attempt(tool, argv):
    """Serialize equal CLI calls in the same turn. Store only opaque digests."""
    from io_utils import file_lock
    if (scope := os.getenv("ADVISOR_SCOPE")) and not permitted(tool, argv, scope):
        raise ValueError("请只处理刚才登录的站点和原来的请求。")
    folder = os.getenv("ADVISOR_TURN_DIR")
    if not folder:
        yield lambda result: None
        return
    path = Path(folder) / digest([tool, argv])
    with file_lock(path):
        seen = Counter(path.read_text().splitlines() if path.exists() else ())
        if max(seen.values(), default=0) >= 2:
            raise RepeatedCall("这一步已经失败两次，请换一种办法。")

        def record(result):
            if reason := failure(result):
                with path.open("a") as out:
                    out.write(reason + "\n")
        try:
            yield record
        except (OSError, ValueError) as exc:
            record({"error": type(exc).__name__, "rc": getattr(exc, "errno", None)})
            raise


def repeated_step(steps):
    """Terminate visual planning once an identical action has the same error twice."""
    entry = steps[-1]
    keys = ("action", "selector", "target_label", "field_key", "result")
    return not entry["ok"] and any(
        step.get("ok") is False and all(step.get(k) == entry[k] for k in keys)
        for step in steps[:-1])


def run_local(fn, tool, argv):
    if os.getenv("ADVISOR_BROKER_SOCKET") or not os.getenv("ADVISOR_TURN_DIR"):
        return fn()
    try:
        with attempt(tool, argv) as record:
            with redirect_stdout(StringIO()) as output:
                rc = fn()
            text = output.getvalue()
            print(text, end="")
            record({"rc": rc, "stdout": text})
            return rc
    except ValueError as exc:
        if isinstance(exc, RepeatedCall):
            print(str(exc))
        return 2


_CJK = re.compile(r"[\u4e00-\u9fff]")
_INTERIM_SENTENCE_EN = re.compile(
    r"(?:"
    r"(?:i'?m|i\s+am|we'?re|we\s+are)\s+(?:currently\s+|still\s+|now\s+)?"
    r"(?:running|working\s+on|checking|fetching|waiting\s+for|processing|looking\s+into|verifying|inspecting|retrying)\b[\w\s,'/()-]*"
    r"|(?:let\s+me|i'?ll|i\s+will)\s+(?:first\s+|now\s+)?"
    r"(?:check|run|fetch|look\s+into|inspect|verify|wait\s+for|proceed\s+(?:once|when|after))\b[\w\s,'/()-]*"
    r"|(?:please\s+)?(?:stand\s+by|hold\s+on|wait\s+a\s+moment)(?:\s+(?:while|as|until)\b[\w\s,'/()-]*)?"
    r")",
    re.I,
)


_OWNER_ASK_EN = re.compile(
    r"\b(?:"
    r"please\s+(?!stand\s+by\b|hold\s+on\b|wait\b)"
    r"|(?:can|could|would|will)\s+you\b"
    r"|you\s+(?:need|must|should|can|may)\b"
    r"|need(?:s)?\s+(?:your|you\s+to)\b"
    r"|(?:but|however)\b"
    r"|(?:upload|confirm|approve|reply|respond|provide|send\s+me|let\s+me\s+know|sign\s+in|log\s+in)\b"
    r")",
    re.I,
)


def english_interim(reply):
    """True only when every sentence in a short English reply is disposable progress chatter."""
    text = str(reply or "").strip()
    if not text or len(text) > 260 or "?" in text or _CJK.search(text):
        return False
    if re.search(r"https?://|\S+@\S+|\b20\d{2}\b", text) or _OWNER_ASK_EN.search(text):
        return False
    clauses = [
        re.sub(r"[.!?…\s]+$", "", part.strip())
        for part in re.split(r"(?:[\r\n;]+|(?<=[.!?])\s+)", text)
        if part and part.strip()
    ]
    clauses = [c for c in clauses if c]
    if not clauses or len(clauses) > 2:
        return False
    letters = sum(ch.isascii() and ch.isalpha() for ch in text)
    return letters >= 0.5 * len(text) and all(_INTERIM_SENTENCE_EN.fullmatch(c) for c in clauses)


def form_reply(prompt, reply, cards, active=False):
    """Suppress filler text when a form approval card is already sent; leave wording to the model."""
    if cards and (active or re.search("填.{0,8}表|预填|填写.{0,8}申请", prompt)):
        return ""
    return reply
