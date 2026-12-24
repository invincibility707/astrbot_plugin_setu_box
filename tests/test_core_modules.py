from __future__ import annotations

import hashlib
import tempfile
import time
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from PIL import Image

from ._astrbot_stub import install_astrbot_stubs

install_astrbot_stubs()

from astrbot_plugin_setu_box.jm_crypto import (  # noqa: E402
    _aes_decrypt_block,
    _aes_encrypt_block,
    _expand_key_256,
    decrypt_jm_data,
    descramble_jm_image,
    encrypt_jm_data,
    jm_auth_headers,
    jm_slice_count,
    scramble_jm_image,
)
from astrbot_plugin_setu_box.models import SessionPolicy, SetuArtwork  # noqa: E402
from astrbot_plugin_setu_box.packager import (  # noqa: E402
    TempArtifactManager,
    build_doujinshi_pdf,
    build_doujinshi_zip,
    build_r18_docx,
    perturb_image_bytes,
    process_setu_image_bytes,
)
from astrbot_plugin_setu_box.safety import (  # noqa: E402
    expand_tags,
    find_blocked_term,
    is_content_safe,
    parse_doujinshi_args,
    parse_jm_args,
    parse_natural_language,
    parse_search_doujinshi_args,
    parse_search_session_reply,
    parse_setu_args,
    sanitize_filename,
)
from astrbot_plugin_setu_box.settings import PluginSettings  # noqa: E402
from astrbot_plugin_setu_box.storage import GovernanceStore  # noqa: E402


