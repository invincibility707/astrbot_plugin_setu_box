from __future__ import annotations

import hashlib
import os
import random
import struct
import time
import zipfile
import zlib
from io import BytesIO
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape

from PIL import Image

from astrbot.api import logger

from .models import SetuArtwork
from .safety import sanitize_filename
from .settings import PLUGIN_DISPLAY_NAME

# Standard PDF 1.4 padding string (ISO 32000-1 Table 21)
_PDF_PADDING = bytes(
    [
        0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41,
        0x64, 0x00, 0x4E, 0x56, 0xFF, 0xFA, 0x01, 0x08,
        0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
        0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A,
    ]
)


def process_setu_image_bytes(
    raw: bytes,
    *,
    quality_tier: str = "regular",
    anti_hash: bool = True,
) -> bytes:
    """Apply quality-tier resizing (for oversized single-URL sources) and optional anti-hash perturbation."""
    tier = (quality_tier or "regular").strip().lower()
    if tier == "small":
        max_side, jpeg_q, subsampling = 720, 86, 2
    elif tier == "original":
        max_side, jpeg_q, subsampling = 0, 96, 0
    else:
        max_side, jpeg_q, subsampling = 1440, 92, 1

    try:
        with Image.open(BytesIO(raw)) as src:
            # Preserve animated GIF frames cleanly
            if getattr(src, "is_animated", False) and src.format == "GIF":
                if not anti_hash:
                    return raw
                salt = bytes([random.randint(33, 126) for _ in range(6)])
                if raw.endswith(b"\x3b"):
                    return raw[:-1] + b"\x21\xfe\x06" + salt + b"\x00\x3b"
                return raw + salt

            src_fmt = (src.format or "").upper()
            w, h = src.size
            needs_resize = max_side > 0 and max(w, h) > max_side
            if not needs_resize and not anti_hash:
                return raw

            has_alpha = src.mode in ("RGBA", "LA") or (
                src.mode == "P" and "transparency" in src.info
            )
            img = src.convert("RGBA" if has_alpha else "RGB")
            if needs_resize:
                scale = max_side / float(max(w, h))
                nw = max(1, int(round(w * scale)))
                nh = max(1, int(round(h * scale)))
                img = img.resize((nw, nh), Image.Resampling.LANCZOS)
                w, h = img.size

            if anti_hash and w > 0 and h > 0:
                px = img.load()
                cx = random.choice((0, w - 1))
                cy = random.choice((0, h - 1))
                pixel = px[cx, cy]
                delta = random.choice((-1, 1))
                if has_alpha:
                    r, g, b, a = pixel
                    r = min(255, max(0, r + delta if 0 < r < 255 else (1 if r == 0 else 254)))
                    px[cx, cy] = (r, g, b, a)
                else:
                    r, g, b = pixel
                    r = min(255, max(0, r + delta if 0 < r < 255 else (1 if r == 0 else 254)))
                    px[cx, cy] = (r, g, b)

            out = BytesIO()
            if has_alpha or (tier == "original" and src_fmt == "PNG"):
                img.save(out, format="PNG", optimize=False)
            else:
                img.save(out, format="JPEG", quality=jpeg_q, subsampling=subsampling)
            return out.getvalue()
    except Exception as exc:
        logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 图片清晰度/防哈希处理回退原图: {exc}")
        return raw


def perturb_image_bytes(raw: bytes) -> bytes:
    """Apply an imperceptible 1px corner delta & strip EXIF to change file hash (anti-hash)."""
    return process_setu_image_bytes(raw, quality_tier="original", anti_hash=True)


def _prepare_docx_image(raw: bytes, anti_hash: bool) -> Tuple[bytes, str, int, int]:
    """Convert image into Word-compatible JPEG/PNG and return (bytes, ext, w, h)."""
    data = perturb_image_bytes(raw) if anti_hash else raw
    with Image.open(BytesIO(data)) as src:
        fmt = (src.format or "").upper()
        w, h = src.size
        if fmt in ("JPEG", "JPG") and src.mode == "RGB":
            return data, "jpeg", w, h
        if fmt == "PNG":
            return data, "png", w, h
        # Convert WebP / GIF / BMP / RGBA -> PNG for guaranteed Word compatibility
        out = BytesIO()
        if src.mode in ("RGBA", "LA") or "transparency" in src.info:
            src.convert("RGBA").save(out, format="PNG")
            return out.getvalue(), "png", w, h
        src.convert("RGB").save(out, format="JPEG", quality=92)
        return out.getvalue(), "jpeg", w, h


