"""Locate statutory references, local aliases, quotations and case numbers."""
from dataclasses import dataclass
import re
import unicodedata

from law_source import ALIASES, ARTICLE, NUM, VERSION, article_key, normalize_title, number

TITLE = r"《(?:[^《》\n]|《[^《》\n]+》)+》"
CASE = r"[〔(]\s*\d{4}\s*[〕)]\s*[\w\s]{0,40}?\d+\s*号"
TOKEN = rf"(?P<case>{CASE})|(?P<title>{TITLE})|(?P<same>该法|本法|同法)"
DEFINITION = re.compile(r"\s*\(\s*以下简?称\s*《([^《》]+)》\s*\)")
SUFFIX = re.compile(r"\s*" + VERSION)
PREFIX = re.compile(r"(\d{4})年?(?:修订|修正|版)?的?\s*$")
SPACE = re.compile(r"\s*")
CONTINUATION = re.compile(rf"(?:第\s*({NUM})\s*款)?(?:\s*第?\s*(?:\(\s*({NUM})\s*\)|({NUM}))\s*项)?")
REFERENCE = re.compile(ARTICLE + r"\s*" + CONTINUATION.pattern)
NEXT = re.compile(r"\s*(?:、|,|以及|及|和|与)\s*")
AFTER = re.compile(r'\s*(?:的?\s*(?:明确|具体)?(?:规定|载明|指出|要求|写明|原文|为)(?:如下|为)?)?\s*[:,]?\s*“([^”]*)”')
BEFORE = re.compile(r'“([^”]*)”\s*[,。]?\s*\(?\s*(?:见|引自|出自|依据)?\s*$')


@dataclass(frozen=True)
class Citation:
    label: str
    title: str = ""
    article: str = ""
    paragraph: int | None = None
    item: int | None = None
    quote: str | None = None
    year: str = ""


def _optional(token):
    return number(token) if token else None


_MEMBER = rf"(?:\(\s*{NUM}\s*\)|{NUM})"
_GROUP = re.compile(rf"第\s*({_MEMBER}(?:\s*[,、]\s*第?\s*{_MEMBER})+)\s*([条款项])")
_RANGE = re.compile(rf"第\s*({_MEMBER})\s*([条款项]?)\s*(?:至|到|[-~—])\s*第?\s*({_MEMBER})\s*([条款项])")
_CHAIN = re.compile(r"[\d零〇一二两三四五六七八九十百千第条款项之至到、,及和与以及()~—\s-]+")


def _expand_range(match):
    start, end = [number(x.strip("() ")) for x in (match[1], match[3])]
    if (match[2] and match[2] != match[4]) or not 0 <= end - start <= 2000:
        return match[0]
    return "、".join(f"第{i}{match[4]}" for i in range(start, end + 1))


def unsupported_range(text):
    """Avoid silently reporting only the first article of an ambiguous or unbounded range."""
    normalized = unicodedata.normalize("NFKC", text)
    return any(_expand_range(m) == m[0] for m in _RANGE.finditer(normalized))


def _expand_chain(line, pos):
    chain = _CHAIN.match(line, pos)
    if not chain:
        return line

    def expand(match):
        return "、".join(f"第{x}{match[2]}" for x in re.findall(NUM, match[1]))

    expanded = _RANGE.sub(_expand_range, chain[0])
    expanded = _GROUP.sub(expand, expanded)
    return line[:pos] + expanded + line[chain.end():]


