from __future__ import annotations

import unittest
from io import BytesIO
from typing import Any, Dict, List, Tuple

from PIL import Image

from ._astrbot_stub import install_astrbot_stubs

install_astrbot_stubs()

from astrbot_plugin_setu_box.doujinshi_providers import DoujinshiAggregator  # noqa: E402
from astrbot_plugin_setu_box.http_pool import AsyncHttpPool, HttpRequestError  # noqa: E402
from astrbot_plugin_setu_box.jm_crypto import (  # noqa: E402
    decrypt_jm_domain_server,
    encrypt_jm_data,
    encrypt_jm_domain_server,
    scramble_jm_image,
)
from astrbot_plugin_setu_box.models import CustomDoujinshiApi, CustomSetuApi  # noqa: E402
from astrbot_plugin_setu_box.setu_providers import SetuAggregator, rewrite_pixiv_proxy  # noqa: E402
from astrbot_plugin_setu_box.settings import PluginSettings  # noqa: E402


def _png_bytes(color=(120, 180, 220)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (60, 80), color).save(buf, format="PNG")
    return buf.getvalue()


class MockHttpPool(AsyncHttpPool):
    """Offline mock transport that exercises real cooldown/health state machine."""

    def __init__(self, settings: PluginSettings, routes: Dict[str, Any], blobs: Dict[str, bytes]):
        super().__init__(settings)
        self.routes = routes
        self.blobs = blobs
        self.calls: List[Tuple[str, str]] = []

    async def request_json(self, method: str, url: str, **kwargs: Any):
        self.calls.append((method, url))
        for prefix, handler in self.routes.items():
            if prefix in url:
                res = handler(url, kwargs) if callable(handler) else handler
                if isinstance(res, Exception):
                    raise res
                return res, 42
        raise HttpRequestError(f"Unmocked URL: {url}", status=404)

    async def request_text(self, method: str, url: str, **kwargs: Any):
        self.calls.append((method, url))
        for prefix, handler in self.routes.items():
            if prefix in url:
                res = handler(url, kwargs) if callable(handler) else handler
                if isinstance(res, Exception):
                    raise res
                return str(res), 28
        raise HttpRequestError(f"Unmocked text URL: {url}", status=404)

    async def download_bytes(self, url: str, **kwargs: Any) -> bytes:
        for prefix, data in self.blobs.items():
            if prefix in url:
                return data
        return _png_bytes()


