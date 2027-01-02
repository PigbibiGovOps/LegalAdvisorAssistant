"""The complete command-line capability table for the agent socket."""
from dataclasses import dataclass
import re

from trusted_runtime import validate_public_portal_url


class Refused(ValueError):
    pass


# A bare flag takes a value, ! is a switch, @ is a frozen file, > an
# exported file, and * an original evidence target (a mutation, not an input).
ADVISOR = {
    "check-session": "channel region level",
    "clear-session": "channel region level",
    "check-cases": "channel region level limit within-days !active-only",
    "court-drafts": "action court cause keep !dry-run !notify-telegram",
    "sign-court-delivery": "delivery-id case-no delivery-url !notify-telegram",
    "petition-detail": "record-id region",
    "search-recordings": "query limit",
    "check-leads": "limit",
    "prepare-lead-12315": "issue !notify-telegram",
    "login": "channel region level ttl !notify-telegram !background",
    "web-login": "channel url display-name mode ttl !notify-telegram !allow-web-takeover !background",
    "login-takeover": "channel region level ttl !notify-telegram",
    "prepare": "channel region level @payload-json batch-id !live-prefill !notify-telegram",
    "check-portal": "region level target-organ",
    "prepare-web": "channel @payload-json batch-id @spec-json ttl !notify-telegram",
    "plan-web-form": "channel url @fields-json intent >out-spec",
    "web-agent": "channel url goal @fields-json @uploads-json max-steps !replay !notify-telegram",
    "portal-read": "channel url goal organ query-code date-hint max-steps !notify-telegram",
    "cancel": "approval-id reason",
    "resolve-unknown": "approval-id outcome note receipt-no",
    "list-approvals": "status limit",
    "verify-submission": "approval-id recent !live",
    "check-inbox": "limit !include-sent",
}
TABLE = {
    "advisor_ops": ADVISOR,
    "followup": {"add": "kind goal at next every-days until case-id source !silent", "list": "!all",
                 "update": "number at next note every-days until !silent", "wait": "number question",
                 "done": "number result", "cancel": "number reason"},
    "petition_queue": {"enqueue": "region target-organ summary @payload-json priority", "list": "status"},
    "deadline_watch": {"--dismiss": "dismiss dismiss-date", "--triage-list": "!triage-list",
                       "--triage-assign": "triage-assign case-id", "--triage-drop": "triage-drop"},
    "portal_query": {"": "preset codes max-attempts !json"},
    "captcha_solver": {"": "@image kind length min-length max-length !show-code"},
    "case_search_index": {"search": "query limit !json"},
    "evidence_guard": {"protect": "*path", "delete": "approval-id *path !purge"},
}
LOGIN = {"login", "web-login", "login-takeover"}


@dataclass
class Operation:
    tool: str
    verb: str
    prefix: list
    options: list

    def argv(self):
        args = self.prefix.copy()
        for flag, kind, value in self.options:
            args.append(flag)
            if kind != "!":
                args.append(value)
        return args

    def timeout(self):
        if self.verb in LOGIN:
            # Interactive requests may wait for a tap, then for the owner to open and use the page.
            if "--background" not in self.argv():
                return 4200
            return 30 + next((int(v) for f, _, v in self.options if f == "--ttl"), 300)
        if self.verb == "web-agent":
            return 1500
        if self.verb == "sign-court-delivery":
            return 300
        if self.verb == "portal-read":
            return 300
        if "--live-prefill" in self.argv():
            return 600
        return 180


def verb_for(tool, argv):
    if tool not in TABLE:
        raise Refused("这个工具未开放。")
    if "" in TABLE[tool]:
        return "", []
    if tool == "deadline_watch":
        verbs = {a.partition("=")[0] for a in argv} & TABLE[tool].keys()
        if len(verbs) != 1:
            raise Refused("请选择一项期限处理操作。")
        return verbs.pop(), []
    if tool == "advisor_ops" and argv[:1] == ["prefill-takeover"]:
        raise Refused("隔离模式请用 prepare-web 生成确认卡；需要扫码登录时用 login。")
    if not argv or argv[0] not in TABLE[tool]:
        raise Refused("这个操作未开放，请使用查询或准备材料命令；正式提交需经确认。")
    return argv[0], argv[:1]


def validate_value(flag, value):
    if not value.strip() or value.startswith("-") or "\x00" in value:
        raise Refused("参数缺少有效的值。")
    if flag in {"--url", "--delivery-url"}:
        try:
            validate_public_portal_url(value)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        if flag == "--delivery-url":
            from urllib.parse import urlsplit
            host = (urlsplit(value).hostname or "").lower().rstrip(".")
            if not (host == "court.gov.cn" or host.endswith(".court.gov.cn") or host.endswith(".gov.cn")):
                raise Refused("法院电子送达链接仅允许官方 .court.gov.cn 或 .gov.cn 域名。")
    if flag in {"--channel", "--case-id", "--approval-id"} and not re.fullmatch(r"[\w:-][\w.:-]{0,127}", value):
        raise Refused("标识符格式无效。")


def parse_options(args, grammar):
    flags = {"--" + s.lstrip("!@>*"): s[0] if s[0] in "!@>*" else "" for s in grammar.split()}
    options = []
    seen = set()
    tokens = iter(args)
    for token in tokens:
        flag, eq, inline = token.partition("=")
        if flag not in flags:
            if flag in {"--user-env", "--pwd-env", "--phone-env", "--backend"}:
                raise Refused("登录凭据和识别服务由主机管理，请去掉该参数。")
            if flag == "--approval-id":
                raise Refused("网页操作不能携带审批凭据，请先准备材料供确认。")
            label = flag if re.fullmatch(r"--[a-z][a-z-]{0,31}", flag) else "该参数"
            raise Refused(f"此操作不允许使用{label}。")
        kind = flags[flag]
        if flag in seen and kind != "*":
            raise Refused("参数不能重复。")
        seen.add(flag)
        if kind == "!" and eq:
            raise Refused("开关参数不能带值。")
        value = ""
        if kind != "!":
            value = inline if eq else next(tokens, "")
            validate_value(flag, value)
        options.append((flag, kind, value))
    return options


def _check_court_drafts_cleanup(options):
    action_val = next((v for f, _, v in options if f == "--action"), "list")
    has_dry_run = any(f == "--dry-run" for f, _, _ in options)
    if action_val != "cleanup" or has_dry_run:
        return
    court_val = next((v.strip() for f, _, v in options if f == "--court"), "")
    keep_raw = next((v.strip() for f, _, v in options if f == "--keep"), "")
    if not (court_val and re.fullmatch(r"[1-9][0-9]*", keep_raw)):
        raise Refused("隔离模式下正式清理法院立案草稿须显式指定 --court <法院名> 与 --keep <正整数>=1>，否则仅允许 --dry-run 预览。")


def operation(tool, argv):
    if not isinstance(tool, str) or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise Refused("工具名称或参数格式无效。")
    verb, prefix = verb_for(tool, argv)
    args = argv[len(prefix):]
    if tool == "case_search_index" and verb == "search":
        args = [re.sub(r"^-q(?==|$)", "--query", arg) for arg in args]
    options = parse_options(args, TABLE[tool][verb])
    if tool == "advisor_ops" and verb == "court-drafts":
        _check_court_drafts_cleanup(options)
    if verb in LOGIN:
        for flag, _, value in options:
            if flag == "--ttl" and not (re.fullmatch(r"[0-9]{1,3}", value) and 60 <= int(value) <= 600):
                raise Refused("登录验证时长应为 60 至 600 秒。")
    return Operation(tool, verb, prefix, options)
