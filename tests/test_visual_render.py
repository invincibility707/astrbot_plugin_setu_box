from __future__ import annotations

import unittest
from io import BytesIO

from PIL import Image, ImageDraw

from ._astrbot_stub import install_astrbot_stubs

install_astrbot_stubs()

from astrbot_plugin_setu_box.models import DoujinshiSearchItem, SessionPolicy  # noqa: E402
from astrbot_plugin_setu_box.settings import PluginSettings  # noqa: E402
from astrbot_plugin_setu_box.visual_render import (  # noqa: E402
    _menu_sections,
    draw_supersampled_badge_text,
    format_help_menu_text,
    render_help_menu,
    render_search_results_card,
    render_status_card,
    trim_artwork_letterbox,
)


def _make_letterboxed_cover(color=(60, 120, 200)) -> bytes:
    """Create artwork surrounded by a thick pure-white letterbox margin."""
    img = Image.new("RGB", (200, 260), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((30, 30, 169, 229), fill=color)
    draw.ellipse((65, 80, 135, 160), fill=(245, 180, 210))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestVisualRender(unittest.TestCase):
    def test_supersampled_badge_contains_white_core_and_dark_stroke_and_safe_clipping(self):
        canvas = Image.new("RGBA", (120, 80), (90, 110, 150, 255))
        draw_supersampled_badge_text(
            canvas,
            (60, 40),
            "12",
            base_size=26,
            fill=(255, 255, 255, 255),
            stroke_fill=(12, 16, 28, 255),
            stroke_width=2.2,
        )
        # Boundary clipping at negative/overflow coordinates must NOT raise ValueError
        draw_supersampled_badge_text(canvas, (-5, -5), "99", base_size=24)
        draw_supersampled_badge_text(canvas, (118, 78), "8", base_size=24)

        pixels = list(canvas.getdata())
        has_white_core = any(r > 235 and g > 235 and b > 235 for r, g, b, _ in pixels)
        has_dark_stroke = any(r < 40 and g < 45 and b < 60 for r, g, b, _ in pixels)
        self.assertTrue(has_white_core, "Supersampled badge missing bright white core pixels")
        self.assertTrue(has_dark_stroke, "Supersampled badge missing dark antialiased stroke pixels")

    def test_letterbox_trim_removes_white_borders(self):
        raw = _make_letterboxed_cover((40, 90, 175))
        with Image.open(BytesIO(raw)) as src:
            trimmed = trim_artwork_letterbox(src)
            self.assertLess(trimmed.width, src.width)
            self.assertLess(trimmed.height, src.height)
            # Edge pixel must no longer be pure white
            edge = trimmed.getpixel((2, trimmed.height // 2))
            self.assertLess(sum(edge), 680)

    def test_render_help_search_and_status_cards(self):
        settings = PluginSettings.from_config({"doujinshi_enabled": False, "doujinshi_password": "abc"})
        policy = SessionPolicy(session_id="g1", rating_mode="mix")
        # Strictly enforce pure `/` commands only (no non-command fluff)
        for _, _, items in _menu_sections(settings):
            for primary, _, _, _, _ in items:
                self.assertTrue(primary.startswith("/"), f"Non-slash entry found in help menu: {primary}")

        text_fallback = format_help_menu_text(settings, policy)
        self.assertIn("[已关]", text_fallback)
        self.assertIn("MIX", text_fallback)
        for forbidden in ("默认安全守卫", "防风控机制", "自然语言", "AstrBot Plugin Pages", "冷却与每日配额"):
            self.assertNotIn(forbidden, text_fallback)

        help_png = render_help_menu(settings, policy)
        self.assertTrue(help_png.startswith(b"\x89PNG"))
        with Image.open(BytesIO(help_png)) as im:
            self.assertEqual(im.width, 780)
            self.assertGreater(im.height, 600)

        items = [
            DoujinshiSearchItem(
                source="jm",
                work_id="422866",
                title="碧蓝档案·夏莱日常精选同人画集（测试样本一）",
                author="夏莱同人社",
                category="同人志",
                tags=["碧蓝档案", "全彩", "日常"],
            ),
            DoujinshiSearchItem(
                source="jm",
                work_id="510921",
                title="明日方舟罗德岛插画合集 Vol.2",
                author="罗德岛画室",
                category="画集",
                tags=["明日方舟", "精装"],
            ),
        ]
        covers = {"422866": _make_letterboxed_cover((52, 118, 198))}
        search_png = render_search_results_card(
            "碧蓝档案",
            items,
            covers,
            page=2,
            total_pages=5,
            has_prev=True,
            has_next=True,
        )
        self.assertTrue(search_png.startswith(b"\x89PNG"))
        with Image.open(BytesIO(search_png)) as im:
            self.assertEqual(im.width, 920)
            self.assertGreater(im.height, 300)

        health = [
            {"name": "setu:lolicon", "cooling_down": False, "cooldown_remaining_sec": 0, "ok_count": 12, "fail_count": 0, "last_latency_ms": 185},
            {"name": "jm:www.cdnmhws.cc", "cooling_down": True, "cooldown_remaining_sec": 142, "ok_count": 3, "fail_count": 2, "last_latency_ms": 0},
        ]
        status_png = render_status_card(settings, policy, health, pending_revokes=2)
        self.assertTrue(status_png.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
