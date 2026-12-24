from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from astrbot.api import logger

from .http_pool import AsyncHttpPool
from .models import CustomDoujinshiApi, CustomSetuApi, SessionPolicy
from .safety import HARD_BLOCKED_TERMS
from .settings import (
    PLUGIN_DISPLAY_NAME,
    PLUGIN_ID,
    PLUGIN_VERSION,
    PluginSettings,
    VALID_DELIVERY_MODES,
    VALID_IMAGE_QUALITIES,
    VALID_RATING_MODES,
)
from .storage import GovernanceStore


def _make_json_response(payload: Dict[str, Any], status: int = 200) -> Any:
    """Return AstrBot web json_response / Quart jsonify in production, or raw dict in unit tests."""
    try:
        from astrbot.api.web import json_response  # type: ignore

        try:
            return json_response(payload, status=status)
        except TypeError:
            try:
                return json_response(payload, status_code=status)
            except TypeError:
                return json_response(payload)
    except Exception:
        pass
    try:
        from quart import jsonify  # type: ignore

        resp = jsonify(payload)
        resp.status_code = status
        return resp
    except Exception:
        return payload


async def _extract_json_from_object(req: Any) -> Optional[Dict[str, Any]]:
    """Safely extract JSON dict from an AstrBot web request, Quart request, or mock object."""
    if req is None:
        return None
    if isinstance(req, dict):
        return req

    # 1. AstrBot v4 official `astrbot.api.web.request`: `await request.json(default={})`
    json_attr = getattr(req, "json", None)
    if callable(json_attr):
        try:
            res = json_attr(default={})
            if hasattr(res, "__await__"):
                res = await res
            if isinstance(res, dict) and res:
                return res
        except TypeError:
            try:
                res = json_attr()
                if hasattr(res, "__await__"):
                    res = await res
                if isinstance(res, dict) and res:
                    return res
            except Exception:
                pass
        except Exception:
            pass
    elif isinstance(json_attr, dict):
        return json_attr

    # 2. Quart / Flask style: `await request.get_json(force=True, silent=True)`
    get_json = getattr(req, "get_json", None)
    if callable(get_json):
        for kwargs in ({"force": True, "silent": True}, {"silent": True}, {}):
            try:
                res = get_json(**kwargs)
                if hasattr(res, "__await__"):
                    res = await res
                if isinstance(res, dict):
                    return res
                break
            except TypeError:
                continue
            except Exception:
                break

    # 3. Raw body bytes/str fallback: `await request.body()` / `await request.get_data()` / `request.data`
    for attr_name in ("body", "get_data", "data"):
        raw_attr = getattr(req, attr_name, None)
        if raw_attr is None:
            continue
        try:
            raw = raw_attr() if callable(raw_attr) else raw_attr
            if hasattr(raw, "__await__"):
                raw = await raw
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="ignore")
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            continue
    return None


async def _read_json_body(explicit_request: Any = None) -> Dict[str, Any]:
    """Read POST JSON body from explicit request (tests) or AstrBot/Quart context proxy."""
    if explicit_request is not None:
        extracted = await _extract_json_from_object(explicit_request)
        return extracted if isinstance(extracted, dict) else {}

    # Prefer official AstrBot v4 context proxy `astrbot.api.web.request`
    try:
        from astrbot.api.web import request as web_req  # type: ignore

        extracted = await _extract_json_from_object(web_req)
        if isinstance(extracted, dict):
            return extracted
    except Exception:
        pass

    # Fallback to Quart context proxy `quart.request`
    try:
        from quart import request as quart_req  # type: ignore

        extracted = await _extract_json_from_object(quart_req)
        if isinstance(extracted, dict):
            return extracted
    except Exception:
        pass

    return {}


