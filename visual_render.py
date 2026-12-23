from __future__ import annotations

import math
import struct
import zlib
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .models import DoujinshiSearchItem, SessionPolicy
from .settings import PLUGIN_DISPLAY_NAME, PLUGIN_VERSION, PluginSettings

_MENU_VERSION = PLUGIN_VERSION
_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
_FONTS_DIR = _ASSETS_DIR / "fonts"


class FontUnavailable(RuntimeError):
    """Raised when no Chinese TrueType/WOFF font can be loaded for visual cards."""


def _woff_to_ttf(woff_bytes: bytes) -> bytes:
    """Decode WOFF 1.0 font bytes into SFNT/TTF in memory using stdlib struct+zlib."""
    if len(woff_bytes) < 44 or woff_bytes[:4] != b"wOFF":
        return woff_bytes
    _, flavor, _, num_tables, _, _ = struct.unpack_from(">4sIIHHI", woff_bytes, 0)
    search_range = 1
    entry_selector = 0
    while search_range * 2 <= num_tables:
        search_range *= 2
        entry_selector += 1
    search_range *= 16
    range_shift = num_tables * 16 - search_range
    header = struct.pack(
        ">IHHHH", flavor, num_tables, search_range, entry_selector, range_shift
    )

    entries = []
    pos = 44
    for _ in range(num_tables):
        tag, offset, comp_len, orig_len, checksum = struct.unpack_from(
            ">4sIIII", woff_bytes, pos
        )
        pos += 20
        raw = woff_bytes[offset : offset + comp_len]
        data = zlib.decompress(raw) if comp_len < orig_len else raw
        entries.append((tag, checksum, data))

    table_dir = bytearray()
    table_data = bytearray()
    data_offset = 12 + num_tables * 16
    for tag, checksum, data in entries:
        table_dir.extend(struct.pack(">4sIII", tag, checksum, data_offset, len(data)))
        table_data.extend(data)
        pad = (-len(data)) % 4
        if pad:
            table_data.extend(b"\x00" * pad)
        data_offset += len(data) + pad
    return bytes(header + table_dir + table_data)


@lru_cache(maxsize=8)
def _load_bundled_ttf(filename: str) -> Optional[bytes]:
    path = _FONTS_DIR / filename
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        return _woff_to_ttf(raw) if path.suffix.lower() == ".woff" else raw
    except (OSError, zlib.error, struct.error):
        return None


@lru_cache(maxsize=16)
def _find_system_zh_font(custom_path: str = "") -> Optional[str]:
    candidates: List[str] = []
    if custom_path:
        candidates.append(custom_path)
    candidates.extend(
        [
            "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/msyhbd.ttc",
            "C:/Windows/Fonts/simhei.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ]
    )
    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


@lru_cache(maxsize=64)
def load_font(size: int, *, bold: bool = False, custom_path: str = "") -> ImageFont.FreeTypeFont:
    """Load bundled WOFF 1.0 Chinese font or custom/system fallback; raises FontUnavailable if none."""
    if custom_path and Path(custom_path).is_file():
        try:
            raw = Path(custom_path).read_bytes()
            data = _woff_to_ttf(raw) if custom_path.lower().endswith(".woff") else raw
            return ImageFont.truetype(BytesIO(data), size)
        except (OSError, zlib.error, struct.error):
            pass

    bundled_name = "GBJenLei-Medium.woff" if bold else "BlizzardGlobal.woff"
    bundled = _load_bundled_ttf(bundled_name) or _load_bundled_ttf("BlizzardGlobal.woff")
    if bundled:
        try:
            return ImageFont.truetype(BytesIO(bundled), size)
        except OSError:
            pass

    sys_font = _find_system_zh_font(custom_path)
    if sys_font:
        try:
            return ImageFont.truetype(sys_font, size)
        except OSError:
            pass

    raise FontUnavailable("未找到可用的中文字体")


def fit_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> str:
    """Truncate text cleanly with ellipsis to fit within max_width pixels."""
    if not text or max_width <= 12:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + ellipsis, font=font) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ellipsis if lo > 0 else ellipsis


