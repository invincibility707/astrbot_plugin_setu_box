from __future__ import annotations

import asyncio
import random
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astrbot.api import logger

from .http_pool import AsyncHttpPool, HttpRequestError
from .models import CustomSetuApi, SetuArtwork
from .safety import is_content_safe
from .settings import PLUGIN_DISPLAY_NAME, PluginSettings

_URL_SCHEME_HOST_RE = re.compile(r"^(https?://)([^/:?#]+)(.*)$", re.IGNORECASE)


def extract_dot_path(obj: Any, path_expr: str) -> Any:
    """Resolve dot-separated paths with `|` fallback alternatives (e.g. `urls.original|url`)."""
    if not path_expr:
        return obj
    for candidate in path_expr.split("|"):
        candidate = candidate.strip()
        if not candidate:
            continue
        cur = obj
        ok = True
        for part in candidate.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                ok = False
                break
        if ok and cur not in (None, ""):
            return cur
    return None


def _extract_host(url: str) -> str:
    m = _URL_SCHEME_HOST_RE.match((url or "").strip())
    return m.group(2).lower() if m else ""


def rewrite_pixiv_proxy(url: str, proxy_host: str) -> str:
    """Replace i.pximg.net with configured Pixiv reverse proxy domain."""
    if not url or not proxy_host:
        return url
    m = _URL_SCHEME_HOST_RE.match(url.strip())
    if not m:
        return url
    host = m.group(2).lower()
    if host in {"i.pximg.net", "pximg.net"}:
        clean_proxy = proxy_host.replace("https://", "").replace("http://", "").strip("/")
        if clean_proxy:
            return f"https://{clean_proxy}{m.group(3)}"
    return url


def _coerce_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "r18", "nsfw"}
    return default


def _coerce_tags(val: Any) -> List[str]:
    if isinstance(val, list):
        return [str(t).strip() for t in val if str(t).strip()]
    if isinstance(val, str):
        return [t.strip() for t in val.replace("，", ",").split(",") if t.strip()]
    return []


def _rating_to_int(mode: str) -> int:
    if mode == "r18":
        return 1
    if mode == "mix":
        return 2
    return 0


def _pick_quality_url(
    *,
    original_url: str,
    regular_url: str,
    small_url: str,
    fallback_url: str,
    quality: str,
) -> str:
    tier = (quality or "regular").strip().lower()
    if tier == "original":
        order = (original_url, regular_url, fallback_url, small_url)
    elif tier == "small":
        order = (small_url, regular_url, fallback_url, original_url)
    else:
        order = (regular_url, fallback_url, original_url, small_url)
    for u in order:
        if u:
            return u
    return ""