def build_r18_docx(
    artworks: Sequence[Tuple[SetuArtwork, bytes]],
    *,
    doc_title: str = "Setu Collection",
    anti_hash: bool = True,
) -> bytes:
    """Build a standard OOXML .docx embedding images sequentially (zero external docx dependency)."""
    if not artworks:
        raise ValueError("没有可封装的图片")

    max_emu_w = 5394960  # ~5.9 inches (A4 printable width)
    max_emu_h = 7772400  # ~8.5 inches

    media_entries: List[Tuple[str, bytes]] = []
    rel_xml_parts: List[str] = []
    body_xml_parts: List[str] = [
        f"<w:p><w:r><w:rPr><w:b/><w:sz w:val=\"28\"/></w:rPr>"
        f"<w:t>{xml_escape(doc_title)}</w:t></w:r></w:p>"
    ]
    used_exts = set()

    for idx, (art, raw) in enumerate(artworks, start=1):
        img_bytes, ext, w, h = _prepare_docx_image(raw, anti_hash=anti_hash)
        used_exts.add(ext)
        rid = f"rIdImg{idx}"
        filename = f"image{idx}.{ext}"
        media_entries.append((f"word/media/{filename}", img_bytes))
        rel_xml_parts.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            f'Target="media/{filename}"/>'
        )

        # Compute proportional EMU dimensions fitting inside A4 printable box
        aspect = (w / h) if h > 0 else 1.0
        cx = max_emu_w
        cy = int(cx / max(0.1, aspect))
        if cy > max_emu_h:
            cy = max_emu_h
            cx = int(cy * aspect)
        cx = max(914400, cx)
        cy = max(914400, cy)

        caption = f"{idx}. {art.title} | 画师: {art.author}"
        if art.pid:
            caption += f" | PID: {art.pid}"
        body_xml_parts.append(
            f"<w:p><w:r><w:rPr><w:sz w:val=\"20\"/></w:rPr>"
            f"<w:t>{xml_escape(caption)}</w:t></w:r></w:p>"
        )
        body_xml_parts.append(
            f"""<w:p><w:r><w:drawing>
<wp:inline distT="0" distB="0" distL="0" distR="0"
  xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">
  <wp:extent cx="{cx}" cy="{cy}"/>
  <wp:docPr id="{idx}" name="Picture {idx}"/>
  <a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
    <a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">
      <pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">
        <pic:nvPicPr>
          <pic:cNvPr id="{idx}" name="{xml_escape(filename)}"/>
          <pic:cNvPicPr/>
        </pic:nvPicPr>
        <pic:blipFill>
          <a:blip r:embed="{rid}"/>
          <a:stretch><a:fillRect/></a:stretch>
        </pic:blipFill>
        <pic:spPr>
          <a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>
          <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
        </pic:spPr>
      </pic:pic>
    </a:graphicData>
  </a:graphic>
</wp:inline>
</w:drawing></w:r></w:p>"""
        )

    ext_types = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                 '<Default Extension="xml" ContentType="application/xml"/>']
    if "jpeg" in used_exts:
        ext_types.append('<Default Extension="jpeg" ContentType="image/jpeg"/>')
    if "png" in used_exts:
        ext_types.append('<Default Extension="png" ContentType="image/png"/>')

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        + "".join(ext_types)
        + '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rel_xml_parts)
        + "</Relationships>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>"
        + "".join(body_xml_parts)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="720" w:right="720" w:bottom="720" w:left="720"/></w:sectPr>'
        "</w:body></w:document>"
    )

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/_rels/document.xml.rels", doc_rels_xml)
        for path, img_bytes in media_entries:
            zf.writestr(path, img_bytes)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Pure-Python RC4 & PDF 1.4 compact JPEG-stream builder with optional encryption
# ---------------------------------------------------------------------------
def _rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = 0
    j = 0
    for idx, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[idx] = byte ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def _pdf_pad_password(pw: str) -> bytes:
    raw = pw.encode("latin-1", errors="ignore")[:32]
    return (raw + _PDF_PADDING)[:32]