def _make_sample_png(w: int = 120, h: int = 160, color=(90, 140, 210)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_striped_png(w: int = 80, h: int = 137) -> bytes:
    """Create vertical color-gradient image whose rows uniquely identify vertical order."""
    img = Image.new("RGB", (w, h))
    px = img.load()
    for y in range(h):
        r = (y * 255) // max(1, h - 1)
        g = ((h - 1 - y) * 255) // max(1, h - 1)
        b = (y * 3) % 256
        for x in range(w):
            px[x, y] = (r, g, b)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestSafetyAndParsers(unittest.TestCase):
    def test_setu_arg_parsing_variants(self):
        q1 = parse_setu_args("三份 白丝, 碧蓝档案 r18 -ai", max_count=5)
        self.assertEqual(q1.error, "")
        self.assertEqual(q1.count, 3)
        self.assertEqual(q1.tags, ["白丝", "碧蓝档案"])
        self.assertEqual(q1.requested_rating, "r18")
        self.assertTrue(q1.exclude_ai)

        q2 = parse_setu_args("2白丝r18", max_count=5)
        self.assertEqual(q2.error, "")
        self.assertEqual(q2.count, 2)
        self.assertEqual(q2.tags, ["白丝"])
        self.assertEqual(q2.requested_rating, "r18")

        q_bad = parse_setu_args("99 白丝", max_count=5)
        self.assertNotEqual(q_bad.error, "")
        q_zero = parse_setu_args("0 白丝", max_count=5)
        self.assertNotEqual(q_zero.error, "")

    def test_jm_and_doujinshi_args(self):
        j1 = parse_jm_args("JM422866 2 zip")
        self.assertEqual(j1.error, "")
        self.assertEqual(j1.work_id, "422866")
        self.assertEqual(j1.chapter_index, 2)
        self.assertEqual(j1.format_override, "zip")

        j_bad = parse_jm_args("abcxyz")
        self.assertNotEqual(j_bad.error, "")

        d1 = parse_doujinshi_args("碧蓝档案, 白丝 --zip")
        self.assertEqual(d1.tags, ["碧蓝档案", "白丝"])
        self.assertEqual(d1.format_override, "zip")

    def test_natural_language_skips_prefixes_and_casual_chat(self):
        self.assertIsNone(parse_natural_language("/色图 3 白丝"))
        self.assertIsNone(parse_natural_language("!来张色图"))
        self.assertIsNone(parse_natural_language("！来份本子"))
        self.assertIsNone(parse_natural_language("今天天气真不错，等会吃什么"))

        m1 = parse_natural_language("来三张白丝色图r18")
        self.assertIsNotNone(m1)
        self.assertEqual(m1.kind, "setu")
        self.assertIn("三", m1.body)
        self.assertIn("白丝", m1.body)
        self.assertIn("r18", m1.body.lower())

        m2 = parse_natural_language("来份碧蓝档案本子")
        self.assertIsNotNone(m2)
        self.assertEqual(m2.kind, "doujinshi")
        self.assertEqual(m2.body, "碧蓝档案")

        m3 = parse_natural_language("看本子 JM422866 2")
        self.assertIsNotNone(m3)
        self.assertEqual(m3.kind, "jm")
        self.assertEqual(m3.body, "422866 2")

    def test_hard_blocked_and_custom_blocked_and_aliases(self):
        self.assertIsNotNone(find_blocked_term(["underage", "anime"]))
        self.assertIsNotNone(find_blocked_term(["可爱 幼女"]))
        self.assertIsNotNone(find_blocked_term(["blood gore"], custom_blocked=["gore"]))
        self.assertIsNone(find_blocked_term(["碧蓝档案", "白丝"]))

        safe, hit = is_content_safe("Safe Artwork", ["blue_archive", "white_thighhighs"])
        self.assertTrue(safe)
        self.assertIsNone(hit)

        expanded = expand_tags(["ba", "白丝", "BA"], {"ba": "碧蓝档案", "白丝": "白ストッキング"})
        self.assertEqual(expanded, ["碧蓝档案", "白ストッキング"])

        safe_name = sanitize_filename('../../../bad:name*?.pdf')
        self.assertEqual(safe_name, "bad_name_.pdf")
        self.assertNotIn("..", safe_name)
        self.assertNotIn("/", safe_name)

    def test_search_doujinshi_args_and_session_reply_parsers(self):
        # Empty input
        self.assertTrue(parse_search_doujinshi_args("").error)

        # Single numeric token stays keyword (page 1)
        q_year_only = parse_search_doujinshi_args("2024")
        self.assertEqual((q_year_only.keyword, q_year_only.page, q_year_only.error), ("2024", 1, ""))

        # Multi-token with year >= 100 keeps year in keyword
        q_with_year = parse_search_doujinshi_args("碧蓝档案 2024")
        self.assertEqual((q_with_year.keyword, q_with_year.page, q_with_year.error), ("碧蓝档案 2024", 1, ""))

        # Trailing page formats: bare digit, pN, 第N页
        q_p2 = parse_search_doujinshi_args("碧蓝档案 2")
        self.assertEqual((q_p2.keyword, q_p2.page, q_p2.error), ("碧蓝档案", 2, ""))
        q_p3 = parse_search_doujinshi_args("碧蓝档案 泳装 p3")
        self.assertEqual((q_p3.keyword, q_p3.page, q_p3.error), ("碧蓝档案 泳装", 3, ""))
        q_zh = parse_search_doujinshi_args("明日方舟 第4页")
        self.assertEqual((q_zh.keyword, q_zh.page, q_zh.error), ("明日方舟", 4, ""))

        # Out-of-range page numbers rejected
        self.assertTrue(parse_search_doujinshi_args("碧蓝档案 0").error)
        self.assertTrue(parse_search_doujinshi_args("碧蓝档案 p100").error)

        # Session replies
        self.assertEqual(parse_search_session_reply("下一页").kind, "next")
        self.assertEqual(parse_search_session_reply("n").kind, "next")
        self.assertEqual(parse_search_session_reply("上一页").kind, "prev")
        self.assertEqual(parse_search_session_reply("P").kind, "prev")
        a_goto = parse_search_session_reply("第3页")
        self.assertEqual((a_goto.kind, a_goto.target_page), ("goto", 3))
        a_p5 = parse_search_session_reply("p5")
        self.assertEqual((a_p5.kind, a_p5.target_page), ("goto", 5))
        a_pick = parse_search_session_reply("4")
        self.assertEqual((a_pick.kind, a_pick.target_page), ("pick", 4))
        self.assertEqual(parse_search_session_reply("取消").kind, "cancel")
        self.assertIsNone(parse_search_session_reply("/搜本子 碧蓝档案"))
        self.assertIsNone(parse_search_session_reply("普通聊天消息"))


class TestJmCryptoAndDescramble(unittest.TestCase):
    def test_fips_197_aes_256_vector(self):
        # Official NIST FIPS-197 Appendix C.3 AES-256 test vector
        key = bytes.fromhex(
            "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
        )
        pt = bytes.fromhex("00112233445566778899aabbccddeeff")
        expected_ct = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
        rks = _expand_key_256(key)
        ct = _aes_encrypt_block(pt, rks)
        self.assertEqual(ct, expected_ct)
        self.assertEqual(_aes_decrypt_block(ct, rks), pt)

    def test_jm_envelope_roundtrip_and_headers(self):
        ts, headers = jm_auth_headers(ts=1700000000)
        self.assertEqual(ts, 1700000000)
        self.assertIn("token", headers)
        self.assertTrue(headers["tokenparam"].startswith("1700000000,"))

        payload = {"id": "422866", "name": "测试作品", "images": ["00001.webp", "00002.webp"]}
        enc = encrypt_jm_data(payload, ts)
        dec = decrypt_jm_data(enc, ts)
        self.assertEqual(dec, payload)

    def test_jm_slice_count_and_image_descramble_roundtrip(self):
        self.assertEqual(jm_slice_count(200000, "00001.webp"), 0)
        self.assertEqual(jm_slice_count(230000, "00001.webp"), 10)
        n_mid = jm_slice_count(350000, "00001.webp")
        self.assertIn(n_mid, {2, 4, 6, 8, 10, 12, 14, 16, 18, 20})
        n_high = jm_slice_count(450000, "00001.webp")
        self.assertIn(n_high, {2, 4, 6, 8, 10, 12, 14, 16})

        clean_png = _make_striped_png(80, 137)  # prime height ensures h % num != 0
        scrambled = scramble_jm_image(clean_png, 450000, "00001.webp")
        restored = descramble_jm_image(scrambled, 450000, "00001.webp")

        with Image.open(BytesIO(clean_png)) as orig, Image.open(BytesIO(restored)) as dec:
            self.assertEqual(orig.size, dec.size)
            # Check vertical monotonicity of red channel (0 at top -> 255 at bottom)
            top_r = dec.getpixel((40, 2))[0]
            mid_r = dec.getpixel((40, 68))[0]
            bot_r = dec.getpixel((40, 134))[0]
            self.assertLess(top_r, 30)
            self.assertGreater(mid_r, 95)
            self.assertLess(mid_r, 160)
            self.assertGreater(bot_r, 225)


class TestPackagerAndGovernanceStore(unittest.TestCase):
    def test_perturb_changes_md5_keeps_dimensions(self):
        raw = _make_sample_png(64, 64, (100, 120, 140))
        out = perturb_image_bytes(raw)
        self.assertNotEqual(hashlib.md5(raw).hexdigest(), hashlib.md5(out).hexdigest())
        with Image.open(BytesIO(out)) as im:
            self.assertEqual(im.size, (64, 64))

    def test_r18_docx_embeds_webp_converted_and_jpeg(self):
        webp_buf = BytesIO()
        Image.new("RGBA", (100, 80), (200, 100, 150, 200)).save(webp_buf, format="WEBP")
        jpg_buf = BytesIO()
        Image.new("RGB", (80, 120), (80, 150, 220)).save(jpg_buf, format="JPEG")

        art1 = SetuArtwork(source="lolicon", url="https://a/1.webp", title="T1", author="A1", pid="111", r18=True)
        art2 = SetuArtwork(source="sexnyan", url="https://a/2.jpg", title="T2", author="A2", pid="222", r18=True)
        docx = build_r18_docx([(art1, webp_buf.getvalue()), (art2, jpg_buf.getvalue())], doc_title="测试封装")

        with zipfile.ZipFile(BytesIO(docx), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("word/document.xml", names)
            self.assertIn("word/_rels/document.xml.rels", names)
            self.assertTrue(any(n.startswith("word/media/image1.") for n in names))
            self.assertTrue(any(n.startswith("word/media/image2.") for n in names))
            self.assertIn("T1", zf.read("word/document.xml").decode("utf-8"))

    def test_pdf_and_encrypted_zip_builders(self):
        pages = [_make_sample_png(200, 280, (c, 100, 180)) for c in (40, 120, 200)]
        pdf_plain, enc_flag = build_doujinshi_pdf(pages, max_file_mb=10, password="")
        self.assertTrue(pdf_plain.startswith(b"%PDF-1.4"))
        self.assertFalse(enc_flag)
        self.assertIn(b"/Count 3", pdf_plain)

        pdf_enc, enc_flag2 = build_doujinshi_pdf(pages, max_file_mb=10, password="secret123")
        self.assertTrue(enc_flag2)
        self.assertIn(b"/Encrypt", pdf_enc)

        zip_enc, z_flag = build_doujinshi_zip(pages, max_file_mb=10, password="pass2026")
        self.assertTrue(z_flag)
        with zipfile.ZipFile(BytesIO(zip_enc), "r") as zf:
            self.assertEqual(zf.namelist(), ["001.jpg", "002.jpg", "003.jpg"])
            # Wrong password fails, right password extracts valid JPEG!
            with self.assertRaises(RuntimeError):
                zf.read("001.jpg", pwd=b"wrongpw")
            extracted = zf.read("001.jpg", pwd=b"pass2026")
            with Image.open(BytesIO(extracted)) as im:
                self.assertEqual(im.size, (200, 280))

    def test_temp_artifact_manager_and_sqlite_store_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = TempArtifactManager(root, ttl_seconds=60)
            p, disp = mgr.write_artifact("测试/标题:1", "pdf", b"%PDF-1.4")
            self.assertTrue(p.is_file())
            self.assertTrue(disp.endswith(".pdf"))
            self.assertEqual(mgr.sweep_expired(now=time.time() + 120), 1)
            self.assertFalse(p.exists())

            db_path = root / "setu_box.db"
            store = GovernanceStore(db_path)
            settings = PluginSettings.from_config({"default_rating_mode": "sfw", "session_blacklist": ["99999"]})

            # Blacklisted group denied
            p_bl = store.resolve_effective_policy(settings, "aiocqhttp:GroupMessage:99999", group_id="99999")
            self.assertFalse(p_bl.enabled)

            # Upsert policy + enqueue revoke
            store.upsert_session_policy(SessionPolicy(session_id="group_1", enabled=True, rating_mode="r18", note="VIP"))
            tid = store.enqueue_revoke(
                platform="aiocqhttp",
                session_id="group_1",
                group_id="1",
                user_id="2",
                message_id="88888",
                target_type="setu",
                delay_seconds=1,
            )
            store.increment_daily_usage("u1", "setu", 3)
            store.record_sent_keys("group_1", ["k1", "k2"])
            store.close()

            # Reopen DB to verify restart durability
            store2 = GovernanceStore(db_path)
            loaded = store2.get_session_policy("group_1")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.rating_mode, "r18")
            due = store2.fetch_due_revokes(now=time.time() + 10)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0].task_id, tid)
            self.assertEqual(store2.get_daily_usage("u1", "setu"), 3)
            self.assertEqual(store2.get_recent_dedup_keys("group_1"), {"k1", "k2"})
            store2.close()

    def test_legacy_sqlite_migration_adds_auto_revoke_override(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE session_policies (
                    session_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    rating_mode TEXT NOT NULL DEFAULT 'sfw',
                    allow_setu INTEGER NOT NULL DEFAULT 1,
                    allow_doujinshi INTEGER NOT NULL DEFAULT 1,
                    r18_docx_override INTEGER,
                    delivery_mode_override TEXT,
                    auto_revoke_delay_override INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "INSERT INTO session_policies (session_id, rating_mode, auto_revoke_delay_override, note) VALUES (?, ?, ?, ?)",
                ("legacy_group", "mix", 90, "old row"),
            )
            conn.commit()
            conn.close()

            store = GovernanceStore(db_path)
            loaded = store.get_session_policy("legacy_group")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.rating_mode, "mix")
            self.assertIsNone(loaded.auto_revoke_override)
            self.assertEqual(loaded.auto_revoke_delay_override, 90)

            loaded.auto_revoke_override = False
            loaded.image_quality_override = "original"
            store.upsert_session_policy(loaded)
            reloaded = store.get_session_policy("legacy_group")
            self.assertFalse(reloaded.auto_revoke_override)
            self.assertEqual(reloaded.image_quality_override, "original")
            self.assertEqual(reloaded.auto_revoke_delay_override, 90)
            store.close()

    def test_setu_image_quality_parsing_and_processing(self):
        # 1. Argument parsing for quality tokens
        q1 = parse_setu_args("2 碧蓝档案 原图 r18", max_count=5)
        self.assertEqual((q1.count, q1.tags, q1.requested_rating, q1.requested_quality), (2, ["碧蓝档案"], "r18", "original"))
        q2 = parse_setu_args("白丝 省流", max_count=5)
        self.assertEqual((q2.count, q2.tags, q2.requested_quality), (1, ["白丝"], "small"))
        q3 = parse_setu_args("hd", max_count=5)
        self.assertEqual((q3.count, q3.tags, q3.requested_quality), (1, [], "regular"))

        # 2. Image quality scaling & original lossless PNG high-fidelity preservation
        big_buf = BytesIO()
        Image.new("RGB", (2000, 1000), color=(90, 150, 220)).save(big_buf, format="PNG")
        big_png = big_buf.getvalue()

        small_out = process_setu_image_bytes(big_png, quality_tier="small", anti_hash=True)
        with Image.open(BytesIO(small_out)) as im_s:
            self.assertEqual(im_s.size, (720, 360))

        reg_out = process_setu_image_bytes(big_png, quality_tier="regular", anti_hash=True)
        with Image.open(BytesIO(reg_out)) as im_r:
            self.assertEqual(im_r.size, (1440, 720))

        orig_out = process_setu_image_bytes(big_png, quality_tier="original", anti_hash=True)
        self.assertNotEqual(hashlib.md5(orig_out).hexdigest(), hashlib.md5(big_png).hexdigest())
        with Image.open(BytesIO(orig_out)) as im_o:
            self.assertEqual(im_o.size, (2000, 1000))
            self.assertEqual(im_o.format, "PNG")


if __name__ == "__main__":
    unittest.main()
