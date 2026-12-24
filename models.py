from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class SetuArtwork:
    """Unified artwork representation across Setu upstream providers."""

    source: str
    url: str
    title: str = "未命名作品"
    author: str = "未知画师"
    pid: str = ""
    page: int = 0
    uid: str = ""
    r18: bool = False
    ai_type: int = 0
    width: int = 0
    height: int = 0
    tags: List[str] = field(default_factory=list)
    original_url: str = ""
    regular_url: str = ""
    small_url: str = ""
    ext: str = "jpg"

    def candidate_urls(self, quality: str = "regular") -> List[str]:
        tier = (quality or "regular").strip().lower()
        if tier == "original":
            order = (self.original_url, self.url, self.regular_url, self.small_url)
        elif tier == "small":
            order = (self.small_url, self.regular_url, self.url, self.original_url)
        else:
            order = (self.regular_url, self.url, self.original_url, self.small_url)
        out: List[str] = []
        for u in order:
            clean = (u or "").strip()
            if clean and clean not in out:
                out.append(clean)
        return out

    def dedup_key(self) -> str:
        if self.pid:
            return f"{self.source}:{self.pid}:{self.page}"
        return f"{self.source}:{self.url}"

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "pid": self.pid,
            "page": self.page,
            "title": self.title,
            "author": self.author,
            "r18": self.r18,
            "tags": self.tags[:8],
            "url": self.url,
        }


@dataclass
class DoujinshiWork:
    """Unified doujinshi/comic work payload ready for page download & packaging."""

    source: str
    work_id: str
    title: str
    page_urls: List[str] = field(default_factory=list)
    author: str = ""
    tags: List[str] = field(default_factory=list)
    cover_url: str = ""
    description: str = ""
    chapter_id: str = ""
    chapter_index: int = 1
    total_chapters: int = 1
    scramble_id: int = 0
    is_scrambled: bool = False
    chapters: List[Tuple[str, str]] = field(default_factory=list)
    r18: bool = True

    def total_pages(self) -> int:
        return len(self.page_urls)


@dataclass
class DoujinshiSearchItem:
    """Single item shown in /搜本子 visual search cards."""

    source: str
    work_id: str
    title: str
    author: str = ""
    category: str = ""
    cover_url: str = ""
    tags: List[str] = field(default_factory=list)
    pages: int = 0


@dataclass
class DoujinshiSearchBatch:
    """One upstream JM /search API page response with pagination metadata."""

    items: List[DoujinshiSearchItem]
    api_page: int = 1
    raw_count: int = 0
    total_hint: int = 0
    has_more_api: bool = False


@dataclass
class SessionPolicy:
    """Per-session governance policy persisted in SQLite."""

    session_id: str
    enabled: bool = True
    rating_mode: str = "sfw"  # sfw | mix | r18
    allow_setu: bool = True
    allow_doujinshi: bool = True
    r18_docx_override: Optional[bool] = None
    delivery_mode_override: Optional[str] = None  # auto | direct | forward
    image_quality_override: Optional[str] = None  # None=inherit | original | regular | small
    auto_revoke_override: Optional[bool] = None  # None=inherit | True=force on | False=force off
    auto_revoke_delay_override: Optional[int] = None
    note: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "enabled": self.enabled,
            "rating_mode": self.rating_mode,
            "allow_setu": self.allow_setu,
            "allow_doujinshi": self.allow_doujinshi,
            "r18_docx_override": self.r18_docx_override,
            "delivery_mode_override": self.delivery_mode_override,
            "image_quality_override": self.image_quality_override,
            "auto_revoke_override": self.auto_revoke_override,
            "auto_revoke_delay_override": self.auto_revoke_delay_override,
            "note": self.note,
            "updated_at": self.updated_at,
        }


@dataclass
class RevokeTask:
    """Persistent auto-revoke task stored in SQLite for restart recovery."""

    task_id: int
    platform: str
    session_id: str
    group_id: str
    user_id: str
    message_id: str
    target_type: str  # setu | doujinshi
    execute_at: float
    attempts: int = 0
    created_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "platform": self.platform,
            "session_id": self.session_id,
            "group_id": self.group_id,
            "user_id": self.user_id,
            "message_id": self.message_id,
            "target_type": self.target_type,
            "execute_at": self.execute_at,
            "attempts": self.attempts,
            "created_at": self.created_at,
        }


