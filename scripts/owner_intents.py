"""Whole-message owner controls. No IO, model output, or document content."""
import re
from typing import NamedTuple


class TaskAction(NamedTuple):
    action: str
    words: str
    kind: str = ""


# Only list/status questions may end in a question mark.
_READ = {
    "/auto-report": (r"(?:你|最近|这几天|这周|近期|今天|这段时间|都|帮我|替我){0,5}(?:自动|自主|自行)(?:都|帮我|替我|最近)?"
                     r"(?:办|办过|办理|处理|提交|发出|发|催办|跟进|做)了?(?:些|过)?(?:什么|哪些|哪几件|啥)(?:事|事情|事项|材料)?了?"),
    "/help": r"帮助|使用说明|怎么用|你能做什么",
    "/status": (r"好了吗|好了没|好没|弄好了吗|快好了吗|进度|进展|进展怎么样|怎么样了|还在跑吗|卡住?了吗|"
                r"你?(?:现在|还)?在(?:线)?吗|你在不在|你还在不在|(?:看看|查看)?(?:当前|你的)?状态|现在什么状态"),
    "/search": r"搜索|搜案卷|搜索案卷",
    "/auto": r"自动(?:提交|外发|发送)(?:状态|开着吗|开了吗|还开着吗|现在开着吗|暂停了吗)",
    "/tasks": (r"(?:你|现在|正在|还在|在|帮我|替我|给我){0,4}(?:盯着?|跟进着?|记着?)"
               r"(?:(?:哪几件|哪些|什么|啥)(?:事儿?|事情|事项|任务)?|的事有哪些)|"
               r"(?:我|现在|最近)?(?:都|还)?有(?:什么|哪些|啥)(?:要|在)?(?:提醒|跟进|盯着)(?:的|的事)?|"
               r"(?:我的)?(?:跟进|提醒|任务|盯办)(?:列表|清单|事项|的事|和提醒|和跟进)?"),
    "/cases": (r"(?:我|我的)?(?:近期|最近|近两周|未来两周|接下来|快到期|即将到期|在办)?的?(?:还有|有)?(?:哪些|什么|啥)?"
               r"(?:近期|最近|在办|快到期的|即将到期的)?(?:案件|案子|期限|截止日期|到期日|案卷列表|案件和期限|期限和(?:在办)?案件)"
               r"(?:快到期|要到期|到期|列表|进展|情况)?|(?:最近|近期|接下来)有什么(?:快|要)?到期的"),
    "/pending": (r"(?:现在|还有|我)?(?:还有|有)?(?:什么|哪些|啥)(?:事|东西|材料|事项)?(?:在|还在)?"
                 r"(?:等|等着|需要|要|待)我(?:点头|确认|批准|审批|同意)(?:的|的事|的事项|的提交)?吗?|"
                 r"我(?:需要|要)确认什么|(?:还有|有)等我(?:确认|点头)的吗|"
                 r"(?:现在|还有)?(?:有)?(?:什么|哪些)?待(?:确认|审批|批准|提交|批)(?:的|事项|的事项|的提交|列表)?吗?"),
    "/sessions": (r"(?:各个?|所有)?(?:平台|账号)?(?:的)?登录(?:状态|情况)|(?:哪些|有什么)平台(?:还)?(?:已|要|需要)?登录了?|"
                  r"(?:平台|账号)(?:还)?登(?:录)?着吗"),
    "/model": r"(?:你|你现在|现在|当前)?(?:用的?是?|在用|用的是|选)?(?:什么|哪个|哪种)?模型(?:选择|列表|是什么)?|换模型|切换模型",
}
_AUTO = r"自动(?:提交|发送|外发)"
_PAUSE_TARGET = rf"(?:{_AUTO}|自动发出?|自己(?:发|提交|发送))"
_WORK = r"(?:帮我|替我)?(?:主动|自动)?(?:跟进|盯办|盯着?)"
_WRITE = {
    "/auto off": (rf"(?:先|暂时|这几天|最近)?(?:(?:暂停|停止|关闭|关掉|停掉|停一下|别|不要|别再|不要再|不用){_PAUSE_TARGET}"
                  rf"|把?{_PAUSE_TARGET}(?:先)?(?:关掉|暂停|停掉|停一下|停一停|关了|停)|什么都别{_PAUSE_TARGET})了?"),
    "/auto on": (rf"(?:现在)?(?:(?:恢复|重新开启|打开|开启|继续){_AUTO}|把{_AUTO}(?:打开|开启|恢复)"
                 rf"|{_AUTO}(?:现在)?可以恢复了?|可以(?:继续)?{_AUTO}了?)"),
    "/tasks off": rf"(?:先|暂时)?(?:(?:暂停|停止|关闭|停掉|别|不要|不用|别再){_WORK}|{_WORK}(?:先)?(?:暂停|停一下|停一停))了?",
    "/tasks on": rf"(?:(?:恢复|继续|重新开启){_WORK}|{_WORK}(?:可以)?恢复|可以继续{_WORK})了?",
    "/tasks review off": r"(?:先)?(?:别|不用|不要|别再)每天(?:都)?(?:主动)?(?:帮我|替我)?(?:看|翻|想)(?:看)?(?:案子|案件|案卷)了?",
    "/tasks review on": r"(?:以后|恢复)?每天(?:都)?(?:主动)?(?:帮我|替我)(?:看|翻)(?:看|一下|一遍)?(?:案子|案件|案卷)",
    "/new": r"(?:另|重新)?(?:开|换|开始|聊)?(?:一?个)?新话题|换个话题|重新开始对话|新对话",
    "/stop": (r"(?:先)?(?:停|停下|停一下|停止|停一停|停下来|停止处理|停手)了?|"
              r"(?:先)?(?:别|不用|不要)(?:再)?(?:写|查|弄|做|办|处理|继续|找|搜)了|算了|取消"),
    "/model reset": r"(?:恢复|换回|切回|用回)默认模型",
}
_REQUEST = re.compile(r"^(?:请你?|麻烦你?)?(?:帮我|给我|替我)?")
# An argument must look like a short name, never a second instruction or quoted speech.
_UNCERTAIN = re.compile(
    r"如果|要是|假如|假设|是否|的话|能不能|是不是|不要|不用|不想|不能|别|说|告诉|然后|并|总结|分析|发给|整理|解释|翻译|同时|顺便|顺手|以及|另外|再|看看|给我|"
    r"帮我|提醒我|写一|可以|能否|怎么|怎样|什么|哪些|为何|为什么|吗|呢|么|一下|暂停|恢复|自动提交|"
    r"^(?:请|先|不|若|取消|修改|改一下|对方|能|能不能|把|给我)"
)
_NAME = r"[\u3400-\u9fffA-Za-z0-9_\- ]{2,24}?"
_WHICH = r"(?:那件事?|那一?个|这件事?|这个)"
_NOW = r"(?:现在|马上|立刻)就?(?:去)?(?:做|办|处理|查|跟进)(?:吧|一下)?"
_MODEL = re.compile(
    r"(?:(?:把|切换|换)?模型(?:换成|切到|改成|切换到|到|为)|"
    r"(?:切换到|切到|换用|改用|换成|用) *(?:模型|(?=gemini-|gpt-|claude-))) *([A-Za-z][\w.:-]{2,47})",
    re.ASCII | re.I,
)
_SEARCH = re.compile(
    rf"(?:(?:在|从)?案卷里?)?(?:搜索一下|搜索|搜一下|搜下|搜搜|搜)(?:案卷里?)? *({_NAME})|查一下 *([0-9]{{2,12}} *号)"
)


