from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Unbypassable safety baseline: strictly rejects CSAM, minors, bestiality, necrophilia,
# non-consensual sexual violence, and illegal gore terms across EN/ZH/JA.
HARD_BLOCKED_TERMS: frozenset[str] = frozenset(
    {
        "csam",
        "cp",
        "childporn",
        "child_porn",
        "underage",
        "minor",
        "toddler",
        "toddlercon",
        "infant",
        "baby",
        "loli",
        "shota",
        "lolicon",
        "shotacon",
        "cub",
        "bestiality",
        "zoophilia",
        "necrophilia",
        "snuff",
        "rape",
        "noncon",
        "non-con",
        "incest_child",
        "未成年",
        "幼女",
        "幼童",
        "儿童",
        "男童",
        "女童",
        "萝莉",
        "正太",
        "炼铜",
        "恋童",
        "兽交",
        "尸奸",
        "强奸",
        "迷奸",
        "ロリ",
        "ショタ",
        "幼女",
        "児童",
        "獣姦",
        "屍姦",
        "強姦",
    }
)

_COMMAND_PREFIXES = ("/", "!", "！", "\\", ".", "。")
_TAG_SPLIT_RE = re.compile(r"[\s,，、;；|]+")
_FILENAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE_RE = re.compile(r"\s+")

_CHINESE_NUMERALS: Dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "几": 3,
}

_NL_SETU_RE = re.compile(
    r"^(?:给我|帮我|请)?来"
    r"(?:(?:点|一点|些)|(?P<num>[一二两三四五六七八九十几\d]+)\s*(?:[张份个幅波])?)?"
    r"\s*(?P<tags>.{0,48}?)\s*"
    r"(?:色图|涩图|瑟图|setu|SETU)"
    r"(?:\s*(?P<rating>r18|R18|nsfw|NSFW|sfw|SFW))?"
    r"[！!。.~～\s]*$"
)

_NL_DOUJINSHI_RE = re.compile(
    r"^(?:给我|帮我|请)?来"
    r"(?:点|一点|一本|一份|[一1]\s*[本份个]?|[本份])?"
    r"\s*(?P<tags>.{0,48}?)\s*"
    r"(?:本子|同人志|doujinshi|DOUJINSHI)"
    r"[！!。.~～\s]*$"
)

_NL_JM_RE = re.compile(
    r"^(?:看本子|来本|查车牌|下载本子)\s*(?:jm|JM)?(?P<aid>\d{4,9})(?:\s+(?P<ch>\d{1,3}))?[！!。.~～\s]*$"
)

_COUNT_TOKEN_RE = re.compile(r"^(?:(?P<digit>-?\d+)|(?P<zh>[一二两三四五六七八九十几]))(?:[张份个幅波])?$")
_SEARCH_PAGE_EXPLICIT_RE = re.compile(r"^(?:第\s*(?P<zh_p>\d{1,3})\s*页|[pP]\s*(?P<en_p>\d{1,3}))$")
_SEARCH_CANCEL_WORDS = frozenset({"取消", "退出", "关闭", "cancel", "exit", "q"})
_SEARCH_NEXT_WORDS = frozenset({"下一页", "下页", "翻页", "next", "n", ">"})
_SEARCH_PREV_WORDS = frozenset({"上一页", "上页", "prev", "previous", "p", "<"})


@dataclass
class ParsedSetuQuery:
    count: int = 1
    tags: List[str] = field(default_factory=list)
    requested_rating: Optional[str] = None  # "r18" | "sfw" | None
    requested_quality: Optional[str] = None  # "original" | "regular" | "small" | None
    exclude_ai: Optional[bool] = None
    error: str = ""


@dataclass
class ParsedDoujinshiQuery:
    tags: List[str] = field(default_factory=list)
    format_override: Optional[str] = None  # "pdf" | "zip" | None
    error: str = ""


@dataclass
class ParsedJmQuery:
    work_id: str = ""
    chapter_index: int = 1
    format_override: Optional[str] = None
    error: str = ""


@dataclass
class ParsedSearchQuery:
    keyword: str = ""
    page: int = 1
    error: str = ""


@dataclass
class SearchPageAction:
    kind: str  # "pick" | "next" | "prev" | "goto" | "cancel"
    target_page: int = 0


@dataclass
class NaturalLanguageIntent:
    kind: str  # "setu" | "doujinshi" | "jm"
    body: str


def command_body(message_text: str) -> str:
    """Extract argument body after command trigger using split(maxsplit=1)."""
    text = (message_text or "").strip()
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def split_raw_tags(raw: str) -> List[str]:
    if not raw:
        return []
    tokens = [tok.strip() for tok in _TAG_SPLIT_RE.split(raw.strip()) if tok.strip()]
    return tokens


def normalize_tag(tag: str) -> str:
    return re.sub(r"\s+", " ", (tag or "").strip()).lower()


