from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from astrbot.api import logger

from .models import CustomDoujinshiApi, CustomSetuApi

PLUGIN_ID = "astrbot_plugin_setu_box"
PLUGIN_DISPLAY_NAME = "涩图本子盒子"
PLUGIN_VERSION = "v1.0.14"
DEFAULT_ATRI_API_URL = "https://api.atri.rodeo/v1/doujinshi/random"

DEFAULT_TAG_ALIASES: Dict[str, str] = {
    "ba": "碧蓝档案",
    "档案": "碧蓝档案",
    "原神": "Genshin Impact",
    "星铁": "崩坏：星穹铁道",
    "方舟": "明日方舟",
    "白丝": "白ストッキング",
    "黑丝": "黒ストッキング",
    "兽耳": "獣耳",
    "猫娘": "猫耳",
    "女仆": "メイド",
}

DEFAULT_JM_DOMAINS: List[str] = [
    "www.cdnbtd.net",
    "www.cdnutc.cc",
    "www.cdngwc.net",
    "www.cdngwc.club",
    "www.cdnbtd.me",
]

VALID_RATING_MODES = ("sfw", "mix", "r18")
VALID_ACCESS_MODES = ("blacklist", "whitelist")
VALID_SETU_API_TYPES = ("all", "lolicon", "sexnyan", "custom")
VALID_DELIVERY_MODES = ("auto", "direct", "forward")
VALID_IMAGE_QUALITIES = ("original", "regular", "small")
VALID_DOUJINSHI_SOURCES = ("auto", "atri", "jm", "custom")
VALID_DOUJINSHI_FORMATS = ("pdf", "zip")
VALID_ONEBOT_FILE_TRANSPORTS = ("auto", "stream", "local", "base64")


def _as_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in {"true", "1", "yes", "on"}:
            return True
        if val in {"false", "0", "no", "off"}:
            return False
    return default