def _pdf_compute_encryption_params(
    user_pw: str,
    owner_pw: str,
    file_id: bytes,
) -> Tuple[bytes, bytes, bytes, int]:
    """Compute PDF Standard Security Handler V=2 R=3 (RC4-128) keys (O, U, enc_key, P)."""
    p_val = -4  # Allow print & copy, standard user permissions (signed 32-bit int)
    p_bytes = struct.pack("<i", p_val)

    # Algorithm 3: Owner value O
    o_hash = hashlib.md5(_pdf_pad_password(owner_pw or user_pw)).digest()
    for _ in range(50):
        o_hash = hashlib.md5(o_hash).digest()
    o_key = o_hash[:16]
    o_val = _pdf_pad_password(user_pw)
    for i in range(20):
        step_key = bytes(b ^ i for b in o_key)
        o_val = _rc4(step_key, o_val)

    # Algorithm 2: Encryption key (16 bytes)
    m = hashlib.md5()
    m.update(_pdf_pad_password(user_pw))
    m.update(o_val)
    m.update(p_bytes)
    m.update(file_id)
    enc_key = m.digest()
    for _ in range(50):
        enc_key = hashlib.md5(enc_key[:16]).digest()
    enc_key = enc_key[:16]

    # Algorithm 5: User value U
    u_hash = hashlib.md5(_PDF_PADDING + file_id).digest()
    u_val = u_hash
    for i in range(20):
        step_key = bytes(b ^ i for b in enc_key)
        u_val = _rc4(step_key, u_val)
    u_val = u_val + os.urandom(16)
    return o_val, u_val, enc_key, p_val


def _pdf_object_key(file_key: bytes, obj_num: int, gen_num: int = 0) -> bytes:
    m = hashlib.md5()
    m.update(file_key)
    m.update(struct.pack("<I", obj_num)[:3])
    m.update(struct.pack("<H", gen_num)[:2])
    return m.digest()[: min(16, len(file_key) + 5)]


def _normalize_page_jpeg(raw: bytes, max_width: int, quality: int) -> Tuple[bytes, int, int]:
    """Decode any comic page image into clean RGB JPEG resized within max_width."""
    with Image.open(BytesIO(raw)) as src:
        if src.mode in ("RGBA", "LA") or (src.mode == "P" and "transparency" in src.info):
            bg = Image.new("RGB", src.size, (255, 255, 255))
            rgba = src.convert("RGBA")
            bg.paste(rgba, mask=rgba.getchannel("A"))
            rgb = bg
        else:
            rgb = src.convert("RGB")

        w, h = rgb.size
        if w > max_width and max_width > 0:
            nh = max(1, int(round(h * (max_width / w))))
            rgb = rgb.resize((max_width, nh), Image.Resampling.LANCZOS)
            w, h = rgb.size

        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), w, h