def _references(line, start, pos, title, year):
    line = _expand_chain(line, pos)
    first = True
    while True:
        ref = REFERENCE.match(line, pos)
        if ref:
            article = article_key(ref[1], ref[2])
            paragraph, item = _optional(ref[3]), _optional(ref[4] or ref[5])
            suffix = re.sub(r"\s+", "", ref[0]).replace("(", "（").replace(")", "）")
            label = f"《{title}》{suffix}"
        elif not first:
            ref = CONTINUATION.match(line, pos)
            if not ref[0]:
                return
            paragraph = number(ref[1]) if ref[1] else paragraph
            item = _optional(ref[2] or ref[3])
            main, _, extra = article.partition("之")
            label = f"《{title}》第{main}条" + ("之" + extra if extra else "")
            if paragraph:
                label += f"第{paragraph}款"
            if item:
                label += f"第（{item}）项"
        else:
            return
        quoted = AFTER.match(line, ref.end())
        if not quoted and first:
            quoted = BEFORE.search(line, 0, start)
        yield Citation(label, title, article, paragraph, item, quoted[1] if quoted else None, year)
        sep = NEXT.match(line, ref.end())
        if not sep:
            return
        pos = sep.end()
        first = False


def _named_law(line, match, aliases):
    name = match["title"][1:-1] if match["title"] else match["short"]
    pos = match.end()
    version = SUFFIX.match(line, pos)
    if version:
        pos = version.end()
    else:
        version = re.search(VERSION + "$", name) or PREFIX.search(line, 0, match.start())
    year = version[1] if version else ""
    name = re.sub(VERSION + "$", "", name).strip()
    title, prior_year = aliases.get(name, (name, ""))
    definition = DEFINITION.match(line, pos)
    if definition:
        aliases[definition[1].strip()] = (title, year or prior_year)
        pos = definition.end()
    return title, year or prior_year, pos


def _tokens(aliases):
    names = sorted(set(ALIASES).union(aliases), key=len, reverse=True)
    short = "|".join(map(re.escape, names))
    return re.compile(TOKEN + rf"|(?P<short>{short})(?=\s*第)")


def _paragraph(line, aliases):
    current = None
    pos = 0
    tokens = _tokens(aliases)
    while match := tokens.search(line, pos):
        pos = match.end()
        if match["case"]:
            yield Citation(match[0])
            continue
        if not match["same"]:
            title, year, pos = _named_law(line, match, aliases)
            if pos > match.end():
                tokens = _tokens(aliases)
            current = title, year
        if current:
            pos = SPACE.match(line, pos).end()
            yield from _references(line, match.start(), pos, *current)


# Repair only soft wraps inside bounded citation syntax, never a blank line.
_WRAPPED = re.compile(r"《[^《》]{1,120}》|“[^”]{1,2000}”|第[零〇一二两三四五六七八九十百千\d\s()]{1,32}[条款项]")
_JOIN = re.compile(
    r"(?:》|条|款|项|、|规定(?:如下)?|载明|指出|要求|写明|原文|”|该法|本法|同法)[ \t]*:?[ \t]*\n[ \t]*"
    r"(?=第|之|规定|“|[(:、]|《)"
)


def _unwrap(block):
    def compact(match):
        return re.sub(r"[ \t]*\n[ \t]*", "", match[0])
    block = _WRAPPED.sub(compact, block)
    return _JOIN.sub(compact, block)


def find_citations(text):
    aliases = {}
    normalized = unicodedata.normalize("NFKC", text).replace("〈", "《").replace("〉", "》")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n[ \t]*\n", normalized):
        for line in _unwrap(block).splitlines():
            yield from _paragraph(line, aliases)


def lookup_citation(title, article):
    value = unicodedata.normalize("NFKC", article).strip()
    if re.fullmatch(rf"{NUM}(?:之{NUM})?", value):
        main, separator, extra = value.partition("之")
        value = f"第{main}条{separator}{extra}"
    if not REFERENCE.fullmatch(value):
        raise ValueError("请填写条号，如 38 或 第三十八条第一款第（二）项")
    name = unicodedata.normalize("NFKC", title).strip()
    version = re.search(VERSION + r"》?$", name)
    return next(_references(value, 0, 0, normalize_title(name), version[1] if version else ""))


def normalized_words(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text)
                   if not c.isspace() and not unicodedata.category(c).startswith("P"))
