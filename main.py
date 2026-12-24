from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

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
from .models import DoujinshiSearchBatch, DoujinshiSearchItem, DoujinshiWork, SessionPolicy, SetuArtwork
from .packager import (
    TempArtifactManager,
    build_doujinshi_pdf,
    build_doujinshi_zip,
    build_r18_docx,
    perturb_image_bytes,
    process_setu_image_bytes,
)
from .safety import (
    command_body,
    expand_tags,
    find_blocked_term,
    parse_doujinshi_args,
    parse_jm_args,
    parse_natural_language,
    parse_search_doujinshi_args,
    parse_search_session_reply,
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

SEARCH_SESSION_TTL_SECONDS = 90.0
SEARCH_PAGE_SIZE = 8
SEARCH_MAX_API_FETCH_PER_FLIP = 6
MAINTENANCE_TICK_SECONDS = 5.0


class GroupFileSpaceFullError(RuntimeError):
    """Raised when QQ group permanent file quota is full (code=-403) and cannot upload directly."""

    def __init__(self, message: str, *, remote_file_ref: str = "", deleted_count: int = 0):
        super().__init__(message)
        self.remote_file_ref = remote_file_ref
        self.deleted_count = deleted_count


@dataclass
class SearchPickSession:
    display_keyword: str
    search_keyword: str
    cached_items: List[DoujinshiSearchItem] = field(default_factory=list)
    seen_ids: Set[str] = field(default_factory=set)
    cover_cache: Dict[str, bytes] = field(default_factory=dict)
    page: int = 1
    page_size: int = SEARCH_PAGE_SIZE
    fetched_api_pages: int = 0
    seen_raw_count: int = 0
    has_more_api: bool = True
    total_hint: int = 0
    created_at: float = 0.0
    requester_id: str = ""

    @property
    def items(self) -> List[DoujinshiSearchItem]:
        start = max(0, self.page - 1) * self.page_size
        return self.cached_items[start : start + self.page_size]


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
            if task.message_id.startswith(("group_file:", "group_file_name:")):
                ok = await self._call_onebot_delete_group_file_task(bot, task.group_id, task.message_id)
            else:
                ok = await self._call_onebot_delete_msg(bot, task.message_id)
            if ok:
                self.store.delete_revoke_task(task.task_id)
                revoked += 1
            else:
                self.store.mark_revoke_retry(task.task_id, backoff_seconds=15, max_attempts=3)
        return revoked

    @staticmethod
    def _get_onebot_call_fn(bot: Any) -> Optional[Any]:
        if bot is None:
            return None
        if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
            return bot.api.call_action
        if hasattr(bot, "call_action"):
            return bot.call_action
        return None

    @staticmethod
    def _is_group_file_space_full_error(exc: Exception) -> bool:
        text = str(exc or "").lower()
        markers = (
            "永久空间不足",
            "空间不足",
            "容量不足",
            "文件数量已达上限",
            "文件个数超过",
            "code=-403",
            "code': -403",
            "code\": -403",
            "retcode=-403",
        )
        return any(m in text for m in markers)

    @staticmethod
    def _extract_group_files_list(resp: Any) -> List[Dict[str, Any]]:
        if isinstance(resp, dict):
            if isinstance(resp.get("files"), list):
                return [f for f in resp["files"] if isinstance(f, dict)]
            inner = resp.get("data")
            if isinstance(inner, dict) and isinstance(inner.get("files"), list):
                return [f for f in inner["files"] if isinstance(f, dict)]
        return []

    async def _resolve_onebot_self_id(self, call_fn: Any, event: Optional[AstrMessageEvent] = None) -> str:
        if event is not None:
            try:
                sid = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
                if sid and sid.isdigit():
                    return sid
            except Exception:
                pass
        try:
            info = await call_fn("get_login_info")
            if isinstance(info, dict):
                uid = info.get("user_id") or (info.get("data") or {}).get("user_id")
                if uid:
                    return str(uid).strip()
        except Exception:
            pass
        return ""

    async def _delete_onebot_group_file(
        self,
        call_fn: Any,
        group_id: str,
        file_id: str,
        busid: int = 102,
    ) -> bool:
        if not (group_id and group_id.isdigit() and file_id):
            return False
        gid = int(group_id)
        for kwargs in (
            {"group_id": gid, "file_id": file_id, "busid": int(busid or 102)},
            {"group_id": gid, "file_id": file_id, "bus_id": int(busid or 102)},
            {"group_id": gid, "file_id": file_id},
        ):
            try:
                await call_fn("delete_group_file", **kwargs)
                return True
            except TypeError:
                continue
            except Exception as exc:
                low = str(exc).lower()
                if "not found" in low or "不存在" in low or "已删除" in low:
                    return True
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] delete_group_file({file_id}) 失败: {exc}")
                return False
        return False

    async def _call_onebot_delete_group_file_task(self, bot: Any, group_id: str, token: str) -> bool:
        call_fn = self._get_onebot_call_fn(bot)
        if call_fn is None or not (group_id and group_id.isdigit()):
            return True
        if token.startswith("group_file:"):
            parts = token.split(":", 2)
            file_id = parts[1] if len(parts) > 1 else ""
            busid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 102
            return await self._delete_onebot_group_file(call_fn, group_id, file_id, busid=busid)

        if token.startswith("group_file_name:"):
            target_name = token[len("group_file_name:") :]
            self_id = await self._resolve_onebot_self_id(call_fn)
            try:
                resp = await call_fn("get_group_root_files", group_id=int(group_id))
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 撤回删文件查询群根目录失败: {exc}")
                return False
            files = self._extract_group_files_list(resp)
            matches = [
                f
                for f in files
                if str(f.get("file_name") or "") == target_name
                and (not self_id or str(f.get("uploader") or "") == self_id)
            ]
            if not matches:
                # Already deleted manually or expired
                return True
            matches.sort(key=lambda f: int(f.get("upload_time") or 0), reverse=True)
            chosen = matches[0]
            fid = str(chosen.get("file_id") or "")
            busid = int(chosen.get("busid") or chosen.get("bus_id") or 102)
            return await self._delete_onebot_group_file(call_fn, group_id, fid, busid=busid)
        return True

    async def _cleanup_bot_old_group_files(
        self,
        call_fn: Any,
        *,
        group_id: str,
        self_id: str,
        needed_bytes: int,
        max_delete: int = 10,
    ) -> Tuple[int, int]:
        """Delete oldest bot-uploaded PDF/ZIP/DOCX files in group root to reclaim permanent quota."""
        if not (group_id and group_id.isdigit() and self_id):
            return 0, 0
        try:
            resp = await call_fn("get_group_root_files", group_id=int(group_id))
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 获取群文件列表以自动清理空间失败: {exc}")
            return 0, 0

        files = self._extract_group_files_list(resp)
        # Strictly delete ONLY files uploaded by this bot with plugin output extensions
        bot_files = [
            f
            for f in files
            if str(f.get("uploader") or "").strip() == self_id
            and str(f.get("file_name") or "").lower().endswith((".pdf", ".zip", ".docx"))
            and str(f.get("file_id") or "").strip()
        ]
        bot_files.sort(key=lambda f: int(f.get("upload_time") or 0))

        deleted = 0
        freed_bytes = 0
        target_bytes = max(1, int(needed_bytes)) + 512 * 1024
        for entry in bot_files:
            if deleted >= max_delete:
                break
            fid = str(entry.get("file_id") or "").strip()
            busid = int(entry.get("busid") or entry.get("bus_id") or 102)
            fsize = int(entry.get("file_size") or 0)
            ok = await self._delete_onebot_group_file(call_fn, group_id, fid, busid=busid)
            if ok:
                deleted += 1
                freed_bytes += max(0, fsize)
                if freed_bytes >= target_bytes:
                    break
        if deleted > 0:
            logger.info(
                f"[{PLUGIN_DISPLAY_NAME}] 群 {group_id} 永久空间不足，已自动清理 {deleted} 个机器人旧群文件（释放约 {freed_bytes / (1024 * 1024):.1f} MB）"
            )
        return deleted, freed_bytes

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
        force_private: bool = False,
    ) -> Tuple[Optional[str], Optional[str], int]:
        """Call OneBot upload_group_file / upload_private_file; returns (message_id, file_id, busid)."""
        if not force_private and group_id and group_id.isdigit():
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

        mid: Optional[str] = None
        fid: Optional[str] = None
        busid: int = 102
        if isinstance(resp, dict):
            payload = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            raw_mid = resp.get("message_id") or payload.get("message_id")
            if raw_mid:
                mid = str(raw_mid)
            raw_fid = resp.get("file_id") or payload.get("file_id")
            if raw_fid:
                fid = str(raw_fid)
            raw_busid = resp.get("busid") or resp.get("bus_id") or payload.get("busid") or payload.get("bus_id")
            if raw_busid is not None and str(raw_busid).isdigit():
                busid = int(raw_busid)
        return mid, fid, busid

    async def _try_onebot_upload_with_quota_recovery(
        self,
        event: AstrMessageEvent,
        call_fn: Any,
        *,
        file_ref: str,
        file_size: int,
        display_name: str,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        target_type: str,
        delay_seconds: int,
        allow_private_fallback: bool = True,
    ) -> Tuple[bool, str]:
        """Upload file via OneBot with automatic -403 permanent-space cleanup & optional private-chat fallback.

        Returns (sent_to_private, extra_note).
        """
        extra_note = ""
        try:
            sent_mid, file_id, busid = await self._onebot_upload_file_action(
                call_fn,
                group_id=group_id,
                user_id=user_id,
                file_ref=file_ref,
                display_name=display_name,
            )
        except Exception as exc:
            if not (group_id and group_id.isdigit() and self._is_group_file_space_full_error(exc)):
                raise

            # QQ group permanent file quota full (-403):
            # Step A: Reclaim space by deleting ONLY oldest bot-uploaded PDF/ZIP/DOCX files and retry group upload
            self_id = await self._resolve_onebot_self_id(call_fn, event)
            deleted_cnt, _ = await self._cleanup_bot_old_group_files(
                call_fn,
                group_id=group_id,
                self_id=self_id,
                needed_bytes=file_size,
            )
            retried_ok = False
            sent_mid, file_id, busid = None, None, 102
            if deleted_cnt > 0:
                try:
                    sent_mid, file_id, busid = await self._onebot_upload_file_action(
                        call_fn,
                        group_id=group_id,
                        user_id=user_id,
                        file_ref=file_ref,
                        display_name=display_name,
                    )
                    retried_ok = True
                    extra_note = f"（群永久空间已满，已自动清理 {deleted_cnt} 个历史机器人群文件并重传成功）"
                except Exception as retry_exc:
                    exc = retry_exc
                    logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 清理机器人旧群文件后重传仍失败: {retry_exc}")

            if not retried_ok:
                if not allow_private_fallback:
                    raise GroupFileSpaceFullError(
                        f"当前 QQ 群永久文件空间已满（code=-403，已尝试清理 {deleted_cnt} 个机器人旧群文件）：{exc}",
                        remote_file_ref=file_ref,
                        deleted_count=deleted_cnt,
                    ) from exc

                # Step B: Fall back to private offline file transfer (does not consume group permanent quota)
                private_err = "缺少有效用户 QQ 号"
                if user_id and user_id.isdigit():
                    try:
                        p_mid, _, _ = await self._onebot_upload_file_action(
                            call_fn,
                            group_id=group_id,
                            user_id=user_id,
                            file_ref=file_ref,
                            display_name=display_name,
                            force_private=True,
                        )
                        if delay_seconds > 0 and p_mid:
                            self.store.enqueue_revoke(
                                platform=platform,
                                session_id=session_id,
                                group_id="",
                                user_id=user_id,
                                message_id=p_mid,
                                target_type=target_type,
                                delay_seconds=delay_seconds,
                            )
                        return (
                            True,
                            "提示：当前 QQ 群永久文件空间已满（code=-403），已自动改发至你的私聊，请注意查收！",
                        )
                    except Exception as p_exc:
                        private_err = str(p_exc)
                        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 群空间满降级私聊文件发送失败: {p_exc}")

                raise GroupFileSpaceFullError(
                    f"当前 QQ 群永久文件空间已满（code=-403），已尝试自动清理机器人旧群文件（清理 {deleted_cnt} 个）"
                    f"及转私聊发送均未成功（{private_err}）。请群管理员清理群文件列表后重试，或添加机器人好友后重试。",
                    remote_file_ref=file_ref,
                    deleted_count=deleted_cnt,
                ) from exc

        # Group/private upload succeeded: schedule chat message revoke & optional group-file cleanup
        if delay_seconds > 0:
            if sent_mid:
                self.store.enqueue_revoke(
                    platform=platform,
                    session_id=session_id,
                    group_id=group_id,
                    user_id=user_id,
                    message_id=sent_mid,
                    target_type=target_type,
                    delay_seconds=delay_seconds,
                )
            if group_id and group_id.isdigit() and self.settings.auto_delete_group_file_on_revoke:
                gf_token = f"group_file:{file_id}:{busid}" if file_id else f"group_file_name:{display_name}"
                self.store.enqueue_revoke(
                    platform=platform,
                    session_id=session_id,
                    group_id=group_id,
                    user_id=user_id,
                    message_id=gf_token,
                    target_type=target_type,
                    delay_seconds=delay_seconds,
                )
        return False, extra_note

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
        allow_private_fallback: bool = True,
    ) -> None:
        bot = getattr(event, "bot", None)
        call_fn = self._get_onebot_call_fn(bot)
        mode = self.settings.onebot_file_transport
        file_size = file_path.stat().st_size if file_path.exists() else 0
        last_error: Optional[Exception] = None

        async def _emit_notice(extra_note: str = "") -> None:
            combined = "\n".join(p for p in (notice_text, extra_note) if p).strip()
            if combined:
                await self._send_and_schedule_revoke(
                    event,
                    [Plain(combined)],
                    platform=platform,
                    session_id=session_id,
                    group_id=group_id,
                    user_id=user_id,
                    target_type=target_type,
                    delay_seconds=delay_seconds,
                )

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
                    _, extra_note = await self._try_onebot_upload_with_quota_recovery(
                        event,
                        call_fn,
                        file_ref=remote_path,
                        file_size=file_size,
                        display_name=display_name,
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        target_type=target_type,
                        delay_seconds=delay_seconds,
                        allow_private_fallback=allow_private_fallback,
                    )
                    await _emit_notice(extra_note)
                    return
                except Exception as exc:
                    if isinstance(exc, GroupFileSpaceFullError) or self._is_group_file_space_full_error(exc):
                        raise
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
                await _emit_notice()
                return
            except Exception as exc:
                last_error = exc
                if self._is_group_file_space_full_error(exc) and platform == "aiocqhttp" and call_fn is not None:
                    # Standard File hit -403 on same-host OneBot -> run quota recovery via OneBot API
                    try:
                        _, extra_note = await self._try_onebot_upload_with_quota_recovery(
                            event,
                            call_fn,
                            file_ref=str(file_path),
                            file_size=file_size,
                            display_name=display_name,
                            platform=platform,
                            session_id=session_id,
                            group_id=group_id,
                            user_id=user_id,
                            target_type=target_type,
                            delay_seconds=delay_seconds,
                            allow_private_fallback=allow_private_fallback,
                        )
                        await _emit_notice(extra_note)
                        return
                    except Exception as rec_exc:
                        raise rec_exc
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 标准 File 组件发送失败，尝试协议兜底: {exc}")

        # Tier 3: OneBot direct base64:// fallback (cross-container fallback when stream is unavailable)
        if platform == "aiocqhttp" and call_fn is not None:
            try:
                raw_bytes = await asyncio.to_thread(file_path.read_bytes)
                if len(raw_bytes) <= 45 * 1024 * 1024:
                    b64_uri = "base64://" + base64.b64encode(raw_bytes).decode("ascii")
                    _, extra_note = await self._try_onebot_upload_with_quota_recovery(
                        event,
                        call_fn,
                        file_ref=b64_uri,
                        file_size=len(raw_bytes),
                        display_name=display_name,
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        target_type=target_type,
                        delay_seconds=delay_seconds,
                        allow_private_fallback=allow_private_fallback,
                    )
                    await _emit_notice(extra_note)
                    return
            except Exception as exc:
                if isinstance(exc, GroupFileSpaceFullError) or self._is_group_file_space_full_error(exc):
                    raise
                last_error = exc
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] OneBot base64:// 文件上传失败: {exc}")

            # Final fallback: try raw local path via upload_group_file when explicitly forced to local
            if mode == "local":
                try:
                    _, extra_note = await self._try_onebot_upload_with_quota_recovery(
                        event,
                        call_fn,
                        file_ref=str(file_path),
                        file_size=file_size,
                        display_name=display_name,
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        target_type=target_type,
                        delay_seconds=delay_seconds,
                        allow_private_fallback=allow_private_fallback,
                    )
                    await _emit_notice(extra_note)
                    return
                except Exception as exc:
                    if isinstance(exc, GroupFileSpaceFullError) or self._is_group_file_space_full_error(exc):
                        raise
                    last_error = exc

        raise RuntimeError(
            f"文件发送失败（请确认协议端支持 upload_file_stream / base64:// 或已挂载共享目录）：{last_error}"
        )

    @staticmethod
    def _is_delivery_unconfirmed_error(exc: Exception) -> bool:
        low = str(exc or "").lower()
        return "delivery was not confirmed" in low or "no message receipt" in low

    async def _confirm_group_forward_delivery(
        self,
        call_fn: Any,
        *,
        group_id: str,
        self_id: str,
        sent_after_ts: float,
    ) -> Tuple[bool, Optional[str]]:
        """Verify whether an 'unconfirmed' SnowLuma forward actually landed in group history."""
        if not (group_id and group_id.isdigit()):
            return False, None
        await asyncio.sleep(2.2)
        try:
            resp = await call_fn("get_group_msg_history", group_id=int(group_id), count=6)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 查询群历史核验转发回执失败: {exc}")
            return False, None

        msgs: List[Dict[str, Any]] = []
        if isinstance(resp, dict):
            if isinstance(resp.get("messages"), list):
                msgs = [m for m in resp["messages"] if isinstance(m, dict)]
            elif isinstance(resp.get("data"), dict) and isinstance(resp["data"].get("messages"), list):
                msgs = [m for m in resp["data"]["messages"] if isinstance(m, dict)]
        elif isinstance(resp, list):
            msgs = [m for m in resp if isinstance(m, dict)]

        for msg in reversed(msgs):
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
            uid = str(msg.get("user_id") or sender.get("user_id") or "").strip()
            if self_id and uid and uid != self_id:
                continue
            msg_time = float(msg.get("time") or 0)
            if msg_time > 0 and msg_time < (sent_after_ts - 5):
                continue
            raw_m = msg.get("message")
            raw_str = str(msg.get("raw_message") or "")
            is_fwd = "[CQ:forward" in raw_str or "[聊天记录]" in raw_str
            if not is_fwd and isinstance(raw_m, list):
                is_fwd = any(isinstance(s, dict) and s.get("type") == "forward" for s in raw_m)
            if is_fwd:
                mid = str(msg.get("message_id") or "").strip() or None
                logger.info(f"[{PLUGIN_DISPLAY_NAME}] 经群历史核验，合并转发聊天记录已成功送达（msg_id={mid}）")
                return True, mid
        return False, None

    async def _dispatch_onebot_forward_messages(
        self,
        call_fn: Any,
        ob_messages: List[Dict[str, Any]],
        *,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        self_id: str,
        target_type: str,
        delay_seconds: int,
    ) -> Tuple[bool, Optional[Exception]]:
        """Call OneBot send_group_forward_msg (with SnowLuma unconfirmed-delivery verification)."""
        last_ob_exc: Optional[Exception] = None
        for action, kwargs in (
            ("send_group_forward_msg", {"group_id": int(group_id), "messages": ob_messages}),
            ("send_forward_msg", {"message_type": "group", "group_id": int(group_id), "messages": ob_messages}),
        ):
            sent_ts = time.time()
            try:
                resp = await call_fn(action, **kwargs)
                mid: Optional[str] = None
                if isinstance(resp, dict):
                    payload = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                    raw_mid = resp.get("message_id") or payload.get("message_id")
                    if raw_mid:
                        mid = str(raw_mid)
                elif isinstance(resp, (int, str)) and str(resp).isdigit():
                    mid = str(resp)
                if delay_seconds > 0 and mid:
                    self.store.enqueue_revoke(
                        platform=platform,
                        session_id=session_id,
                        group_id=group_id,
                        user_id=user_id,
                        message_id=mid,
                        target_type=target_type,
                        delay_seconds=delay_seconds,
                    )
                return True, None
            except Exception as exc:
                last_ob_exc = exc
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] OneBot {action} 发送合并转发失败: {exc}")
                if self._is_delivery_unconfirmed_error(exc):
                    confirmed, conf_mid = await self._confirm_group_forward_delivery(
                        call_fn,
                        group_id=group_id,
                        self_id=self_id,
                        sent_after_ts=sent_ts,
                    )
                    if confirmed:
                        if delay_seconds > 0 and conf_mid:
                            self.store.enqueue_revoke(
                                platform=platform,
                                session_id=session_id,
                                group_id=group_id,
                                user_id=user_id,
                                message_id=conf_mid,
                                target_type=target_type,
                                delay_seconds=delay_seconds,
                            )
                        return True, None
                    # QQ silently dropped this payload shape (result=0 sequence=null); don't spam identical retry
                    break
        return False, last_ob_exc

    @staticmethod
    def _build_ob_node(
        self_id: str,
        nickname: str,
        content: Any,
    ) -> Dict[str, Any]:
        return {
            "type": "node",
            "data": {
                "user_id": self_id,
                "nickname": nickname,
                "uin": self_id,
                "name": nickname,
                "content": content,
            },
        }

    async def _send_forward_entries(
        self,
        event: AstrMessageEvent,
        entries: Sequence[Tuple[str, Sequence[bytes]]],
        *,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        target_type: str,
        delay_seconds: int,
    ) -> None:
        """Send merged forward chat history with guaranteed base64:// images on OneBot (SnowLuma/NapCat).

        Each entry is `(optional_text, list_of_image_bytes)`.
        """
        bot = getattr(event, "bot", None)
        call_fn = self._get_onebot_call_fn(bot)
        self_id = (
            await self._resolve_onebot_self_id(call_fn, event)
            if call_fn is not None
            else str(getattr(event, "get_self_id", lambda: "10000")() or "10000")
        ) or "10000"

        # Prefer direct OneBot v11 send_group_forward_msg with explicit base64:// image segments
        if platform == "aiocqhttp" and call_fn is not None and group_id and group_id.isdigit():
            ob_messages: List[Dict[str, Any]] = []
            for text, img_list in entries:
                segs: List[Dict[str, Any]] = []
                if text:
                    segs.append({"type": "text", "data": {"text": text}})
                for raw in img_list:
                    if isinstance(raw, (bytes, bytearray)) and raw:
                        b64 = base64.b64encode(raw).decode("ascii")
                        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
                if segs:
                    ob_messages.append(self._build_ob_node(self_id, PLUGIN_DISPLAY_NAME, segs))

            if not ob_messages:
                return

            ok, last_ob_exc = await self._dispatch_onebot_forward_messages(
                call_fn,
                ob_messages,
                platform=platform,
                session_id=session_id,
                group_id=group_id,
                user_id=user_id,
                self_id=self_id,
                target_type=target_type,
                delay_seconds=delay_seconds,
            )
            if ok:
                return
            if last_ob_exc is not None and self._is_delivery_unconfirmed_error(last_ob_exc):
                raise last_ob_exc
            logger.warning(
                f"[{PLUGIN_DISPLAY_NAME}] OneBot 直调合并转发均失败，回退 AstrBot Nodes 组件: {last_ob_exc}"
            )

        # Fallback (non-OneBot / private / adapters without direct call_action)
        nodes: List[Node] = []
        for text, img_list in entries:
            content: List[Any] = []
            if text:
                content.append(Plain(text))
            for raw in img_list:
                if isinstance(raw, (bytes, bytearray)) and raw:
                    content.append(Image.fromBytes(bytes(raw)))
            if content:
                nodes.append(Node(uin=self_id, name=PLUGIN_DISPLAY_NAME, content=content))
        if not nodes:
            return
        await self._send_and_schedule_revoke(
            event,
            [Nodes(nodes)],
            platform=platform,
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
            target_type=target_type,
            delay_seconds=delay_seconds,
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
        effective_quality = (
            parsed.requested_quality
            or policy.image_quality_override
            or self.settings.setu_image_quality
        )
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
            image_quality=effective_quality,
        )
        if not artworks:
            err_hint = f"（{errors[0]}）" if errors else ""
            return f"未找到符合条件的安全插画{err_hint}，请更换标签或稍后重试。"

        downloaded = await self.setu_engine.download_artworks(
            artworks,
            image_quality=effective_quality,
        )
        if not downloaded:
            return "插画元数据已获取，但图片下载全部失败，请检查 Pixiv 反代或代理配置。"

        # Apply quality-tier sizing & optional anti-hash perturbation
        prepared: List[Tuple[SetuArtwork, bytes]] = []
        for art, raw in downloaded:
            final_bytes = await asyncio.to_thread(
                process_setu_image_bytes,
                raw,
                quality_tier=effective_quality,
                anti_hash=self.settings.anti_hash_perturb,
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
                    allow_private_fallback=True,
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
                fwd_entries = []
                for idx, (art, img_bytes) in enumerate(prepared, start=1):
                    meta = f"[{idx}/{len(prepared)}] {art.title} | 画师: {art.author}"
                    if art.pid:
                        meta += f" | PID: {art.pid}"
                    fwd_entries.append((meta, (img_bytes,)))
                try:
                    await self._send_forward_entries(
                        event,
                        fwd_entries,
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
        effective_max_pages = self.store.get_effective_doujinshi_max_pages(self.settings)
        pages, failed, truncated = await self.dj_engine.download_work_pages(
            work,
            max_pages=effective_max_pages,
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
            total_orig = len(work.page_urls)
            kept_target = max(0, total_orig - truncated)
            info_lines.append(
                f"提示：原作品共 {total_orig} 页，超出单本上限 {effective_max_pages} 页，已截取前 {kept_target} 页，略过 {truncated} 页。"
            )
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
                allow_private_fallback=True,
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

    async def _fetch_jm_search_batch(
        self,
        search_kw: str,
        *,
        api_page: int,
        blocked_tags: Sequence[str],
        domains: Sequence[str],
    ) -> DoujinshiSearchBatch:
        """Fetch one JM search API page; stays compatible with tests mocking `search_jm` directly."""
        if "search_jm" in self.dj_engine.__dict__ and "search_jm_batch" not in self.dj_engine.__dict__:
            items = await self.dj_engine.search_jm(
                search_kw,
                page=api_page,
                limit=SEARCH_PAGE_SIZE,
                custom_blocked_tags=blocked_tags,
                domains=domains,
            )
            return DoujinshiSearchBatch(
                items=list(items),
                api_page=api_page,
                raw_count=len(items),
                total_hint=len(items),
                has_more_api=False,
            )
        return await self.dj_engine.search_jm_batch(
            search_kw,
            api_page=api_page,
            custom_blocked_tags=blocked_tags,
            domains=domains,
        )

    async def _ensure_search_session_page(
        self,
        sess: SearchPickSession,
        target_page: int,
        *,
        blocked_tags: Sequence[str],
        domains: Sequence[str],
    ) -> Tuple[List[DoujinshiSearchItem], int, bool, bool, bool]:
        """Ensure `sess.cached_items` covers `target_page`, fetching more JM API pages on demand."""
        needed = target_page * sess.page_size
        fetches = 0
        while len(sess.cached_items) < needed and sess.has_more_api and fetches < SEARCH_MAX_API_FETCH_PER_FLIP:
            next_api_page = sess.fetched_api_pages + 1
            batch = await self._fetch_jm_search_batch(
                sess.search_keyword,
                api_page=next_api_page,
                blocked_tags=blocked_tags,
                domains=domains,
            )
            fetches += 1
            sess.fetched_api_pages = next_api_page
            sess.seen_raw_count += batch.raw_count
            if batch.total_hint > 0:
                sess.total_hint = max(sess.total_hint, batch.total_hint)
            for item in batch.items:
                if item.work_id not in sess.seen_ids:
                    sess.seen_ids.add(item.work_id)
                    sess.cached_items.append(item)

            if batch.raw_count == 0:
                sess.has_more_api = False
            elif sess.total_hint > 0:
                sess.has_more_api = sess.seen_raw_count < sess.total_hint
            else:
                sess.has_more_api = batch.has_more_api

        start = max(0, target_page - 1) * sess.page_size
        page_items = sess.cached_items[start : start + sess.page_size]
        loaded_pages = max(1, math.ceil(len(sess.cached_items) / sess.page_size)) if sess.cached_items else 1
        has_prev = target_page > 1
        has_next = (len(sess.cached_items) > target_page * sess.page_size) or sess.has_more_api
        if not sess.has_more_api:
            total_pages = loaded_pages
            has_more_unknown = False
        elif sess.total_hint > 0:
            est_pages = max(loaded_pages, math.ceil(sess.total_hint / sess.page_size))
            total_pages = max(target_page + (1 if has_next else 0), est_pages)
            has_more_unknown = False
        else:
            total_pages = max(target_page, loaded_pages)
            has_more_unknown = True

        return page_items, total_pages, has_prev, has_next, has_more_unknown

    async def _send_search_page_card(
        self,
        event: AstrMessageEvent,
        sess: SearchPickSession,
        page_items: Sequence[DoujinshiSearchItem],
        *,
        page: int,
        total_pages: int,
        has_prev: bool,
        has_next: bool,
        has_more_unknown: bool,
    ) -> None:
        """Fetch missing cover thumbnails for current page and send rendered visual pick card."""
        missing = [it for it in page_items if it.cover_url and it.work_id not in sess.cover_cache]
        if missing:
            async def _get_cover(item: DoujinshiSearchItem) -> Tuple[str, Optional[bytes]]:
                try:
                    raw = await self.http.download_bytes(
                        item.cover_url, max_bytes=3 * 1024 * 1024, timeout_seconds=6.0
                    )
                    return item.work_id, raw
                except Exception:
                    return item.work_id, None

            pairs = await asyncio.gather(*(_get_cover(it) for it in missing))
            for wid, raw in pairs:
                if raw:
                    sess.cover_cache[wid] = raw

        covers = {it.work_id: sess.cover_cache[it.work_id] for it in page_items if it.work_id in sess.cover_cache}
        try:
            card_png = await asyncio.to_thread(
                render_search_results_card,
                sess.display_keyword,
                page_items,
                covers,
                self.settings.font_path,
                page=page,
                total_pages=total_pages,
                has_prev=has_prev,
                has_next=has_next,
                has_more_unknown=has_more_unknown,
            )
            await event.send(MessageChain([Image.fromBytes(card_png)]))
        except FontUnavailable:
            await event.send(
                MessageChain(
                    [
                        Plain(
                            format_search_results_text(
                                sess.display_keyword,
                                page_items,
                                page=page,
                                total_pages=total_pages,
                                has_prev=has_prev,
                                has_next=has_next,
                                has_more_unknown=has_more_unknown,
                            )
                        )
                    ]
                )
            )

    async def _handle_search_doujinshi(self, event: AstrMessageEvent, body: str) -> Optional[str]:
        parsed = parse_search_doujinshi_args(body)
        if parsed.error:
            return parsed.error
        kw = parsed.keyword
        target_page = parsed.page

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
        domains = self.store.get_effective_jm_domains(self.settings)
        sess = SearchPickSession(
            display_keyword=kw,
            search_keyword=search_kw,
            page=target_page,
            page_size=SEARCH_PAGE_SIZE,
            created_at=time.monotonic(),
            requester_id=user_id,
        )
        try:
            page_items, total_pages, has_prev, has_next, has_more_unknown = await self._ensure_search_session_page(
                sess,
                target_page,
                blocked_tags=blocked_tags,
                domains=domains,
            )
        except HttpRequestError as exc:
            return f"搜本失败：{exc}"

        if not sess.cached_items:
            return f"未搜索到与「{kw}」相关的合规作品。"

        if not page_items:
            max_loaded = max(1, math.ceil(len(sess.cached_items) / sess.page_size))
            return f"「{kw}」共 {max_loaded} 页结果，第 {target_page} 页暂无内容（可发 /搜本子 {kw} {max_loaded} 查看末页）。"

        sess.page = target_page
        sess.created_at = time.monotonic()
        async with self._get_session_lock(session_id):
            self._search_sessions[session_id] = sess

        await self._send_search_page_card(
            event,
            sess,
            page_items,
            page=target_page,
            total_pages=total_pages,
            has_prev=has_prev,
            has_next=has_next,
            has_more_unknown=has_more_unknown,
        )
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
        """关键词搜索 JM 本子并生成选本图文卡片（支持翻页）：/搜本子 <关键词> [页码]"""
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

        # 1. Active /搜本子 interactive reply: pick / next / prev / goto / cancel
        if session_id in self._search_sessions:
            action = parse_search_session_reply(text)
            if action is not None:
                picked_item: Optional[DoujinshiSearchItem] = None
                reply_msg: Optional[str] = None
                consumed = False

                async with self._get_session_lock(session_id):
                    sess = self._search_sessions.get(session_id)
                    if sess is not None:
                        if (time.monotonic() - sess.created_at) > SEARCH_SESSION_TTL_SECONDS:
                            self._search_sessions.pop(session_id, None)
                        elif action.kind == "cancel":
                            self._search_sessions.pop(session_id, None)
                            consumed = True
                            reply_msg = "已关闭本次搜本选本会话。"
                        elif action.kind == "pick":
                            cur_items = sess.items
                            if 1 <= action.target_page <= len(cur_items):
                                picked_item = cur_items[action.target_page - 1]
                                self._search_sessions.pop(session_id, None)
                                consumed = True
                        elif action.kind in {"next", "prev", "goto"}:
                            consumed = True
                            if action.kind == "prev":
                                if sess.page <= 1:
                                    sess.created_at = time.monotonic()
                                    reply_msg = "当前已在第 1 页，无法继续向前翻页。"
                                else:
                                    target_page = sess.page - 1
                                    blocked_tags = self.store.get_effective_blocked_tags(self.settings)
                                    domains = self.store.get_effective_jm_domains(self.settings)
                                    try:
                                        page_items, total_pages, has_prev, has_next, has_more_unknown = (
                                            await self._ensure_search_session_page(
                                                sess,
                                                target_page,
                                                blocked_tags=blocked_tags,
                                                domains=domains,
                                            )
                                        )
                                        sess.page = target_page
                                        sess.created_at = time.monotonic()
                                        await self._send_search_page_card(
                                            event,
                                            sess,
                                            page_items,
                                            page=target_page,
                                            total_pages=total_pages,
                                            has_prev=has_prev,
                                            has_next=has_next,
                                            has_more_unknown=has_more_unknown,
                                        )
                                    except HttpRequestError as exc:
                                        reply_msg = f"翻页失败：{exc}"
                            else:
                                target_page = (sess.page + 1) if action.kind == "next" else action.target_page
                                if target_page < 1 or target_page > 99:
                                    sess.created_at = time.monotonic()
                                    reply_msg = "页码需在 1~99 之间。"
                                else:
                                    blocked_tags = self.store.get_effective_blocked_tags(self.settings)
                                    domains = self.store.get_effective_jm_domains(self.settings)
                                    try:
                                        page_items, total_pages, has_prev, has_next, has_more_unknown = (
                                            await self._ensure_search_session_page(
                                                sess,
                                                target_page,
                                                blocked_tags=blocked_tags,
                                                domains=domains,
                                            )
                                        )
                                        if not page_items:
                                            max_loaded = max(1, math.ceil(len(sess.cached_items) / sess.page_size))
                                            sess.created_at = time.monotonic()
                                            if action.kind == "next":
                                                reply_msg = f"当前已在最后一页（共 {max_loaded} 页），无法继续向后翻页。"
                                            else:
                                                reply_msg = f"「{sess.display_keyword}」共 {max_loaded} 页结果，第 {target_page} 页暂无内容。"
                                        else:
                                            sess.page = target_page
                                            sess.created_at = time.monotonic()
                                            await self._send_search_page_card(
                                                event,
                                                sess,
                                                page_items,
                                                page=target_page,
                                                total_pages=total_pages,
                                                has_prev=has_prev,
                                                has_next=has_next,
                                                has_more_unknown=has_more_unknown,
                                            )
                                    except HttpRequestError as exc:
                                        reply_msg = f"翻页失败：{exc}"

                if consumed:
                    if hasattr(event, "stop_event"):
                        event.stop_event()
                    if picked_item is not None:
                        msg = await self._handle_jm_request(event, picked_item.work_id)
                        if msg:
                            yield event.plain_result(msg)
                    elif reply_msg:
                        yield event.plain_result(reply_msg)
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