def _assemble_pdf_bytes(
    jpeg_pages: Sequence[Tuple[bytes, int, int]],
    *,
    password: str = "",
) -> Tuple[bytes, bool]:
    """Assemble compact JPEG-stream PDF 1.4, optionally encrypted (pypdf or pure-Python RC4-128)."""
    if not jpeg_pages:
        raise ValueError("没有可写入 PDF 的页面")

    use_rc4_builtin = False
    file_id = hashlib.md5(os.urandom(16) + str(time.time()).encode()).digest()
    o_val = b""
    u_val = b""
    enc_key = b""
    p_val = -4

    # Try pypdf encryption on unencrypted PDF first; fallback to built-in RC4-128 if pypdf unavailable
    has_pypdf = False
    if password:
        try:
            import pypdf  # type: ignore  # noqa: F401

            has_pypdf = True
        except ImportError:
            use_rc4_builtin = True
            o_val, u_val, enc_key, p_val = _pdf_compute_encryption_params(password, password, file_id)

    objects: List[bytes] = []
    # Object 1: Catalog, Object 2: Pages
    page_obj_nums: List[int] = []
    # Reserve slots 1 and 2 (filled after pages are generated)
    objects.append(b"")  # obj 1
    objects.append(b"")  # obj 2

    for idx, (jpg_bytes, w, h) in enumerate(jpeg_pages, start=1):
        img_obj_num = len(objects) + 1
        img_stream = _rc4(_pdf_object_key(enc_key, img_obj_num), jpg_bytes) if use_rc4_builtin else jpg_bytes
        img_obj = (
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(img_stream)} >>\n"
            f"stream\n"
        ).encode("ascii") + img_stream + b"\nendstream"
        objects.append(img_obj)

        content_raw = f"q {w} 0 0 {h} 0 0 cm /Im{idx} Do Q\n".encode("ascii")
        content_obj_num = len(objects) + 1
        content_stream = (
            _rc4(_pdf_object_key(enc_key, content_obj_num), content_raw) if use_rc4_builtin else content_raw
        )
        content_obj = (
            f"<< /Length {len(content_stream)} >>\nstream\n".encode("ascii")
            + content_stream
            + b"\nendstream"
        )
        objects.append(content_obj)

        page_obj_num = len(objects) + 1
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
            f"/Resources << /XObject << /Im{idx} {img_obj_num} 0 R >> >> "
            f"/Contents {content_obj_num} 0 R >>"
        ).encode("ascii")
        objects.append(page_obj)
        page_obj_nums.append(page_obj_num)

    kids_str = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_obj_nums)} >>".encode("ascii")

    encrypt_obj_num: Optional[int] = None
    if use_rc4_builtin:
        encrypt_obj_num = len(objects) + 1
        enc_dict = (
            f"<< /Filter /Standard /V 2 /R 3 /Length 128 /P {p_val} "
            f"/O <{o_val.hex().upper()}> /U <{u_val.hex().upper()}> >>"
        ).encode("ascii")
        objects.append(enc_dict)

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: List[int] = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    id_hex = file_id.hex().upper()
    encrypt_ref = f" /Encrypt {encrypt_obj_num} 0 R" if encrypt_obj_num is not None else ""
    trailer = (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{encrypt_ref} "
        f"/ID [<{id_hex}> <{id_hex}>] >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("ascii")
    out.extend(trailer)
    raw_pdf = bytes(out)

    if password and has_pypdf:
        from pypdf import PdfReader, PdfWriter  # type: ignore

        reader = PdfReader(BytesIO(raw_pdf))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        writer.encrypt(user_password=password, owner_password=password)
        enc_buf = BytesIO()
        writer.write(enc_buf)
        return enc_buf.getvalue(), True

    return raw_pdf, use_rc4_builtin


def build_doujinshi_pdf(
    pages: Sequence[bytes],
    *,
    max_file_mb: int = 35,
    password: str = "",
) -> Tuple[bytes, bool]:
    """Build size-capped multi-page PDF with adaptive resolution/quality ladder & optional encryption."""
    max_bytes = max(1, max_file_mb) * 1024 * 1024
    ladder = (
        (1440, 84),
        (1120, 74),
        (900, 64),
        (720, 54),
    )
    best_pdf = b""
    best_encrypted = False
    for max_w, quality in ladder:
        converted: List[Tuple[bytes, int, int]] = []
        for raw in pages:
            try:
                converted.append(_normalize_page_jpeg(raw, max_width=max_w, quality=quality))
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] 跳过无法解码的本子页面: {exc}")
        if not converted:
            raise ValueError("所有本子页图均无法解码")
        pdf_bytes, encrypted = _assemble_pdf_bytes(converted, password=password)
        best_pdf = pdf_bytes
        best_encrypted = encrypted
        if len(pdf_bytes) <= max_bytes:
            return pdf_bytes, encrypted
    return best_pdf, best_encrypted


# ---------------------------------------------------------------------------
# Pure-Python ZipCrypto ZIP builder (stdlib compatible, zero C deps)
# ---------------------------------------------------------------------------
def _crc32_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (0xEDB88320 ^ (c >> 1)) if (c & 1) else (c >> 1)
        table.append(c)
    return tuple(table)


_CRC_TABLE = _crc32_table()


def _zipcrypto_encrypt(data: bytes, password: bytes, crc32_val: int) -> bytes:
    """Traditional PKWARE ZipCrypto stream encryption (readable by stdlib zipfile & 7-Zip/WinRAR)."""
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890

    def _update(byte: int) -> None:
        nonlocal k0, k1, k2
        k0 = ((k0 >> 8) ^ _CRC_TABLE[(k0 ^ byte) & 0xFF]) & 0xFFFFFFFF
        k1 = (((k1 + (k0 & 0xFF)) & 0xFFFFFFFF) * 134775813 + 1) & 0xFFFFFFFF
        k2 = ((k2 >> 8) ^ _CRC_TABLE[(k2 ^ (k1 >> 24)) & 0xFF]) & 0xFFFFFFFF

    def _decrypt_byte() -> int:
        temp = (k2 | 2) & 0xFFFF
        return ((temp * (temp ^ 1)) >> 8) & 0xFF

    for b in password:
        _update(b)

    # 12-byte encryption header; last byte is high byte of CRC-32 for password verification
    header_plain = os.urandom(11) + bytes([(crc32_val >> 24) & 0xFF])
    out = bytearray(12 + len(data))
    for i, b in enumerate(header_plain):
        t = _decrypt_byte()
        _update(b)
        out[i] = b ^ t
    for i, b in enumerate(data):
        t = _decrypt_byte()
        _update(b)
        out[12 + i] = b ^ t
    return bytes(out)