def expand_tags(tags: Sequence[str], aliases: Dict[str, str]) -> List[str]:
    """Expand aliases and deduplicate tags while preserving order."""
    lower_aliases = {k.strip().lower(): v.strip() for k, v in aliases.items() if k.strip() and v.strip()}
    out: List[str] = []
    seen = set()
    for raw in tags:
        clean = raw.strip()
        if not clean:
            continue
        mapped = lower_aliases.get(clean.lower(), clean)
        key = mapped.lower()
        if key not in seen:
            seen.add(key)
            out.append(mapped)
    return out


def find_blocked_term(
    texts: Iterable[str],
    custom_blocked: Sequence[str] = (),
) -> Optional[str]:
    """Return the first matched forbidden or custom-blocked term, or None."""
    blocked_custom = {normalize_tag(t) for t in custom_blocked if normalize_tag(t)}
    for item in texts:
        norm = normalize_tag(item)
        if not norm:
            continue
        compact = re.sub(r"[\s_\-]+", "", norm)
        # Check exact & substring matches for unbypassable terms
        for term in HARD_BLOCKED_TERMS:
            if len(term) <= 2 and term.isascii():
                # Short ASCII tokens like 'cp' match only as whole word/tag
                if norm == term or re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", norm):
                    return term
            elif term in norm or term in compact:
                return term
        # Check custom blocked terms
        for term in blocked_custom:
            if len(term) <= 2 and term.isascii():
                if norm == term:
                    return term
            elif term in norm:
                return term
    return None


def is_content_safe(
    title: str,
    tags: Sequence[str],
    custom_blocked: Sequence[str] = (),
    description: str = "",
) -> Tuple[bool, Optional[str]]:
    fields = [title or "", description or "", *(tags or ())]
    hit = find_blocked_term(fields, custom_blocked=custom_blocked)
    return (hit is None, hit)


def _parse_count_token(token: str) -> Optional[int]:
    m = _COUNT_TOKEN_RE.match(token.strip())
    if not m:
        return None
    if m.group("digit") is not None:
        return int(m.group("digit"))
    return _CHINESE_NUMERALS.get(m.group("zh"))


def parse_setu_args(body: str, max_count: int = 5) -> ParsedSetuQuery:
    """Parse `/色图 [数量] [标签...] [r18|sfw]` arguments strictly."""
    result = ParsedSetuQuery()
    raw = (body or "").strip()
    if not raw:
        return result

    tokens = split_raw_tags(raw)
    count_set = False
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        if low in {"r18", "nsfw", "18+", "里"}:
            result.requested_rating = "r18"
            continue
        if low in {"sfw", "全年龄", "安全"}:
            result.requested_rating = "sfw"
            continue
        if low in {"原图", "orig", "original", "超清", "无损"}:
            result.requested_quality = "original"
            continue
        if low in {"高清", "标清", "regular", "hd", "标准"}:
            result.requested_quality = "regular"
            continue
        if low in {"省流", "缩略", "低清", "small", "low", "thumb"}:
            result.requested_quality = "small"
            continue
        if low in {"-ai", "--no-ai", "去ai", "非ai", "noai"}:
            result.exclude_ai = True
            continue
        if low in {"+ai", "--allow-ai", "含ai", "allowai"}:
            result.exclude_ai = False
            continue
        if not count_set:
            parsed_num = _parse_count_token(tok)
            if parsed_num is not None:
                if parsed_num < 1:
                    result.error = f"请求张数必须 ≥ 1（收到：{parsed_num}）。"
                    return result
                if parsed_num > max_count:
                    result.error = f"单次最多请求 {max_count} 张色图（收到：{parsed_num}）。"
                    return result
                result.count = parsed_num
                count_set = True
                continue
        # Handle glued trailing r18 like "白丝r18" or "2白丝r18"
        if low.endswith("r18") and len(tok) > 3:
            result.requested_rating = "r18"
            tok = tok[:-3].strip()
            low = tok.lower()
            if not tok:
                continue
        # Handle glued leading count like "3白丝" on first token
        if idx == 0 and not count_set:
            lead = re.match(r"^(\d+)[张份个幅波]?(.+)$", tok)
            if lead:
                num = int(lead.group(1))
                if num < 1 or num > max_count:
                    result.error = f"单次请求张数需在 1~{max_count} 之间（收到：{num}）。"
                    return result
                result.count = num
                count_set = True
                rest = lead.group(2).strip()
                if rest:
                    result.tags.append(rest)
                continue
        result.tags.append(tok)

    return result


def parse_doujinshi_args(body: str) -> ParsedDoujinshiQuery:
    result = ParsedDoujinshiQuery()
    raw = (body or "").strip()
    if not raw:
        return result
    for tok in split_raw_tags(raw):
        low = tok.lower()
        if low in {"--pdf", "格式:pdf", "pdf"} and len(result.tags) > 0:
            result.format_override = "pdf"
            continue
        if low in {"--zip", "格式:zip", "zip"}:
            result.format_override = "zip"
            continue
        if low in {"--pdf", "格式:pdf"}:
            result.format_override = "pdf"
            continue
        result.tags.append(tok)
    return result


