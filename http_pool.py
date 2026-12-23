from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from astrbot.api import logger

from .models import SourceHealth
from .settings import PLUGIN_DISPLAY_NAME, PluginSettings

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class HttpRequestError(RuntimeError):
    """Sanitized upstream HTTP failure (never contains secrets/tokens)."""

    def __init__(self, message: str, status: int = 0, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class AsyncHttpPool:
    """Shared aiohttp session manager with short connect timeout & per-source cooldown."""

    def __init__(self, settings: PluginSettings):
        self.settings = settings
        self._session: Optional[aiohttp.ClientSession] = None
        self._health: Dict[str, SourceHealth] = {}
        self._lock = asyncio.Lock()

    def update_settings(self, settings: PluginSettings) -> None:
        self.settings = settings

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is not None and not self._session.closed:
            return self._session
        async with self._lock:
            if self._session is not None and not self._session.closed:
                return self._session
            timeout = aiohttp.ClientTimeout(
                total=float(self.settings.http_timeout_seconds),
                sock_connect=min(6.0, max(4.0, float(self.settings.http_connect_timeout_seconds))),
                sock_read=float(self.settings.http_timeout_seconds),
            )
            connector = aiohttp.TCPConnector(limit=32, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            return self._session

    async def close(self) -> None:
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 关闭 aiohttp 会话时异常: {exc}")

    def _ensure_health(self, name: str, kind: str) -> SourceHealth:
        entry = self._health.get(name)
        if entry is None:
            entry = SourceHealth(name=name, kind=kind)
            self._health[name] = entry
        return entry

    def is_cooling_down(self, name: str) -> bool:
        entry = self._health.get(name)
        if entry is None:
            return False
        return entry.is_cooling_down(time.time())

    def record_success(self, name: str, kind: str, latency_ms: int) -> None:
        now = time.time()
        entry = self._ensure_health(name, kind)
        entry.ok_count += 1
        entry.consecutive_fails = 0
        entry.last_latency_ms = max(0, latency_ms)
        entry.last_checked_at = now
        entry.cooldown_until = 0.0

    def record_failure(
        self,
        name: str,
        kind: str,
        error_msg: str,
        immediate_cooldown: bool = False,
        cooldown_seconds: Optional[int] = None,
    ) -> None:
        now = time.time()
        entry = self._ensure_health(name, kind)
        entry.fail_count += 1
        entry.consecutive_fails += 1
        entry.last_error = str(error_msg)[:180]
        entry.last_checked_at = now
        if immediate_cooldown or entry.consecutive_fails >= 2:
            cd = cooldown_seconds if cooldown_seconds is not None else self.settings.source_cooldown_seconds
            entry.cooldown_until = now + max(15, int(cd))
            logger.warning(
                f"[{PLUGIN_DISPLAY_NAME}] 数据源 {name} 进入冷却 {int(cd)}s（原因：{entry.last_error}）"
            )
        else:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 数据源 {name} 请求失败：{entry.last_error}")

    def reset_cooldown(self, name: Optional[str] = None) -> int:
        """Reset cooldown for a specific source or all sources; returns reset count."""
        count = 0
        if name:
            entry = self._health.get(name)
            if entry is not None:
                entry.cooldown_until = 0.0
                entry.consecutive_fails = 0
                count = 1
            return count
        for entry in self._health.values():
            if entry.cooldown_until > 0 or entry.consecutive_fails > 0:
                entry.cooldown_until = 0.0
                entry.consecutive_fails = 0
                count += 1
        return count

    def list_health(self) -> List[Dict[str, Any]]:
        now = time.time()
        return [entry.to_dict(now) for entry in sorted(self._health.values(), key=lambda x: (x.kind, x.name))]

    def register_known_sources(self, names_and_kinds: List[Tuple[str, str]]) -> None:
        for name, kind in names_and_kinds:
            self._ensure_health(name, kind)

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[Any, int]:
        """Perform an async HTTP request and return (parsed_json, latency_ms)."""
        session = await self.get_session()
        req_timeout = (
            aiohttp.ClientTimeout(
                total=timeout_seconds,
                sock_connect=min(5.0, timeout_seconds),
            )
            if timeout_seconds
            else None
        )
        proxy = self.settings.http_proxy or None
        started = time.monotonic()
        try:
            async with session.request(
                method.upper(),
                url,
                params=params,
                json=json_body,
                headers=headers,
                proxy=proxy,
                timeout=req_timeout,
            ) as resp:
                latency_ms = int((time.monotonic() - started) * 1000)
                if resp.status == 429:
                    raise HttpRequestError("HTTP 429 请求过于频繁", status=429, retryable=True)
                if resp.status >= 500:
                    raise HttpRequestError(f"HTTP {resp.status} 上游服务异常", status=resp.status, retryable=True)
                if resp.status >= 400:
                    raise HttpRequestError(f"HTTP {resp.status} 请求被拒绝", status=resp.status, retryable=False)
                payload = await resp.json(content_type=None)
                return payload, latency_ms
        except HttpRequestError:
            raise
        except asyncio.TimeoutError as exc:
            raise HttpRequestError("请求超时", status=0, retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise HttpRequestError(f"网络连接异常: {type(exc).__name__}", status=0, retryable=True) from exc
        except ValueError as exc:
            raise HttpRequestError(f"响应非合法 JSON: {exc}", status=0, retryable=False) from exc

    async def request_text(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[str, int]:
        """Perform an async HTTP request and return (response_text, latency_ms)."""
        session = await self.get_session()
        req_timeout = (
            aiohttp.ClientTimeout(
                total=timeout_seconds,
                sock_connect=min(5.0, timeout_seconds),
            )
            if timeout_seconds
            else None
        )
        proxy = self.settings.http_proxy or None
        started = time.monotonic()
        try:
            async with session.request(
                method.upper(),
                url,
                params=params,
                headers=headers,
                proxy=proxy,
                timeout=req_timeout,
            ) as resp:
                latency_ms = int((time.monotonic() - started) * 1000)
                if resp.status >= 400:
                    raise HttpRequestError(f"HTTP {resp.status}", status=resp.status, retryable=(resp.status >= 500 or resp.status == 429))
                text = await resp.text()
                return text, latency_ms
        except HttpRequestError:
            raise
        except asyncio.TimeoutError as exc:
            raise HttpRequestError("请求超时", status=0, retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise HttpRequestError(f"网络连接异常: {type(exc).__name__}", status=0, retryable=True) from exc

    async def download_bytes(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        max_bytes: int = 25 * 1024 * 1024,
        timeout_seconds: Optional[float] = None,
    ) -> bytes:
        """Download binary asset (image/cover) with size guard and short connect timeout."""
        session = await self.get_session()
        req_timeout = (
            aiohttp.ClientTimeout(
                total=timeout_seconds or float(self.settings.http_timeout_seconds),
                sock_connect=5.0,
            )
            if timeout_seconds
            else None
        )
        proxy = self.settings.http_proxy or None
        try:
            async with session.get(
                url,
                headers=headers,
                proxy=proxy,
                timeout=req_timeout,
            ) as resp:
                if resp.status >= 400:
                    raise HttpRequestError(f"下载失败 HTTP {resp.status}", status=resp.status)
                chunks: List[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise HttpRequestError(f"单文件体积超过上限 {max_bytes // (1024 * 1024)}MB", status=0, retryable=False)
                    chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    raise HttpRequestError("上游返回空文件内容", status=0)
                return data
        except HttpRequestError:
            raise
        except asyncio.TimeoutError as exc:
            raise HttpRequestError("图片下载超时", status=0) from exc
        except aiohttp.ClientError as exc:
            raise HttpRequestError(f"图片下载网络异常: {type(exc).__name__}", status=0) from exc
