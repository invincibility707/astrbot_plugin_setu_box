from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from astrbot.api import logger

from .models import CustomDoujinshiApi, CustomSetuApi, RevokeTask, SessionPolicy
from .settings import (
    PLUGIN_DISPLAY_NAME,
    PluginSettings,
    VALID_DELIVERY_MODES,
    VALID_IMAGE_QUALITIES,
    VALID_RATING_MODES,
)

CHINA_TZ = timezone(timedelta(hours=8))


def _today_str() -> str:
    return datetime.now(CHINA_TZ).strftime("%Y-%m-%d")


class GovernanceStore:
    """SQLite persistence layer inside StarTools.get_data_dir() (WAL mode, thread-safe)."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS session_policies (
                    session_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    rating_mode TEXT NOT NULL DEFAULT 'sfw',
                    allow_setu INTEGER NOT NULL DEFAULT 1,
                    allow_doujinshi INTEGER NOT NULL DEFAULT 1,
                    r18_docx_override INTEGER,
                    delivery_mode_override TEXT,
                    image_quality_override TEXT,
                    auto_revoke_override INTEGER,
                    auto_revoke_delay_override INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS revoke_queue (
                    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL,
                    target_type TEXT NOT NULL DEFAULT 'setu',
                    execute_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_revoke_execute_at ON revoke_queue(execute_at);

                CREATE TABLE IF NOT EXISTS daily_usage (
                    usage_date TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (usage_date, user_id, kind)
                );

                CREATE TABLE IF NOT EXISTS kv_overrides (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recent_sent (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    dedup_key TEXT NOT NULL,
                    sent_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recent_session ON recent_sent(session_id, sent_at DESC);
                """
            )
            # Seamless schema migrations for older SQLite databases
            cols = {
                str(r["name"])
                for r in cur.execute("PRAGMA table_info(session_policies)").fetchall()
            }
            if "auto_revoke_override" not in cols:
                cur.execute("ALTER TABLE session_policies ADD COLUMN auto_revoke_override INTEGER")
            if "image_quality_override" not in cols:
                cur.execute("ALTER TABLE session_policies ADD COLUMN image_quality_override TEXT")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 关闭 SQLite 数据库异常: {exc}")

    # ------------------------------------------------------------------
    # Session policies & access resolution
    # ------------------------------------------------------------------
    def _row_to_policy(self, row: sqlite3.Row) -> SessionPolicy:
        return SessionPolicy(
            session_id=str(row["session_id"]),
            enabled=bool(row["enabled"]),
            rating_mode=str(row["rating_mode"]),
            allow_setu=bool(row["allow_setu"]),
            allow_doujinshi=bool(row["allow_doujinshi"]),
            r18_docx_override=None if row["r18_docx_override"] is None else bool(row["r18_docx_override"]),
            delivery_mode_override=row["delivery_mode_override"],
            image_quality_override=row["image_quality_override"],
            auto_revoke_override=(
                None if row["auto_revoke_override"] is None else bool(row["auto_revoke_override"])
            ),
            auto_revoke_delay_override=row["auto_revoke_delay_override"],
            note=str(row["note"] or ""),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def get_session_policy(self, session_id: str) -> Optional[SessionPolicy]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM session_policies WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_policy(row) if row else None

    def list_session_policies(self) -> List[SessionPolicy]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM session_policies ORDER BY updated_at DESC, session_id ASC"
            ).fetchall()
            return [self._row_to_policy(r) for r in rows]

    def upsert_session_policy(self, policy: SessionPolicy) -> SessionPolicy:
        rating = policy.rating_mode if policy.rating_mode in VALID_RATING_MODES else "sfw"
        delivery = (
            policy.delivery_mode_override
            if policy.delivery_mode_override in VALID_DELIVERY_MODES
            else None
        )
        quality = (
            policy.image_quality_override
            if policy.image_quality_override in VALID_IMAGE_QUALITIES
            else None
        )
        now = time.time()
        policy.rating_mode = rating
        policy.delivery_mode_override = delivery
        policy.image_quality_override = quality
        policy.updated_at = now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO session_policies (
                    session_id, enabled, rating_mode, allow_setu, allow_doujinshi,
                    r18_docx_override, delivery_mode_override, image_quality_override,
                    auto_revoke_override, auto_revoke_delay_override, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    rating_mode = excluded.rating_mode,
                    allow_setu = excluded.allow_setu,
                    allow_doujinshi = excluded.allow_doujinshi,
                    r18_docx_override = excluded.r18_docx_override,
                    delivery_mode_override = excluded.delivery_mode_override,
                    image_quality_override = excluded.image_quality_override,
                    auto_revoke_override = excluded.auto_revoke_override,
                    auto_revoke_delay_override = excluded.auto_revoke_delay_override,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    policy.session_id,
                    int(policy.enabled),
                    policy.rating_mode,
                    int(policy.allow_setu),
                    int(policy.allow_doujinshi),
                    None if policy.r18_docx_override is None else int(policy.r18_docx_override),
                    policy.delivery_mode_override,
                    policy.image_quality_override,
                    None if policy.auto_revoke_override is None else int(policy.auto_revoke_override),
                    policy.auto_revoke_delay_override,
                    policy.note,
                    now,
                ),
            )
            self._conn.commit()
        return policy

    def delete_session_policy(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM session_policies WHERE session_id = ?", (session_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def resolve_effective_policy(
        self,
        settings: PluginSettings,
        session_id: str,
        group_id: str = "",
        user_id: str = "",
    ) -> SessionPolicy:
        """Merge static config whitelist/blacklist/defaults with SQLite per-session overrides."""
        # Exact UMO override first, then group_id shortcut override
        stored = self.get_session_policy(session_id)
        if stored is None and group_id:
            stored = self.get_session_policy(group_id)
        if stored is not None:
            return stored

        identities = {x for x in (session_id, group_id, user_id) if x}
        wl = set(settings.session_whitelist)
        bl = set(settings.session_blacklist)

        if settings.access_control_mode == "whitelist":
            allowed = bool(identities & wl) and not bool(identities & bl)
        else:
            allowed = not bool(identities & bl)

        return SessionPolicy(
            session_id=session_id,
            enabled=allowed,
            rating_mode=settings.default_rating_mode,
            allow_setu=True,
            allow_doujinshi=True,
        )

    # ------------------------------------------------------------------
    # Persistent Auto-Revoke Queue
    # ------------------------------------------------------------------
    def enqueue_revoke(
        self,
        *,
        platform: str,
        session_id: str,
        group_id: str,
        user_id: str,
        message_id: str,
        target_type: str,
        delay_seconds: int,
    ) -> int:
        now = time.time()
        execute_at = now + max(1, int(delay_seconds))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO revoke_queue (
                    platform, session_id, group_id, user_id, message_id,
                    target_type, execute_at, attempts, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (platform, session_id, group_id, user_id, str(message_id), target_type, execute_at, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def fetch_due_revokes(self, now: Optional[float] = None, limit: int = 20) -> List[RevokeTask]:
        ts = now if now is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM revoke_queue WHERE execute_at <= ? ORDER BY execute_at ASC LIMIT ?",
                (ts, limit),
            ).fetchall()
            return [
                RevokeTask(
                    task_id=int(r["task_id"]),
                    platform=str(r["platform"]),
                    session_id=str(r["session_id"]),
                    group_id=str(r["group_id"]),
                    user_id=str(r["user_id"]),
                    message_id=str(r["message_id"]),
                    target_type=str(r["target_type"]),
                    execute_at=float(r["execute_at"]),
                    attempts=int(r["attempts"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def list_revoke_tasks(self, limit: int = 100) -> List[RevokeTask]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM revoke_queue ORDER BY execute_at ASC LIMIT ?", (limit,)
            ).fetchall()
            return [
                RevokeTask(
                    task_id=int(r["task_id"]),
                    platform=str(r["platform"]),
                    session_id=str(r["session_id"]),
                    group_id=str(r["group_id"]),
                    user_id=str(r["user_id"]),
                    message_id=str(r["message_id"]),
                    target_type=str(r["target_type"]),
                    execute_at=float(r["execute_at"]),
                    attempts=int(r["attempts"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def delete_revoke_task(self, task_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM revoke_queue WHERE task_id = ?", (task_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def mark_revoke_retry(self, task_id: int, backoff_seconds: int = 15, max_attempts: int = 3) -> bool:
        """Increment retry counter; returns False if deleted after exceeding max_attempts."""
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts FROM revoke_queue WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row:
                return False
            next_attempts = int(row["attempts"]) + 1
            if next_attempts >= max_attempts:
                self._conn.execute("DELETE FROM revoke_queue WHERE task_id = ?", (task_id,))
                self._conn.commit()
                return False
            self._conn.execute(
                "UPDATE revoke_queue SET attempts = ?, execute_at = ? WHERE task_id = ?",
                (next_attempts, time.time() + backoff_seconds, task_id),
            )
            self._conn.commit()
            return True

    # ------------------------------------------------------------------
    # Daily quotas
    # ------------------------------------------------------------------
    def get_daily_usage(self, user_id: str, kind: str, date_str: Optional[str] = None) -> int:
        day = date_str or _today_str()
        with self._lock:
            row = self._conn.execute(
                "SELECT used_count FROM daily_usage WHERE usage_date = ? AND user_id = ? AND kind = ?",
                (day, str(user_id), kind),
            ).fetchone()
            return int(row["used_count"]) if row else 0

    def increment_daily_usage(self, user_id: str, kind: str, amount: int = 1, date_str: Optional[str] = None) -> int:
        day = date_str or _today_str()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO daily_usage (usage_date, user_id, kind, used_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(usage_date, user_id, kind) DO UPDATE SET
                    used_count = used_count + excluded.used_count
                """,
                (day, str(user_id), kind, max(0, int(amount))),
            )
            self._conn.commit()
            return self.get_daily_usage(user_id, kind, day)

    # ------------------------------------------------------------------
    # Recent dedup ring buffer
    # ------------------------------------------------------------------
    def get_recent_dedup_keys(self, session_id: str, limit: int = 120) -> Set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT dedup_key FROM recent_sent WHERE session_id = ? ORDER BY sent_at DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
            return {str(r["dedup_key"]) for r in rows}

    def record_sent_keys(self, session_id: str, keys: Sequence[str], max_keep: int = 200) -> None:
        if not keys:
            return
        now = time.time()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO recent_sent (session_id, dedup_key, sent_at) VALUES (?, ?, ?)",
                [(session_id, k, now) for k in keys],
            )
            # Prune old rows beyond max_keep per session
            self._conn.execute(
                """
                DELETE FROM recent_sent
                WHERE session_id = ? AND id NOT IN (
                    SELECT id FROM recent_sent WHERE session_id = ? ORDER BY sent_at DESC LIMIT ?
                )
                """,
                (session_id, session_id, max_keep),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Dynamic Dashboard KV Overrides
    # ------------------------------------------------------------------
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM kv_overrides WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except json.JSONDecodeError:
                return default

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_overrides (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    def delete_kv(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM kv_overrides WHERE key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_effective_doujinshi_max_pages(self, settings: PluginSettings) -> int:
        override = self.get_kv("doujinshi_max_pages")
        if override is not None and not isinstance(override, bool):
            try:
                val = int(override)
                return 0 if val <= 0 else max(5, min(1000, val))
            except (TypeError, ValueError):
                pass
        return settings.doujinshi_max_pages

    def get_effective_tag_aliases(self, settings: PluginSettings) -> Dict[str, str]:
        merged = dict(settings.tag_aliases)
        override = self.get_kv("tag_aliases")
        if isinstance(override, dict):
            return {str(k).strip().lower(): str(v).strip() for k, v in override.items() if str(k).strip() and str(v).strip()}
        return merged

    def get_effective_blocked_tags(self, settings: PluginSettings) -> List[str]:
        override = self.get_kv("custom_blocked_tags")
        if isinstance(override, list):
            return [str(x).strip() for x in override if str(x).strip()]
        return list(settings.custom_blocked_tags)

    def get_effective_custom_setu_apis(self, settings: PluginSettings) -> List[CustomSetuApi]:
        override = self.get_kv("custom_setu_apis")
        if isinstance(override, list):
            return [a for a in (CustomSetuApi.from_dict(x) for x in override) if a]
        return list(settings.custom_setu_apis)

    def get_effective_custom_doujinshi_apis(self, settings: PluginSettings) -> List[CustomDoujinshiApi]:
        override = self.get_kv("custom_doujinshi_apis")
        if isinstance(override, list):
            return [a for a in (CustomDoujinshiApi.from_dict(x) for x in override) if a]
        return list(settings.custom_doujinshi_apis)

    def get_effective_jm_domains(self, settings: PluginSettings) -> List[str]:
        override = self.get_kv("jm_api_domains")
        if isinstance(override, list):
            cleaned = [str(d).strip() for d in override if str(d).strip()]
            if cleaned:
                return cleaned
        return list(settings.jm_api_domains)
