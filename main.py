from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File, Image, Node, Nodes, Plain
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except ImportError:
    StarTools = None

from .dashboard_api import DashboardApiController
from .doujinshi_providers import DoujinshiAggregator
from .http_pool import AsyncHttpPool, HttpRequestError
from .models import DoujinshiSearchItem, DoujinshiWork, SessionPolicy, SetuArtwork
from .packager import (
    TempArtifactManager,
    build_doujinshi_pdf,
    build_doujinshi_zip,
    build_r18_docx,
    perturb_image_bytes,
)
from .safety import (
    command_body,
    expand_tags,
    find_blocked_term,
    parse_doujinshi_args,
    parse_jm_args,
    parse_natural_language,
    parse_setu_args,
)
from .settings import (
    PLUGIN_DISPLAY_NAME,
    PLUGIN_ID,
    PLUGIN_VERSION,
    PluginSettings,
    VALID_RATING_MODES,
)
from .setu_providers import SetuAggregator
from .storage import GovernanceStore
from .visual_render import (
    FontUnavailable,
    format_help_menu_text,
    format_search_results_text,
    format_status_text,
    render_help_menu,
    render_search_results_card,
    render_status_card,
)

SEARCH_SESSION_TTL_SECONDS = 60.0
MAINTENANCE_TICK_SECONDS = 5.0


@dataclass
class SearchPickSession:
    keyword: str
    items: List[DoujinshiSearchItem]
    created_at: float
    requester_id: str


def _resolve_plugin_data_dir() -> Path:
    if StarTools is not None:
        try:
            data_dir = Path(StarTools.get_data_dir(PLUGIN_ID))
            data_dir.mkdir(parents=True, exist_ok=True)
            return data_dir
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 获取 StarTools 数据目录失败，回退临时目录: {exc}")
    fallback = Path(tempfile.gettempdir()) / PLUGIN_ID
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