def parse_jm_args(body: str) -> ParsedJmQuery:
    result = ParsedJmQuery()
    raw = (body or "").strip()
    if not raw:
        result.error = "请提供 JM 车牌号，例如：/jm 422866 或 /jm 422866 2"
        return result

    tokens = split_raw_tags(raw)
    for tok in tokens:
        low = tok.lower()
        if low in {"--pdf", "pdf"}:
            result.format_override = "pdf"
            continue
        if low in {"--zip", "zip"}:
            result.format_override = "zip"
            continue
        cleaned = re.sub(r"^(?:jm|JM)", "", tok)
        if not result.work_id:
            if cleaned.isdigit() and 3 <= len(cleaned) <= 10:
                result.work_id = cleaned
                continue
            result.error = f"无效的 JM 车牌号：{tok}（应为纯数字 ID，如 422866）。"
            return result
        if cleaned.isdigit():
            ch = int(cleaned)
            if ch < 1 or ch > 999:
                result.error = f"无效的章节序号：{tok}（需在 1~999 之间）。"
                return result
            result.chapter_index = ch
            continue
        result.error = f"无法识别的参数：{tok}。用法：/jm <车牌号> [章节序号] [pdf|zip]"
        return result

    if not result.work_id:
        result.error = "请提供 JM 车牌号，例如：/jm 422866"
    return result


def parse_search_doujinshi_args(body: str) -> ParsedSearchQuery:
    """Parse `/搜本子 <关键词> [页码|pN|第N页]` while preserving single-token numeric keywords (e.g. `2024`)."""
    result = ParsedSearchQuery()
    raw = (body or "").strip()
    if not raw:
        result.error = "请输入搜索关键词，例如：/搜本子 碧蓝档案 或 /搜本子 碧蓝档案 2"
        return result

    tokens = raw.split()
    if len(tokens) >= 2:
        last = tokens[-1].strip()
        m_exp = _SEARCH_PAGE_EXPLICIT_RE.match(last)
        if m_exp:
            page_val = int(m_exp.group("zh_p") or m_exp.group("en_p"))
            if page_val < 1 or page_val > 99:
                result.error = f"无效的页码：{last}（需在 1~99 之间）。"
                return result
            result.page = page_val
            tokens = tokens[:-1]
        elif last.isdigit():
            page_val = int(last)
            if page_val == 0:
                result.error = "页码需从 1 开始（范围 1~99）。"
                return result
            if 1 <= page_val <= 99:
                result.page = page_val
                tokens = tokens[:-1]
            # Numbers >= 100 (e.g. years like "2024") stay part of the search keyword.

    result.keyword = " ".join(tokens).strip()
    if not result.keyword:
        result.error = "请输入搜索关键词，例如：/搜本子 碧蓝档案 或 /搜本子 碧蓝档案 2"
    return result


def parse_search_session_reply(text: str) -> Optional[SearchPageAction]:
    """Parse interactive replies to an active `/搜本子` pick card."""
    raw = (text or "").strip()
    if not raw or raw.startswith(_COMMAND_PREFIXES):
        return None
    low = raw.lower()
    if low in _SEARCH_CANCEL_WORDS:
        return SearchPageAction(kind="cancel")
    if low in _SEARCH_NEXT_WORDS:
        return SearchPageAction(kind="next")
    if low in _SEARCH_PREV_WORDS:
        return SearchPageAction(kind="prev")
    m_exp = _SEARCH_PAGE_EXPLICIT_RE.match(raw)
    if m_exp:
        page_val = int(m_exp.group("zh_p") or m_exp.group("en_p"))
        return SearchPageAction(kind="goto", target_page=page_val)
    if raw.isdigit():
        return SearchPageAction(kind="pick", target_page=int(raw))
    return None


def parse_natural_language(message: str) -> Optional[NaturalLanguageIntent]:
    """Match anchored Chinese natural-language requests while skipping all command prefixes."""
    text = (message or "").strip()
    if not text or text.startswith(_COMMAND_PREFIXES):
        return None
    if len(text) > 80:
        return None

    m_jm = _NL_JM_RE.match(text)
    if m_jm:
        aid = m_jm.group("aid")
        ch = m_jm.group("ch")
        body = f"{aid} {ch}" if ch else aid
        return NaturalLanguageIntent(kind="jm", body=body)

    m_setu = _NL_SETU_RE.match(text)
    if m_setu:
        parts: List[str] = []
        if m_setu.group("num"):
            parts.append(m_setu.group("num"))
        if m_setu.group("tags") and m_setu.group("tags").strip():
            parts.append(m_setu.group("tags").strip())
        if m_setu.group("rating"):
            parts.append(m_setu.group("rating"))
        return NaturalLanguageIntent(kind="setu", body=" ".join(parts).strip())

    m_dj = _NL_DOUJINSHI_RE.match(text)
    if m_dj:
        tags = (m_dj.group("tags") or "").strip()
        return NaturalLanguageIntent(kind="doujinshi", body=tags)

    return None


def sanitize_filename(name: str, fallback: str = "doujinshi", max_len: int = 72) -> str:
    """Sanitize title into a cross-platform safe file stem (no path traversal)."""
    cleaned = _FILENAME_BAD_RE.sub("_", (name or "").strip())
    cleaned = cleaned.replace("..", "_")
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned or fallback