def _assemble_encrypted_zip(files: Sequence[Tuple[str, bytes]], password: str) -> bytes:
    pw_bytes = password.encode("utf-8")
    out = bytearray()
    central_dir = bytearray()
    dos_time = 0
    dos_date = (2026 - 1980) << 9 | (1 << 5) | 1

    for filename, raw in files:
        name_bytes = filename.encode("utf-8")
        crc = zlib.crc32(raw) & 0xFFFFFFFF
        comp = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
        deflated = comp.compress(raw) + comp.flush()
        encrypted = _zipcrypto_encrypt(deflated, pw_bytes, crc)
        flags = 0x0001 | 0x0800  # Bit 0: encrypted, Bit 11: UTF-8 filename

        local_offset = len(out)
        out.extend(
            struct.pack(
                "<IHHHHHIIIHH",
                0x04034B50,
                20,
                flags,
                8,  # Deflate
                dos_time,
                dos_date,
                crc,
                len(encrypted),
                len(raw),
                len(name_bytes),
                0,
            )
        )
        out.extend(name_bytes)
        out.extend(encrypted)

        central_dir.extend(
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,
                20,
                20,
                flags,
                8,
                dos_time,
                dos_date,
                crc,
                len(encrypted),
                len(raw),
                len(name_bytes),
                0,
                0,
                0,
                0,
                0,
                local_offset,
            )
        )
        central_dir.extend(name_bytes)

    cd_offset = len(out)
    out.extend(central_dir)
    out.extend(
        struct.pack(
            "<IHHHHIIH",
            0x06054B50,
            0,
            0,
            len(files),
            len(files),
            len(central_dir),
            cd_offset,
            0,
        )
    )
    return bytes(out)


def build_doujinshi_zip(
    pages: Sequence[bytes],
    *,
    max_file_mb: int = 35,
    password: str = "",
) -> Tuple[bytes, bool]:
    """Build size-capped ZIP archive with optional pure-Python ZipCrypto password encryption."""
    max_bytes = max(1, max_file_mb) * 1024 * 1024
    ladder = ((1440, 86), (1120, 74), (880, 62))
    best_zip = b""
    for max_w, quality in ladder:
        entries: List[Tuple[str, bytes]] = []
        for idx, raw in enumerate(pages, start=1):
            try:
                jpg, _, _ = _normalize_page_jpeg(raw, max_width=max_w, quality=quality)
                entries.append((f"{idx:03d}.jpg", jpg))
            except Exception as exc:
                logger.warning(f"[{PLUGIN_DISPLAY_NAME}] ZIP 打包跳过损坏页 {idx}: {exc}")
        if not entries:
            raise ValueError("所有本子页图均无法解码")
        if password:
            zip_bytes = _assemble_encrypted_zip(entries, password)
        else:
            buf = BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for name, jpg in entries:
                    zf.writestr(name, jpg)
            zip_bytes = buf.getvalue()
        best_zip = zip_bytes
        if len(zip_bytes) <= max_bytes:
            return zip_bytes, bool(password)
    return best_zip, bool(password)


class TempArtifactManager:
    """Manages temporary packaged files strictly inside AstrBot's plugin data directory."""

    def __init__(self, data_dir: Path, ttl_seconds: int = 600):
        self.tmp_dir = data_dir / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = max(30, ttl_seconds)

    def update_ttl(self, ttl_seconds: int) -> None:
        self.ttl_seconds = max(30, ttl_seconds)

    def write_artifact(self, title: str, ext: str, payload: bytes) -> Tuple[Path, str]:
        """Write packaged payload into data_dir/tmp and return (file_path, display_filename)."""
        clean_ext = ext.lstrip(".").lower() or "bin"
        stem = sanitize_filename(title, fallback="setu_box")
        display_name = f"{stem}.{clean_ext}"
        unique_prefix = f"{int(time.time())}_{random.randint(1000, 9999)}"
        target = self.tmp_dir / f"{unique_prefix}_{display_name}"
        target.write_bytes(payload)
        return target, display_name

    def sweep_expired(self, now: Optional[float] = None) -> int:
        """Delete expired temporary files older than ttl_seconds."""
        ref = now if now is not None else time.time()
        removed = 0
        if not self.tmp_dir.exists():
            return 0
        for item in self.tmp_dir.iterdir():
            if not item.is_file():
                continue
            try:
                age = ref - item.stat().st_mtime
                if age >= self.ttl_seconds:
                    item.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed
