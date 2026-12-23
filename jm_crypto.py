from __future__ import annotations

import base64
import hashlib
import json
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

JM_APP_VERSION = "1.8.2"
JM_TOKEN_SECRET = "18comicAPP"
JM_TOKEN_SECRET_CONTENT = "18comicAPPContent"
JM_DATA_SECRET = "185Hcomic3PAPP7R"
JM_DOMAIN_SERVER_SECRET = "diosfjckwpqpdfjkvnqQjsik"
JM_DEFAULT_SCRAMBLE_ID = 220980

# Standard FIPS-197 AES S-Box and Inverse S-Box for zero-dependency pure-Python AES-256-ECB fallback.
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _expand_key_256(key: bytes) -> List[List[int]]:
    if len(key) not in (16, 24, 32):
        raise ValueError(f"Unsupported AES key length: {len(key)}")
    nk = len(key) // 4
    nr = nk + 6
    words: List[List[int]] = [list(key[i : i + 4]) for i in range(0, len(key), 4)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= _RCON[i // nk]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    round_keys: List[List[int]] = []
    for r in range(nr + 1):
        rk: List[int] = []
        for c in range(4):
            rk.extend(words[r * 4 + c])
        round_keys.append(rk)
    return round_keys


def _aes_encrypt_block(block: bytes, round_keys: List[List[int]]) -> bytes:
    nr = len(round_keys) - 1
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for r in range(1, nr + 1):
        # SubBytes
        s = [_SBOX[b] for b in s]
        # ShiftRows
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        # MixColumns
        if r < nr:
            ns = [0] * 16
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                ns[i] = _xtime(a0) ^ _gmul(a1, 3) ^ a2 ^ a3
                ns[i + 1] = a0 ^ _xtime(a1) ^ _gmul(a2, 3) ^ a3
                ns[i + 2] = a0 ^ a1 ^ _xtime(a2) ^ _gmul(a3, 3)
                ns[i + 3] = _gmul(a0, 3) ^ a1 ^ a2 ^ _xtime(a3)
            s = ns
        rk = round_keys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
    return bytes(s)


def _aes_decrypt_block(block: bytes, round_keys: List[List[int]]) -> bytes:
    nr = len(round_keys) - 1
    s = [block[i] ^ round_keys[nr][i] for i in range(16)]
    for r in range(nr - 1, -1, -1):
        # InvShiftRows
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        # InvSubBytes
        s = [_INV_SBOX[b] for b in s]
        # AddRoundKey
        rk = round_keys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
        # InvMixColumns
        if r > 0:
            ns = [0] * 16
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                ns[i] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                ns[i + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                ns[i + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                ns[i + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
            s = ns
    return bytes(s)


def aes_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt bytes using AES-ECB with PKCS#7 padding (fast C backend if installed, pure Python fallback)."""
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    try:
        from Crypto.Cipher import AES  # type: ignore

        return AES.new(key, AES.MODE_ECB).encrypt(padded)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore

        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(padded) + enc.finalize()
    except ImportError:
        pass
    rks = _expand_key_256(key)
    return b"".join(_aes_encrypt_block(padded[i : i + 16], rks) for i in range(0, len(padded), 16))


def aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-ECB ciphertext and strip PKCS#7 padding."""
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise ValueError("Invalid AES ciphertext length")
    raw: Optional[bytes] = None
    try:
        from Crypto.Cipher import AES  # type: ignore

        raw = AES.new(key, AES.MODE_ECB).decrypt(ciphertext)
    except ImportError:
        pass
    if raw is None:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore

            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            raw = dec.update(ciphertext) + dec.finalize()
        except ImportError:
            pass
    if raw is None:
        rks = _expand_key_256(key)
        raw = b"".join(_aes_decrypt_block(ciphertext[i : i + 16], rks) for i in range(0, len(ciphertext), 16))
    pad_len = raw[-1]
    if 1 <= pad_len <= 16 and raw[-pad_len:] == bytes([pad_len]) * pad_len:
        return raw[:-pad_len]
    return raw


def jm_auth_headers(
    ts: Optional[int] = None,
    *,
    app_version: str = JM_APP_VERSION,
    secret: str = JM_TOKEN_SECRET,
) -> Tuple[int, Dict[str, str]]:
    """Build JM mobile app signed headers (token + tokenparam)."""
    now_ts = int(ts if ts is not None else time.time())
    token = hashlib.md5(f"{now_ts}{secret}".encode("utf-8")).hexdigest()
    headers = {
        "token": token,
        "tokenparam": f"{now_ts},{app_version}",
        "Accept-Encoding": "gzip, deflate",
        "User-Agent": f"Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 JM/{app_version}",
    }
    return now_ts, headers


def encrypt_jm_data(obj: Any, ts: int, secret: str = JM_DATA_SECRET) -> str:
    """Encrypt JSON-serializable object into JM API base64 AES-256-ECB envelope (useful for tests)."""
    key = hashlib.md5(f"{ts}{secret}".encode("utf-8")).hexdigest().encode("utf-8")
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(aes_ecb_encrypt(raw, key)).decode("ascii")


def decrypt_jm_data(encrypted_b64: str, ts: int, secret: str = JM_DATA_SECRET) -> Any:
    """Decrypt JM API base64 AES-256-ECB `data` payload into Python object."""
    key = hashlib.md5(f"{ts}{secret}".encode("utf-8")).hexdigest().encode("utf-8")
    cipher_bytes = base64.b64decode(encrypted_b64)
    plain = aes_ecb_decrypt(cipher_bytes, key)
    return json.loads(plain.decode("utf-8"))


def encrypt_jm_domain_server(obj: Any, secret: str = JM_DOMAIN_SERVER_SECRET) -> str:
    """Encrypt JM cloud domain-server config payload (helper for offline tests)."""
    key = hashlib.md5(secret.encode("utf-8")).hexdigest().encode("utf-8")
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(aes_ecb_encrypt(raw, key)).decode("ascii")


def decrypt_jm_domain_server(raw_b64: str, secret: str = JM_DOMAIN_SERVER_SECRET) -> List[str]:
    """Decrypt JM BytePlus newsvr-*.txt payload and return deduplicated active API domains."""
    cleaned = (raw_b64 or "").strip().lstrip("\ufeff")
    if not cleaned:
        return []
    key = hashlib.md5(secret.encode("utf-8")).hexdigest().encode("utf-8")
    plain = aes_ecb_decrypt(base64.b64decode(cleaned), key).decode("utf-8")
    payload = json.loads(plain)
    if not isinstance(payload, dict):
        return []

    domains: List[str] = []
    seen = set()

    def _add(raw_host: Any) -> None:
        host = str(raw_host or "").strip().replace("https://", "").replace("http://", "").strip("/")
        if host and "." in host and host not in seen:
            seen.add(host)
            domains.append(host)

    for key_name in ("Server", "Setting"):
        entries = payload.get(key_name)
        if isinstance(entries, list):
            for entry in entries:
                _add(entry)
    jm3 = payload.get("jm3_Server")
    if isinstance(jm3, list):
        for entry in jm3:
            if isinstance(entry, list) and entry:
                _add(entry[0])
            elif isinstance(entry, str):
                _add(entry)
    return domains


def jm_slice_count(aid: int, image_name: str, scramble_id: int = JM_DEFAULT_SCRAMBLE_ID) -> int:
    """Compute JM horizontal strip count `num` matching JMComic-Crawler-Python."""
    if aid < scramble_id:
        return 0
    if aid < 268850:
        return 10
    stem = Path(image_name).stem
    md5_hex = hashlib.md5(f"{aid}{stem}".encode("utf-8")).hexdigest()
    last_ord = ord(md5_hex[-1])
    if aid < 421926:
        return (last_ord % 10) * 2 + 2
    return (last_ord % 8) * 2 + 2


def scramble_jm_image(image_bytes: bytes, aid: int, image_name: str, scramble_id: int = JM_DEFAULT_SCRAMBLE_ID) -> bytes:
    """Inverse of descramble_jm_image: scramble a clean image (for deterministic offline unit tests)."""
    num = jm_slice_count(aid, image_name, scramble_id)
    if num <= 1 or image_name.lower().endswith(".gif"):
        return image_bytes
    with Image.open(BytesIO(image_bytes)) as src:
        rgb = src.convert("RGB")
        w, h = rgb.size
        over = h % num
        block_h = h // num
        if block_h <= 0:
            return image_bytes
        out = Image.new("RGB", (w, h))
        for i in range(num):
            move = block_h + (over if i == 0 else 0)
            y_src_clean = 0 if i == 0 else block_h * i + over
            y_dst_scrambled = h - block_h * (i + 1) - over
            strip = rgb.crop((0, y_src_clean, w, y_src_clean + move))
            out.paste(strip, (0, y_dst_scrambled))
        buf = BytesIO()
        out.save(buf, format="PNG")
        return buf.getvalue()


def descramble_jm_image(
    image_bytes: bytes,
    aid: int,
    image_name: str,
    scramble_id: int = JM_DEFAULT_SCRAMBLE_ID,
) -> bytes:
    """Restore a JM scrambled comic page back to its original vertical strip order."""
    num = jm_slice_count(aid, image_name, scramble_id)
    if num <= 1 or image_name.lower().endswith(".gif"):
        return image_bytes
    with Image.open(BytesIO(image_bytes)) as src:
        rgb = src.convert("RGB")
        w, h = rgb.size
        over = h % num
        block_h = h // num
        if block_h <= 0:
            return image_bytes
        out = Image.new("RGB", (w, h))
        for i in range(num):
            move = block_h + (over if i == 0 else 0)
            y_src = h - block_h * (i + 1) - over
            y_dst = 0 if i == 0 else block_h * i + over
            strip = rgb.crop((0, y_src, w, y_src + move))
            out.paste(strip, (0, y_dst))
        buf = BytesIO()
        out.save(buf, format="JPEG", quality=92)
        return buf.getvalue()