def _with_argument(text):
    host = r"([a-zA-Z0-9.-]+\.[a-zA-Z]+(?::[0-9]+)?)"
    if m := re.fullmatch(rf"(?:以后)?(?:取消|撤销|收回|不再允许|禁止|别再|不要再) *(?:自动)?(?:登录|授权|允许)? *(?:https://)?{host} *(?:的)?(?:登录)?(?:权限|授权|许可)?了?", text):
        return "/revoke-login " + m[1].lower()
    if m := re.fullmatch(rf"{host} *(?:以后)?(?:不再允许|不允许|别再|不要再)(?:自动)?登录了?", text):
        return "/revoke-login " + m[1].lower()
    if m := _MODEL.fullmatch(text):
        return "/model " + m[1]
    if m := _SEARCH.fullmatch(text):
        words = (m[1] or m[2]).strip()
        if words and not _UNCERTAIN.search(words):
            return "/search " + words
    if m := re.fullmatch(rf"({_NAME})(?:{_WHICH}|的)?先?(?:不用再?|不要再?|别再?|取消)(提醒|跟进|盯着?)了?", text):
        return _task("cancel", m[1], "remind" if m[2] == "提醒" else "work")
    if m := re.fullmatch(rf"取消掉?({_NAME})(?:{_WHICH}|的)?(提醒|跟进|任务|{_WHICH})", text):
        return _task("cancel", m[1], {"提醒": "remind", "跟进": "work"}.get(m[2], ""))
    if m := re.fullmatch(rf"({_NAME}){_WHICH}取消(?:了|吧|掉)?", text):
        return _task("cancel", m[1], "")
    if m := re.fullmatch(rf"({_NAME})(?:{_WHICH}|的跟进)?{_NOW}|{_NOW}({_NAME})(?:{_WHICH}|的跟进)", text):
        return _task("now", m[1] or m[2], "work")


