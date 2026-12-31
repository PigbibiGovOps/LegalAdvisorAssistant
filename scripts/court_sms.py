"""Name the sender, the document and the case of an official text message in plain words."""
import hashlib
import re

_COURT = re.compile(
    r"(?:^|[^一-龥]|收到|来自|关于|您在|你在|您有|您好|由)"
    r"([一-龥]{2,16}?(?:人民(?:法院|检察院)|(?:铁路运输|知识产权|海事|互联网|金融|军事|林区|农垦|矿区)(?:中级|第一|第二)?法院))"
)
_NOT_COURT = re.compile(r"向|要求|有关|相关|请|找|去|到|给|对|致|诉|告|让|把|被|与|和|及|或|的|不予|涉及|干预|同级|上级")
_SENDER = re.compile(r"【([一-龥]{2,20})】")
_NUMBER = re.compile(r"[（(〔\[](20\d\d)[）)〕\]]\s*([一-龥]{1,3}\d{0,6}[一-龥]{1,4}\d{1,7}号)")
_DOCUMENT = re.compile("判决书|裁定书|调解书|决定书|传票|开庭通知|补正通知|送达回证|电子送达|法院送达")
_PERIOD = re.compile(r"[一二三四五六七八九十百0-9]{1,3}个?(?:工作日|日|天)内(?:提交材料|补正|举证|上诉|缴费)")


def _court_name(text):
    raw = str(text or "")
    stripped = re.sub(r"^\s*【[^】]{2,24}】\s*", "", raw)
    for source in ((stripped, raw) if stripped != raw else (raw,)):
        for m in _COURT.finditer(source):
            name = m[1]
            if not _NOT_COURT.search(name):
                return name
    return None


_FWD_LINE_RE = re.compile(
    r"^\s*(?:短信转发(?:\s+标题[：:]\s*短信转发)?|标题[：:]\s*短信转发|"
    r"(?:链接|发件号码|发件人|发件时间|本机号码|开机时长|运营商|信号|卡槽|SIM\d?)\s*[：:].*|#SMS)\s*$",
    re.I,
)


def strip_forward_envelope(raw):
    lines = [
        ln.strip()
        for ln in str(raw or "").splitlines()
        if ln.strip() and not _FWD_LINE_RE.match(ln)
    ]
    text = " ".join(lines)
    text = re.sub(
        r"^(?:短信转发\s+)?(?:标题[：:]\s*短信转发\s+)?(?:链接[：:]\s*https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+\s*)?",
        "",
        text,
    )
    text = re.sub(r"\s+(?:发件号码|发件人|发件时间|本机号码)[：:].*$", "", text)
    return text.strip()


def details(text):
    """Taken from the whole message. The stored preview is cut after 120 characters."""
    cleaned = strip_forward_envelope(text) or str(text or "")
    court, sender, number = _court_name(cleaned), _SENDER.search(cleaned), _NUMBER.search(cleaned)
    found = dict(court=court, sms_sender=sender and sender[1],
                 docket=number and f"（{number[1]}）{number[2]}")
    return {key: value for key, value in found.items() if value}


def case_name(docket):
    """The parties and the cause as the court's own list or CaseStateStore shows them."""
    from case_state import CaseStateError, CaseStateStore
    store = CaseStateStore()
    variants = (docket, docket.replace("（", "(").replace("）", ")"))
    for number in variants:
        try:
            case = store.get("court-" + hashlib.sha1(number.encode()).hexdigest()[:10])
        except (CaseStateError, OSError, ValueError):
            continue
        title = str(case.get("title") or "").partition(number)[2].strip()
        if title:
            return title
    try:
        for case in store.iter_cases():
            raw_title = str(case.get("title") or "")
            for number in variants:
                if number in raw_title:
                    tail = raw_title.partition(number)[2].strip(" ·-—:：")
                    return tail or raw_title
    except Exception:
        pass
    return ""


_SMS_HEADER_RE = re.compile(r"^\s*【[^】]{1,24}】\s*")
_SMS_SALUTATION_RE = re.compile(r"^(?:尊敬的)?[\u4e00-\u9fff]{0,4}(?:先生/女士|先生|女士|同志|市民|您好|你好)[：:，,\s]*")


def _clean_sms_gist(raw):
    text = strip_forward_envelope(raw) or str(raw or "").strip()
    text = _SMS_HEADER_RE.sub("", text)
    text = _SMS_SALUTATION_RE.sub("", text)
    text = re.sub(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", "", text)
    text = re.sub(r"(?:工单|编号|单号|回执号?|查询码)[：:\s]*[A-Za-z0-9_-]{5,}", "", text)
    text = re.sub(r"[【】\[\]<>`_|｜]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ，,。；;：:！!？?")
    first_clause = re.split(r"[。！？!?]", text)[0].strip(" ，,；;：:")
    if len(first_clause) > 46:
        first_clause = first_clause[:45].rstrip(" ，,；;：:")
    return first_clause


def sentence(row, phrase, about):
    raw = row.get("summary") or row.get("preview") or ""
    who = phrase(row.get("court") or row.get("sms_sender"), "")
    case = phrase(case_name(row["docket"]), "") if row.get("docket") else ""
    which = f"，是“{case}”这件案子" if case else ""
    if period := _PERIOD.search(raw):
        return f"{who}发来短信{which}，要求{period[0]}。" if who else f"{about}，短信要求{period[0]}。"
    if document := _DOCUMENT.search(raw):
        name = document[0] if document[0] not in ("电子送达", "法院送达") else "文书"
        if "小程序" in raw or "数字法庭" in raw or "粤公正" in raw:
            return (f"{who}在小程序发来{name}" if who else f"小程序收到{name}提醒") + f"{which}，请把小程序里的文书导出发给我，我来算期限。"
        return (f"{who}发来{name}" if who else f"收到{name}的短信") + f"{which}，请把文书转给我，我来入卷算期限。"
    gist = phrase(_clean_sms_gist(raw), "")
    if gist and gist != who:
        return f"{who}发来短信{which}，内容是{gist}。" if who else f"{about}，短信提到{gist}。"
    return f"{who}发来短信{which}，提示有新通知，我已记录跟进。" if who else f"{about}，收到一条新通知，我已记录跟进。"
