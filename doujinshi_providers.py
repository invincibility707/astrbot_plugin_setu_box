from __future__ import annotations

import asyncio
import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astrbot.api import logger

from .http_pool import AsyncHttpPool, HttpRequestError
from .jm_crypto import (
    JM_DEFAULT_SCRAMBLE_ID,
    JM_TOKEN_SECRET,
    decrypt_jm_data,
    descramble_jm_image,
    jm_auth_headers,
)
from .models import CustomDoujinshiApi, DoujinshiSearchItem, DoujinshiWork
from .safety import is_content_safe
from .setu_providers import extract_dot_path
from .settings import PLUGIN_DISPLAY_NAME, PluginSettings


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

    def __init__(self, http_pool: AsyncHttpPool, settings: PluginSettings):
        self.http = http_pool
        self.settings = settings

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
    # Pure-async JMComic mobile API (multi-domain failover + AES-256-ECB + descramble)
    # ------------------------------------------------------------------
    async def _jm_api_get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        domains: Optional[Sequence[str]] = None,
    ) -> Tuple[Any, str]:
        domain_list = [d.strip() for d in (domains or self.settings.jm_api_domains) if d.strip()]
        if not domain_list:
            raise HttpRequestError("未配置任何 JM API 域名")

        ready_domains = [d for d in domain_list if not self.http.is_cooling_down(f"jm:{d}")]
        if not ready_domains:
            ready_domains = domain_list

        last_error = "JM 所有节点均不可用"
        for domain in ready_domains:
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
                last_error = f"{domain}: {exc}"
                continue

            if not isinstance(envelope, dict):
                self.http.record_failure(source_name, "jm_domain", "响应格式非法", immediate_cooldown=True)
                last_error = f"{domain}: 响应格式非法"
                continue

            code = envelope.get("code")
            if code not in (None, 200, "200"):
                msg = str(envelope.get("errorMsg") or envelope.get("msg") or f"code={code}")
                self.http.record_failure(source_name, "jm_domain", msg)
                last_error = f"{domain}: {msg}"
                continue

            raw_data = envelope.get("data")
            try:
                if isinstance(raw_data, str):
                    decoded = decrypt_jm_data(raw_data, ts)
                else:
                    decoded = raw_data
            except Exception as exc:
                self.http.record_failure(source_name, "jm_domain", f"解密失败: {exc}")
                last_error = f"{domain}: 数据解密失败"
                continue

            self.http.record_success(source_name, "jm_domain", latency)
            return decoded, domain

        raise HttpRequestError(last_error)

    def _jm_cdn_base(self, active_domain: str) -> str:
        cdn = (self.settings.jm_cdn_domain or active_domain).strip()
        if not cdn.startswith("http"):
            cdn = f"https://{cdn}"
        return cdn.rstrip("/")

    async def search_jm(
        self,
        keyword: str,
        *,
        page: int = 1,
        limit: int = 8,
        custom_blocked_tags: Sequence[str] = (),
        domains: Optional[Sequence[str]] = None,
    ) -> List[DoujinshiSearchItem]:
        data, active_domain = await self._jm_api_get(
            "/search",
            params={"search_query": keyword, "page": page, "o": "mr"},
            domains=domains,
        )
        content = data.get("content") if isinstance(data, dict) else data
        if not isinstance(content, list):
            return []

        cdn_base = self._jm_cdn_base(active_domain)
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
                    pages=int(entry.get("total_views") or 0) if False else int(entry.get("pages") or 0),
                )
            )
            if len(items) >= limit:
                break
        return items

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

        cdn_base = self._jm_cdn_base(active_domain)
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
            plan.append(("atri", None))
            for spec in enabled_custom:
                plan.append((f"custom:{spec.name}", spec))
            plan.append(("jm", None))

        errors: List[str] = []
        for source_key, spec in plan:
            if source_key != "jm" and self.http.is_cooling_down(f"doujinshi:{source_key}"):
                continue
            try:
                if source_key == "atri":
                    work = await self.fetch_atri_random(tags=tags)
                elif source_key == "jm":
                    kw = " ".join(tags) if tags else "汉化"
                    hits = await self.search_jm(
                        kw, limit=10, custom_blocked_tags=custom_blocked_tags, domains=jm_domains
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
        target_urls = work.page_urls[: max(1, max_pages)]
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
