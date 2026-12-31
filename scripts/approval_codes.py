"""Owner confirmation codes and unit identifiers."""
import re
import secrets
from typing import Any

CARD_SECONDS = 86400  # How long the owner may answer a card. Changed content cancels it earlier.
APPROVED_SECONDS = 3600  # An approval that was given is for now, not for the rest of the day.

_WEAK_4DIGIT_CODES = {
    "0000", "1111", "2222", "3333", "4444", "5555", "6666", "7777", "8888", "9999",
    "1234", "2345", "3456", "4567", "5678", "6789", "9876", "8765", "7654", "6543", "5432", "4321",
}


def batch_sort_key(record: dict[str, Any]) -> tuple[int, str]:
    """Deterministic chronological sort key preserving sub-second creation order within a batch."""
    ts_ns = record.get("created_at_ns")
    if isinstance(ts_ns, int) and ts_ns > 0:
        return (ts_ns, str(record.get("approval_id") or ""))
    return (int(record.get("created_at") or 0) * 1_000_000_000, str(record.get("approval_id") or ""))


def _normalize_batch_id(raw: Any) -> str:
    """Normalize an optional batch identifier used to share one 4-digit confirm_code across related items."""
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "-", str(raw or "").strip()).strip("-")
    return cleaned[:64]


def _is_year(number: int) -> bool:
    return 1900 <= number <= 2099


def _generate_4digit_code(existing: set[str] | None = None) -> str:
    """Generate a random 4-digit numeric confirmation code avoiding weak patterns and active collisions."""
    used = existing or set()
    for _ in range(64):
        number = secrets.randbelow(9000) + 1000
        if _is_year(number) or number % 100 == 0:
            continue
        code = str(number)
        if code not in _WEAK_4DIGIT_CODES and code not in used:
            return code
    raise ApprovalError("暂时无法分配确认码，请稍后再试")


class ApprovalError(RuntimeError):
    """Raised when an approval transition or commit gate check fails."""


def confirmation_code(record: str | dict[str, Any]) -> str:
    if not isinstance(record, dict):
        return ""
    code = str(record.get("confirm_code") or "")
    if code in _WEAK_4DIGIT_CODES or code == str(record.get("approval_id") or "")[-4:]:
        return ""
    return code if re.fullmatch(r"[0-9]{4}", code) else ""


# Accept punctuation around an entire owner reply; never match an arbitrary number in prose.
BARE_CODE = re.compile(r'[「“"（(【\s]*([0-9]{4})[」”"）)】。.!！,，、?？；;\s]*')
_VERB = r"(?:确认(?:提交|发送)?|批准(?:提交)?|取消(?:提交|发送)?|暂缓(?:取消)?|作废|不发了|先不发|不用发了|算了)"
_PREFIX = rf"(?:确认码|验证码|{_VERB})(?:是|为)?[ \t:：#「“]*(?:[0-9]{{1,3}}[ \t]+)?"
# Dates, monetary amounts, identifiers and phone-number segments can follow the same verbs.
_TIED_CODE = re.compile(
    rf"(?P<prefix>{_PREFIX})(?P<after>[0-9]{{4}})(?!\d|[.,/－-]\d|[A-Za-z_]|[ \t]*(?:[年月日元圆块号万千百%％]|民初|民终|行初|行终|执字|刑初|刑终))"
    rf"|(?P<lead>(?:^|[，,。！!；;\n]|(?:我用|请用|回复|输入))[ \t]*)(?P<before>[0-9]{{4}})(?=[ \t]*{_VERB})"
)


def mask_codes(text: str, records: list[dict[str, Any]], *, bare: bool = True) -> str:
    codes = {confirmation_code(record) for record in records} - {""}
    if not codes:
        return text
    reply = BARE_CODE.fullmatch(text.strip())
    if bare and reply and reply[1] in codes:
        return text.replace(reply[1], "[确认码]", 1)

    def redact(match: re.Match) -> str:
        code = match["after"] or match["before"]
        if code not in codes:
            return match[0]
        return (match["prefix"] or match["lead"] or "") + "[确认码]"

    return _TIED_CODE.sub(redact, text)

def unmatched_year(text, pending):
    bare = BARE_CODE.fullmatch(text.strip())
    if not bare or not _is_year(int(bare[1])):
        return False
    return all(bare[1] not in (confirmation_code(rec), rec["approval_id"][-4:], *rec.get("retired_codes", []))
               for rec in pending)