def _task(action, words, kind):
    words = words.strip()
    if len(words) >= 2 and not words.isdigit() and not _UNCERTAIN.search(words):
        return TaskAction(action, words, kind)


def recognize(text):
    """Return a legacy command or a named task action, otherwise defer to conversation."""
    text = text.strip()
    if len(text) > (320 if "." in text else 48) or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9_.:/ \-]+[。！？!?]*", text):
        return None
    question = "?" in text or "？" in text
    body = _REQUEST.sub("", text.rstrip("。！？!?").strip()).strip()
    query = re.sub(r"^(?:看看|看一下|看下|查看|查一下|列一下|列出)", "", body)
    for command, pattern in _READ.items():
        if re.fullmatch(pattern, query):
            return command
    if m := re.fullmatch(r"(?:为什么|怎么|为何|为啥)(?:你)?(?:还|一直)?没(?:有)?(?:帮我|替我|自动)?催(?:办|促)? *(.{1,32}?)呢?", query):
        return "/auto-report " + m[1]
    if m := re.fullmatch(r"(.{1,30}?)(?:那件事)?(?:怎么|为什么|为何)(?:还)?没(?:有)?催(?:办)?呢?", query):
        return "/auto-report " + m[1]
    if re.fullmatch(r"(?:好|同意|可以)?(?:给我)?(?:看|看看|看一下|发来)(?:刚才的|这份|自动跟进的)?草稿", body):
        return "/auto-report draft"
    if question:
        return None
    for command, pattern in _WRITE.items():
        if re.fullmatch(pattern, body.removesuffix("吧")):
            return command
    return _with_argument(body)


def part_of_talk(text):
    """With nothing running these words continue the conversation, e.g. about a case or an offer."""
    return bool(re.fullmatch(r"(?:好了吗|好了没|好没|弄好了吗|快好了吗|进度|进展|进展怎么样|怎么样了|取消|算了)[。！？!?]*", text.strip()))


def quoted(msg):
    sender = msg.get("from") or {}
    chat = (msg.get("chat") or {}).get("id")
    if sender.get("is_bot") or str(sender.get("id", chat)) != str(chat):
        return True
    text = msg.get("text") or msg.get("caption") or ""
    if re.fullmatch(r'[“「『"].+[”」』"][。！？!?]*', text.strip(), re.S):
        return True
    if msg.get("quote") and not msg.get("reply_to_message"):
        return True
    if any(k.startswith("forward_") or k in ("via_bot", "sender_chat", "quoted", "automatic") and msg[k] for k in msg):
        return True
    return any(e.get("type") in {"blockquote", "expandable_blockquote", "code", "pre", "text_link"}
               for key in ("entities", "caption_entities") for e in msg.get(key, []))


def transcript(msg):
    voice = msg.get("voice") or {}
    value = (msg.get("voice_text") or msg.get("transcription") or msg.get("transcript")
             or voice.get("transcript") or voice.get("transcription"))
    return value.strip() if isinstance(value, str) else ""


def message_intent(msg):
    """Only allow standalone text or a single voice message with an available transcript."""
    if quoted(msg) or any(msg.get(k) for k in ("caption", "document", "photo", "audio", "video", "media_group_id",
                                              "animation", "sticker", "video_note", "contact", "location", "poll")):
        return None
    text = msg.get("text")
    voice = msg.get("voice")
    if voice:
        words = transcript(msg)
        if text and words and text != words:
            return None
        text = words
    return recognize(text) if isinstance(text, str) else None
