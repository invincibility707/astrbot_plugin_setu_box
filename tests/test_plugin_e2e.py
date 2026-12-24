from __future__ import annotations

import re
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

from PIL import Image

from ._astrbot_stub import PLUGIN_ROOT, install_astrbot_stubs

install_astrbot_stubs()

from astrbot.api import AstrBotConfig  # noqa: E402
from astrbot.api.event import AstrMessageEvent, FakeBot  # noqa: E402
from astrbot.api.message_components import File, Image as CompImage  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from astrbot_plugin_setu_box.main import SetuBoxPlugin  # noqa: E402
from astrbot_plugin_setu_box.models import DoujinshiSearchItem, DoujinshiWork, SetuArtwork  # noqa: E402
from astrbot_plugin_setu_box.settings import PLUGIN_ID  # noqa: E402


def _make_png(color=(100, 160, 220)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (90, 120), color).save(buf, format="PNG")
    return buf.getvalue()


async def _collect_gen(async_gen):
    out = []
    async for item in async_gen:
        out.append(item)
    return out


class TestPluginE2EAndCompliance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.ctx = Context()
        self.cfg = AstrBotConfig(
            {
                "default_rating_mode": "sfw",
                "setu_cooldown_seconds": 30,
                "doujinshi_cooldown_seconds": 60,
                "setu_daily_quota": 5,
                "doujinshi_daily_quota": 2,
                "auto_revoke_delay": 2,
                "doujinshi_password": "pw123",
                "admin_users": ["admin_1"],
                "llm_tools_enabled": False,
            }
        )
        self.plugin = SetuBoxPlugin(self.ctx, self.cfg)
        # Clear any leftover test policies from prior test methods
        for sess in self.plugin.store.list_session_policies():
            self.plugin.store.delete_session_policy(sess.session_id)
        for task in self.plugin.store.list_revoke_tasks():
            self.plugin.store.delete_revoke_task(task.task_id)

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()

    def test_compliance_redlines_no_logging_no_blocking_io(self):
        """Enforce workspace AGENTS.md marketplace compliance rules across all plugin source files."""
        forbidden_patterns = [
            (r"\bimport\s+logging\b", "forbidden `import logging`"),
            (r"\bfrom\s+logging\b", "forbidden `from logging`"),
            (r"logging\.getLogger", "forbidden `logging.getLogger`"),
            (r"\bimport\s+requests\b", "forbidden blocking `requests`"),
            (r"\bfrom\s+requests\b", "forbidden blocking `requests`"),
            (r"\burllib\b", "forbidden `urllib`"),
            (r"\btime\.sleep\s*\(", "forbidden blocking `time.sleep`"),
        ]
        py_files = [
            p
            for p in PLUGIN_ROOT.rglob("*.py")
            if "tests" not in p.parts and "__pycache__" not in p.parts
        ]
        self.assertGreaterEqual(len(py_files), 10)
        for py_file in py_files:
            content = py_file.read_text(encoding="utf-8")
            for pattern, label in forbidden_patterns:
                self.assertIsNone(
                    re.search(pattern, content),
                    f"{py_file.name} violated compliance rule: {label}",
                )

    def test_global_command_and_alias_zero_conflict(self):
        seen: dict[str, str] = {}
        for attr_name in dir(SetuBoxPlugin):
            attr = getattr(SetuBoxPlugin, attr_name)
            cmd = getattr(attr, "_cmd_name", None)
            if not cmd:
                continue
            aliases = getattr(attr, "_cmd_aliases", set())
            for trigger in [cmd, *aliases]:
                self.assertNotIn(
                    trigger,
                    seen,
                    f"Command/alias collision on `{trigger}` between `{seen.get(trigger)}` and `{attr_name}`",
                )
                seen[trigger] = attr_name
        self.assertGreaterEqual(len(seen), 25)

    async def test_sfw_guard_invalid_args_no_cooldown_and_admin_mode_switch(self):
        # 1. Invalid args MUST NOT consume cooldown
        ev_bad = AstrMessageEvent("/色图 99 白丝", group_id="g1", user_id="u10")
        res_bad = await _collect_gen(self.plugin.cmd_setu(ev_bad))
        self.assertIn("最多请求", res_bad[0][1])
        self.assertEqual(self.plugin._check_cooldown("setu", "u10", 30), 0)

        # 2. SFW default rejects R18 and does NOT consume cooldown
        ev_r18 = AstrMessageEvent("/色图 1 白丝 r18", group_id="g1", user_id="u10")
        res_r18 = await _collect_gen(self.plugin.cmd_setu(ev_r18))
        self.assertIn("SFW 安全模式", res_r18[0][1])
        self.assertEqual(self.plugin._check_cooldown("setu", "u10", 30), 0)

        # 3. Non-admin rejected on /色图模式; admin succeeds
        ev_nonadmin = AstrMessageEvent("/色图模式 r18", group_id="g1", user_id="u10", admin=False)
        res_na = await _collect_gen(self.plugin.cmd_set_mode(ev_nonadmin))
        self.assertIn("权限不足", res_na[0][1])

        ev_admin = AstrMessageEvent("/色图模式 r18", group_id="g1", user_id="admin_1", admin=True)
        res_ok = await _collect_gen(self.plugin.cmd_set_mode(ev_admin))
        self.assertIn("R18", res_ok[0][1])

        # 4. R18 Setu now delivers DOCX file + schedules SQLite revoke + marks cooldown
        sample_art = SetuArtwork(
            source="lolicon",
            url="https://i.pixiv.re/1.jpg",
            title="TestArt",
            author="Artist",
            pid="12345",
            r18=True,
        )
        self.plugin.setu_engine.fetch_setu = AsyncMock(return_value=([sample_art], []))
        self.plugin.setu_engine.download_artworks = AsyncMock(return_value=[(sample_art, _make_png())])

        bot = FakeBot()
        ev_go = AstrMessageEvent(
            "/色图 1 白丝 r18",
            group_id="g1",
            user_id="u10",
            bot=bot,
            send_return_msg_id=50001,
        )
        res_go = await _collect_gen(self.plugin.cmd_setu(ev_go))
        self.assertEqual(res_go, [])
        # Confirm DOCX File component was sent
        file_comps = [c for ch in ev_go.sent_chains for c in ch.chain if isinstance(c, File)]
        self.assertEqual(len(file_comps), 1)
        self.assertTrue(file_comps[0].name.endswith(".docx"))
        self.assertTrue(Path(file_comps[0].file).is_file())
        # Cooldown is now active
        self.assertGreater(self.plugin._check_cooldown("setu", "u10", 30), 0)

        # Confirm revoke task was persisted and executes delete_msg when due
        tasks = self.plugin.store.list_revoke_tasks()
        self.assertGreaterEqual(len(tasks), 1)
        # Force due timestamp to the past
        with self.plugin.store._lock:
            self.plugin.store._conn.execute("UPDATE revoke_queue SET execute_at = ?", (time.time() - 5,))
            self.plugin.store._conn.commit()
        revoked = await self.plugin.process_due_revokes()
        self.assertGreaterEqual(revoked, 1)
        self.assertTrue(any(act == "delete_msg" for act, _ in bot.api.actions))

    async def test_search_pick_session_and_nl_and_llm_tools(self):
        # Enable R18 mode on group g2
        await _collect_gen(
            self.plugin.cmd_set_mode(AstrMessageEvent("/色图模式 mix", group_id="g2", user_id="admin_1", admin=True))
        )

        # Mock /搜本子 and JM download
        item = DoujinshiSearchItem(
            source="jm",
            work_id="422866",
            title="碧蓝档案短篇集",
            author="测试画师",
            tags=["碧蓝档案"],
        )
        self.plugin.dj_engine.search_jm = AsyncMock(return_value=[item])
        self.plugin.dj_engine.fetch_jm_album = AsyncMock(
            return_value=DoujinshiWork(
                source="jm",
                work_id="422866",
                title="碧蓝档案短篇集",
                page_urls=["https://img/1.jpg", "https://img/2.jpg"],
                chapter_id="422866",
                is_scrambled=False,
            )
        )
        self.plugin.dj_engine.download_work_pages = AsyncMock(
            return_value=([_make_png(), _make_png((200, 100, 120))], 0, 0)
        )

        # 1. /搜本子 sends visual card PNG
        ev_search = AstrMessageEvent("/搜本子 碧蓝档案", group_id="g2", user_id="u22")
        await _collect_gen(self.plugin.cmd_search_doujinshi(ev_search))
        img_comps = [c for ch in ev_search.sent_chains for c in ch.chain if isinstance(c, CompImage)]
        self.assertEqual(len(img_comps), 1)
        self.assertTrue(img_comps[0].data.startswith(b"\x89PNG"))

        # 2. Replying "1" triggers stop_event() and sends encrypted PDF file
        ev_pick = AstrMessageEvent("1", group_id="g2", user_id="u22")
        await _collect_gen(self.plugin.on_message_interaction(ev_pick))
        self.assertTrue(ev_pick.stopped)
        pdf_files = [c for ch in ev_pick.sent_chains for c in ch.chain if isinstance(c, File)]
        self.assertEqual(len(pdf_files), 1)
        self.assertTrue(pdf_files[0].name.endswith(".pdf"))

        # 3. Natural language ignores /prefix and triggers on anchored phrase
        ev_cmd_skip = AstrMessageEvent("/帮助", group_id="g2", user_id="u23")
        await _collect_gen(self.plugin.on_message_interaction(ev_cmd_skip))
        self.assertFalse(ev_cmd_skip.stopped)

        # 4. LLM tool blocked when disabled, works when enabled
        ev_llm = AstrMessageEvent("帮我找张图", group_id="g2", user_id="u24")
        res_off = await self.plugin.tool_get_setu_image(ev_llm, tags="碧蓝档案", count=1)
        self.assertIn("未开启", res_off)

        self.plugin.settings.llm_tools_enabled = True
        art = SetuArtwork(source="lolicon", url="https://i.pixiv.re/2.jpg", title="LLM图", pid="555", r18=False)
        self.plugin.setu_engine.fetch_setu = AsyncMock(return_value=([art], []))
        self.plugin.setu_engine.download_artworks = AsyncMock(return_value=[(art, _make_png())])
        res_on = await self.plugin.tool_get_setu_image(ev_llm, tags="碧蓝档案", count=1)
        self.assertIn("已成功发送", res_on)

    async def test_dashboard_web_api_registration_and_roundtrip(self):
        self.assertIn(f"/{PLUGIN_ID}/overview", self.ctx.web_routes)
        ov = await self.plugin.dashboard.handle_overview()
        self.assertEqual(ov["status"], "ok")
        self.assertEqual(ov["plugin"]["id"], PLUGIN_ID)

        # Upsert session via Dashboard API
        up = await self.plugin.dashboard.handle_session_upsert(
            {
                "session_id": "aiocqhttp:GroupMessage:77777",
                "enabled": True,
                "rating_mode": "mix",
                "allow_setu": True,
                "allow_doujinshi": False,
                "r18_docx_override": True,
                "note": "Dashboard测试群",
            }
        )
        self.assertEqual(up["status"], "ok")
        self.assertEqual(up["session"]["rating_mode"], "mix")

        # Save aliases + custom blocked
        al = await self.plugin.dashboard.handle_aliases_save(
            {"tag_aliases": {"mytag": "目标标签"}, "custom_blocked_tags": ["gore", "custombad"]}
        )
        self.assertEqual(al["tag_aliases"]["mytag"], "目标标签")
        self.assertIn("custombad", al["custom_blocked_tags"])

        # Save custom API & JM domains
        ca = await self.plugin.dashboard.handle_custom_apis_save(
            {
                "custom_setu_apis": [{"name": "s1", "url": "https://s1.local/api"}],
                "jm_api_domains": ["jm1.local", "jm2.local"],
            }
        )
        self.assertEqual(len(ca["custom_setu_apis"]), 1)
        self.assertEqual(ca["jm_api_domains"], ["jm1.local", "jm2.local"])

        # Reset cooldown
        self.plugin.http.record_failure("setu:lolicon", "setu", "429", immediate_cooldown=True)
        self.assertTrue(self.plugin.http.is_cooling_down("setu:lolicon"))
        rst = await self.plugin.dashboard.handle_sources_reset({"name": "setu:lolicon"})
        self.assertEqual(rst["reset_count"], 1)
        self.assertFalse(self.plugin.http.is_cooling_down("setu:lolicon"))

    async def test_dashboard_zero_arg_astrbot_web_request_proxy(self):
        """Regression test: AstrBot/Quart invokes register_web_api handlers with 0 args via context proxy."""
        import sys
        import types

        web_mod = types.ModuleType("astrbot.api.web")

        class _FakeWebRequest:
            async def json(self, default=None):
                return {
                    "session_id": "aiocqhttp:GroupMessage:909090",
                    "enabled": True,
                    "rating_mode": "r18",
                    "allow_setu": True,
                    "allow_doujinshi": True,
                    "note": "代理取参回归测试",
                }

        web_mod.request = _FakeWebRequest()
        web_mod.json_response = lambda payload, status=200: {"_http_status": status, **payload}
        prev = sys.modules.get("astrbot.api.web")
        sys.modules["astrbot.api.web"] = web_mod
        try:
            # Call with ZERO arguments, exactly how AstrBot/Quart invokes it!
            res = await self.plugin.dashboard.handle_session_upsert()
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["session"]["session_id"], "aiocqhttp:GroupMessage:909090")
            self.assertEqual(res["session"]["rating_mode"], "r18")
            saved = self.plugin.store.get_session_policy("aiocqhttp:GroupMessage:909090")
            self.assertIsNotNone(saved)
            self.assertEqual(saved.note, "代理取参回归测试")
        finally:
            if prev is None:
                sys.modules.pop("astrbot.api.web", None)
            else:
                sys.modules["astrbot.api.web"] = prev

    async def test_onebot_stream_upload_cross_container_success(self):
        """SnowLuma/NapCat cross-container upload uses chunked upload_file_stream + protocol-local path."""
        import base64
        import hashlib

        chunks_by_stream: dict[str, dict[int, bytes]] = {}
        uploaded_group_files: list[dict] = []

        class _StreamBotApi:
            async def call_action(self, action: str, **kwargs):
                if action == "upload_file_stream":
                    sid = kwargs["stream_id"]
                    if kwargs.get("is_complete"):
                        buf = b"".join(v for _, v in sorted(chunks_by_stream[sid].items()))
                        assert hashlib.sha256(buf).hexdigest() == kwargs["expected_sha256"]
                        return {"file_path": f"/snowluma/cache/{kwargs['filename']}"}
                    chunks_by_stream.setdefault(sid, {})[int(kwargs["chunk_index"])] = base64.b64decode(
                        kwargs["chunk_data"]
                    )
                    return {"status": "ok"}
                if action == "upload_group_file":
                    uploaded_group_files.append(dict(kwargs))
                    return {"message_id": 778899}
                if action == "send_group_msg":
                    return {"message_id": 778800}
                return {"status": "ok"}

        class _StreamBot:
            api = _StreamBotApi()

        # Write a multi-chunk payload (~100 KiB with chunk_kb=32 -> 4 chunks)
        self.plugin.settings.stream_chunk_kb = 32
        payload = (b"%PDF-1.4\n" + b"ABCD" * 26000)
        file_path, display_name = self.plugin.artifacts.write_artifact("测试跨容器本子", "pdf", payload)
        ev = AstrMessageEvent("/本子", group_id="667788", user_id="u31", bot=_StreamBot())

        await self.plugin._send_file_artifact(
            ev,
            file_path,
            display_name,
            "已打包测试本子",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:667788",
            group_id="667788",
            user_id="u31",
            target_type="doujinshi",
            delay_seconds=60,
        )
        self.assertEqual(len(uploaded_group_files), 1)
        call_args = uploaded_group_files[0]
        self.assertEqual(call_args["group_id"], 667788)
        self.assertTrue(call_args["file"].startswith("/snowluma/cache/"))
        self.assertEqual(call_args["name"], display_name)
        # Verify reassembled bytes match original payload byte-for-byte
        stream_chunks = next(iter(chunks_by_stream.values()))
        self.assertGreaterEqual(len(stream_chunks), 3)
        self.assertEqual(b"".join(v for _, v in sorted(stream_chunks.items())), payload)

    async def test_onebot_base64_fallback_when_stream_unsupported_and_local_enoent(self):
        """When upload_file_stream is unsupported and local path raises ENOENT, fall back to base64://."""
        import base64

        uploaded_group_files: list[dict] = []

        class _FallbackBotApi:
            async def call_action(self, action: str, **kwargs):
                if action == "upload_file_stream":
                    raise RuntimeError("unsupported action: upload_file_stream")
                if action == "upload_group_file":
                    uploaded_group_files.append(dict(kwargs))
                    return {"message_id": 889900}
                return {"status": "ok"}

        class _FallbackBot:
            api = _FallbackBotApi()

        class _EnoentFileEvent(AstrMessageEvent):
            async def send(self, chain):
                if any(isinstance(c, File) for c in chain.chain):
                    raise RuntimeError("ENOENT: no such file or directory, realpath '/AstrBot/...'")
                return await super().send(chain)

        payload = b"%PDF-1.4\nhello cross container"
        file_path, display_name = self.plugin.artifacts.write_artifact("兜底本子", "pdf", payload)
        ev = _EnoentFileEvent("/本子", group_id="554433", user_id="u32", bot=_FallbackBot())

        await self.plugin._send_file_artifact(
            ev,
            file_path,
            display_name,
            "已打包兜底本子",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:554433",
            group_id="554433",
            user_id="u32",
            target_type="doujinshi",
            delay_seconds=0,
        )
        self.assertEqual(len(uploaded_group_files), 1)
        file_arg = uploaded_group_files[0]["file"]
        self.assertTrue(file_arg.startswith("base64://"))
        self.assertEqual(base64.b64decode(file_arg[len("base64://") :]), payload)
        # Confirm unsupported stream capability was cached to avoid re-probing
        self.assertFalse(self.plugin._stream_upload_supported.get("aiocqhttp", True))

    async def test_session_tri_state_auto_revoke_override_and_fallback(self):
        """Verify inherit / force-on (with 120s fallback when global=0) / force-off preserving delay."""
        # Upsert via Dashboard API with force-off while keeping a saved delay of 45s
        res_off = await self.plugin.dashboard.handle_session_upsert(
            {
                "session_id": "aiocqhttp:GroupMessage:33333",
                "rating_mode": "mix",
                "auto_revoke_override": False,
                "auto_revoke_delay_override": 45,
            }
        )
        self.assertEqual(res_off["status"], "ok")
        pol = self.plugin.store.get_session_policy("aiocqhttp:GroupMessage:33333")
        self.assertFalse(pol.auto_revoke_override)
        self.assertEqual(pol.auto_revoke_delay_override, 45)
        self.assertEqual(self.plugin._effective_revoke_delay(pol, "setu"), 0)
        self.assertEqual(self.plugin._effective_revoke_delay(pol, "doujinshi"), 0)

        # Toggle back to force-on -> reuses preserved 45s delay!
        pol.auto_revoke_override = True
        self.assertEqual(self.plugin._effective_revoke_delay(pol, "setu"), 45)

        # Force-on without custom delay when global auto_revoke_delay == 0 -> falls back to 120s!
        self.plugin.settings.auto_revoke_delay = 0
        self.plugin.settings.auto_revoke_setu = False
        pol.auto_revoke_delay_override = None
        self.assertEqual(self.plugin._effective_revoke_delay(pol, "setu"), 120)

        # Inherit global when global delay == 0 -> returns 0
        pol.auto_revoke_override = None
        self.assertEqual(self.plugin._effective_revoke_delay(pol, "setu"), 0)

    async def test_doujinshi_max_pages_default_hot_override_unlimited_and_prompt(self):
        """Verify default=100, 0=unlimited, Dashboard /settings/save override, and exact truncation notice."""
        from io import BytesIO
        from PIL import Image
        from astrbot_plugin_setu_box.models import DoujinshiWork, SessionPolicy
        from astrbot_plugin_setu_box.settings import PluginSettings

        # 1. Config normalization defaults & bounds
        self.assertEqual(PluginSettings.from_config({}).doujinshi_max_pages, 100)
        self.assertEqual(PluginSettings.from_config({"doujinshi_max_pages": 0}).doujinshi_max_pages, 0)
        self.assertEqual(PluginSettings.from_config({"doujinshi_max_pages": 80}).doujinshi_max_pages, 80)
        self.assertEqual(PluginSettings.from_config({"doujinshi_max_pages": 1500}).doujinshi_max_pages, 1000)
        self.assertEqual(PluginSettings.from_config({"doujinshi_max_pages": 2}).doujinshi_max_pages, 5)

        # 2. Dashboard /settings/save validation & roundtrip
        bad = await self.plugin.dashboard.handle_settings_save({"doujinshi_max_pages": 3})
        self.assertEqual(bad["status"], "error")
        bad_bool = await self.plugin.dashboard.handle_settings_save({"doujinshi_max_pages": True})
        self.assertEqual(bad_bool["status"], "error")

        res_set = await self.plugin.dashboard.handle_settings_save({"doujinshi_max_pages": 8})
        self.assertEqual(res_set["status"], "ok")
        self.assertEqual(res_set["doujinshi_max_pages"], 8)
        self.assertTrue(res_set["doujinshi_max_pages_overridden"])

        ov = await self.plugin.dashboard.handle_overview()
        self.assertEqual(ov["settings"]["doujinshi_max_pages"], 8)
        self.assertTrue(ov["settings"]["doujinshi_max_pages_overridden"])

        # 3. Truncation prompt shows total, limit, kept target (even with 1 failed page), and skipped count
        buf = BytesIO()
        Image.new("RGB", (32, 32), color=(200, 180, 220)).save(buf, format="JPEG")
        fake_jpg = buf.getvalue()

        async def _fake_download_bytes(url: str, max_bytes: int = 0):
            if url.endswith("/p2.jpg"):
                raise RuntimeError("mock transient error")
            return fake_jpg

        self.plugin.http.download_bytes = _fake_download_bytes  # type: ignore[method-assign]

        work = DoujinshiWork(
            source="jm",
            work_id="123456",
            title="超页数测试本",
            page_urls=[f"https://cdn.local/p{i}.jpg" for i in range(1, 13)],  # 12 pages
        )
        ev1 = AstrMessageEvent("/随机本子", group_id="667788", user_id="u80")
        pol = SessionPolicy(session_id="aiocqhttp:GroupMessage:667788", rating_mode="mix")
        err1 = await self.plugin._package_and_send_work(
            ev1,
            work,
            policy=pol,
            format_override="pdf",
            platform="telegram",
            session_id="aiocqhttp:GroupMessage:667788",
            group_id="667788",
            user_id="u80",
        )
        self.assertIsNone(err1)
        sent_text_1 = "\n".join(
            getattr(c, "text", "") for msg in ev1.sent_chains for c in getattr(msg, "chain", [])
        )
        self.assertIn("提示：原作品共 12 页，超出单本上限 8 页，已截取前 8 页，略过 4 页。", sent_text_1)
        self.assertIn("有 1 页下载失败已自动跳过", sent_text_1)

        # 4. Hot-override to 0 (unlimited) -> all 12 pages requested, no truncation prompt
        res_unlim = await self.plugin.dashboard.handle_settings_save({"doujinshi_max_pages": 0})
        self.assertEqual(res_unlim["doujinshi_max_pages"], 0)
        ev2 = AstrMessageEvent("/随机本子", group_id="667788", user_id="u81")
        err2 = await self.plugin._package_and_send_work(
            ev2,
            work,
            policy=pol,
            format_override="pdf",
            platform="telegram",
            session_id="aiocqhttp:GroupMessage:667788",
            group_id="667788",
            user_id="u81",
        )
        self.assertIsNone(err2)
        sent_text_2 = "\n".join(
            getattr(c, "text", "") for msg in ev2.sent_chains for c in getattr(msg, "chain", [])
        )
        self.assertIn("11 页", sent_text_2)  # 12 total - 1 failed = 11 packaged
        self.assertNotIn("超出单本上限", sent_text_2)

    async def test_search_doujinshi_pagination_local_cache_cross_api_and_cancel(self):
        """Verify /搜本子 & /查本子 direct jump, local cached flip, cross-API lazy fetch, page-local pick, and cancel."""
        from astrbot_plugin_setu_box.models import DoujinshiSearchBatch

        self.plugin.store.upsert_session_policy(
            self.plugin.store.resolve_effective_policy(self.plugin.settings, "aiocqhttp:GroupMessage:g_page", "g_page", "u1")
        )
        pol = self.plugin.store.get_session_policy("aiocqhttp:GroupMessage:g_page")
        pol.rating_mode = "mix"
        self.plugin.store.upsert_session_policy(pol)

        # Simulate 2 JM API pages: API page 1 has 10 items (101..110), API page 2 has 9 items (201..209), total=19
        api_calls: list[int] = []

        async def _fake_batch(keyword: str, *, api_page: int = 1, custom_blocked_tags=(), domains=None):
            api_calls.append(api_page)
            if api_page == 1:
                items = [
                    DoujinshiSearchItem(source="jm", work_id=str(100 + i), title=f"{keyword} 作品#{i}", author=f"A{i}")
                    for i in range(1, 11)
                ]
                return DoujinshiSearchBatch(items=items, api_page=1, raw_count=10, total_hint=19, has_more_api=True)
            if api_page == 2:
                items = [
                    DoujinshiSearchItem(source="jm", work_id=str(200 + i), title=f"{keyword} 续集#{i}", author=f"B{i}")
                    for i in range(1, 10)
                ]
                return DoujinshiSearchBatch(items=items, api_page=2, raw_count=9, total_hint=19, has_more_api=False)
            return DoujinshiSearchBatch(items=[], api_page=api_page, raw_count=0, total_hint=19, has_more_api=False)

        self.plugin.dj_engine.search_jm_batch = _fake_batch  # type: ignore[method-assign]

        picked_ids: list[str] = []

        async def _fake_jm_req(event, body: str):
            picked_ids.append(body)
            return f"已触发下载 JM{body}"

        self.plugin._handle_jm_request = _fake_jm_req  # type: ignore[method-assign]

        # 1. Initial /查本子 starts on page 1 (8 items: 101..108) with only 1 API call
        ev1 = AstrMessageEvent("/查本子 碧蓝档案", group_id="g_page", user_id="u10")
        await _collect_gen(self.plugin.cmd_search_doujinshi(ev1))
        self.assertEqual(api_calls, [1])
        self.assertEqual(len(ev1.sent_chains), 1)
        sess = self.plugin._search_sessions["aiocqhttp:GroupMessage:g_page"]
        self.assertEqual(sess.page, 1)
        self.assertEqual([x.work_id for x in sess.items], [str(100 + i) for i in range(1, 9)])

        def _out_text(items_out) -> str:
            return "".join(str(x[1]) if isinstance(x, tuple) and len(x) > 1 else str(x) for x in items_out)

        # 2. Prev on page 1 gives friendly hint and keeps session alive
        ev_prev1 = AstrMessageEvent("上一页", group_id="g_page", user_id="u11")
        out_prev1 = await _collect_gen(self.plugin.on_message_interaction(ev_prev1))
        self.assertTrue(ev_prev1.stopped)
        self.assertIn("第 1 页", _out_text(out_prev1))

        # 3. Next -> page 2 needs 16 items > 10 cached -> seamlessly fetches API page 2!
        ev_next = AstrMessageEvent("下一页", group_id="g_page", user_id="u11")
        await _collect_gen(self.plugin.on_message_interaction(ev_next))
        self.assertTrue(ev_next.stopped)
        self.assertEqual(api_calls, [1, 2])
        self.assertEqual(sess.page, 2)
        self.assertEqual(
            [x.work_id for x in sess.items],
            ["109", "110", "201", "202", "203", "204", "205", "206"],
        )

        # 4. Jump to page 3 ("第3页") uses local cache (0 extra API calls!) -> 3 items (207..209)
        ev_p3 = AstrMessageEvent("第3页", group_id="g_page", user_id="u12")
        await _collect_gen(self.plugin.on_message_interaction(ev_p3))
        self.assertEqual(api_calls, [1, 2])
        self.assertEqual(sess.page, 3)
        self.assertEqual([x.work_id for x in sess.items], ["207", "208", "209"])

        # 5. Next past last page (page 3 of 3) gives friendly end-of-list notice
        ev_end = AstrMessageEvent("n", group_id="g_page", user_id="u12")
        out_end = await _collect_gen(self.plugin.on_message_interaction(ev_end))
        self.assertTrue(ev_end.stopped)
        self.assertIn("最后一页", _out_text(out_end))

        # 6. Pick "2" on page 3 selects page-local item #2 (JM208) and closes session!
        ev_pick = AstrMessageEvent("2", group_id="g_page", user_id="u13")
        out_pick = await _collect_gen(self.plugin.on_message_interaction(ev_pick))
        self.assertTrue(ev_pick.stopped)
        self.assertEqual(picked_ids, ["208"])
        self.assertIn("JM208", _out_text(out_pick))
        self.assertNotIn("aiocqhttp:GroupMessage:g_page", self.plugin._search_sessions)

        # 7. Direct jump command `/搜本子 碧蓝档案 2` + cancel reply closes session cleanly
        api_calls.clear()
        ev_direct = AstrMessageEvent("/搜本子 碧蓝档案 2", group_id="g_page", user_id="u14")
        await _collect_gen(self.plugin.cmd_search_doujinshi(ev_direct))
        self.assertEqual(api_calls, [1, 2])
        self.assertEqual(self.plugin._search_sessions["aiocqhttp:GroupMessage:g_page"].page, 2)

        ev_cancel = AstrMessageEvent("取消", group_id="g_page", user_id="u14")
        out_cancel = await _collect_gen(self.plugin.on_message_interaction(ev_cancel))
        self.assertTrue(ev_cancel.stopped)
        self.assertIn("已关闭", _out_text(out_cancel))
        self.assertNotIn("aiocqhttp:GroupMessage:g_page", self.plugin._search_sessions)

        # After cancel, sending "下一页" in chat is NOT intercepted
        ev_chat = AstrMessageEvent("下一页", group_id="g_page", user_id="u15")
        await _collect_gen(self.plugin.on_message_interaction(ev_chat))
        self.assertFalse(ev_chat.stopped)

    async def test_setu_image_quality_precedence_and_dashboard_session_override(self):
        """Verify precedence: command quality > session override > global default, plus Dashboard upsert validation."""
        from io import BytesIO
        from PIL import Image

        # 1. Dashboard session upsert validates & persists image_quality_override
        bad_q = await self.plugin.dashboard.handle_session_upsert(
            {"session_id": "aiocqhttp:GroupMessage:g_qual", "rating_mode": "sfw", "image_quality_override": "ultra"}
        )
        self.assertEqual(bad_q["status"], "error")

        ok_q = await self.plugin.dashboard.handle_session_upsert(
            {"session_id": "aiocqhttp:GroupMessage:g_qual", "rating_mode": "sfw", "image_quality_override": "small"}
        )
        self.assertEqual(ok_q["status"], "ok")
        self.assertEqual(ok_q["session"]["image_quality_override"], "small")

        # Prepare a 1600x800 PNG to distinguish small (720x360) vs original (1600x800)
        buf = BytesIO()
        Image.new("RGB", (1600, 800), color=(120, 160, 210)).save(buf, format="PNG")
        big_png = buf.getvalue()

        art = SetuArtwork(
            source="lolicon",
            pid="778899",
            title="清晰度测试图",
            author="画师Q",
            r18=False,
            url="https://i.pixiv.re/regular.jpg",
            original_url="https://i.pixiv.re/original.png",
            regular_url="https://i.pixiv.re/regular.jpg",
            small_url="https://i.pixiv.re/small.jpg",
        )
        self.assertEqual(art.candidate_urls("original")[0], "https://i.pixiv.re/original.png")
        self.assertEqual(art.candidate_urls("small")[0], "https://i.pixiv.re/small.jpg")
        self.assertEqual(art.candidate_urls("regular")[0], "https://i.pixiv.re/regular.jpg")

        seen_qualities: list[str] = []

        async def _fake_fetch_setu(**kwargs):
            seen_qualities.append(kwargs.get("image_quality", ""))
            return [art], []

        async def _fake_dl(artworks, concurrency=4, image_quality="regular"):
            seen_qualities.append(f"dl:{image_quality}")
            return [(artworks[0], big_png)]

        self.plugin.setu_engine.fetch_setu = _fake_fetch_setu  # type: ignore[method-assign]
        self.plugin.setu_engine.download_artworks = _fake_dl  # type: ignore[method-assign]
        self.plugin.settings.setu_cooldown_seconds = 0

        # 2. Without per-command quality -> uses session override "small" (scaled to 720x360)
        ev_sess = AstrMessageEvent("/setu 碧蓝档案", group_id="g_qual", user_id="uq1")
        await _collect_gen(self.plugin.cmd_setu(ev_sess))
        self.assertEqual(seen_qualities, ["small", "dl:small"])
        imgs_small = [c for ch in ev_sess.sent_chains for c in ch.chain if isinstance(c, CompImage)]
        self.assertEqual(len(imgs_small), 1)
        with Image.open(BytesIO(imgs_small[0].data)) as im:
            self.assertEqual(im.size, (720, 360))

        # 3. With per-command quality "原图" -> overrides session "small", preserves 1600x800!
        seen_qualities.clear()
        ev_orig = AstrMessageEvent("/setu 碧蓝档案 原图", group_id="g_qual", user_id="uq2")
        await _collect_gen(self.plugin.cmd_setu(ev_orig))
        self.assertEqual(seen_qualities, ["original", "dl:original"])
        imgs_orig = [c for ch in ev_orig.sent_chains for c in ch.chain if isinstance(c, CompImage)]
        self.assertEqual(len(imgs_orig), 1)
        with Image.open(BytesIO(imgs_orig[0].data)) as im:
            self.assertEqual(im.size, (1600, 800))

    async def test_onebot_403_permanent_space_auto_cleans_only_bot_files_and_revokes_group_file(self):
        """On -403 permanent space full, delete ONLY oldest bot PDF/ZIP/DOCX, retry group upload, and delete on revoke."""
        deleted_files: list[dict] = []
        upload_attempts = 0
        deleted_msgs: list[int] = []

        class _QuotaBotApi:
            async def call_action(self, action: str, **kwargs):
                nonlocal upload_attempts
                if action == "upload_file_stream":
                    if kwargs.get("is_complete"):
                        return {"file_path": f"/snowluma/cache/{kwargs['filename']}"}
                    return {"status": "ok"}
                if action == "upload_group_file":
                    upload_attempts += 1
                    if upload_attempts == 1:
                        raise RuntimeError(
                            "<ActionFailed status='failed', retcode=100, wording='group file upload failed: code=-403 msg=永久空间不足, 请清理文件列表后重试'>"
                        )
                    return {"message_id": 9901, "file_id": "/new_bot_pdf", "busid": 102}
                if action == "get_group_root_files":
                    return {
                        "files": [
                            # Human member file: MUST NEVER BE DELETED
                            {"file_id": "/human_file", "file_name": "群友重要资料.pdf", "busid": 102, "uploader": 555555, "upload_time": 100, "file_size": 50_000_000},
                            # Bot non-plugin file: MUST NOT BE DELETED
                            {"file_id": "/bot_txt", "file_name": "readme.txt", "busid": 102, "uploader": 999999, "upload_time": 110, "file_size": 1000},
                            # Bot oldest PDF: MUST BE DELETED (stub default self_id is "999999")
                            {"file_id": "/old_bot_pdf", "file_name": "旧本子.pdf", "busid": 102, "uploader": 999999, "upload_time": 120, "file_size": 2_000_000},
                        ]
                    }
                if action == "delete_group_file":
                    deleted_files.append(dict(kwargs))
                    return {"status": "ok"}
                if action == "delete_msg":
                    deleted_msgs.append(int(kwargs["message_id"]))
                    return {"status": "ok"}
                if action == "send_group_msg":
                    return {"message_id": 9902}
                return {"status": "ok"}

        class _QuotaBot:
            api = _QuotaBotApi()

        payload = b"%PDF-1.4\n" + b"X" * 4096
        file_path, display_name = self.plugin.artifacts.write_artifact("空间自愈本子", "pdf", payload)
        ev = AstrMessageEvent("/随机本子", group_id="778899", user_id="123456", bot=_QuotaBot())
        self.plugin._bot_clients["aiocqhttp"] = ev.bot

        await self.plugin._send_file_artifact(
            ev,
            file_path,
            display_name,
            "已打包《空间自愈本子》",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:778899",
            group_id="778899",
            user_id="123456",
            target_type="doujinshi",
            delay_seconds=1,
        )
        self.assertEqual(upload_attempts, 2)
        self.assertEqual([d["file_id"] for d in deleted_files], ["/old_bot_pdf"])
        self.assertEqual(deleted_files[0]["busid"], 102)

        # Simulate timer expiry -> process_due_revokes deletes chat msg AND the newly uploaded group file!
        with self.plugin.store._lock:
            self.plugin.store._conn.execute("UPDATE revoke_queue SET execute_at = 0")
            self.plugin.store._conn.commit()
        revoked_cnt = await self.plugin.process_due_revokes()
        self.assertGreaterEqual(revoked_cnt, 2)
        self.assertIn(9901, deleted_msgs)
        self.assertIn("/new_bot_pdf", [d["file_id"] for d in deleted_files])

    async def test_onebot_403_falls_back_to_private_and_reports_clear_error_on_total_fail(self):
        """When group has 0 bot files to delete, fall back to upload_private_file; if that fails too, give clear -403 error."""
        private_uploads: list[dict] = []
        fail_private = False

        class _FullGroupBotApi:
            async def call_action(self, action: str, **kwargs):
                if action == "upload_file_stream":
                    if kwargs.get("is_complete"):
                        return {"file_path": f"/snowluma/cache/{kwargs['filename']}"}
                    return {"status": "ok"}
                if action == "upload_group_file":
                    raise RuntimeError("group file upload failed: code=-403 msg=永久空间不足, 请清理文件列表后重试")
                if action == "get_group_root_files":
                    return {
                        "files": [
                            {"file_id": "/member_only", "file_name": "别人的大文件.pdf", "busid": 102, "uploader": 888888, "upload_time": 100, "file_size": 99_000_000}
                        ]
                    }
                if action == "upload_private_file":
                    if fail_private:
                        raise RuntimeError("not friend")
                    private_uploads.append(dict(kwargs))
                    return {"message_id": 5566}
                if action == "send_group_msg":
                    return {"message_id": 5567}
                return {"status": "ok"}

        class _FullGroupBot:
            api = _FullGroupBotApi()

        payload = b"%PDF-1.4\nhello"
        file_path, display_name = self.plugin.artifacts.write_artifact("私聊兜底本子", "pdf", payload)
        ev1 = AstrMessageEvent("/随机本子", group_id="889900", user_id="123456", bot=_FullGroupBot())

        await self.plugin._send_file_artifact(
            ev1,
            file_path,
            display_name,
            "已打包《私聊兜底本子》",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:889900",
            group_id="889900",
            user_id="123456",
            target_type="doujinshi",
            delay_seconds=0,
        )
        self.assertEqual(len(private_uploads), 1)
        self.assertEqual(private_uploads[0]["user_id"], 123456)
        sent_notice = "\n".join(
            getattr(c, "text", "") for ch in ev1.sent_chains for c in getattr(ch, "chain", [])
        )
        self.assertIn("已自动改发至你的私聊", sent_notice)

        # Case 2: Private fallback also fails -> clear -403 error without misleading stream/base64 hint
        fail_private = True
        ev2 = AstrMessageEvent("/随机本子", group_id="889900", user_id="123456", bot=_FullGroupBot())
        with self.assertRaises(RuntimeError) as ctx:
            await self.plugin._send_file_artifact(
                ev2,
                file_path,
                display_name,
                "已打包《私聊兜底本子》",
                platform="aiocqhttp",
                session_id="aiocqhttp:GroupMessage:889900",
                group_id="889900",
                user_id="123456",
                target_type="doujinshi",
                delay_seconds=0,
            )
        err_msg = str(ctx.exception)
        self.assertIn("永久文件空间已满", err_msg)
        self.assertIn("-403", err_msg)
        self.assertNotIn("upload_file_stream", err_msg)

    async def test_onebot_403_doujinshi_goes_directly_to_private_file_without_forward(self):
        """On -403 permanent space full (with 0 bot files), deliver PDF directly via upload_private_file with zero forward calls."""
        import asyncio
        import time
        from io import BytesIO
        from PIL import Image
        from astrbot_plugin_setu_box.models import DoujinshiWork, SessionPolicy

        buf = BytesIO()
        Image.new("RGB", (64, 96), color=(140, 170, 220)).save(buf, format="PNG")
        page_png = buf.getvalue()

        async def _fake_dl(url: str, max_bytes: int = 0):
            return page_png

        self.plugin.http.download_bytes = _fake_dl  # type: ignore[method-assign]

        private_uploads: list[dict] = []
        forward_calls: list[str] = []

        class _FullSpaceBotApi:
            async def call_action(self, action: str, **kwargs):
                if action == "upload_file_stream":
                    if kwargs.get("is_complete"):
                        return {"file_path": f"/snowluma/cache/{kwargs['filename']}"}
                    return {"status": "ok"}
                if action == "upload_group_file":
                    raise RuntimeError("group file upload failed: code=-403 msg=永久空间不足, 请清理文件列表后重试")
                if action == "get_group_root_files":
                    return {"files": [{"file_id": "/member", "file_name": "big.pdf", "busid": 102, "uploader": 555555, "upload_time": 100, "file_size": 99_000_000}]}
                if action == "upload_private_file":
                    private_uploads.append(dict(kwargs))
                    return {"message_id": 66101}
                if action in ("send_group_forward_msg", "send_forward_msg"):
                    forward_calls.append(action)
                    raise RuntimeError(
                        "group message delivery was not confirmed: QQ returned no message receipt; check the conversation before retrying"
                    )
                if action == "get_group_msg_history":
                    return {
                        "messages": [
                            {
                                "message_id": 777001,
                                "user_id": 999999,
                                "time": int(time.time()),
                                "raw_message": "[CQ:forward,id=abc]",
                                "message": [{"type": "forward", "data": {"id": "abc"}}],
                            }
                        ]
                    }
                return {"status": "ok"}

        class _FullSpaceBot:
            api = _FullSpaceBotApi()

        work = DoujinshiWork(
            source="jm",
            work_id="1499297",
            title="直转私聊测试本",
            page_urls=["https://cdn.local/p1.png", "https://cdn.local/p2.png"],
        )
        pol = SessionPolicy(session_id="aiocqhttp:GroupMessage:998877", rating_mode="r18")
        ev = AstrMessageEvent("/随机本子", group_id="998877", user_id="123456", bot=_FullSpaceBot())

        err = await self.plugin._package_and_send_work(
            ev,
            work,
            policy=pol,
            format_override="pdf",
            platform="aiocqhttp",
            session_id="aiocqhttp:GroupMessage:998877",
            group_id="998877",
            user_id="123456",
        )
        self.assertIsNone(err)
        self.assertEqual(forward_calls, [])
        self.assertEqual(len(private_uploads), 1)
        self.assertEqual(private_uploads[0]["user_id"], 123456)
        self.assertTrue(private_uploads[0]["file"].startswith("/snowluma/cache/"))
        sent_notice = "\n".join(
            getattr(c, "text", "") for ch in ev.sent_chains for c in getattr(ch, "chain", [])
        )
        self.assertIn("已自动改发至你的私聊", sent_notice)

        # Also verify normal _send_forward_entries confirms SnowLuma unconfirmed delivery via history
        orig_sleep = asyncio.sleep

        async def _fast_sleep(_sec):
            return None

        asyncio.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            await self.plugin._send_forward_entries(
                ev,
                [("图1", (page_png,))],
                platform="aiocqhttp",
                session_id="aiocqhttp:GroupMessage:998877",
                group_id="998877",
                user_id="123456",
                target_type="setu",
                delay_seconds=0,
            )
            self.assertEqual(forward_calls, ["send_group_forward_msg"])
        finally:
            asyncio.sleep = orig_sleep  # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
