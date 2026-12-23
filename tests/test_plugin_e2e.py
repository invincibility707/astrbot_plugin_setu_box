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


if __name__ == "__main__":
    unittest.main()