@dataclass
class CustomSetuApi:
    """User-defined generic JSON Setu API specification."""

    name: str
    url: str
    method: str = "GET"
    enabled: bool = True
    list_path: str = "data"
    url_field: str = "urls.original|urls.regular|url"
    title_field: str = "title"
    author_field: str = "author"
    pid_field: str = "pid"
    tags_field: str = "tags"
    r18_field: str = "r18"
    tag_param: str = "tag"
    num_param: str = "num"
    r18_param: str = "r18"
    headers: Dict[str, str] = field(default_factory=dict)
    extra_params: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Optional["CustomSetuApi"]:
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not name or not url:
            return None
        headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
        extra = raw.get("extra_params") if isinstance(raw.get("extra_params"), dict) else {}
        return cls(
            name=name,
            url=url,
            method=str(raw.get("method") or "GET").upper(),
            enabled=bool(raw.get("enabled", True)),
            list_path=str(raw.get("list_path", "data")),
            url_field=str(raw.get("url_field") or "urls.original|urls.regular|url"),
            title_field=str(raw.get("title_field") or "title"),
            author_field=str(raw.get("author_field") or "author"),
            pid_field=str(raw.get("pid_field") or "pid"),
            tags_field=str(raw.get("tags_field") or "tags"),
            r18_field=str(raw.get("r18_field") or "r18"),
            tag_param=str(raw.get("tag_param") or "tag"),
            num_param=str(raw.get("num_param") or "num"),
            r18_param=str(raw.get("r18_param") or "r18"),
            headers={str(k): str(v) for k, v in headers.items()},
            extra_params=dict(extra),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "method": self.method,
            "enabled": self.enabled,
            "list_path": self.list_path,
            "url_field": self.url_field,
            "title_field": self.title_field,
            "author_field": self.author_field,
            "pid_field": self.pid_field,
            "tags_field": self.tags_field,
            "r18_field": self.r18_field,
            "tag_param": self.tag_param,
            "num_param": self.num_param,
            "r18_param": self.r18_param,
            "headers": dict(self.headers),
            "extra_params": dict(self.extra_params),
        }


@dataclass
class CustomDoujinshiApi:
    """User-defined generic JSON Doujinshi API specification."""

    name: str
    url: str
    method: str = "GET"
    enabled: bool = True
    title_field: str = "title|name"
    pages_field: str = "pages|images|urls"
    author_field: str = "author|artist"
    tags_field: str = "tags"
    id_field: str = "id|gid"
    cover_field: str = "cover|thumbnail"
    tag_param: str = "tag"
    headers: Dict[str, str] = field(default_factory=dict)
    extra_params: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Optional["CustomDoujinshiApi"]:
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not name or not url:
            return None
        headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
        extra = raw.get("extra_params") if isinstance(raw.get("extra_params"), dict) else {}
        return cls(
            name=name,
            url=url,
            method=str(raw.get("method") or "GET").upper(),
            enabled=bool(raw.get("enabled", True)),
            title_field=str(raw.get("title_field") or "title|name"),
            pages_field=str(raw.get("pages_field") or "pages|images|urls"),
            author_field=str(raw.get("author_field") or "author|artist"),
            tags_field=str(raw.get("tags_field") or "tags"),
            id_field=str(raw.get("id_field") or "id|gid"),
            cover_field=str(raw.get("cover_field") or "cover|thumbnail"),
            tag_param=str(raw.get("tag_param") or "tag"),
            headers={str(k): str(v) for k, v in headers.items()},
            extra_params=dict(extra),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "method": self.method,
            "enabled": self.enabled,
            "title_field": self.title_field,
            "pages_field": self.pages_field,
            "author_field": self.author_field,
            "tags_field": self.tags_field,
            "id_field": self.id_field,
            "cover_field": self.cover_field,
            "tag_param": self.tag_param,
            "headers": dict(self.headers),
            "extra_params": dict(self.extra_params),
        }


@dataclass
class SourceHealth:
    """Live runtime metrics and cooldown state for an upstream endpoint."""

    name: str
    kind: str  # setu | doujinshi | jm_domain
    ok_count: int = 0
    fail_count: int = 0
    consecutive_fails: int = 0
    last_error: str = ""
    last_latency_ms: int = 0
    cooldown_until: float = 0.0
    last_checked_at: float = 0.0

    def is_cooling_down(self, now: float) -> bool:
        return self.cooldown_until > now

    def to_dict(self, now: float) -> Dict[str, Any]:
        remaining = max(0, int(round(self.cooldown_until - now)))
        return {
            "name": self.name,
            "kind": self.kind,
            "ok_count": self.ok_count,
            "fail_count": self.fail_count,
            "consecutive_fails": self.consecutive_fails,
            "last_error": self.last_error,
            "last_latency_ms": self.last_latency_ms,
            "cooling_down": remaining > 0,
            "cooldown_remaining_sec": remaining,
            "last_checked_at": self.last_checked_at,
        }
