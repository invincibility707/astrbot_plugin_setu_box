from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from astrbot.api import logger

from .http_pool import AsyncHttpPool, HttpRequestError
from .jm_crypto import (
    JM_DEFAULT_SCRAMBLE_ID,
    JM_TOKEN_SECRET,
    decrypt_jm_data,
    decrypt_jm_domain_server,
    descramble_jm_image,
    jm_auth_headers,
)
from .models import CustomDoujinshiApi, DoujinshiSearchBatch, DoujinshiSearchItem, DoujinshiWork
from .safety import is_content_safe
from .setu_providers import extract_dot_path
from .settings import DEFAULT_ATRI_API_URL, DEFAULT_JM_DOMAINS, PLUGIN_DISPLAY_NAME, PluginSettings

JM_DOMAIN_SERVER_URLS: Tuple[str, ...] = (
    "https://rup4a04-c03.tos-cn-beijing.bytepluses.com.cn/newsvr-2025.txt",
    "https://rup4a04-c02.tos-cn-hongkong.bytepluses.com/newsvr-2025.txt",
    "https://rup4a04-c01.tos-ap-southeast-1.bytepluses.com/newsvr-2025.txt",
)
JM_DISCOVERY_CACHE_TTL = 1800.0
JM_SETTING_CACHE_TTL = 3600.0


def _coerce_str_list(val: Any) -> List[str]:
    if isinstance(val, list):
        out: List[str] = []
        for item in val:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                url = item.get("url") or item.get("src") or item.get("image") or item.get("name")
                if url:
                    out.append(str(url).strip())
        return out
    if isinstance(val, str) and val.strip():
        return [p.strip() for p in val.replace("，", ",").split(",") if p.strip()]
    return []