class SetuAggregator:
    """Multi-source async Setu engine (Lolicon v2 + SexNyan v2 + Custom JSON APIs)."""

    def __init__(self, http_pool: AsyncHttpPool, settings: PluginSettings):
        self.http = http_pool
        self.settings = settings

    def update_settings(self, settings: PluginSettings) -> None:
        self.settings = settings

    async def fetch_lolicon(
        self,
        *,
        count: int,
        tags: Sequence[str],
        rating_mode: str,
        exclude_ai: bool,
        image_quality: str = "regular",
    ) -> List[SetuArtwork]:
        source_name = "setu:lolicon"
        body: Dict[str, Any] = {
            "r18": _rating_to_int(rating_mode),
            "num": max(1, min(20, count)),
            "excludeAI": bool(exclude_ai),
            "size": ["original", "regular", "small"],
        }
        if self.settings.pixiv_image_proxy:
            body["proxy"] = self.settings.pixiv_image_proxy
        if tags:
            body["tag"] = list(tags)[:3]

        try:
            payload, latency = await self.http.request_json(
                "POST",
                self.settings.lolicon_api_url,
                json_body=body,
            )
        except HttpRequestError as exc:
            self.http.record_failure(
                source_name,
                "setu",
                str(exc),
                immediate_cooldown=(exc.status in {429, 500, 502, 503, 504} or exc.status == 0),
            )
            raise

        if not isinstance(payload, dict):
            self.http.record_failure(source_name, "setu", "响应结构异常")
            raise HttpRequestError("Lolicon 响应结构异常")
        if payload.get("error"):
            msg = str(payload.get("error"))
            self.http.record_failure(source_name, "setu", msg)
            raise HttpRequestError(f"Lolicon 返回错误: {msg}")

        self.http.record_success(source_name, "setu", latency)
        items = payload.get("data") or []
        results: List[SetuArtwork] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            urls = item.get("urls") if isinstance(item.get("urls"), dict) else {}
            orig_raw = str(urls.get("original") or "").strip()
            reg_raw = str(urls.get("regular") or "").strip()
            small_raw = str(urls.get("small") or urls.get("thumb") or "").strip()
            orig_url = rewrite_pixiv_proxy(orig_raw, self.settings.pixiv_image_proxy) if orig_raw else ""
            reg_url = rewrite_pixiv_proxy(reg_raw, self.settings.pixiv_image_proxy) if reg_raw else ""
            small_url = rewrite_pixiv_proxy(small_raw, self.settings.pixiv_image_proxy) if small_raw else ""
            final_url = _pick_quality_url(
                original_url=orig_url,
                regular_url=reg_url,
                small_url=small_url,
                fallback_url="",
                quality=image_quality,
            )
            if not final_url:
                continue
            results.append(
                SetuArtwork(
                    source="lolicon",
                    pid=str(item.get("pid") or ""),
                    page=int(item.get("p") or 0),
                    uid=str(item.get("uid") or ""),
                    title=str(item.get("title") or "未命名作品"),
                    author=str(item.get("author") or "未知画师"),
                    r18=_coerce_bool(item.get("r18"), default=(rating_mode == "r18")),
                    ai_type=int(item.get("aiType") or 0),
                    width=int(item.get("width") or 0),
                    height=int(item.get("height") or 0),
                    tags=_coerce_tags(item.get("tags")),
                    url=final_url,
                    original_url=orig_url or final_url,
                    regular_url=reg_url,
                    small_url=small_url,
                    ext=str(item.get("ext") or "jpg"),
                )
            )
        return results

    async def fetch_sexnyan(
        self,
        *,
        count: int,
        tags: Sequence[str],
        rating_mode: str,
        image_quality: str = "regular",
    ) -> List[SetuArtwork]:
        source_name = "setu:sexnyan"
        params: Dict[str, Any] = {
            "num": max(1, min(10, count)),
            "r18": _rating_to_int(rating_mode),
        }
        if tags:
            params["keyword"] = " ".join(tags[:3])

        try:
            payload, latency = await self.http.request_json(
                "GET",
                self.settings.sexnyan_api_url,
                params=params,
            )
        except HttpRequestError as exc:
            self.http.record_failure(
                source_name,
                "setu",
                str(exc),
                immediate_cooldown=(exc.status in {429, 500, 502, 503, 504} or exc.status == 0),
            )
            raise

        self.http.record_success(source_name, "setu", latency)
        items = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return []

        results: List[SetuArtwork] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            orig_raw = str(extract_dot_path(item, "urls.original") or "").strip()
            reg_raw = str(extract_dot_path(item, "urls.regular") or "").strip()
            small_raw = str(extract_dot_path(item, "urls.small|urls.thumb") or "").strip()
            fallback_raw = str(extract_dot_path(item, "url|img_url") or "").strip()
            orig_url = rewrite_pixiv_proxy(orig_raw, self.settings.pixiv_image_proxy) if orig_raw else ""
            reg_url = rewrite_pixiv_proxy(reg_raw, self.settings.pixiv_image_proxy) if reg_raw else ""
            small_url = rewrite_pixiv_proxy(small_raw, self.settings.pixiv_image_proxy) if small_raw else ""
            fallback_url = rewrite_pixiv_proxy(fallback_raw, self.settings.pixiv_image_proxy) if fallback_raw else ""
            final_url = _pick_quality_url(
                original_url=orig_url,
                regular_url=reg_url,
                small_url=small_url,
                fallback_url=fallback_url,
                quality=image_quality,
            )
            if not final_url:
                continue
            results.append(
                SetuArtwork(
                    source="sexnyan",
                    pid=str(item.get("pid") or item.get("id") or ""),
                    page=int(item.get("p") or item.get("page") or 0),
                    uid=str(item.get("uid") or ""),
                    title=str(item.get("title") or "未命名作品"),
                    author=str(item.get("author") or "未知画师"),
                    r18=_coerce_bool(item.get("r18"), default=(rating_mode == "r18")),
                    tags=_coerce_tags(item.get("tags")),
                    url=final_url,
                    original_url=orig_url or final_url,
                    regular_url=reg_url,
                    small_url=small_url,
                )
            )
        return results

    async def fetch_custom(
        self,
        spec: CustomSetuApi,
        *,
        count: int,
        tags: Sequence[str],
        rating_mode: str,
    ) -> List[SetuArtwork]:
        source_name = f"setu:custom:{spec.name}"
        params: Dict[str, Any] = dict(spec.extra_params)
        if spec.num_param:
            params[spec.num_param] = count
        if spec.r18_param:
            params[spec.r18_param] = _rating_to_int(rating_mode)
        if spec.tag_param and tags:
            params[spec.tag_param] = " ".join(tags)

        try:
            if spec.method == "POST":
                payload, latency = await self.http.request_json(
                    "POST", spec.url, json_body=params, headers=spec.headers or None
                )
            else:
                payload, latency = await self.http.request_json(
                    "GET", spec.url, params=params, headers=spec.headers or None
                )
        except HttpRequestError as exc:
            self.http.record_failure(source_name, "setu", str(exc), immediate_cooldown=True)
            raise

        self.http.record_success(source_name, "setu", latency)
        raw_items = extract_dot_path(payload, spec.list_path) if spec.list_path else payload
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        if not isinstance(raw_items, list):
            return []

        results: List[SetuArtwork] = []
        for item in raw_items:
            if isinstance(item, str) and item.startswith("http"):
                results.append(
                    SetuArtwork(
                        source=f"custom:{spec.name}",
                        url=rewrite_pixiv_proxy(item, self.settings.pixiv_image_proxy),
                        r18=(rating_mode == "r18"),
                    )
                )
                continue
            if not isinstance(item, dict):
                continue
            raw_url = str(extract_dot_path(item, spec.url_field) or "")
            if not raw_url:
                continue
            final_url = rewrite_pixiv_proxy(raw_url, self.settings.pixiv_image_proxy)
            r18_val = extract_dot_path(item, spec.r18_field)
            results.append(
                SetuArtwork(
                    source=f"custom:{spec.name}",
                    pid=str(extract_dot_path(item, spec.pid_field) or ""),
                    title=str(extract_dot_path(item, spec.title_field) or "未命名作品"),
                    author=str(extract_dot_path(item, spec.author_field) or "未知画师"),
                    tags=_coerce_tags(extract_dot_path(item, spec.tags_field)),
                    r18=_coerce_bool(r18_val, default=(rating_mode == "r18")) if r18_val is not None else (rating_mode == "r18"),
                    url=final_url,
                    original_url=final_url,
                )
            )
        return results

    async def fetch_setu(
        self,
        *,
        count: int,
        tags: Sequence[str],
        rating_mode: str,
        exclude_ai: bool,
        custom_apis: Sequence[CustomSetuApi],
        custom_blocked_tags: Sequence[str],
        recent_keys: Optional[set[str]] = None,
        api_type_override: Optional[str] = None,
        image_quality: str = "regular",
    ) -> Tuple[List[SetuArtwork], List[str]]:
        """Fetch artworks across configured sources with cooldown failover, safety & dedup filtering."""
        api_type = (api_type_override or self.settings.setu_api_type).lower()
        enabled_custom = [c for c in custom_apis if c.enabled]
        plan: List[Tuple[str, Optional[CustomSetuApi]]] = []

        if api_type == "lolicon":
            plan.append(("lolicon", None))
        elif api_type == "sexnyan":
            plan.append(("sexnyan", None))
        elif api_type == "custom":
            for spec in enabled_custom:
                plan.append((f"custom:{spec.name}", spec))
        else:
            # 'all' multi-source mode: prioritize Lolicon -> SexNyan -> enabled Custom APIs
            plan.append(("lolicon", None))
            plan.append(("sexnyan", None))
            for spec in enabled_custom:
                plan.append((f"custom:{spec.name}", spec))

        if not plan:
            return [], ["未配置任何可用的色图数据源。"]

        # Skip sources currently in cooldown unless every planned source is cooling down
        ready_plan = [p for p in plan if not self.http.is_cooling_down(f"setu:{p[0]}")]
        if not ready_plan:
            logger.info(f"[{PLUGIN_DISPLAY_NAME}] 所有色图源均处于冷却期，尝试兜底探测")
            ready_plan = plan

        collected: List[SetuArtwork] = []
        seen_keys: set[str] = set(recent_keys or ())
        errors: List[str] = []
        # Request slightly more to allow post-filtering by safety/dedup/r18
        fetch_overshoot = min(10, max(count, count + 2))

        for source_key, spec in ready_plan:
            if len(collected) >= count:
                break
            need = max(1, count - len(collected))
            ask_num = fetch_overshoot if not collected else min(10, need + 2)
            try:
                if source_key == "lolicon":
                    batch = await self.fetch_lolicon(
                        count=ask_num,
                        tags=tags,
                        rating_mode=rating_mode,
                        exclude_ai=exclude_ai,
                        image_quality=image_quality,
                    )
                elif source_key == "sexnyan":
                    batch = await self.fetch_sexnyan(
                        count=ask_num,
                        tags=tags,
                        rating_mode=rating_mode,
                        image_quality=image_quality,
                    )
                elif spec is not None:
                    batch = await self.fetch_custom(
                        spec, count=ask_num, tags=tags, rating_mode=rating_mode
                    )
                else:
                    continue
            except HttpRequestError as exc:
                errors.append(f"{source_key}: {exc}")
                continue

            random.shuffle(batch)
            for art in batch:
                if len(collected) >= count:
                    break
                # Strict rating enforcement: never leak R18 in SFW session
                if rating_mode == "sfw" and art.r18:
                    continue
                if exclude_ai and art.ai_type == 2:
                    continue
                safe, hit = is_content_safe(art.title, art.tags, custom_blocked=custom_blocked_tags)
                if not safe:
                    logger.info(f"[{PLUGIN_DISPLAY_NAME}] 已拦截命中违禁/屏蔽词({hit})的候选作品 pid={art.pid}")
                    continue
                dk = art.dedup_key()
                if dk in seen_keys:
                    continue
                seen_keys.add(dk)
                collected.append(art)

        return collected, errors

    async def download_artworks(
        self,
        artworks: Sequence[SetuArtwork],
        concurrency: int = 4,
        image_quality: str = "regular",
    ) -> List[Tuple[SetuArtwork, bytes]]:
        """Download image payloads concurrently with Pixiv Referer & multi-tier URL fallback."""
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _fetch_one(art: SetuArtwork) -> Optional[Tuple[SetuArtwork, bytes]]:
            async with sem:
                candidates = art.candidate_urls(image_quality)
                for url in candidates:
                    headers = {}
                    host = _extract_host(url)
                    if "pximg" in host or "pixiv" in host:
                        headers["Referer"] = "https://www.pixiv.net/"
                    try:
                        raw = await self.http.download_bytes(url, headers=headers or None)
                        return (art, raw)
                    except HttpRequestError as exc:
                        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 下载色图失败({art.source} pid={art.pid}): {exc}")
                return None

        results = await asyncio.gather(*(_fetch_one(a) for a in artworks))
        return [item for item in results if item is not None]