def trim_artwork_letterbox(img: Image.Image) -> Image.Image:
    """Strip uniform solid white/black/color letterbox margins before ImageOps.fit cropping."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w < 32 or h < 32:
        return rgb
    px = rgb.load()

    def _col_uniform(x: int, ref: Tuple[int, int, int]) -> bool:
        step = max(1, h // 40)
        for y in range(0, h, step):
            r, g, b = px[x, y]
            if abs(r - ref[0]) + abs(g - ref[1]) + abs(b - ref[2]) > 38:
                return False
        return True

    def _row_uniform(y: int, ref: Tuple[int, int, int]) -> bool:
        step = max(1, w // 40)
        for x in range(0, w, step):
            r, g, b = px[x, y]
            if abs(r - ref[0]) + abs(g - ref[1]) + abs(b - ref[2]) > 38:
                return False
        return True

    max_x = int(w * 0.25)
    max_y = int(h * 0.22)

    left = 0
    l_ref = px[0, h // 2]
    while left < max_x and _col_uniform(left, l_ref):
        left += 1

    right = w - 1
    r_ref = px[w - 1, h // 2]
    while (w - 1 - right) < max_x and _col_uniform(right, r_ref):
        right -= 1

    top = 0
    t_ref = px[w // 2, 0]
    while top < max_y and _row_uniform(top, t_ref):
        top += 1

    bottom = h - 1
    b_ref = px[w // 2, h - 1]
    while (h - 1 - bottom) < max_y and _row_uniform(bottom, b_ref):
        bottom -= 1

    if right - left >= 24 and bottom - top >= 24 and (left > 0 or top > 0 or right < w - 1 or bottom < h - 1):
        return rgb.crop((left, top, right + 1, bottom + 1))
    return rgb


def draw_supersampled_badge_text(
    canvas: Image.Image,
    center: Tuple[int, int],
    text: str,
    *,
    base_size: int = 24,
    fill: Tuple[int, int, int, int] = (255, 255, 255, 255),
    stroke_fill: Tuple[int, int, int, int] = (14, 18, 30, 255),
    stroke_width: float = 2.0,
    shadow_offset: Tuple[int, int] = (0, 2),
    shadow_blur: float = 1.8,
    auto_shrink: bool = True,
    custom_font_path: str = "",
) -> None:
    """4x supersampled antialiased stroke text with soft alpha shadow & safe boundary clipping."""
    scale = 4
    n_chars = len(text)
    if not auto_shrink:
        size_factor = 1.0
    elif n_chars >= 3:
        size_factor = 0.72
    elif n_chars == 2:
        size_factor = 0.86
    else:
        size_factor = 1.0

    eff_size = max(10, int(round(base_size * size_factor)))
    eff_stroke = max(1, int(round(stroke_width * size_factor * scale)))
    hi_font = load_font(eff_size * scale, bold=True, custom_path=custom_font_path)

    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8), (0, 0, 0, 0)))
    bbox = probe.textbbox((0, 0), text, font=hi_font, stroke_width=eff_stroke)
    tw = max(4, bbox[2] - bbox[0])
    th = max(4, bbox[3] - bbox[1])
    pad = eff_stroke * 2 + scale * 4

    hi_w = tw + pad * 2
    hi_h = th + pad * 2
    hi_img = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    hi_draw = ImageDraw.Draw(hi_img)
    hi_draw.text(
        (pad - bbox[0], pad - bbox[1]),
        text,
        font=hi_font,
        fill=fill,
        stroke_width=eff_stroke,
        stroke_fill=stroke_fill,
    )

    lo_w = max(1, int(round(hi_w / scale)))
    lo_h = max(1, int(round(hi_h / scale)))
    lo_img = hi_img.resize((lo_w, lo_h), Image.Resampling.LANCZOS)

    # Soft shadow reusing downsampled alpha channel at 1x
    alpha = lo_img.getchannel("A")
    shadow_layer = Image.new("RGBA", (lo_w + 8, lo_h + 8), (0, 0, 0, 0))
    shadow_solid = Image.new("RGBA", (lo_w, lo_h), (6, 9, 18, 165))
    shadow_solid.putalpha(alpha.point(lambda a: int(a * 0.65)))
    shadow_layer.paste(shadow_solid, (4 + shadow_offset[0], 4 + shadow_offset[1]))
    if shadow_blur > 0:
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=shadow_blur))

    dest_x = int(round(center[0] - lo_w / 2))
    dest_y = int(round(center[1] - lo_h / 2))
    _safe_alpha_composite(canvas, shadow_layer, dest_x - 4, dest_y - 4)
    _safe_alpha_composite(canvas, lo_img, dest_x, dest_y)


def _safe_alpha_composite(dst: Image.Image, src: Image.Image, x: int, y: int) -> None:
    """Boundary-safe alpha_composite that cleanly clips negative or overflowing coordinates."""
    dw, dh = dst.size
    sw, sh = src.size
    src_x0 = max(0, -x)
    src_y0 = max(0, -y)
    dst_x0 = max(0, x)
    dst_y0 = max(0, y)
    copy_w = min(sw - src_x0, dw - dst_x0)
    copy_h = min(sh - src_y0, dh - dst_y0)
    if copy_w <= 0 or copy_h <= 0:
        return
    region = src.crop((src_x0, src_y0, src_x0 + copy_w, src_y0 + copy_h))
    dst.alpha_composite(region, (dst_x0, dst_y0))


def _apply_cosine_row_artwork(
    row_bg: Image.Image,
    artwork: Image.Image,
    base_rgb: Tuple[int, int, int] = (22, 27, 41),
) -> Image.Image:
    """Right-align artwork into a dark row and apply bidirectional cosine dark gradient mask."""
    rw, rh = row_bg.size
    art_w = int(rw * 0.52)
    trimmed = trim_artwork_letterbox(artwork)
    fitted = ImageOps.fit(trimmed, (art_w, rh), Image.Resampling.LANCZOS).convert("RGBA")

    # Bidirectional smooth cosine visibility curve:
    # Left edge blends seamlessly (0.0), middle reveals artwork (~0.42), right edge darkens for badge contrast (~0.20)
    mask_row = bytearray(art_w)
    for x in range(art_w):
        t = x / max(1, art_w - 1)
        if t < 0.45:
            # Smooth cosine ramp 0 -> 1
            k = 0.5 * (1.0 - math.cos(math.pi * (t / 0.45)))
            vis = 0.44 * k
        else:
            # Gentle cosine taper toward right side 0.44 -> 0.18
            k = 0.5 * (1.0 + math.cos(math.pi * ((t - 0.45) / 0.55)))
            vis = 0.18 + 0.26 * k
        mask_row[x] = int(round(vis * 255))

    alpha_strip = Image.frombytes("L", (art_w, 1), bytes(mask_row)).resize((art_w, rh), Image.Resampling.NEAREST)
    fitted.putalpha(alpha_strip)

    composed = row_bg.convert("RGBA")
    composed.alpha_composite(fitted, (rw - art_w, 0))
    return composed


def _rounded_thumbnail(img_bytes: Optional[bytes], size: Tuple[int, int], index: int) -> Image.Image:
    w, h = size
    if img_bytes:
        try:
            with Image.open(BytesIO(img_bytes)) as raw:
                trimmed = trim_artwork_letterbox(raw)
                thumb = ImageOps.fit(trimmed, (w, h), Image.Resampling.LANCZOS).convert("RGBA")
        except Exception:
            thumb = _fallback_cover(size, index)
    else:
        thumb = _fallback_cover(size, index)

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=10, fill=255)
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(thumb, (0, 0), mask)
    return out


def _fallback_cover(size: Tuple[int, int], seed: int) -> Image.Image:
    palettes = [
        ((58, 72, 128), (132, 74, 152)),
        ((46, 98, 126), (76, 146, 138)),
        ((118, 62, 92), (176, 96, 108)),
        ((64, 78, 114), (108, 104, 166)),
    ]
    c1, c2 = palettes[seed % len(palettes)]
    w, h = size
    img = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(c1[0] + (c2[0] - c1[0]) * t)
        g = int(c1[1] + (c2[1] - c1[1]) * t)
        b = int(c1[2] + (c2[2] - c1[2]) * t)
        draw.line((0, y, w, y), fill=(r, g, b, 255))
    return img


# ---------------------------------------------------------------------------
# 1. Visual Help Menu (/色图帮助)
# ---------------------------------------------------------------------------
def _menu_sections(settings: PluginSettings) -> List[Tuple[str, str, List[Tuple[str, str]]]]:
    setu_tag = "" if settings.setu_enabled else " [已关]"
    dj_tag = "" if settings.doujinshi_enabled else " [已关]"
    nl_tag = "" if settings.natural_language_enabled else " [已关]"
    return [
        (
            "多源色图检索",
            "#7cc7ff",
            [
                (f"/色图 · /涩图 [数] [标签] [r18]{setu_tag}", "多源拉图（Lolicon/SexNyan/自定义）"),
                (f"/来点色图 · /setu [标签]{setu_tag}", "支持中文数字、逗号/空格分隔与别名"),
                (f"自然语言：来三张白丝色图{nl_tag}", "无需斜杠，支持末尾附带 r18/sfw"),
                ("防风控机制", "自动合并转发、R18 DOCX、防哈希与撤回"),
            ],
        ),
        (
            "本子随机 · 搜本 · 车牌",
            "#ff9ec4",
            [
                (f"/本子 · /随机本子 [标签]{dj_tag}", "随机拉取本子并封装 PDF/ZIP 发送"),
                (f"/搜本子 · /查本子 <关键词>{dj_tag}", "生成图文卡片，直接回复序号即可下载"),
                (f"/jm · /车牌 <ID> [章节] [zip]{dj_tag}", "JM 车牌直取（自动切片还原与加密）"),
                (f"自然语言：来份碧蓝档案本子{nl_tag}", "亦支持“看本子 422866”直达下载"),
            ],
        ),
        (
            "群内管理与治理",
            "#ffd080",
            [
                ("/色图模式 <sfw|mix|r18>", "管理员热切换当前会话分级模式"),
                ("/色图开关 <开|关> [色图|本子]", "按会话独立开关色图或本子模块"),
                ("/色图状态 · /涩图状态", "查看会话权限、上游健康度与撤回队列"),
                ("/色图重置冷却 [源名]", "手动解除异常上游的自动冷却状态"),
            ],
        ),
        (
            "安全与 Web 控制台",
            "#7be3b5",
            [
                ("默认安全守卫", "全局默认 SFW，内置违禁词硬过滤不可绕过"),
                ("冷却与每日配额", "参数错误绝不扣冷却，防高频刷屏与风控"),
                ("AstrBot Plugin Pages", "内置原生网页控制台：会话/源/别名/撤回"),
                ("/色图帮助 · /本子帮助", "随时召唤本图形化命令速查菜单"),
            ],
        ),
    ]


def format_help_menu_text(
    settings: PluginSettings,
    policy: Optional[SessionPolicy] = None,
) -> str:
    mode_label = (policy.rating_mode if policy else settings.default_rating_mode).upper()
    lines = [f"{PLUGIN_DISPLAY_NAME} {_MENU_VERSION}  [当前会话模式: {mode_label}]"]
    for title, _, items in _menu_sections(settings):
        lines.append(f"\n【{title}】")
        for cmd, desc in items:
            lines.append(f"• {cmd} — {desc}")
    lines.append("\n快捷示例：/色图 3 碧蓝档案 · /搜本子 明日方舟 · /jm 422866 · /本子 白丝")
    return "\n".join(lines)


def render_help_menu(
    settings: PluginSettings,
    policy: Optional[SessionPolicy] = None,
    custom_font_path: str = "",
) -> bytes:
    fp = custom_font_path or settings.font_path
    title_font = load_font(34, bold=True, custom_path=fp)
    sub_font = load_font(17, bold=False, custom_path=fp)
    sec_font = load_font(22, bold=True, custom_path=fp)
    cmd_font = load_font(17, bold=True, custom_path=fp)
    desc_font = load_font(15, bold=False, custom_path=fp)

    sections = _menu_sections(settings)
    width = 980
    pad = 28
    gap = 18
    col_w = (width - pad * 2 - gap) // 2
    header_h = 132
    row_pairs = [(sections[0], sections[1]), (sections[2], sections[3])]
    pair_heights = [64 + max(len(a[2]), len(b[2])) * 58 + 16 for a, b in row_pairs]
    footer_h = 52
    height = header_h + sum(pair_heights) + gap * len(row_pairs) + footer_h + 22

    img = Image.new("RGBA", (width, height), (14, 18, 29, 255))
    draw = ImageDraw.Draw(img)

    # Subtle ambient top highlight gradient composited properly on separate overlay
    glow = Image.new("RGBA", (width, min(220, height)), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    glow_h = glow.height
    for y in range(glow_h):
        alpha = int(34 * (1.0 - y / max(1, glow_h)))
        glow_draw.line((0, y, width, y), fill=(88, 134, 255, alpha))
    img.alpha_composite(glow, (0, 0))
    draw = ImageDraw.Draw(img)

    # Header card
    draw.rounded_rectangle(
        (pad, 20, width - pad, header_h - 6),
        radius=16,
        fill=(22, 28, 44, 255),
        outline=(64, 82, 122, 255),
        width=2,
    )
    draw.line((pad + 24, 21, pad + 340, 21), fill=(124, 199, 255, 255), width=3)
    draw.text((pad + 24, 34), PLUGIN_DISPLAY_NAME, font=title_font, fill=(246, 248, 255, 255))

    mode_str = (policy.rating_mode if policy else settings.default_rating_mode).upper()
    mode_colors = {
        "SFW": ((28, 72, 56, 255), (123, 227, 181, 255)),
        "MIX": ((74, 58, 26, 255), (255, 208, 128, 255)),
        "R18": ((86, 32, 54, 255), (255, 138, 182, 255)),
    }
    pill_bg, pill_fg = mode_colors.get(mode_str, mode_colors["SFW"])

    # Version pill + mode pill
    draw.rounded_rectangle(
        (width - pad - 110, 34, width - pad - 20, 68),
        radius=10,
        fill=(36, 46, 72, 255),
        outline=(124, 199, 255, 255),
        width=1,
    )
    draw_supersampled_badge_text(
        img,
        (width - pad - 65, 51),
        _MENU_VERSION,
        base_size=16,
        fill=(186, 226, 255, 255),
        stroke_fill=(12, 16, 28, 255),
        stroke_width=1.4,
        auto_shrink=False,
        custom_font_path=fp,
    )
    draw.rounded_rectangle(
        (width - pad - 242, 34, width - pad - 122, 68),
        radius=10,
        fill=pill_bg,
        outline=pill_fg,
        width=1,
    )
    draw_supersampled_badge_text(
        img,
        (width - pad - 182, 51),
        f"模式:{mode_str}",
        base_size=15,
        fill=pill_fg,
        stroke_fill=(12, 16, 28, 255),
        stroke_width=1.3,
        auto_shrink=False,
        custom_font_path=fp,
    )

    subtitle = (
        f"色图源: {settings.setu_api_type.upper()}  ·  "
        f"本子格式: {settings.doujinshi_format.upper()}"
        f"{'(加密)' if settings.doujinshi_password else ''}  ·  "
        f"撤回: {settings.auto_revoke_delay}s"
    )
    draw.text((pad + 26, 86), subtitle, font=sub_font, fill=(166, 182, 212, 255))

    y = header_h + 12
    for (left_sec, right_sec), card_h in zip(row_pairs, pair_heights):
        for col_idx, sec in enumerate((left_sec, right_sec)):
            cx = pad + col_idx * (col_w + gap)
            title, accent_hex, items = sec
            draw.rounded_rectangle(
                (cx, y, cx + col_w, y + card_h),
                radius=14,
                fill=(20, 26, 40, 255),
                outline=(48, 60, 90, 255),
                width=1,
            )
            draw.rounded_rectangle(
                (cx + 16, y + 18, cx + 22, y + 44),
                radius=3,
                fill=accent_hex,
            )
            draw.text((cx + 32, y + 17), title, font=sec_font, fill=accent_hex)
            draw.line((cx + 16, y + 54, cx + col_w - 16, y + 54), fill=(42, 52, 78, 255), width=1)

            iy = y + 66
            for cmd, desc in items:
                cmd_fit = fit_text(draw, cmd, cmd_font, col_w - 34)
                desc_fit = fit_text(draw, desc, desc_font, col_w - 34)
                draw.text((cx + 18, iy), cmd_fit, font=cmd_font, fill=(238, 243, 255, 255))
                draw.text((cx + 18, iy + 24), desc_fit, font=desc_font, fill=(154, 168, 198, 255))
                iy += 58
        y += card_h + gap

    # Footer bar
    draw.rounded_rectangle(
        (pad, y, width - pad, y + footer_h - 6),
        radius=12,
        fill=(22, 28, 44, 255),
        outline=(48, 60, 90, 255),
        width=1,
    )
    footer_tip = "示例：/色图 3 碧蓝档案  ·  /搜本子 明日方舟  ·  /jm 422866  ·  /色图状态"
    draw.text(
        (width // 2, y + (footer_h - 6) // 2),
        footer_tip,
        font=sub_font,
        anchor="mm",
        fill=(186, 200, 228, 255),
    )

    buf = BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 2. Visual Search Results Card (/搜本子)
# ---------------------------------------------------------------------------
def format_search_results_text(keyword: str, items: Sequence[DoujinshiSearchItem]) -> str:
    lines = [f"【搜本子结果：{keyword}】共 {len(items)} 条："]
    for idx, item in enumerate(items, start=1):
        author_part = f" | {item.author}" if item.author else ""
        lines.append(f"{idx}. [JM{item.work_id}] {item.title}{author_part}")
    lines.append("\n直接回复序号（如 1）即可打包下载，或使用 /jm <车牌号>。")
    return "\n".join(lines)


def render_search_results_card(
    keyword: str,
    items: Sequence[DoujinshiSearchItem],
    covers: Optional[Dict[str, bytes]] = None,
    custom_font_path: str = "",
) -> bytes:
    title_font = load_font(30, bold=True, custom_path=custom_font_path)
    sub_font = load_font(16, bold=False, custom_path=custom_font_path)
    item_title_font = load_font(20, bold=True, custom_path=custom_font_path)
    meta_font = load_font(15, bold=False, custom_path=custom_font_path)

    width = 920
    pad = 24
    header_h = 98
    row_h = 114
    row_gap = 12
    footer_h = 54
    shown = list(items)[:8]
    height = header_h + len(shown) * (row_h + row_gap) + footer_h + 24

    img = Image.new("RGBA", (width, height), (14, 18, 29, 255))
    draw = ImageDraw.Draw(img)

    # Header
    draw.rounded_rectangle(
        (pad, 18, width - pad, header_h - 4),
        radius=14,
        fill=(22, 28, 44, 255),
        outline=(68, 86, 130, 255),
        width=2,
    )
    header_title = fit_text(draw, f"搜本子 · {keyword}", title_font, width - pad * 2 - 180)
    draw.text((pad + 22, 30), header_title, font=title_font, fill=(246, 248, 255, 255))
    draw.text(
        (pad + 22, 68),
        f"匹配到 {len(shown)} 部安全合规作品 · 回复数字序号（1~{len(shown)}）立即打包下载",
        font=sub_font,
        fill=(164, 180, 210, 255),
    )

    y = header_h + 10
    cover_map = covers or {}
    row_w = width - pad * 2

    for idx, item in enumerate(shown, start=1):
        row_img = Image.new("RGBA", (row_w, row_h), (21, 27, 42, 255))
        raw_cover = cover_map.get(item.work_id)
        if raw_cover:
            try:
                with Image.open(BytesIO(raw_cover)) as art_src:
                    row_img = _apply_cosine_row_artwork(row_img, art_src)
            except Exception:
                pass

        # Round corners of row card
        row_mask = Image.new("L", (row_w, row_h), 0)
        ImageDraw.Draw(row_mask).rounded_rectangle((0, 0, row_w - 1, row_h - 1), radius=12, fill=255)
        clipped = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
        clipped.paste(row_img, (0, 0), row_mask)
        img.alpha_composite(clipped, (pad, y))

        draw.rounded_rectangle(
            (pad, y, pad + row_w, y + row_h),
            radius=12,
            outline=(56, 70, 104, 255),
            width=1,
        )

        # Left cover thumbnail
        thumb = _rounded_thumbnail(raw_cover, (72, 94), idx)
        img.alpha_composite(thumb, (pad + 14, y + 10))

        # 4x supersampled index badge on top-left corner of thumbnail
        badge_cx = pad + 26
        badge_cy = y + 22
        draw.ellipse((badge_cx - 16, badge_cy - 16, badge_cx + 16, badge_cy + 16), fill=(244, 106, 152, 255), outline=(255, 224, 236, 255), width=2)
        draw_supersampled_badge_text(
            img,
            (badge_cx, badge_cy),
            str(idx),
            base_size=18,
            fill=(255, 255, 255, 255),
            stroke_fill=(36, 12, 28, 255),
            stroke_width=1.8,
            custom_font_path=custom_font_path,
        )

        # Text column with 1px dark stroke for crisp contrast over gradient art
        tx = pad + 102
        max_tw = row_w - 255
        t_fit = fit_text(draw, item.title, item_title_font, max_tw)
        draw.text(
            (tx, y + 14),
            t_fit,
            font=item_title_font,
            fill=(246, 249, 255, 255),
            stroke_width=1,
            stroke_fill=(12, 16, 26, 255),
        )

        author_line = f"作者：{item.author or '未知'}"
        if item.category:
            author_line += f"  ·  分类：{item.category}"
        draw.text(
            (tx, y + 48),
            fit_text(draw, author_line, meta_font, max_tw),
            font=meta_font,
            fill=(182, 198, 228, 255),
            stroke_width=1,
            stroke_fill=(12, 16, 26, 255),
        )

        tag_str = " · ".join(item.tags[:5]) if item.tags else "未标注标签"
        draw.text(
            (tx, y + 76),
            fit_text(draw, f"标签：{tag_str}", meta_font, max_tw),
            font=meta_font,
            fill=(146, 212, 255, 255),
            stroke_width=1,
            stroke_fill=(12, 16, 26, 255),
        )

        # Right JM ID pill
        pill_x0 = pad + row_w - 146
        pill_y0 = y + 36
        draw.rounded_rectangle(
            (pill_x0, pill_y0, pad + row_w - 14, pill_y0 + 40),
            radius=10,
            fill=(26, 36, 58, 235),
            outline=(124, 199, 255, 255),
            width=1,
        )
        draw_supersampled_badge_text(
            img,
            ((pill_x0 + pad + row_w - 14) // 2, pill_y0 + 20),
            f"JM{item.work_id}",
            base_size=17,
            fill=(210, 236, 255, 255),
            stroke_fill=(12, 18, 32, 255),
            stroke_width=1.4,
            auto_shrink=False,
            custom_font_path=custom_font_path,
        )

        y += row_h + row_gap

    # Footer
    draw.rounded_rectangle(
        (pad, y + 2, width - pad, y + footer_h - 6),
        radius=12,
        fill=(22, 28, 44, 255),
        outline=(52, 66, 98, 255),
        width=1,
    )
    draw.text(
        (width // 2, y + footer_h // 2 - 2),
        "提示：60 秒内直接回复序号（如 1）自动下载，也可随时发 /jm <车牌号> [章节]",
        font=sub_font,
        anchor="mm",
        fill=(188, 204, 232, 255),
    )

    buf = BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 3. Visual Status Card (/色图状态)
# ---------------------------------------------------------------------------
def format_status_text(
    settings: PluginSettings,
    policy: SessionPolicy,
    health_list: Sequence[Dict[str, Any]],
    pending_revokes: int,
) -> str:
    lines = [
        f"【{PLUGIN_DISPLAY_NAME} 运行状态 {_MENU_VERSION}】",
        f"会话启用：{'开' if policy.enabled else '关'} | 分级模式：{policy.rating_mode.upper()} "
        f"| 色图：{'开' if (settings.setu_enabled and policy.allow_setu) else '关'} "
        f"| 本子：{'开' if (settings.doujinshi_enabled and policy.allow_doujinshi) else '关'}",
        f"待执行自动撤回任务：{pending_revokes} 条",
        "数据源状态：",
    ]
    if not health_list:
        lines.append("• 暂无调用记录（待命）")
    else:
        for h in health_list[:10]:
            st = f"冷却中({h['cooldown_remaining_sec']}s)" if h["cooling_down"] else "正常"
            lines.append(f"• {h['name']}: {st} | 成功 {h['ok_count']} / 失败 {h['fail_count']} | {h['last_latency_ms']}ms")
    return "\n".join(lines)


def render_status_card(
    settings: PluginSettings,
    policy: SessionPolicy,
    health_list: Sequence[Dict[str, Any]],
    pending_revokes: int,
    custom_font_path: str = "",
) -> bytes:
    fp = custom_font_path or settings.font_path
    title_font = load_font(28, bold=True, custom_path=fp)
    body_font = load_font(17, bold=False, custom_path=fp)
    small_font = load_font(15, bold=False, custom_path=fp)

    rows = list(health_list)[:10]
    width = 860
    pad = 24
    header_h = 116
    row_h = 44
    body_h = max(1, len(rows)) * row_h + 52
    height = header_h + body_h + 44

    img = Image.new("RGBA", (width, height), (14, 18, 29, 255))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        (pad, 18, width - pad, header_h - 4),
        radius=14,
        fill=(22, 28, 44, 255),
        outline=(64, 82, 122, 255),
        width=2,
    )
    draw.text((pad + 22, 30), f"{PLUGIN_DISPLAY_NAME} · 状态监控", font=title_font, fill=(246, 248, 255, 255))
    summary = (
        f"当前会话: {'启用' if policy.enabled else '禁用'} · 模式 {policy.rating_mode.upper()} · "
        f"色图{'开' if (settings.setu_enabled and policy.allow_setu) else '关'} · "
        f"本子{'开' if (settings.doujinshi_enabled and policy.allow_doujinshi) else '关'} · "
        f"待撤回 {pending_revokes} 条"
    )
    draw.text((pad + 22, 72), summary, font=body_font, fill=(166, 186, 218, 255))

    y0 = header_h + 12
    draw.rounded_rectangle(
        (pad, y0, width - pad, y0 + body_h),
        radius=14,
        fill=(20, 26, 40, 255),
        outline=(48, 60, 90, 255),
        width=1,
    )
    draw.text((pad + 20, y0 + 14), "上游数据源健康度与冷却状态", font=body_font, fill=(124, 199, 255, 255))
    draw.line((pad + 16, y0 + 44, width - pad - 16, y0 + 44), fill=(42, 52, 78, 255), width=1)

    y = y0 + 52
    if not rows:
        draw.text((pad + 20, y + 6), "尚无请求记录，所有数据源处于就绪状态。", font=small_font, fill=(166, 180, 206, 255))
    else:
        for h in rows:
            cooling = bool(h.get("cooling_down"))
            badge_col = (244, 114, 146, 255) if cooling else (123, 227, 181, 255)
            status_txt = f"冷却 {h['cooldown_remaining_sec']}s" if cooling else "就绪"
            draw.ellipse((pad + 22, y + 12, pad + 32, y + 22), fill=badge_col)
            draw.text((pad + 42, y + 7), fit_text(draw, str(h["name"]), body_font, 280), font=body_font, fill=(238, 243, 255, 255))
            draw.text((pad + 340, y + 8), status_txt, font=small_font, fill=badge_col)
            stats = f"成功 {h['ok_count']}  /  失败 {h['fail_count']}  ·  延迟 {h['last_latency_ms']}ms"
            draw.text((pad + 470, y + 8), stats, font=small_font, fill=(176, 190, 218, 255))
            y += row_h

    buf = BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