def _as_int(raw: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def normalize_doujinshi_max_pages(raw: Any, default: int = 100) -> int:
    """Normalize doujinshi_max_pages: 0 means unlimited; positive integers clamped to [5, 1000]."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    if val <= 0:
        return 0
    return max(5, min(1000, val))


def _as_choice(raw: Any, default: str, choices: tuple[str, ...]) -> str:
    val = str(raw or "").strip().lower()
    return val if val in choices else default


def _as_str_list(raw: Any, default: Optional[List[str]] = None) -> List[str]:
    if raw is None:
        return list(default or [])
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("，", ",").split(",")]
        return [p for p in parts if p]
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return list(default or [])


def _parse_json_dict(raw: Any, field_name: str, fallback: Dict[str, str]) -> Dict[str, str]:
    if isinstance(raw, dict):
        return {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}
    text = str(raw or "").strip()
    if not text:
        return dict(fallback)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 配置项 {field_name} JSON 解析失败，使用默认值: {exc}")
        return dict(fallback)
    if not isinstance(parsed, dict):
        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 配置项 {field_name} 须为 JSON 对象，使用默认值")
        return dict(fallback)
    return {str(k).strip().lower(): str(v).strip() for k, v in parsed.items() if str(k).strip() and str(v).strip()}


def _parse_json_list(raw: Any, field_name: str) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 配置项 {field_name} JSON 解析失败，已忽略: {exc}")
        return []
    if not isinstance(parsed, list):
        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 配置项 {field_name} 须为 JSON 数组，已忽略")
        return []
    return [item for item in parsed if isinstance(item, dict)]


@dataclass
class PluginSettings:
    setu_enabled: bool = True
    doujinshi_enabled: bool = True
    natural_language_enabled: bool = True
    llm_tools_enabled: bool = False

    default_rating_mode: str = "sfw"
    access_control_mode: str = "blacklist"
    session_whitelist: List[str] = field(default_factory=list)
    session_blacklist: List[str] = field(default_factory=list)
    admin_users: List[str] = field(default_factory=list)

    setu_api_type: str = "all"
    lolicon_api_url: str = "https://api.lolicon.app/setu/v2"
    pixiv_image_proxy: str = "i.pixiv.re"
    sexnyan_api_url: str = "https://sex.nyan.xyz/api/v2/"
    exclude_ai_default: bool = True
    setu_max_count: int = 5
    setu_delivery_mode: str = "auto"
    setu_image_quality: str = "regular"
    r18_docx_mode: bool = True
    anti_hash_perturb: bool = True
    setu_cooldown_seconds: int = 15
    setu_daily_quota: int = 30

    doujinshi_random_api_url: str = "https://api.atri.rodeo/v1/doujinshi/random"
    doujinshi_source_mode: str = "auto"
    jm_api_domains: List[str] = field(default_factory=lambda: list(DEFAULT_JM_DOMAINS))
    jm_cdn_domain: str = "cdn-msp.jmdanjonproxy.xyz"
    doujinshi_format: str = "pdf"
    doujinshi_password: str = ""
    doujinshi_max_pages: int = 100
    doujinshi_max_file_mb: int = 35
    doujinshi_download_concurrency: int = 4
    doujinshi_cooldown_seconds: int = 60
    doujinshi_daily_quota: int = 5

    auto_revoke_delay: int = 120
    auto_revoke_setu: bool = True
    auto_revoke_doujinshi: bool = True
    auto_delete_group_file_on_revoke: bool = True
    onebot_file_transport: str = "auto"
    stream_chunk_kb: int = 128

    http_proxy: str = ""
    http_timeout_seconds: int = 20
    http_connect_timeout_seconds: float = 5.0
    source_cooldown_seconds: int = 180

    custom_blocked_tags: List[str] = field(
        default_factory=lambda: ["guro", "ryona", "gore", "血腥", "猎奇"]
    )
    tag_aliases: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TAG_ALIASES))
    custom_setu_apis: List[CustomSetuApi] = field(default_factory=list)
    custom_doujinshi_apis: List[CustomDoujinshiApi] = field(default_factory=list)

    temp_file_ttl_seconds: int = 600
    font_path: str = ""

    @classmethod
    def from_config(cls, cfg: Optional[Mapping[str, Any]]) -> "PluginSettings":
        data = cfg if isinstance(cfg, Mapping) else {}
        custom_setu_raw = _parse_json_list(data.get("custom_setu_apis_json"), "custom_setu_apis_json")
        custom_dj_raw = _parse_json_list(
            data.get("custom_doujinshi_apis_json"), "custom_doujinshi_apis_json"
        )
        custom_setu = [api for api in (CustomSetuApi.from_dict(x) for x in custom_setu_raw) if api]
        custom_dj = [api for api in (CustomDoujinshiApi.from_dict(x) for x in custom_dj_raw) if api]

        jm_domains = _as_str_list(data.get("jm_api_domains"), DEFAULT_JM_DOMAINS)
        if not jm_domains:
            jm_domains = list(DEFAULT_JM_DOMAINS)

        return cls(
            setu_enabled=_as_bool(data.get("setu_enabled"), True),
            doujinshi_enabled=_as_bool(data.get("doujinshi_enabled"), True),
            natural_language_enabled=_as_bool(data.get("natural_language_enabled"), True),
            llm_tools_enabled=_as_bool(data.get("llm_tools_enabled"), False),
            default_rating_mode=_as_choice(data.get("default_rating_mode"), "sfw", VALID_RATING_MODES),
            access_control_mode=_as_choice(data.get("access_control_mode"), "blacklist", VALID_ACCESS_MODES),
            session_whitelist=_as_str_list(data.get("session_whitelist")),
            session_blacklist=_as_str_list(data.get("session_blacklist")),
            admin_users=_as_str_list(data.get("admin_users")),
            setu_api_type=_as_choice(data.get("setu_api_type"), "all", VALID_SETU_API_TYPES),
            lolicon_api_url=str(data.get("lolicon_api_url") or "https://api.lolicon.app/setu/v2").strip(),
            pixiv_image_proxy=str(data.get("pixiv_image_proxy", "i.pixiv.re")).strip(),
            sexnyan_api_url=str(data.get("sexnyan_api_url") or "https://sex.nyan.xyz/api/v2/").strip(),
            exclude_ai_default=_as_bool(data.get("exclude_ai_default"), True),
            setu_max_count=_as_int(data.get("setu_max_count"), 5, 1, 10),
            setu_delivery_mode=_as_choice(data.get("setu_delivery_mode"), "auto", VALID_DELIVERY_MODES),
            setu_image_quality=_as_choice(data.get("setu_image_quality"), "regular", VALID_IMAGE_QUALITIES),
            r18_docx_mode=_as_bool(data.get("r18_docx_mode"), True),
            anti_hash_perturb=_as_bool(data.get("anti_hash_perturb"), True),
            setu_cooldown_seconds=_as_int(data.get("setu_cooldown_seconds"), 15, 0, 3600),
            setu_daily_quota=_as_int(data.get("setu_daily_quota"), 30, 0, 10000),
            doujinshi_random_api_url=str(
                data.get("doujinshi_random_api_url") or "https://api.atri.rodeo/v1/doujinshi/random"
            ).strip(),
            doujinshi_source_mode=_as_choice(
                data.get("doujinshi_source_mode"), "auto", VALID_DOUJINSHI_SOURCES
            ),
            jm_api_domains=jm_domains,
            jm_cdn_domain=str(data.get("jm_cdn_domain", "cdn-msp.jmdanjonproxy.xyz")).strip(),
            doujinshi_format=_as_choice(data.get("doujinshi_format"), "pdf", VALID_DOUJINSHI_FORMATS),
            doujinshi_password=str(data.get("doujinshi_password") or "").strip(),
            doujinshi_max_pages=normalize_doujinshi_max_pages(data.get("doujinshi_max_pages"), 100),
            doujinshi_max_file_mb=_as_int(data.get("doujinshi_max_file_mb"), 35, 5, 200),
            doujinshi_download_concurrency=_as_int(
                data.get("doujinshi_download_concurrency"), 4, 1, 12
            ),
            doujinshi_cooldown_seconds=_as_int(data.get("doujinshi_cooldown_seconds"), 60, 0, 3600),
            doujinshi_daily_quota=_as_int(data.get("doujinshi_daily_quota"), 5, 0, 1000),
            auto_revoke_delay=_as_int(data.get("auto_revoke_delay"), 120, 0, 86400),
            auto_revoke_setu=_as_bool(data.get("auto_revoke_setu"), True),
            auto_revoke_doujinshi=_as_bool(data.get("auto_revoke_doujinshi"), True),
            auto_delete_group_file_on_revoke=_as_bool(data.get("auto_delete_group_file_on_revoke"), True),
            onebot_file_transport=_as_choice(
                data.get("onebot_file_transport"), "auto", VALID_ONEBOT_FILE_TRANSPORTS
            ),
            stream_chunk_kb=_as_int(data.get("stream_chunk_kb"), 128, 32, 512),
            http_proxy=str(data.get("http_proxy") or "").strip(),
            http_timeout_seconds=_as_int(data.get("http_timeout_seconds"), 20, 5, 120),
            http_connect_timeout_seconds=5.0,
            source_cooldown_seconds=_as_int(data.get("source_cooldown_seconds"), 180, 15, 3600),
            custom_blocked_tags=_as_str_list(
                data.get("custom_blocked_tags"),
                ["guro", "ryona", "gore", "血腥", "猎奇"],
            ),
            tag_aliases=_parse_json_dict(
                data.get("tag_aliases_json"), "tag_aliases_json", DEFAULT_TAG_ALIASES
            ),
            custom_setu_apis=custom_setu,
            custom_doujinshi_apis=custom_dj,
            temp_file_ttl_seconds=_as_int(data.get("temp_file_ttl_seconds"), 600, 30, 86400),
            font_path=str(data.get("font_path") or "").strip(),
        )

    def to_dashboard_dict(self) -> Dict[str, Any]:
        """Return safe non-secret settings view for the Web Dashboard."""
        return {
            "setu_enabled": self.setu_enabled,
            "doujinshi_enabled": self.doujinshi_enabled,
            "natural_language_enabled": self.natural_language_enabled,
            "llm_tools_enabled": self.llm_tools_enabled,
            "default_rating_mode": self.default_rating_mode,
            "access_control_mode": self.access_control_mode,
            "setu_api_type": self.setu_api_type,
            "pixiv_image_proxy": self.pixiv_image_proxy,
            "exclude_ai_default": self.exclude_ai_default,
            "setu_max_count": self.setu_max_count,
            "setu_delivery_mode": self.setu_delivery_mode,
            "setu_image_quality": self.setu_image_quality,
            "r18_docx_mode": self.r18_docx_mode,
            "anti_hash_perturb": self.anti_hash_perturb,
            "setu_cooldown_seconds": self.setu_cooldown_seconds,
            "setu_daily_quota": self.setu_daily_quota,
            "doujinshi_source_mode": self.doujinshi_source_mode,
            "doujinshi_format": self.doujinshi_format,
            "doujinshi_password_enabled": bool(self.doujinshi_password),
            "doujinshi_max_pages": self.doujinshi_max_pages,
            "doujinshi_max_file_mb": self.doujinshi_max_file_mb,
            "doujinshi_cooldown_seconds": self.doujinshi_cooldown_seconds,
            "doujinshi_daily_quota": self.doujinshi_daily_quota,
            "auto_revoke_delay": self.auto_revoke_delay,
            "auto_revoke_setu": self.auto_revoke_setu,
            "auto_revoke_doujinshi": self.auto_revoke_doujinshi,
            "auto_delete_group_file_on_revoke": self.auto_delete_group_file_on_revoke,
            "http_proxy_configured": bool(self.http_proxy),
            "http_timeout_seconds": self.http_timeout_seconds,
            "source_cooldown_seconds": self.source_cooldown_seconds,
            "jm_api_domains": list(self.jm_api_domains),
            "jm_cdn_domain": self.jm_cdn_domain,
        }