class DashboardApiController:
    """Backend API endpoints powering AstrBot Plugin Page `pages/dashboard/`."""

    def __init__(
        self,
        settings: PluginSettings,
        store: GovernanceStore,
        http_pool: AsyncHttpPool,
    ):
        self.settings = settings
        self.store = store
        self.http = http_pool

    def update_settings(self, settings: PluginSettings) -> None:
        self.settings = settings

    def register_routes(self, context: Any) -> bool:
        """Register Plugin Page routes via context.register_web_api if supported."""
        register_fn = getattr(context, "register_web_api", None)
        if not callable(register_fn):
            logger.info(
                f"[{PLUGIN_DISPLAY_NAME}] 当前 AstrBot 版本不支持 register_web_api，已自动降级为配置页与群内管理指令"
            )
            return False

        routes = [
            (f"/{PLUGIN_ID}/overview", self.handle_overview, ["GET"], "涩图本子盒子控制台总览数据"),
            (f"/{PLUGIN_ID}/session/upsert", self.handle_session_upsert, ["POST"], "保存或更新会话分级与权限"),
            (f"/{PLUGIN_ID}/session/delete", self.handle_session_delete, ["POST"], "删除会话覆盖策略"),
            (f"/{PLUGIN_ID}/sources/reset", self.handle_sources_reset, ["POST"], "重置上游数据源冷却"),
            (f"/{PLUGIN_ID}/aliases/save", self.handle_aliases_save, ["POST"], "保存标签别名与自定义屏蔽词"),
            (f"/{PLUGIN_ID}/custom_apis/save", self.handle_custom_apis_save, ["POST"], "保存自定义数据源与 JM 域名"),
            (f"/{PLUGIN_ID}/revoke/delete", self.handle_revoke_delete, ["POST"], "取消待执行的自动撤回任务"),
            (f"/{PLUGIN_ID}/settings/save", self.handle_settings_save, ["POST"], "保存全局运行参数覆盖"),
        ]
        for path, handler, methods, desc in routes:
            try:
                register_fn(path, handler, methods, desc)
            except TypeError:
                register_fn(path, handler, methods)
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 注册网页 API {path} 失败: {exc}")
                return False
        logger.info(f"[{PLUGIN_DISPLAY_NAME}] 已成功挂载 AstrBot Plugin Pages 后台 API ({len(routes)} 个接口)")
        return True

    def build_overview_payload(self) -> Dict[str, Any]:
        settings_view = self.settings.to_dashboard_dict()
        settings_view["doujinshi_max_pages"] = self.store.get_effective_doujinshi_max_pages(self.settings)
        settings_view["doujinshi_max_pages_config"] = self.settings.doujinshi_max_pages
        settings_view["doujinshi_max_pages_overridden"] = self.store.get_kv("doujinshi_max_pages") is not None
        return {
            "status": "ok",
            "plugin": {
                "id": PLUGIN_ID,
                "name": PLUGIN_DISPLAY_NAME,
                "version": PLUGIN_VERSION,
            },
            "settings": settings_view,
            "sources": self.http.list_health(),
            "sessions": [p.to_dict() for p in self.store.list_session_policies()],
            "revoke_queue": [t.to_dict() for t in self.store.list_revoke_tasks(limit=100)],
            "tag_aliases": self.store.get_effective_tag_aliases(self.settings),
            "custom_blocked_tags": self.store.get_effective_blocked_tags(self.settings),
            "hard_blocked_count": len(HARD_BLOCKED_TERMS),
            "custom_setu_apis": [a.to_dict() for a in self.store.get_effective_custom_setu_apis(self.settings)],
            "custom_doujinshi_apis": [a.to_dict() for a in self.store.get_effective_custom_doujinshi_apis(self.settings)],
            "jm_api_domains": self.store.get_effective_jm_domains(self.settings),
        }

    async def handle_overview(self, request: Any = None) -> Any:
        return _make_json_response(self.build_overview_payload())

    async def handle_session_upsert(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return _make_json_response({"status": "error", "message": "session_id 不能为空"}, status=400)

        rating = str(body.get("rating_mode") or "sfw").strip().lower()
        if rating not in VALID_RATING_MODES:
            return _make_json_response({"status": "error", "message": f"无效分级模式: {rating}"}, status=400)

        delivery_raw = body.get("delivery_mode_override")
        delivery = str(delivery_raw).strip().lower() if delivery_raw else None
        if delivery and delivery not in VALID_DELIVERY_MODES:
            delivery = None

        quality_raw = body.get("image_quality_override")
        image_quality: Optional[str] = None
        if quality_raw not in (None, "", "inherit"):
            q_clean = str(quality_raw).strip().lower()
            if q_clean not in VALID_IMAGE_QUALITIES:
                return _make_json_response(
                    {"status": "error", "message": f"无效清晰度选项: {q_clean}（支持 original / regular / small）"},
                    status=400,
                )
            image_quality = q_clean

        def _parse_tri_bool(raw_val: Any) -> Optional[bool]:
            if raw_val in (None, "", "inherit"):
                return None
            if isinstance(raw_val, bool):
                return raw_val
            if isinstance(raw_val, (int, float)):
                return bool(raw_val)
            low = str(raw_val).strip().lower()
            if low in {"true", "1", "yes", "on"}:
                return True
            if low in {"false", "0", "no", "off"}:
                return False
            return None

        r18_docx: Optional[bool] = _parse_tri_bool(body.get("r18_docx_override"))
        auto_revoke: Optional[bool] = _parse_tri_bool(body.get("auto_revoke_override"))

        delay_raw = body.get("auto_revoke_delay_override")
        delay_val: Optional[int] = None
        if delay_raw not in (None, ""):
            try:
                delay_val = max(0, min(86400, int(delay_raw)))
            except (TypeError, ValueError):
                return _make_json_response({"status": "error", "message": "auto_revoke_delay_override 必须为整数"}, status=400)

        policy = SessionPolicy(
            session_id=sid,
            enabled=bool(body.get("enabled", True)),
            rating_mode=rating,
            allow_setu=bool(body.get("allow_setu", True)),
            allow_doujinshi=bool(body.get("allow_doujinshi", True)),
            r18_docx_override=r18_docx,
            delivery_mode_override=delivery,
            image_quality_override=image_quality,
            auto_revoke_override=auto_revoke,
            auto_revoke_delay_override=delay_val,
            note=str(body.get("note") or "")[:120],
        )
        saved = self.store.upsert_session_policy(policy)
        return _make_json_response({"status": "ok", "session": saved.to_dict()})

    async def handle_session_delete(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return _make_json_response({"status": "error", "message": "session_id 不能为空"}, status=400)
        deleted = self.store.delete_session_policy(sid)
        return _make_json_response({"status": "ok", "deleted": deleted})

    async def handle_sources_reset(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        name = str(body.get("name") or "").strip() or None
        count = self.http.reset_cooldown(name)
        return _make_json_response({"status": "ok", "reset_count": count, "sources": self.http.list_health()})

    async def handle_aliases_save(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        aliases_in = body.get("tag_aliases")
        blocked_in = body.get("custom_blocked_tags")

        if isinstance(aliases_in, dict):
            cleaned_aliases = {
                str(k).strip().lower(): str(v).strip()
                for k, v in aliases_in.items()
                if str(k).strip() and str(v).strip()
            }
            self.store.set_kv("tag_aliases", cleaned_aliases)

        if isinstance(blocked_in, list):
            cleaned_blocked = [str(x).strip() for x in blocked_in if str(x).strip()]
            self.store.set_kv("custom_blocked_tags", cleaned_blocked)

        return _make_json_response(
            {
                "status": "ok",
                "tag_aliases": self.store.get_effective_tag_aliases(self.settings),
                "custom_blocked_tags": self.store.get_effective_blocked_tags(self.settings),
            }
        )

    async def handle_custom_apis_save(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        if "custom_setu_apis" in body and isinstance(body["custom_setu_apis"], list):
            valid_setu = [
                a.to_dict()
                for a in (CustomSetuApi.from_dict(x) for x in body["custom_setu_apis"])
                if a is not None
            ]
            self.store.set_kv("custom_setu_apis", valid_setu)

        if "custom_doujinshi_apis" in body and isinstance(body["custom_doujinshi_apis"], list):
            valid_dj = [
                a.to_dict()
                for a in (CustomDoujinshiApi.from_dict(x) for x in body["custom_doujinshi_apis"])
                if a is not None
            ]
            self.store.set_kv("custom_doujinshi_apis", valid_dj)

        if "jm_api_domains" in body and isinstance(body["jm_api_domains"], list):
            domains: List[str] = [str(d).strip() for d in body["jm_api_domains"] if str(d).strip()]
            if domains:
                self.store.set_kv("jm_api_domains", domains)
                self.http.register_known_sources([(f"jm:{d}", "jm_domain") for d in domains])

        return _make_json_response(
            {
                "status": "ok",
                "custom_setu_apis": [a.to_dict() for a in self.store.get_effective_custom_setu_apis(self.settings)],
                "custom_doujinshi_apis": [a.to_dict() for a in self.store.get_effective_custom_doujinshi_apis(self.settings)],
                "jm_api_domains": self.store.get_effective_jm_domains(self.settings),
            }
        )

    async def handle_revoke_delete(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        try:
            task_id = int(body.get("task_id"))
        except (TypeError, ValueError):
            return _make_json_response({"status": "error", "message": "无效 task_id"}, status=400)
        deleted = self.store.delete_revoke_task(task_id)
        return _make_json_response({"status": "ok", "deleted": deleted})

    async def handle_settings_save(self, request: Any = None) -> Any:
        body = await _read_json_body(request)
        if "doujinshi_max_pages" not in body:
            return _make_json_response({"status": "error", "message": "缺少可保存的全局参数"}, status=400)

        raw_val = body.get("doujinshi_max_pages")
        if raw_val is None or raw_val == "":
            self.store.delete_kv("doujinshi_max_pages")
        else:
            if isinstance(raw_val, bool):
                return _make_json_response(
                    {"status": "error", "message": "单本页数上限需为 0（不限）或 5~1000 之间的整数"},
                    status=400,
                )
            try:
                val = int(raw_val)
            except (TypeError, ValueError):
                return _make_json_response(
                    {"status": "error", "message": "单本页数上限需为 0（不限）或 5~1000 之间的整数"},
                    status=400,
                )
            if val != 0 and not (5 <= val <= 1000):
                return _make_json_response(
                    {"status": "error", "message": "单本页数上限需为 0（不限）或 5~1000 之间的整数"},
                    status=400,
                )
            self.store.set_kv("doujinshi_max_pages", val)

        return _make_json_response(
            {
                "status": "ok",
                "doujinshi_max_pages": self.store.get_effective_doujinshi_max_pages(self.settings),
                "doujinshi_max_pages_config": self.settings.doujinshi_max_pages,
                "doujinshi_max_pages_overridden": self.store.get_kv("doujinshi_max_pages") is not None,
            }
        )