class SetuBoxPlugin(Star):
    """涩图本子盒子：多源色图 + 随机/搜本/JM车牌 + 防风控 + 原生 Web Dashboard。"""

    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context)
        self.config = config
        self.settings = PluginSettings.from_config(config)
        self.data_dir = _resolve_plugin_data_dir()

        self.store = GovernanceStore(self.data_dir / "setu_box.db")
        self.http = AsyncHttpPool(self.settings)
        self.setu_engine = SetuAggregator(self.http, self.settings)
        self.dj_engine = DoujinshiAggregator(
            self.http,
            self.settings,
            on_jm_domains_discovered=lambda doms: self.store.set_kv("jm_api_domains", doms),
        )
        self.artifacts = TempArtifactManager(self.data_dir, self.settings.temp_file_ttl_seconds)
        self.dashboard = DashboardApiController(self.settings, self.store, self.http)

        # Register known source names for initial Dashboard telemetry visibility
        known_sources = [
            ("setu:lolicon", "setu"),
            ("setu:sexnyan", "setu"),
            ("doujinshi:atri", "doujinshi"),
        ]
        for dom in self.store.get_effective_jm_domains(self.settings):
            known_sources.append((f"jm:{dom}", "jm_domain"))
        self.http.register_known_sources(known_sources)

        # Runtime states (cleaned up in terminate())
        self._cooldowns: Dict[Tuple[str, str], float] = {}
        self._search_sessions: Dict[str, SearchPickSession] = {}
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._bot_clients: Dict[str, Any] = {}
        self._stream_upload_supported: Dict[str, bool] = {}
        self._maintenance_task: Optional[asyncio.Task] = None
        self._closed = False

        # Mount AstrBot Plugin Pages API if supported
        self.dashboard.register_routes(context)
        self._start_maintenance_loop()

    def _start_maintenance_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = loop.create_task(self._maintenance_loop())

    async def terminate(self) -> None:
        self._closed = True
        if self._maintenance_task is not None and not self._maintenance_task.done():
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
        self._maintenance_task = None
        await self.http.close()
        self.store.close()
        self._cooldowns.clear()
        self._search_sessions.clear()
        self._session_locks.clear()
        self._bot_clients.clear()
        self._stream_upload_supported.clear()

    # ------------------------------------------------------------------
    # Helpers: Event metadata, locks, permissions, cooldowns, quotas
    # ------------------------------------------------------------------
    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _extract_ids(self, event: AstrMessageEvent) -> Tuple[str, str, str, str]:
        platform = str(getattr(event, "get_platform_name", lambda: "unknown")() or "unknown")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        group_id = ""
        if hasattr(event, "get_group_id"):
            try:
                group_id = str(event.get_group_id() or "")
            except Exception:
                group_id = ""
        user_id = ""
        if hasattr(event, "get_sender_id"):
            try:
                user_id = str(event.get_sender_id() or "")
            except Exception:
                user_id = ""
        if not umo:
            umo = f"{platform}:{'Group' if group_id else 'Private'}:{group_id or user_id or 'default'}"
        bot = getattr(event, "bot", None)
        if bot is not None:
            self._bot_clients[platform] = bot
        return platform, umo, group_id, user_id

    def _is_admin(self, event: AstrMessageEvent, user_id: str) -> bool:
        if user_id and user_id in set(self.settings.admin_users):
            return True
        if hasattr(event, "is_admin"):
            try:
                if event.is_admin():
                    return True
            except Exception:
                pass
        role = str(getattr(event, "role", "") or "").lower()
        return role in {"admin", "owner", "superuser"}

    def _check_cooldown(self, kind: str, user_id: str, cd_seconds: int) -> int:
        if cd_seconds <= 0 or not user_id:
            return 0
        until = self._cooldowns.get((kind, user_id), 0.0)
        rem = until - time.monotonic()
        return max(0, int(rem + 0.999)) if rem > 0 else 0

    def _mark_cooldown(self, kind: str, user_id: str, cd_seconds: int) -> None:
        if cd_seconds > 0 and user_id:
            self._cooldowns[(kind, user_id)] = time.monotonic() + cd_seconds

    def _effective_revoke_delay(self, policy: SessionPolicy, target_type: str) -> int:
        # Tri-state per-session override: False=force off, True=force on (120s fallback), None=inherit global
        if policy.auto_revoke_override is False:
            return 0
        if policy.auto_revoke_override is True:
            if policy.auto_revoke_delay_override is not None and int(policy.auto_revoke_delay_override) > 0:
                return int(policy.auto_revoke_delay_override)
            global_delay = max(0, int(self.settings.auto_revoke_delay))
            return global_delay if global_delay > 0 else 120

        if target_type == "setu" and not self.settings.auto_revoke_setu:
            return 0
        if target_type == "doujinshi" and not self.settings.auto_revoke_doujinshi:
            return 0
        if policy.auto_revoke_delay_override is not None:
            return max(0, int(policy.auto_revoke_delay_override))
        return max(0, int(self.settings.auto_revoke_delay))

    # ------------------------------------------------------------------
    # Background maintenance: persistent revoke queue + temp file cleanup
    # ------------------------------------------------------------------
    async def _maintenance_loop(self) -> None:
        while not self._closed:
            try:
                await self.process_due_revokes()
                self.artifacts.sweep_expired()
                self._prune_expired_search_sessions()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 后台维护循环异常: {exc}")
            await asyncio.sleep(MAINTENANCE_TICK_SECONDS)

    def _prune_expired_search_sessions(self) -> None:
        now = time.monotonic()
        expired = [
            sid
            for sid, sess in self._search_sessions.items()
            if (now - sess.created_at) > SEARCH_SESSION_TTL_SECONDS
        ]
        for sid in expired:
            self._search_sessions.pop(sid, None)

    async def process_due_revokes(self) -> int:
        """Execute due revoke tasks persisted in SQLite; returns count successfully revoked."""
        due_tasks = self.store.fetch_due_revokes(limit=20)
        revoked = 0
        for task in due_tasks:
            bot = self._bot_clients.get(task.platform)
            if bot is None:
                # Bot client not attached yet after restart; retry shortly without dropping immediately
                self.store.mark_revoke_retry(task.task_id, backoff_seconds=20, max_attempts=30)
                continue
            ok = await self._call_onebot_delete_msg(bot, task.message_id)
            if ok:
                self.store.delete_revoke_task(task.task_id)
                revoked += 1
            else:
                self.store.mark_revoke_retry(task.task_id, backoff_seconds=15, max_attempts=3)
        return revoked

    async def _call_onebot_delete_msg(self, bot: Any, message_id: str) -> bool:
        try:
            msg_id_val: Any = int(message_id) if str(message_id).isdigit() else message_id
            if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
                await bot.api.call_action("delete_msg", message_id=msg_id_val)
                return True
            if hasattr(bot, "call_action"):
                await bot.call_action("delete_msg", message_id=msg_id_val)
                return True
            if hasattr(bot, "delete_msg"):
                await bot.delete_msg(message_id=msg_id_val)
                return True
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 自动撤回消息 {message_id} 失败: {exc}")
        return False

    async def _send_and_schedule_revoke(
        self,
        event: AstrMessageEvent,
        chain: List[Any],
        *,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        target_type: str,
        delay_seconds: int,
    ) -> Optional[str]:
        """Send MessageChain via AstrBot (or OneBot action to capture message_id) and enqueue revoke."""
        self._start_maintenance_loop()
        sent_msg_id: Optional[str] = None
        bot = getattr(event, "bot", None)

        # If OneBot/aiocqhttp and auto-revoke is enabled, attempt direct action capture for plain/image
        if delay_seconds > 0 and platform == "aiocqhttp" and bot is not None and not any(
            isinstance(c, (File, Nodes)) for c in chain
        ):
            sent_msg_id = await self._try_onebot_send_msg(bot, group_id, user_id, chain)

        if sent_msg_id is None:
            res = await event.send(MessageChain(chain))
            if isinstance(res, dict) and res.get("message_id"):
                sent_msg_id = str(res["message_id"])
            elif hasattr(res, "message_id") and getattr(res, "message_id"):
                sent_msg_id = str(getattr(res, "message_id"))

        if delay_seconds > 0 and sent_msg_id:
            self.store.enqueue_revoke(
                platform=platform,
                session_id=session_id,
                group_id=group_id,
                user_id=user_id,
                message_id=sent_msg_id,
                target_type=target_type,
                delay_seconds=delay_seconds,
            )
        return sent_msg_id

    async def _try_onebot_send_msg(
        self,
        bot: Any,
        group_id: str,
        user_id: str,
        chain: Sequence[Any],
    ) -> Optional[str]:
        """Send simple Plain+Image chain through OneBot v11 action to reliably capture message_id."""
        call_fn = None
        if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
            call_fn = bot.api.call_action
        elif hasattr(bot, "call_action"):
            call_fn = bot.call_action
        if call_fn is None:
            return None

        segments: List[Dict[str, Any]] = []
        for comp in chain:
            if isinstance(comp, Plain):
                segments.append({"type": "text", "data": {"text": comp.text}})
            elif isinstance(comp, Image):
                raw = getattr(comp, "data", None)
                if isinstance(raw, (bytes, bytearray)):
                    b64 = base64.b64encode(raw).decode("ascii")
                    segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})
                else:
                    return None
            else:
                return None

        try:
            if group_id and group_id.isdigit():
                resp = await call_fn("send_group_msg", group_id=int(group_id), message=segments)
            elif user_id and user_id.isdigit():
                resp = await call_fn("send_private_msg", user_id=int(user_id), message=segments)
            else:
                return None
            if isinstance(resp, dict) and resp.get("message_id"):
                return str(resp["message_id"])
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] OneBot 直发回退标准通道: {exc}")
        return None

    @staticmethod
    def _extract_stream_file_path(resp: Any) -> Optional[str]:
        if isinstance(resp, str) and resp.strip():
            return resp.strip()
        if isinstance(resp, dict):
            for key in ("file_path", "path", "file"):
                val = resp.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            inner = resp.get("data")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
            if isinstance(inner, dict):
                for key in ("file_path", "path", "file"):
                    val = inner.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        return None

    async def _upload_file_via_onebot_stream(
        self,
        call_fn: Any,
        file_path: Path,
        display_name: str,
        *,
        chunk_kb: int = 128,
    ) -> Optional[str]:
        """Upload file in chunks via NapCat/SnowLuma `upload_file_stream`, returning protocol-local path."""
        raw_bytes = await asyncio.to_thread(file_path.read_bytes)
        file_size = len(raw_bytes)
        if file_size == 0:
            return None

        chunk_size = max(32, min(512, int(chunk_kb))) * 1024
        total_chunks = max(1, math.ceil(file_size / chunk_size))
        stream_id = uuid.uuid4().hex
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        ext = file_path.suffix.lower() or ".bin"
        safe_stream_name = f"setubox_{stream_id[:12]}{ext}"
        last_resp: Any = None

        try:
            for idx in range(total_chunks):
                chunk = raw_bytes[idx * chunk_size : (idx + 1) * chunk_size]
                chunk_b64 = base64.b64encode(chunk).decode("ascii")
                last_resp = await call_fn(
                    "upload_file_stream",
                    stream_id=stream_id,
                    chunk_data=chunk_b64,
                    chunk_index=idx,
                    total_chunks=total_chunks,
                    file_size=file_size,
                    filename=safe_stream_name,
                    expected_sha256=sha256_hex,
                    file_retention=300000,
                )

            # Some implementations finalize automatically on the last chunk; otherwise send is_complete=True
            remote_path = self._extract_stream_file_path(last_resp)
            if not remote_path:
                complete_resp = await call_fn(
                    "upload_file_stream",
                    stream_id=stream_id,
                    is_complete=True,
                    expected_sha256=sha256_hex,
                    filename=safe_stream_name,
                )
                remote_path = self._extract_stream_file_path(complete_resp)

            if remote_path:
                logger.info(
                    f"[{PLUGIN_DISPLAY_NAME}] 流式分片上传完成（{total_chunks} 片，{file_size / 1024:.0f} KB）"
                )
                return remote_path
            return None
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] upload_file_stream 不可用或失败: {exc}")
            try:
                await call_fn("upload_file_stream", stream_id=stream_id, reset=True)
            except Exception:
                pass
            return None

    async def _onebot_upload_file_action(
        self,
        call_fn: Any,
        *,
        group_id: str,
        user_id: str,
        file_ref: str,
        display_name: str,
    ) -> Optional[str]:
        """Call OneBot upload_group_file / upload_private_file and return message_id if present."""
        if group_id and group_id.isdigit():
            resp = await call_fn(
                "upload_group_file",
                group_id=int(group_id),
                file=file_ref,
                name=display_name,
            )
        elif user_id and user_id.isdigit():
            resp = await call_fn(
                "upload_private_file",
                user_id=int(user_id),
                file=file_ref,
                name=display_name,
            )
        else:
            raise RuntimeError("缺少有效的群号或用户 ID，无法上传文件")

        if isinstance(resp, dict):
            mid = resp.get("message_id")
            if mid:
                return str(mid)
            inner = resp.get("data")
            if isinstance(inner, dict) and inner.get("message_id"):
                return str(inner["message_id"])
        return None

    async def _send_file_artifact(
        self,
        event: AstrMessageEvent,
        file_path: Path,
        display_name: str,
        notice_text: str,
        *,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        target_type: str,
        delay_seconds: int,
    ) -> None:
        if notice_text:
            await self._send_and_schedule_revoke(
                event,
                [Plain(notice_text)],
                platform=platform,
                session_id=session_id,
                group_id=group_id,
                user_id=user_id,
                target_type=target_type,
                delay_seconds=delay_seconds,
            )

        bot = getattr(event, "bot", None)
        call_fn = None
        if bot is not None:
            if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
                call_fn = bot.api.call_action
            elif hasattr(bot, "call_action"):
                call_fn = bot.call_action

        mode = self.settings.onebot_file_transport
        last_error: Optional[Exception] = None

        # Tier 1 (OneBot / SnowLuma / NapCat): Chunked stream upload solves Docker cross-container ENOENT
        if (
            platform == "aiocqhttp"
            and call_fn is not None
            and mode in ("auto", "stream")
            and self._stream_upload_supported.get(platform, True)
        ):
            remote_path = await self._upload_file_via_onebot_stream(
                call_fn,
                file_path,
                display_name,
                chunk_kb=self.settings.stream_chunk_kb,
            )
            if remote_path:
                try:
                    sent_mid = await self._onebot_upload_file_action(
                        call_fn,
                        group_id=group_id,
                        user_id=user_id,
                        file_ref=remote_path,
                        display_name=display_name,
                    )
                    if delay_seconds > 0 and sent_mid:
                        self.store.enqueue_revoke(
                            platform=platform,
                            session_id=session_id,
                            group_id=group_id,
                            user_id=user_id,
                            message_id=sent_mid,
                            target_type=target_type,
                            delay_seconds=delay_seconds,
                        )
                    return
                except Exception as exc:
                    last_error = exc
                    logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 流式上传后发送群/私聊文件失败: {exc}")
            elif mode == "auto":
                # Avoid repeatedly probing unsupported stream action on legacy adapters
                self._stream_upload_supported[platform] = False

        # Tier 2: Standard AstrBot File component (works natively on same-host OneBot, Telegram, Discord, etc.)
        if mode != "base64":
            file_comp = File(file=str(file_path), name=display_name)
            try:
                await self._send_and_schedule_revoke(
                    event,
                    [file_comp],
                    platform=platform,
                    session_id=session_id,
                    group_id=group_id,
                    user_id=user_id,
                    target_type=target_type,
                    delay_seconds=delay_seconds,
                )
                return
            except Exception as exc:
                last_error = exc
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 标准 File 组件发送失败，尝试协议兜底: {exc}")

        # Tier 3: OneBot direct base64:// fallback (cross-container fallback when stream is unavailable)
        if platform == "aiocqhttp" and call_fn is not None:
            try:
                raw_bytes = await asyncio.to_thread(file_path.read_bytes)
                if len(raw_bytes) <= 45 * 1024 * 1024:
                    b64_uri = "base64://" + base64.b64encode(raw_bytes).decode("ascii")
                    sent_mid = await self._onebot_upload_file_action(
                        call_fn,
                        group_id=group_id,
                        user_id=user_id,
                        file_ref=b64_uri,
                        display_name=display_name,
                    )
                    if delay_seconds > 0 and sent_mid:
                        self.store.enqueue_revoke(
                            platform=platform,
                            session_id=session_id,
                            group_id=group_id,
                            user_id=user_id,
                            message_id=sent_mid,
                            target_type=target_type,
                            delay_seconds=delay_seconds,
                        )
                    return
            except Exception as exc:
                last_error = exc
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] OneBot base64:// 文件上传失败: {exc}")

            # Final fallback: try raw local path via upload_group_file when explicitly forced to local
            if mode == "local":
                try:
                    await self._onebot_upload_file_action(
                        call_fn,
                        group_id=group_id,
                        user_id=user_id,
                        file_ref=str(file_path),
                        display_name=display_name,
                    )
                    return
                except Exception as exc:
                    last_error = exc

        raise RuntimeError(
            f"文件发送失败（请确认协议端支持 upload_file_stream / base64:// 或已挂载共享目录）：{last_error}"
        )

    # ------------------------------------------------------------------
    # Core Business Flows: Setu / Doujinshi / Search / JM
    # ------------------------------------------------------------------
    async def _handle_setu_request(
        self,
        event: AstrMessageEvent,
        body: str,
        *,
        from_llm: bool = False,
    ) -> Optional[str]:
        platform, session_id, group_id, user_id = self._extract_ids(event)
        if not self.settings.setu_enabled:
            return "色图模块当前已关闭。"

        policy = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        if not policy.enabled or not policy.allow_setu:
            return "当前会话未开启色图权限，请联系管理员调整会话策略。"

        parsed = parse_setu_args(body, max_count=self.settings.setu_max_count)
        if parsed.error:
            return parsed.error

        # Enforce session rating guard before hitting any upstream
        effective_rating = policy.rating_mode
        if parsed.requested_rating == "r18":
            if policy.rating_mode == "sfw":
                return "当前会话处于 SFW 安全模式，已拒绝 R18 请求。管理员可通过 /色图模式 r18 或 mix 开启。"
            effective_rating = "r18"
        elif parsed.requested_rating == "sfw":
            effective_rating = "sfw"

        # Expand aliases & enforce unbypassable + custom blocked tags BEFORE cooldown
        aliases = self.store.get_effective_tag_aliases(self.settings)
        blocked_tags = self.store.get_effective_blocked_tags(self.settings)
        expanded_tags = expand_tags(parsed.tags, aliases)
        hit = find_blocked_term(parsed.tags + expanded_tags, custom_blocked=blocked_tags)
        if hit:
            return f"请求包含受限/违禁关键词（{hit}），已拦截。"

        # Check cooldown & daily quota (not yet consumed)
        rem_cd = self._check_cooldown("setu", user_id, self.settings.setu_cooldown_seconds)
        if rem_cd > 0:
            return f"冷却中，请 {rem_cd} 秒后再试。"

        if self.settings.setu_daily_quota > 0 and user_id:
            used = self.store.get_daily_usage(user_id, "setu")
            if used + parsed.count > self.settings.setu_daily_quota:
                left = max(0, self.settings.setu_daily_quota - used)
                return f"今日色图配额不足（剩余 {left}/{self.settings.setu_daily_quota} 张）。"

        exclude_ai = self.settings.exclude_ai_default if parsed.exclude_ai is None else parsed.exclude_ai
        custom_apis = self.store.get_effective_custom_setu_apis(self.settings)
        recent_keys = self.store.get_recent_dedup_keys(session_id)

        artworks, errors = await self.setu_engine.fetch_setu(
            count=parsed.count,
            tags=expanded_tags,
            rating_mode=effective_rating,
            exclude_ai=exclude_ai,
            custom_apis=custom_apis,
            custom_blocked_tags=blocked_tags,
            recent_keys=recent_keys,
        )
        if not artworks:
            err_hint = f"（{errors[0]}）" if errors else ""
            return f"未找到符合条件的安全插画{err_hint}，请更换标签或稍后重试。"

        downloaded = await self.setu_engine.download_artworks(artworks)
        if not downloaded:
            return "插画元数据已获取，但图片下载全部失败，请检查 Pixiv 反代或代理配置。"

        # Apply anti-hash perturbation if enabled
        prepared: List[Tuple[SetuArtwork, bytes]] = []
        for art, raw in downloaded:
            final_bytes = (
                await asyncio.to_thread(perturb_image_bytes, raw)
                if self.settings.anti_hash_perturb
                else raw
            )
            prepared.append((art, final_bytes))

        # Delivery policy
        use_r18_docx = (
            policy.r18_docx_override
            if policy.r18_docx_override is not None
            else self.settings.r18_docx_mode
        )
        delivery_mode = policy.delivery_mode_override or self.settings.setu_delivery_mode
        delay_sec = self._effective_revoke_delay(policy, "setu")
        has_r18 = any(a.r18 for a, _ in prepared)

        if has_r18 and use_r18_docx:
            title_stem = "_".join(expanded_tags[:2]) or "setu_r18"
            docx_bytes = await asyncio.to_thread(
                build_r18_docx,
                prepared,
                doc_title=f"{PLUGIN_DISPLAY_NAME} · {title_stem}",
                anti_hash=False,  # already perturbed above
            )
            file_path, display_name = self.artifacts.write_artifact(title_stem, "docx", docx_bytes)
            notice = (
                f"已将 {len(prepared)} 张图片封装为 DOCX 文档防风控发送"
                + (f"（预计 {delay_sec}s 后自动撤回）" if delay_sec > 0 else "")
            )
            try:
                await self._send_file_artifact(
                    event,
                    file_path,
                    display_name,
                    notice,
                    platform=platform,
                    session_id=session_id,
                    group_id=group_id,
                    user_id=user_id,
                    target_type="setu",
                    delay_seconds=delay_sec,
                )
            except Exception as exc:
                return f"DOCX 文档发送失败：{exc}"
        else:
            use_forward = (
                platform == "aiocqhttp"
                and (
                    delivery_mode == "forward"
                    or (delivery_mode == "auto" and len(prepared) > 1)
                )
            )
            if use_forward:
                self_id = str(getattr(event, "get_self_id", lambda: "10000")() or "10000")
                nodes: List[Node] = []
                for idx, (art, img_bytes) in enumerate(prepared, start=1):
                    meta = f"[{idx}/{len(prepared)}] {art.title} | 画师: {art.author}"
                    if art.pid:
                        meta += f" | PID: {art.pid}"
                    nodes.append(
                        Node(
                            uin=self_id,
                            name=PLUGIN_DISPLAY_NAME,
                            content=[Plain(meta), Image.fromBytes(img_bytes)],
                        )
                    )
                try:
                    await self._send_and_schedule_revoke(
                        event,
                        [Nodes(nodes)],
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        target_type="setu",
                        delay_seconds=delay_sec,
                    )
                except Exception as exc:
                    logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 合并转发失败，降级逐条直发: {exc}")
                    use_forward = False

            if not use_forward:
                for art, img_bytes in prepared:
                    caption = f"{art.title} | 画师: {art.author}"
                    if art.pid:
                        caption += f" | PID: {art.pid}"
                    await self._send_and_schedule_revoke(
                        event,
                        [Plain(caption), Image.fromBytes(img_bytes)],
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        target_type="setu",
                        delay_seconds=delay_sec,
                    )

        # Record cooldown, daily quota & dedup ONLY after successful delivery
        self._mark_cooldown("setu", user_id, self.settings.setu_cooldown_seconds)
        if user_id:
            self.store.increment_daily_usage(user_id, "setu", len(prepared))
        self.store.record_sent_keys(session_id, [a.dedup_key() for a, _ in prepared])

        if from_llm:
            return f"已成功发送 {len(prepared)} 张插画（来源：{'/'.join(sorted({a.source for a, _ in prepared}))}）。"
        return None

    async def _package_and_send_work(
        self,
        event: AstrMessageEvent,
        work: DoujinshiWork,
        *,
        policy: SessionPolicy,
        format_override: Optional[str],
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
    ) -> Optional[str]:
        pages, failed, truncated = await self.dj_engine.download_work_pages(
            work,
            max_pages=self.settings.doujinshi_max_pages,
            concurrency=self.settings.doujinshi_download_concurrency,
        )
        if not pages:
            return f"《{work.title}》全部页图下载失败，请检查网络/代理或切换节点。"

        out_fmt = (format_override or self.settings.doujinshi_format).lower()
        pw = self.settings.doujinshi_password
        if out_fmt == "zip":
            pkg_bytes, encrypted = await asyncio.to_thread(
                build_doujinshi_zip,
                pages,
                max_file_mb=self.settings.doujinshi_max_file_mb,
                password=pw,
            )
            ext = "zip"
        else:
            pkg_bytes, encrypted = await asyncio.to_thread(
                build_doujinshi_pdf,
                pages,
                max_file_mb=self.settings.doujinshi_max_file_mb,
                password=pw,
            )
            ext = "pdf"

        stem = f"{work.title}_JM{work.work_id}" if work.source == "jm" else work.title
        file_path, display_name = self.artifacts.write_artifact(stem, ext, pkg_bytes)
        size_mb = len(pkg_bytes) / (1024 * 1024)
        delay_sec = self._effective_revoke_delay(policy, "doujinshi")

        info_lines = [
            f"已打包《{work.title}》（{len(pages)} 页 · {size_mb:.1f} MB · {ext.upper()}）",
        ]
        if work.source == "jm":
            ch_hint = f" · 第 {work.chapter_index}/{work.total_chapters} 话" if work.total_chapters > 1 else ""
            info_lines.append(f"车牌号：JM{work.work_id}{ch_hint}")
        if truncated > 0:
            info_lines.append(f"提示：原作品超出单本上限，已截取前 {len(pages)} 页（略过 {truncated} 页）。")
        if failed > 0:
            info_lines.append(f"提示：有 {failed} 页下载失败已自动跳过。")
        if encrypted and pw:
            info_lines.append(f"防和谐密码：{pw}")
        if delay_sec > 0:
            info_lines.append(f"将在约 {delay_sec} 秒后自动撤回消息。")

        try:
            await self._send_file_artifact(
                event,
                file_path,
                display_name,
                "\n".join(info_lines),
                platform=platform,
                session_id=session_id,
                group_id=group_id,
                user_id=user_id,
                target_type="doujinshi",
                delay_seconds=delay_sec,
            )
        except Exception as exc:
            return f"本子文件发送失败：{exc}"

        # Record cooldown & quota ONLY after delivery succeeds
        self._mark_cooldown("doujinshi", user_id, self.settings.doujinshi_cooldown_seconds)
        if user_id:
            self.store.increment_daily_usage(user_id, "doujinshi", 1)
        return None

    async def _check_doujinshi_gate(
        self,
        event: AstrMessageEvent,
    ) -> Tuple[Optional[str], Optional[Tuple[str, str, str, str, SessionPolicy]]]:
        platform, session_id, group_id, user_id = self._extract_ids(event)
        if not self.settings.doujinshi_enabled:
            return "本子模块当前已关闭。", None

        policy = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        if not policy.enabled or not policy.allow_doujinshi:
            return "当前会话未开启本子权限，请联系管理员调整会话策略。", None

        if policy.rating_mode == "sfw":
            return "当前会话处于 SFW 安全模式，本子功能默认不可用。管理员可通过 /色图模式 r18 或 mix 放行。", None

        rem_cd = self._check_cooldown("doujinshi", user_id, self.settings.doujinshi_cooldown_seconds)
        if rem_cd > 0:
            return f"本子拉取冷却中，请 {rem_cd} 秒后再试。", None

        if self.settings.doujinshi_daily_quota > 0 and user_id:
            used = self.store.get_daily_usage(user_id, "doujinshi")
            if used >= self.settings.doujinshi_daily_quota:
                return f"今日已达本子配额上限（{self.settings.doujinshi_daily_quota} 本/日）。", None

        return None, (platform, session_id, group_id, user_id, policy)

    async def _handle_doujinshi_request(
        self,
        event: AstrMessageEvent,
        body: str,
        *,
        from_llm: bool = False,
    ) -> Optional[str]:
        parsed = parse_doujinshi_args(body)
        if parsed.error:
            return parsed.error

        aliases = self.store.get_effective_tag_aliases(self.settings)
        blocked_tags = self.store.get_effective_blocked_tags(self.settings)
        expanded = expand_tags(parsed.tags, aliases)
        hit = find_blocked_term(parsed.tags + expanded, custom_blocked=blocked_tags)
        if hit:
            return f"请求包含受限/违禁关键词（{hit}），已拦截。"

        err, gate = await self._check_doujinshi_gate(event)
        if err or gate is None:
            return err
        platform, session_id, group_id, user_id, policy = gate

        work, errors = await self.dj_engine.fetch_random_doujinshi(
            tags=expanded,
            custom_apis=self.store.get_effective_custom_doujinshi_apis(self.settings),
            custom_blocked_tags=blocked_tags,
            jm_domains=self.store.get_effective_jm_domains(self.settings),
        )
        if work is None:
            hint = f"（{'；'.join(errors[:3])}）" if errors else ""
            return f"获取随机本子失败{hint}，请稍后重试或调整标签。"

        err_pkg = await self._package_and_send_work(
            event,
            work,
            policy=policy,
            format_override=parsed.format_override,
            platform=platform,
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
        )
        if err_pkg:
            return err_pkg
        if from_llm:
            return f"已成功打包并发送随机本子《{work.title}》。"
        return None

    async def _handle_jm_request(self, event: AstrMessageEvent, body: str) -> Optional[str]:
        parsed = parse_jm_args(body)
        if parsed.error:
            return parsed.error

        err, gate = await self._check_doujinshi_gate(event)
        if err or gate is None:
            return err
        platform, session_id, group_id, user_id, policy = gate

        blocked_tags = self.store.get_effective_blocked_tags(self.settings)
        try:
            work = await self.dj_engine.fetch_jm_album(
                parsed.work_id,
                chapter_index=parsed.chapter_index,
                custom_blocked_tags=blocked_tags,
                domains=self.store.get_effective_jm_domains(self.settings),
            )
        except ValueError as exc:
            return str(exc)
        except HttpRequestError as exc:
            return f"拉取 JM{parsed.work_id} 失败：{exc}"

        return await self._package_and_send_work(
            event,
            work,
            policy=policy,
            format_override=parsed.format_override,
            platform=platform,
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
        )

    async def _handle_search_doujinshi(self, event: AstrMessageEvent, keyword: str) -> Optional[str]:
        kw = (keyword or "").strip()
        if not kw:
            return "请输入搜索关键词，例如：/搜本子 碧蓝档案"

        aliases = self.store.get_effective_tag_aliases(self.settings)
        blocked_tags = self.store.get_effective_blocked_tags(self.settings)
        expanded = expand_tags([kw], aliases)
        hit = find_blocked_term([kw] + expanded, custom_blocked=blocked_tags)
        if hit:
            return f"搜索词命中受限/违禁词（{hit}），已拦截。"

        platform, session_id, group_id, user_id = self._extract_ids(event)
        if not self.settings.doujinshi_enabled:
            return "本子模块当前已关闭。"
        policy = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        if not policy.enabled or not policy.allow_doujinshi:
            return "当前会话未开启本子权限。"
        if policy.rating_mode == "sfw":
            return "当前会话处于 SFW 安全模式，搜本功能需管理员开启 mix 或 r18 模式。"

        search_kw = expanded[0] if expanded else kw
        try:
            items = await self.dj_engine.search_jm(
                search_kw,
                limit=8,
                custom_blocked_tags=blocked_tags,
                domains=self.store.get_effective_jm_domains(self.settings),
            )
        except HttpRequestError as exc:
            return f"搜本失败：{exc}"

        if not items:
            return f"未搜索到与「{kw}」相关的合规作品。"

        # Fetch cover thumbnails concurrently (best-effort; fallback gradient cover on failure)
        async def _get_cover(item: DoujinshiSearchItem) -> Tuple[str, Optional[bytes]]:
            if not item.cover_url:
                return item.work_id, None
            try:
                raw = await self.http.download_bytes(item.cover_url, max_bytes=3 * 1024 * 1024, timeout_seconds=6.0)
                return item.work_id, raw
            except Exception:
                return item.work_id, None

        cover_pairs = await asyncio.gather(*(_get_cover(it) for it in items))
        covers = {wid: raw for wid, raw in cover_pairs if raw}

        async with self._get_session_lock(session_id):
            self._search_sessions[session_id] = SearchPickSession(
                keyword=kw,
                items=items,
                created_at=time.monotonic(),
                requester_id=user_id,
            )

        try:
            card_png = await asyncio.to_thread(
                render_search_results_card, kw, items, covers, self.settings.font_path
            )
            await event.send(MessageChain([Image.fromBytes(card_png)]))
        except FontUnavailable:
            await event.send(MessageChain([Plain(format_search_results_text(kw, items))]))
        return None

    # ------------------------------------------------------------------
    # Slash Commands (Zero-Conflict Registry)
    # ------------------------------------------------------------------
    @filter.command("色图", alias={"涩图", "瑟图", "来点色图", "setu"})
    async def cmd_setu(self, event: AstrMessageEvent):
        """多源色图检索：/色图 [数量] [标签...] [r18|sfw]"""
        body = command_body(event.get_message_str())
        msg = await self._handle_setu_request(event, body)
        if msg:
            yield event.plain_result(msg)

    @filter.command("本子", alias={"随机本子", "来份本子", "doujinshi"})
    async def cmd_doujinshi(self, event: AstrMessageEvent):
        """随机拉取本子并打包发送：/本子 [标签...] [pdf|zip]"""
        body = command_body(event.get_message_str())
        msg = await self._handle_doujinshi_request(event, body)
        if msg:
            yield event.plain_result(msg)

    @filter.command("搜本子", alias={"查本子", "搜索本子", "找本子"})
    async def cmd_search_doujinshi(self, event: AstrMessageEvent):
        """关键词搜索 JM 本子并生成选本图文卡片：/搜本子 <关键词>"""
        body = command_body(event.get_message_str())
        msg = await self._handle_search_doujinshi(event, body)
        if msg:
            yield event.plain_result(msg)

    @filter.command("jm", alias={"车牌", "看本子", "本子id"})
    async def cmd_jm(self, event: AstrMessageEvent):
        """通过 JM 车牌号直取打包：/jm <车牌号> [章节序号] [pdf|zip]"""
        body = command_body(event.get_message_str())
        msg = await self._handle_jm_request(event, body)
        if msg:
            yield event.plain_result(msg)

    @filter.command("色图帮助", alias={"涩图帮助", "本子帮助", "setu帮助"})
    async def cmd_help(self, event: AstrMessageEvent):
        """展示涩图本子盒子图形化命令速查菜单。"""
        _, session_id, group_id, user_id = self._extract_ids(event)
        policy = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        try:
            png = await asyncio.to_thread(render_help_menu, self.settings, policy, self.settings.font_path)
            yield event.chain_result([Image.fromBytes(png)])
        except FontUnavailable:
            yield event.plain_result(format_help_menu_text(self.settings, policy))

    @filter.command("色图状态", alias={"涩图状态", "本子状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看当前会话分级、各数据源健康度与撤回队列统计。"""
        _, session_id, group_id, user_id = self._extract_ids(event)
        policy = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        health = self.http.list_health()
        pending = len(self.store.list_revoke_tasks(limit=200))
        try:
            png = await asyncio.to_thread(
                render_status_card, self.settings, policy, health, pending, self.settings.font_path
            )
            yield event.chain_result([Image.fromBytes(png)])
        except FontUnavailable:
            yield event.plain_result(format_status_text(self.settings, policy, health, pending))

    @filter.command("色图模式", alias={"涩图模式", "本子模式"})
    async def cmd_set_mode(self, event: AstrMessageEvent):
        """管理员热切换当前会话分级模式：/色图模式 <sfw|mix|r18>"""
        _, session_id, group_id, user_id = self._extract_ids(event)
        if not self._is_admin(event, user_id):
            yield event.plain_result("权限不足：仅管理员可切换会话分级模式。")
            return
        mode = command_body(event.get_message_str()).strip().lower()
        if mode not in VALID_RATING_MODES:
            yield event.plain_result("用法：/色图模式 <sfw|mix|r18>（例如 /色图模式 mix）")
            return
        cur = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        cur.session_id = session_id
        cur.rating_mode = mode
        self.store.upsert_session_policy(cur)
        yield event.plain_result(f"已将当前会话分级模式切换为：{mode.upper()}（持久化立即生效）。")

    @filter.command("色图开关", alias={"涩图开关", "本子开关"})
    async def cmd_toggle_session(self, event: AstrMessageEvent):
        """管理员按会话开关功能：/色图开关 <开|关> [色图|本子]"""
        _, session_id, group_id, user_id = self._extract_ids(event)
        if not self._is_admin(event, user_id):
            yield event.plain_result("权限不足：仅管理员可操作会话开关。")
            return
        parts = command_body(event.get_message_str()).split()
        if not parts:
            yield event.plain_result("用法：/色图开关 <开|关> [色图|本子]（如 /色图开关 关 本子）")
            return
        action = parts[0].strip().lower()
        if action in {"开", "开启", "on", "enable", "true", "1"}:
            flag = True
        elif action in {"关", "关闭", "off", "disable", "false", "0"}:
            flag = False
        else:
            yield event.plain_result("首个参数需为「开」或「关」，例如：/色图开关 关 本子")
            return

        target = parts[1].strip().lower() if len(parts) > 1 else "all"
        cur = self.store.resolve_effective_policy(self.settings, session_id, group_id, user_id)
        cur.session_id = session_id
        if target in {"色图", "涩图", "setu"}:
            cur.allow_setu = flag
            label = "色图模块"
        elif target in {"本子", "doujinshi", "jm"}:
            cur.allow_doujinshi = flag
            label = "本子模块"
        else:
            cur.enabled = flag
            label = "整个插件"
        self.store.upsert_session_policy(cur)
        yield event.plain_result(f"已在本会话{'开启' if flag else '关闭'}{label}。")

    @filter.command("色图重置冷却", alias={"重置色图冷却", "解除色图冷却"})
    async def cmd_reset_cooldown(self, event: AstrMessageEvent):
        """管理员解除异常数据源冷却：/色图重置冷却 [数据源名]"""
        _, _, _, user_id = self._extract_ids(event)
        if not self._is_admin(event, user_id):
            yield event.plain_result("权限不足：仅管理员可重置数据源冷却。")
            return
        name = command_body(event.get_message_str()).strip() or None
        count = self.http.reset_cooldown(name)
        yield event.plain_result(
            f"已解除 {count} 个数据源的异常冷却状态。" if count else "当前没有处于冷却期的数据源。"
        )

    # ------------------------------------------------------------------
    # Message Listener: Search Selection Reply + Anchored Natural Language
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message_interaction(self, event: AstrMessageEvent):
        """Handle numbered selection after /搜本子 and anchored natural-language phrases."""
        text = (event.get_message_str() or "").strip()
        if not text or text.startswith(("/", "!", "！", "\\", ".", "。")):
            return

        _, session_id, _, _ = self._extract_ids(event)

        # 1. Active /搜本子 numeric pick reply (protected by per-session asyncio.Lock)
        if text.isdigit():
            picked_item: Optional[DoujinshiSearchItem] = None
            async with self._get_session_lock(session_id):
                sess = self._search_sessions.get(session_id)
                if sess is not None:
                    if (time.monotonic() - sess.created_at) > SEARCH_SESSION_TTL_SECONDS:
                        self._search_sessions.pop(session_id, None)
                    else:
                        idx = int(text)
                        if 1 <= idx <= len(sess.items):
                            picked_item = sess.items[idx - 1]
                            self._search_sessions.pop(session_id, None)
            if picked_item is not None:
                if hasattr(event, "stop_event"):
                    event.stop_event()
                msg = await self._handle_jm_request(event, picked_item.work_id)
                if msg:
                    yield event.plain_result(msg)
                return

        # 2. Anchored natural language triggers (optional, toggleable)
        if not self.settings.natural_language_enabled:
            return
        intent = parse_natural_language(text)
        if intent is None:
            return

        if hasattr(event, "stop_event"):
            event.stop_event()

        if intent.kind == "setu":
            msg = await self._handle_setu_request(event, intent.body)
        elif intent.kind == "doujinshi":
            msg = await self._handle_doujinshi_request(event, intent.body)
        elif intent.kind == "jm":
            msg = await self._handle_jm_request(event, intent.body)
        else:
            msg = None

        if msg:
            yield event.plain_result(msg)

    # ------------------------------------------------------------------
    # Optional AstrBot LLM Function Tools
    # ------------------------------------------------------------------
    @filter.llm_tool(name="get_setu_image")
    async def tool_get_setu_image(
        self,
        event: AstrMessageEvent,
        tags: str = "",
        count: int = 1,
        r18: bool = False,
    ) -> str:
        """获取动漫插画/色图并发送到当前聊天窗口。

        Args:
            tags(string): 可选搜索标签，多个标签用空格或逗号分隔，例如 "碧蓝档案 白丝"。
            count(number): 获取图片张数，范围 1 到 5，默认 1。
            r18(boolean): 是否请求 R18 内容，仅在会话已开启 R18/MIX 模式时有效，默认 false。
        """
        if not self.settings.llm_tools_enabled:
            return "插件管理员未开启 LLM 自动调图工具（请在插件配置开启 llm_tools_enabled）。"
        parts = [str(max(1, min(self.settings.setu_max_count, int(count or 1))))]
        if tags and tags.strip():
            parts.append(tags.strip())
        if r18:
            parts.append("r18")
        res = await self._handle_setu_request(event, " ".join(parts), from_llm=True)
        return res or "插画已发送。"

    @filter.llm_tool(name="get_random_doujinshi")
    async def tool_get_random_doujinshi(
        self,
        event: AstrMessageEvent,
        tags: str = "",
    ) -> str:
        """随机拉取一部同人本子并打包为 PDF/ZIP 文件发送到当前会话。

        Args:
            tags(string): 可选标签过滤，例如 "碧蓝档案"。
        """
        if not self.settings.llm_tools_enabled:
            return "插件管理员未开启 LLM 自动本子工具（请在插件配置开启 llm_tools_enabled）。"
        res = await self._handle_doujinshi_request(event, (tags or "").strip(), from_llm=True)
        return res or "本子已打包发送。"