class TestSetuAndDoujinshiProviders(unittest.IsolatedAsyncioTestCase):
    async def test_setu_failover_cooldown_proxy_and_safety_filter(self):
        settings = PluginSettings.from_config(
            {
                "setu_api_type": "all",
                "pixiv_image_proxy": "i.pixiv.re",
                "source_cooldown_seconds": 120,
            }
        )
        custom = CustomSetuApi(
            name="myapi",
            url="https://custom.example/setu",
            list_path="items",
            url_field="img.full|img.url",
            title_field="name",
        )
        routes = {
            # Lolicon throws 429 -> enters cooldown immediately
            "api.lolicon.app": HttpRequestError("HTTP 429", status=429),
            # SexNyan returns 1 leaked R18, 1 hard-blocked tag, and 1 clean SFW Pixiv artwork
            "sex.nyan.xyz": {
                "data": [
                    {
                        "pid": "1",
                        "title": "Leaked R18",
                        "author": "A",
                        "r18": True,
                        "tags": ["white"],
                        "url": "https://i.pximg.net/img/1.jpg",
                    },
                    {
                        "pid": "2",
                        "title": "Bad",
                        "author": "B",
                        "r18": False,
                        "tags": ["underage"],
                        "url": "https://i.pximg.net/img/2.jpg",
                    },
                    {
                        "pid": "3",
                        "title": "Clean Art",
                        "author": "C",
                        "r18": False,
                        "tags": ["blue_archive"],
                        "url": "https://i.pximg.net/img/3.jpg",
                    },
                ]
            },
            # Custom API fills the 2nd slot
            "custom.example/setu": {
                "items": [
                    {
                        "pid": "99",
                        "name": "Custom Clean",
                        "author": "D",
                        "r18": False,
                        "tags": ["maid"],
                        "img": {"url": "https://cdn.example/99.jpg"},
                    }
                ]
            },
        }
        pool = MockHttpPool(settings, routes, {})
        agg = SetuAggregator(pool, settings)

        arts, errors = await agg.fetch_setu(
            count=2,
            tags=["碧蓝档案"],
            rating_mode="sfw",
            exclude_ai=True,
            custom_apis=[custom],
            custom_blocked_tags=[],
        )
        self.assertEqual(len(arts), 2)
        self.assertTrue(pool.is_cooling_down("setu:lolicon"))
        self.assertTrue(any("lolicon" in e for e in errors))
        # Verify Pixiv proxy rewrite & SFW strict enforcement
        by_pid = {a.pid: a for a in arts}
        self.assertEqual(by_pid["3"].url, "https://i.pixiv.re/img/3.jpg")
        self.assertEqual(by_pid["99"].source, "custom:myapi")
        self.assertEqual(rewrite_pixiv_proxy("https://i.pximg.net/a.png", "i.pixiv.cat"), "https://i.pixiv.cat/a.png")

    async def test_doujinshi_jm_domain_failover_decrypt_and_descramble(self):
        settings = PluginSettings.from_config(
            {
                "jm_api_domains": ["dead.jm.local", "live.jm.local"],
                "jm_cdn_domain": "cdn.jm.local",
            }
        )
        clean_page = _png_bytes((200, 120, 80))
        scrambled_page = scramble_jm_image(clean_page, 450000, "00001.webp")

        def _jm_live(url: str, kw: Dict[str, Any]):
            ts = int(kw["headers"]["tokenparam"].split(",")[0])
            if "/search" in url:
                data = {
                    "content": [
                        {"id": "450000", "name": "碧蓝档案合集", "author": "测试社团", "tags": ["碧蓝档案"]},
                        {"id": "450001", "name": "Bad underage work", "author": "X", "tags": ["underage"]},
                    ]
                }
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            if "/album" in url:
                data = {
                    "name": "碧蓝档案合集",
                    "author": ["测试社团"],
                    "tags": ["碧蓝档案"],
                    "series": [{"id": "450000", "name": "第1话"}, {"id": "450009", "name": "第2话"}],
                }
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            if "/chapter" in url:
                data = {"images": ["00001.webp", "00002.webp"], "scramble_id": 220980}
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            raise HttpRequestError("not found", status=404)

        routes = {
            "dead.jm.local": HttpRequestError("timeout", status=0),
            "live.jm.local": _jm_live,
            "api.atri.rodeo": {
                "title": "Atri测试本",
                "id": "777",
                "tags": ["白丝"],
                "pages": ["https://img.atri.local/1.jpg", "https://img.atri.local/2.jpg"],
            },
            "custom-dj.example": {
                "name": "自定义本子",
                "images": ["https://img.custom.local/1.jpg"],
            },
        }
        blobs = {"00001.webp": scrambled_page, "00002.webp": scrambled_page}
        pool = MockHttpPool(settings, routes, blobs)
        agg = DoujinshiAggregator(pool, settings)

        # 1. JM search fails over from dead domain -> live domain & filters unsafe item
        hits = await agg.search_jm("碧蓝档案", limit=5)
        self.assertTrue(pool.is_cooling_down("jm:dead.jm.local"))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].work_id, "450000")

        # 2. JM album chapter 2 + download & descramble
        work = await agg.fetch_jm_album("450000", chapter_index=2)
        self.assertEqual(work.chapter_id, "450009")
        self.assertEqual(work.total_chapters, 2)
        pages, failed, truncated = await agg.download_work_pages(work, max_pages=10, concurrency=2)
        self.assertEqual(len(pages), 2)
        self.assertEqual(failed, 0)
        self.assertEqual(truncated, 0)

        # 3. Atri random + Custom doujinshi
        atri_work = await agg.fetch_atri_random(tags=["白丝"])
        self.assertEqual(atri_work.title, "Atri测试本")
        self.assertEqual(atri_work.total_pages(), 2)

        custom_spec = CustomDoujinshiApi(name="c1", url="https://custom-dj.example/rand")
        c_work = await agg.fetch_custom_doujinshi(custom_spec)
        self.assertEqual(c_work.title, "自定义本子")

    async def test_jm_cloud_domain_self_healing_and_live_setting_img_host(self):
        """When all old static JM domains & Atri fail, auto-discover live domains from cloud & recover."""
        settings = PluginSettings.from_config(
            {
                "jm_api_domains": ["expired1.jm.local", "expired2.jm.local"],
                "jm_cdn_domain": "old-cdn.local",
                "doujinshi_source_mode": "auto",
            }
        )
        encrypted_newsvr = encrypt_jm_domain_server(
            {
                "Server": ["fresh.jm.local"],
                "jm3_Server": [["fresh2.jm.local", "线路2"]],
            }
        )
        self.assertEqual(decrypt_jm_domain_server(encrypted_newsvr), ["fresh.jm.local", "fresh2.jm.local"])

        def _fresh_jm(url: str, kw: Dict[str, Any]):
            ts = int(kw["headers"]["tokenparam"].split(",")[0])
            if "/setting" in url:
                return {"code": 200, "data": encrypt_jm_data({"img_host": "https://live-img.jm.local"}, ts)}
            if "/search" in url:
                data = {"content": [{"id": "880001", "name": "自愈本子测试", "author": "社团A", "tags": ["汉化"]}]}
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            if "/album" in url:
                data = {"name": "自愈本子测试", "author": ["社团A"], "tags": ["汉化"], "series": []}
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            if "/chapter" in url:
                data = {"images": ["00001.webp"], "scramble_id": 220980}
                return {"code": 200, "data": encrypt_jm_data(data, ts)}
            raise HttpRequestError("404", status=404)

        routes = {
            "api.atri.rodeo": HttpRequestError("网络连接异常: ClientConnectorDNSError", status=0),
            "expired1.jm.local": HttpRequestError("网络连接异常: ClientConnectorDNSError", status=0),
            "expired2.jm.local": HttpRequestError("HTTP 404", status=404),
            "newsvr-2025.txt": encrypted_newsvr,
            "fresh.jm.local": _fresh_jm,
        }
        persisted: List[List[str]] = []
        pool = MockHttpPool(settings, routes, {})
        agg = DoujinshiAggregator(pool, settings, on_jm_domains_discovered=lambda d: persisted.append(d))

        work, errors = await agg.fetch_random_doujinshi(
            tags=[],
            custom_apis=[],
            custom_blocked_tags=[],
        )
        self.assertIsNotNone(work)
        self.assertEqual(work.work_id, "880001")
        self.assertEqual(work.page_urls, ["https://live-img.jm.local/media/photos/880001/00001.webp"])
        self.assertEqual(persisted, [["fresh.jm.local", "fresh2.jm.local"]])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