class DoujinshiAggregator:
    """Pure-async Doujinshi engine: Atri random API + JMComic mobile API + Custom JSON APIs."""

    def __init__(
        self,
        http_pool: AsyncHttpPool,
        settings: PluginSettings,
        on_jm_domains_discovered: Optional[Callable[[List[str]], None]] = None,
    ):
        self.http = http_pool
        self.settings = settings
        self._on_jm_domains_discovered = on_jm_domains_discovered
        self._discovered_jm_domains: List[str] = []
        self._last_discovery_at: float = 0.0
        self._live_img_host: str = ""
        self._last_setting_at: float = 0.0

    def update_settings(self, settings: PluginSettings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------
    # Atri random doujinshi API (same style as FlanChanXwO/astrbot_plugin_setu)
    # ------------------------------------------------------------------
    async def fetch_atri_random(self, tags: Sequence[str] = ()) -> DoujinshiWork:
        source_name = "doujinshi:atri"
        params: Dict[str, Any] = {}
        if tags:
            params["tag"] = ",".join(tags)

        try:
            payload, latency = await self.http.request_json(
                "GET",
                self.settings.doujinshi_random_api_url,
                params=params or None,
            )
        except HttpRequestError as exc:
            self.http.record_failure(source_name, "doujinshi", str(exc), immediate_cooldown=True)
            raise

        data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            self.http.record_failure(source_name, "doujinshi", "响应格式异常")
            raise HttpRequestError("Atri 随机本子接口响应格式异常")

        pages = _coerce_str_list(extract_dot_path(data, "pages|images|urls|page_urls"))
        if not pages:
            self.http.record_failure(source_name, "doujinshi", "未返回有效页图列表")
            raise HttpRequestError("Atri 接口未返回有效页图列表")

        self.http.record_success(source_name, "doujinshi", latency)
        title = str(extract_dot_path(data, "title|name|japanese_title") or "随机本子").strip()
        work_id = str(extract_dot_path(data, "id|gid|work_id") or random.randint(100000, 999999))
        author = str(extract_dot_path(data, "author|artist") or "").strip()
        work_tags = _coerce_str_list(extract_dot_path(data, "tags"))
        cover = str(extract_dot_path(data, "cover|thumbnail") or pages[0])
        return DoujinshiWork(
            source="atri",
            work_id=work_id,
            title=title,
            author=author,
            tags=work_tags,
            page_urls=pages,
            cover_url=cover,
            is_scrambled=False,
            r18=True,
        )

    # ------------------------------------------------------------------
    # Custom JSON Doujinshi API
    # ------------------------------------------------------------------
    async def fetch_custom_doujinshi(
        self,
        spec: CustomDoujinshiApi,
        tags: Sequence[str] = (),
    ) -> DoujinshiWork:
        source_name = f"doujinshi:custom:{spec.name}"
        params: Dict[str, Any] = dict(spec.extra_params)
        if spec.tag_param and tags:
            params[spec.tag_param] = ",".join(tags)

        try:
            if spec.method == "POST":
                payload, latency = await self.http.request_json(
                    "POST", spec.url, json_body=params, headers=spec.headers or None
                )
            else:
                payload, latency = await self.http.request_json(
                    "GET", spec.url, params=params or None, headers=spec.headers or None
                )
        except HttpRequestError as exc:
            self.http.record_failure(source_name, "doujinshi", str(exc), immediate_cooldown=True)
            raise

        data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            self.http.record_failure(source_name, "doujinshi", "响应非 JSON 对象")
            raise HttpRequestError(f"自定义本子源 {spec.name} 响应结构异常")

        pages = _coerce_str_list(extract_dot_path(data, spec.pages_field))
        if not pages:
            self.http.record_failure(source_name, "doujinshi", "页图列表为空")
            raise HttpRequestError(f"自定义本子源 {spec.name} 未返回页图列表")

        self.http.record_success(source_name, "doujinshi", latency)
        return DoujinshiWork(
            source=f"custom:{spec.name}",
            work_id=str(extract_dot_path(data, spec.id_field) or random.randint(100000, 999999)),
            title=str(extract_dot_path(data, spec.title_field) or spec.name),
            author=str(extract_dot_path(data, spec.author_field) or ""),
            tags=_coerce_str_list(extract_dot_path(data, spec.tags_field)),
            page_urls=pages,
            cover_url=str(extract_dot_path(data, spec.cover_field) or pages[0]),
            is_scrambled=False,
            r18=True,
        )

    # ------------------------------------------------------------------
    # Pure-async JMComic mobile API (cloud domain self-discovery + AES-256-ECB + descramble)
    # ------------------------------------------------------------------
    async def discover_live_jm_domains(self, *, force: bool = False) -> List[str]:
        """Fetch & decrypt latest active JM API domains from BytePlus cloud nodes."""
        now = time.monotonic()
        if (
            not force
            and self._discovered_jm_domains
            and (now - self._last_discovery_at) < JM_DISCOVERY_CACHE_TTL
        ):
            return list(self._discovered_jm_domains)

        for url in JM_DOMAIN_SERVER_URLS:
            try:
                raw_text, _ = await self.http.request_text("GET", url, timeout_seconds=8.0)
                domains = decrypt_jm_domain_server(raw_text)
                if domains:
                    self._discovered_jm_domains = domains
                    self._last_discovery_at = now
                    self.http.register_known_sources([(f"jm:{d}", "jm_domain") for d in domains])
                    if self._on_jm_domains_discovered is not None:
                        try:
                            self._on_jm_domains_discovered(list(domains))
                        except Exception as cb_exc:
                            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 持久化新 JM 域名失败: {cb_exc}")
                    logger.info(f"[{PLUGIN_DISPLAY_NAME}] 已从云端自动发现 {len(domains)} 个可用 JM 域名: {', '.join(domains)}")
                    return list(domains)
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 拉取 JM 云端域名表失败 ({url.split('/')[2]}): {exc}")
                continue

        return list(self._discovered_jm_domains)

    async def _jm_request_single(
        self,
        domain: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], str]:
        source_name = f"jm:{domain}"
        base = domain if domain.startswith("http") else f"https://{domain}"
        url = f"{base.rstrip('/')}/{path.lstrip('/')}"
        ts, headers = jm_auth_headers(secret=JM_TOKEN_SECRET)
        try:
            envelope, latency = await self.http.request_json(
                "GET", url, params=params, headers=headers
            )
        except HttpRequestError as exc:
            self.http.record_failure(source_name, "jm_domain", str(exc), immediate_cooldown=True)
            return None, f"{domain}: {exc}"

        if not isinstance(envelope, dict):
            self.http.record_failure(source_name, "jm_domain", "响应格式非法", immediate_cooldown=True)
            return None, f"{domain}: 响应格式非法"

        code = envelope.get("code")
        if code not in (None, 200, "200"):
            msg = str(envelope.get("errorMsg") or envelope.get("msg") or f"code={code}")
            self.http.record_failure(source_name, "jm_domain", msg)
            return None, f"{domain}: {msg}"

        raw_data = envelope.get("data")
        try:
            decoded = decrypt_jm_data(raw_data, ts) if isinstance(raw_data, str) else raw_data
        except Exception as exc:
            self.http.record_failure(source_name, "jm_domain", f"解密失败: {exc}")
            return None, f"{domain}: 数据解密失败"

        self.http.record_success(source_name, "jm_domain", latency)
        return decoded, ""

    async def _jm_api_get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        domains: Optional[Sequence[str]] = None,
        allow_discovery: bool = True,
    ) -> Tuple[Any, str]:
        base_list = [d.strip() for d in (domains or self.settings.jm_api_domains) if d.strip()]
        # Merge any already-discovered live domains ahead of stale fallbacks
        merged: List[str] = []
        for d in (*self._discovered_jm_domains, *base_list):
            if d and d not in merged:
                merged.append(d)
        if not merged:
            merged = list(DEFAULT_JM_DOMAINS)

        ready_domains = [d for d in merged if not self.http.is_cooling_down(f"jm:{d}")]
        if not ready_domains:
            ready_domains = merged

        tried = set()
        last_error = "JM 所有节点均不可用"
        for domain in ready_domains:
            tried.add(domain)
            decoded, err = await self._jm_request_single(domain, path, params)
            if not err:
                return decoded, domain
            last_error = err

        # Auto self-heal: if every configured domain failed, fetch live cloud domains and retry immediately
        if allow_discovery:
            fresh = await self.discover_live_jm_domains(force=True)
            retry_pool = [d for d in (*fresh, *DEFAULT_JM_DOMAINS) if d not in tried]
            for domain in retry_pool:
                tried.add(domain)
                decoded, err = await self._jm_request_single(domain, path, params)
                if not err:
                    return decoded, domain
                last_error = err

        raise HttpRequestError(last_error)

    async def _resolve_jm_cdn_base(self, active_domain: str) -> str:
        """Return live JM image CDN host (auto-probed via /setting with 1h cache)."""
        now = time.monotonic()
        if not self._live_img_host or (now - self._last_setting_at) >= JM_SETTING_CACHE_TTL:
            try:
                setting, err = await self._jm_request_single(active_domain, "/setting")
                if not err and isinstance(setting, dict):
                    img_host = str(setting.get("img_host") or "").strip()
                    if img_host:
                        self._live_img_host = img_host
                        self._last_setting_at = now
            except Exception:
                pass
        cdn = (self._live_img_host or self.settings.jm_cdn_domain or active_domain).strip()
        if not cdn.startswith("http"):
            cdn = f"https://{cdn}"
        return cdn.rstrip("/")

    async def search_jm_batch(
        self,
        keyword: str,
        *,
        api_page: int = 1,
        custom_blocked_tags: Sequence[str] = (),
        domains: Optional[Sequence[str]] = None,
    ) -> DoujinshiSearchBatch:
        page_num = max(1, int(api_page or 1))
        data, active_domain = await self._jm_api_get(
            "/search",
            params={"search_query": keyword, "page": page_num, "o": "mr"},
            domains=domains,
        )
        content = data.get("content") if isinstance(data, dict) else data
        total_hint = 0
        if isinstance(data, dict):
            raw_total = data.get("total")
            try:
                total_hint = max(0, int(raw_total))
            except (TypeError, ValueError):
                total_hint = 0

        if not isinstance(content, list):
            return DoujinshiSearchBatch(
                items=[],
                api_page=page_num,
                raw_count=0,
                total_hint=total_hint,
                has_more_api=False,
            )

        raw_count = len(content)
        cdn_base = await self._resolve_jm_cdn_base(active_domain)
        items: List[DoujinshiSearchItem] = []
        for entry in content:
            if not isinstance(entry, dict):
                continue
            wid = str(entry.get("id") or "").strip()
            title = str(entry.get("name") or entry.get("title") or "").strip()
            if not wid or not title:
                continue
            author = str(entry.get("author") or "").strip()
            cat_raw = entry.get("category")
            if isinstance(cat_raw, dict):
                category = str(cat_raw.get("title") or "")
            else:
                category = str(cat_raw or "")
            tags = _coerce_str_list(entry.get("tags"))
            safe, hit = is_content_safe(title, tags, custom_blocked=custom_blocked_tags)
            if not safe:
                logger.info(f"[{PLUGIN_DISPLAY_NAME}] 搜本结果过滤违禁/屏蔽条目 JM{wid} ({hit})")
                continue
            cover_url = str(entry.get("image") or f"{cdn_base}/media/albums/{wid}_3x4.jpg")
            items.append(
                DoujinshiSearchItem(
                    source="jm",
                    work_id=wid,
                    title=title,
                    author=author,
                    category=category,
                    cover_url=cover_url,
                    tags=tags,
                    pages=int(entry.get("pages") or 0),
                )
            )

        if raw_count == 0:
            has_more_api = False
        elif total_hint > 0:
            has_more_api = raw_count < total_hint
        else:
            has_more_api = raw_count >= 20

        return DoujinshiSearchBatch(
            items=items,
            api_page=page_num,
            raw_count=raw_count,
            total_hint=total_hint,
            has_more_api=has_more_api,
        )

    async def search_jm(
        self,
        keyword: str,
        *,
        page: int = 1,
        limit: int = 8,
        custom_blocked_tags: Sequence[str] = (),
        domains: Optional[Sequence[str]] = None,
    ) -> List[DoujinshiSearchItem]:
        batch = await self.search_jm_batch(
            keyword,
            api_page=page,
            custom_blocked_tags=custom_blocked_tags,
            domains=domains,
        )
        return batch.items[: max(1, limit)]

    async def fetch_jm_album(
        self,
        work_id: str,
        *,
        chapter_index: int = 1,
        custom_blocked_tags: Sequence[str] = (),
        domains: Optional[Sequence[str]] = None,
    ) -> DoujinshiWork:
        album_data, active_domain = await self._jm_api_get(
            "/album",
            params={"id": str(work_id)},
            domains=domains,
        )
        if not isinstance(album_data, dict):
            raise HttpRequestError(f"未找到 JM 车牌号 {work_id}")

        title = str(album_data.get("name") or album_data.get("title") or f"JM{work_id}").strip()
        authors = _coerce_str_list(album_data.get("author"))
        author = ", ".join(authors)
        tags = _coerce_str_list(album_data.get("tags"))
        desc = str(album_data.get("description") or "").strip()

        safe, hit = is_content_safe(title, tags, custom_blocked=custom_blocked_tags, description=desc)
        if not safe:
            raise ValueError(f"该作品命中安全/屏蔽词（{hit}），已拒绝获取。")

        # Resolve multi-chapter series if present
        series = album_data.get("series") if isinstance(album_data.get("series"), list) else []
        chapters: List[Tuple[str, str]] = []
        for idx, ch in enumerate(series, start=1):
            if isinstance(ch, dict) and ch.get("id"):
                chapters.append((str(ch["id"]), str(ch.get("name") or f"第{idx}话")))

        if chapters:
            clamped_idx = max(1, min(len(chapters), chapter_index))
            chapter_id = chapters[clamped_idx - 1][0]
            total_chapters = len(chapters)
        else:
            clamped_idx = 1
            chapter_id = str(work_id)
            total_chapters = 1

        chapter_data, active_domain = await self._jm_api_get(
            "/chapter",
            params={"id": chapter_id},
            domains=domains,
        )
        if not isinstance(chapter_data, dict):
            raise HttpRequestError(f"获取 JM 章节 {chapter_id} 详情失败")

        images = _coerce_str_list(chapter_data.get("images"))
        if not images:
            raise HttpRequestError(f"JM{work_id} 章节 {chapter_id} 无可用页图")

        cdn_base = await self._resolve_jm_cdn_base(active_domain)
        page_urls: List[str] = []
        for img_name in images:
            if img_name.startswith("http"):
                page_urls.append(img_name)
            else:
                page_urls.append(f"{cdn_base}/media/photos/{chapter_id}/{img_name}")

        scramble_id = int(chapter_data.get("scramble_id") or JM_DEFAULT_SCRAMBLE_ID)
        cover_url = f"{cdn_base}/media/albums/{work_id}_3x4.jpg"

        return DoujinshiWork(
            source="jm",
            work_id=str(work_id),
            title=title,
            author=author,
            tags=tags,
            page_urls=page_urls,
            cover_url=cover_url,
            description=desc,
            chapter_id=chapter_id,
            chapter_index=clamped_idx,
            total_chapters=total_chapters,
            scramble_id=scramble_id,
            is_scrambled=True,
            chapters=chapters,
            r18=True,
        )

    async def fetch_random_doujinshi(
        self,
        *,
        tags: Sequence[str],
        custom_apis: Sequence[CustomDoujinshiApi],
        custom_blocked_tags: Sequence[str],
        source_mode_override: Optional[str] = None,
        jm_domains: Optional[Sequence[str]] = None,
    ) -> Tuple[Optional[DoujinshiWork], List[str]]:
        """Fetch a random safe doujinshi following configured source priority & cooldown failover."""
        mode = (source_mode_override or self.settings.doujinshi_source_mode).lower()
        enabled_custom = [c for c in custom_apis if c.enabled]
        plan: List[Tuple[str, Optional[CustomDoujinshiApi]]] = []

        if mode == "atri":
            plan.append(("atri", None))
        elif mode == "jm":
            plan.append(("jm", None))
        elif mode == "custom":
            for spec in enabled_custom:
                plan.append((f"custom:{spec.name}", spec))
        else:
            # 'auto': custom APIs -> user-customized Atri URL -> self-healing JM -> default Atri fallback
            for spec in enabled_custom:
                plan.append((f"custom:{spec.name}", spec))
            has_custom_atri = (
                bool(self.settings.doujinshi_random_api_url)
                and self.settings.doujinshi_random_api_url.rstrip("/") != DEFAULT_ATRI_API_URL.rstrip("/")
            )
            if has_custom_atri:
                plan.append(("atri", None))
                plan.append(("jm", None))
            else:
                plan.append(("jm", None))
                plan.append(("atri", None))

        errors: List[str] = []
        for source_key, spec in plan:
            if source_key != "jm" and self.http.is_cooling_down(f"doujinshi:{source_key}"):
                continue
            try:
                if source_key == "atri":
                    work = await self.fetch_atri_random(tags=tags)
                elif source_key == "jm":
                    kw = " ".join(tags) if tags else "汉化"
                    rand_page = 1 if tags else random.randint(1, 4)
                    hits = await self.search_jm(
                        kw, page=rand_page, limit=20, custom_blocked_tags=custom_blocked_tags, domains=jm_domains
                    )
                    if not hits and rand_page > 1:
                        hits = await self.search_jm(
                            kw, page=1, limit=20, custom_blocked_tags=custom_blocked_tags, domains=jm_domains
                        )
                    if not hits:
                        errors.append("jm: 未检索到符合条件的随机候选")
                        continue
                    pick = random.choice(hits)
                    work = await self.fetch_jm_album(
                        pick.work_id,
                        chapter_index=1,
                        custom_blocked_tags=custom_blocked_tags,
                        domains=jm_domains,
                    )
                elif spec is not None:
                    work = await self.fetch_custom_doujinshi(spec, tags=tags)
                else:
                    continue

                safe, hit = is_content_safe(
                    work.title, work.tags, custom_blocked=custom_blocked_tags, description=work.description
                )
                if not safe:
                    logger.info(f"[{PLUGIN_DISPLAY_NAME}] 随机本子命中违禁/屏蔽词({hit})，跳过")
                    errors.append(f"{source_key}: 候选命中屏蔽词已过滤")
                    continue
                return work, errors
            except (HttpRequestError, ValueError) as exc:
                errors.append(f"{source_key}: {exc}")
                continue

        return None, errors or ["所有本子数据源暂时不可用或处于冷却期。"]

    async def download_work_pages(
        self,
        work: DoujinshiWork,
        *,
        max_pages: int,
        concurrency: int = 4,
    ) -> Tuple[List[bytes], int, int]:
        """Concurrently download & descramble comic pages; returns (ordered_pages, failed_count, truncated_count)."""
        total_orig = len(work.page_urls)
        if max_pages <= 0:
            target_urls = list(work.page_urls)
        else:
            target_urls = work.page_urls[:max_pages]
        truncated = max(0, total_orig - len(target_urls))
        sem = asyncio.Semaphore(max(1, concurrency))
        aid_int = int(work.chapter_id) if work.chapter_id.isdigit() else (
            int(work.work_id) if work.work_id.isdigit() else 0
        )

        async def _download_one(idx: int, url: str) -> Tuple[int, Optional[bytes]]:
            async with sem:
                last_exc: Optional[Exception] = None
                for attempt in range(2):
                    try:
                        raw = await self.http.download_bytes(url, max_bytes=15 * 1024 * 1024)
                        if work.is_scrambled and aid_int > 0:
                            filename = url.split("?")[0].rsplit("/", 1)[-1]
                            raw = await asyncio.to_thread(
                                descramble_jm_image, raw, aid_int, filename, work.scramble_id
                            )
                        return idx, raw
                    except Exception as exc:
                        last_exc = exc
                        if attempt == 0:
                            await asyncio.sleep(0.35)
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 本子第 {idx + 1} 页下载失败: {last_exc}")
                return idx, None

        results = await asyncio.gather(*(_download_one(i, u) for i, u in enumerate(target_urls)))
        results.sort(key=lambda pair: pair[0])
        ordered: List[bytes] = []
        failed = 0
        for _, data in results:
            if data:
                ordered.append(data)
            else:
                failed += 1
        return ordered, failed, truncated
