#!/usr/bin/env python3
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import http.cookiejar
import json
import math
import os
import pathlib
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ACT_GET = 1
ACT_SET = 2
ACT_ADD = 3
ACT_DEL = 4
ACT_GL = 5
ACT_GS = 6
ACT_OP = 7
ACT_CGI = 8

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
_INV_SBOX = [0] * 256
for _idx, _val in enumerate(_SBOX):
    _INV_SBOX[_val] = _idx
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


class TPLinkAPIError(RuntimeError):
    def __init__(self, message: str, error_code: str = "", data: Any = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.data = data


class AuthLockoutError(TPLinkAPIError):
    pass


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _gmul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


def _aes_key_expansion(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes")
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[b] for b in (temp[1:] + temp[:1])]
            temp[0] ^= _RCON[i // 4 - 1]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [[b for word in words[r * 4:(r + 1) * 4] for b in word] for r in range(11)]


def _aes_encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for r in range(1, 11):
        s = [_SBOX[b] for b in s]
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        if r < 10:
            ns: list[int] = []
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                ns.extend((
                    _gmul(a0, 2) ^ _gmul(a1, 3) ^ a2 ^ a3,
                    a0 ^ _gmul(a1, 2) ^ _gmul(a2, 3) ^ a3,
                    a0 ^ a1 ^ _gmul(a2, 2) ^ _gmul(a3, 3),
                    _gmul(a0, 3) ^ a1 ^ a2 ^ _gmul(a3, 2),
                ))
            s = ns
        s = [s[i] ^ round_keys[r][i] for i in range(16)]
    return bytes(s)


def _aes_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[10][i] for i in range(16)]
    for r in range(9, -1, -1):
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_INV_SBOX[b] for b in s]
        s = [s[i] ^ round_keys[r][i] for i in range(16)]
        if r > 0:
            ns: list[int] = []
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                ns.extend((
                    _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9),
                    _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13),
                    _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11),
                    _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14),
                ))
            s = ns
    return bytes(s)


def aes128_cbc_encrypt_b64(plaintext: bytes, key: bytes, iv: bytes) -> str:
    if len(iv) != 16:
        raise ValueError("AES-128 IV must be 16 bytes")
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    round_keys = _aes_key_expansion(key)
    prev = iv
    out = bytearray()
    for i in range(0, len(padded), 16):
        xored = bytes(a ^ b for a, b in zip(padded[i:i + 16], prev))
        block = _aes_encrypt_block(xored, round_keys)
        out.extend(block)
        prev = block
    return base64.b64encode(bytes(out)).decode("ascii")


def aes128_cbc_decrypt_b64(ciphertext_b64: str, key: bytes, iv: bytes) -> bytes:
    if len(iv) != 16:
        raise ValueError("AES-128 IV must be 16 bytes")
    data = base64.b64decode(ciphertext_b64)
    if not data or len(data) % 16 != 0:
        raise ValueError("Ciphertext length must be a non-zero multiple of 16")
    round_keys = _aes_key_expansion(key)
    prev = iv
    out = bytearray()
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        dec = _aes_decrypt_block(block, round_keys)
        out.extend(bytes(a ^ b for a, b in zip(dec, prev)))
        prev = block
    pad_len = out[-1]
    if pad_len < 1 or pad_len > 16 or out[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("Invalid PKCS#7 padding")
    return bytes(out[:-pad_len])


def rsa_pkcs1_v15_hex(plaintext: bytes, mod_hex: str, exp_hex: str) -> str:
    n = int(mod_hex, 16)
    e = int(exp_hex, 16)
    k = (n.bit_length() + 7) // 8
    pad_len = k - len(plaintext) - 3
    if pad_len < 8:
        raise ValueError("Plaintext too long for RSA key")
    pad = bytearray()
    while len(pad) < pad_len:
        b = secrets.token_bytes(1)[0]
        if b != 0:
            pad.append(b)
    block = b"\x00\x02" + bytes(pad) + b"\x00" + plaintext
    return f"{pow(int.from_bytes(block, 'big'), e, n):0{len(mod_hex)}x}"


def _mgf1_sha1(seed: bytes, length: int) -> bytes:
    out = bytearray()
    for counter in range((length + 19) // 20):
        out.extend(hashlib.sha1(seed + counter.to_bytes(4, "big")).digest())
    return bytes(out[:length])


def _oaep_sha1_block(message: bytes, k: int) -> bytes:
    l_hash = hashlib.sha1(b"").digest()
    ps_len = k - len(message) - 42
    if ps_len < 0:
        raise ValueError("Message too long for OAEP-SHA1 block")
    db = l_hash + (b"\x00" * ps_len) + b"\x01" + message
    seed = secrets.token_bytes(20)
    db_mask = _mgf1_sha1(seed, len(db))
    masked_db = bytes(a ^ b for a, b in zip(db, db_mask))
    seed_mask = _mgf1_sha1(masked_db, 20)
    masked_seed = bytes(a ^ b for a, b in zip(seed, seed_mask))
    return b"\x00" + masked_seed + masked_db


def node_rsa_oaep_sha1_hex(text: str, mod_hex: str, exp_hex: str) -> str:
    # node-rsa splits long inputs into balanced chunks rather than greedy max-size chunks.
    n = int(mod_hex, 16)
    e = int(exp_hex, 16)
    k = (n.bit_length() + 7) // 8
    max_len = k - 42
    data = text.encode("utf-8")
    num_chunks = math.ceil(len(data) / max_len) if data else 1
    chunk_len = math.ceil(len(data) / num_chunks) if data else 0
    out = bytearray()
    for i in range(num_chunks):
        chunk = data[i * chunk_len:(i + 1) * chunk_len]
        em = _oaep_sha1_block(chunk, k)
        out.extend(pow(int.from_bytes(em, "big"), e, n).to_bytes(k, "big"))
    return out.hex()


def rsa_nopadding_hex(text: str, mod_hex: str, exp_hex: str) -> str:
    # EX1500 tpEncrypt.js pads signatures with trailing zero bytes to modulus size.
    n = int(mod_hex, 16)
    e = int(exp_hex, 16)
    k = (n.bit_length() + 7) // 8
    data = text.encode("utf-8")
    if len(data) > k:
        raise ValueError("Plaintext too long for raw RSA block")
    padded = data + (b"\x00" * (k - len(data)))
    return f"{pow(int.from_bytes(padded, 'big'), e, n):0{k * 2}x}"


def normalize_mac(mac: str) -> str:
    raw = re.sub(r"[^0-9A-Fa-f]", "", mac).upper()
    if len(raw) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return "-".join(raw[i:i + 2] for i in range(0, 12, 2))


def easymesh_mac_matches(mac_a: str, mac_b: str) -> bool:
    # EasyMesh virtual node MACs set the locally-administered bit (0x02) in octet 0.
    try:
        a = normalize_mac(mac_a).split("-")
        b = normalize_mac(mac_b).split("-")
    except ValueError:
        return False
    return (int(a[0], 16) & 0xFD) == (int(b[0], 16) & 0xFD) and a[1:] == b[1:]


def load_env_file(path: os.PathLike[str] | str) -> dict[str, str]:
    p = pathlib.Path(path).expanduser()
    if not p.is_file():
        return {}
    values: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _serialize_params(params: dict[str, Any]) -> str:
    parts: list[str] = []
    for k, v in params.items():
        if v is None or callable(v):
            continue
        if isinstance(v, list):
            for item in v:
                if item is None:
                    continue
                val = item if isinstance(item, (str, int, float, bool)) else json.dumps(item)
                if isinstance(val, bool):
                    val = "true" if val else "false"
                parts.append(f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(val), safe='')}")
        else:
            val = v if isinstance(v, (str, int, float, bool)) else json.dumps(v)
            if isinstance(val, bool):
                val = "true" if val else "false"
            parts.append(f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(val), safe='')}")
    return "&".join(parts)


class ArcherAX72Client:
    def __init__(self, host: str = "192.168.0.1", password: str = "", timeout: float = 10.0) -> None:
        self.host = host
        self.base_url = f"http://{host}"
        self._password = password
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._lock = threading.Lock()
        self.stok = ""
        self._aes_key = ""
        self._aes_iv = ""
        self._auth_n = ""
        self._auth_e = ""
        self._seq = 0
        self._hash = ""
        self.auth_failed_permanently = False
        self._upnp_controls: dict[str, str] | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Accept-Encoding": "gzip, identity",
            "Referer": f"{self.base_url}/webpages/index.html",
            "Origin": self.base_url,
            "Content-Type": "application/x-www-form-urlencoded",
            "Cache-Control": "no-cache",
        }

    def _raw_post(self, path: str, body: str) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body.encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        with self._opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", "replace"))

    def _sign(self, seq_val: int, is_login: bool) -> str:
        aes_fmt = f"k={self._aes_key}&i={self._aes_iv}"
        sig_str = f"{aes_fmt}&h={self._hash}&s={seq_val}" if is_login else f"h={self._hash}&s={seq_val}"
        chunks: list[str] = []
        for i in range(0, len(sig_str), 53):
            chunk = sig_str[i:i + 53]
            if is_login:
                chunks.append(node_rsa_oaep_sha1_hex(chunk, self._auth_n, self._auth_e))
            else:
                chunks.append(hmac.new(aes_fmt.encode("utf-8"), chunk.encode("utf-8"), hashlib.sha256).hexdigest())
        return "".join(chunks)

    def _encrypted_post(self, path: str, params: dict[str, Any], is_login: bool = False) -> dict[str, Any]:
        plain = _serialize_params(params).encode("utf-8")
        data_b64 = aes128_cbc_encrypt_b64(plain, self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8"))
        # SG CLS L1 STAGE2 enables 12_replace_hash after stok is issued.
        if not is_login and self.stok:
            self._hash = hashlib.sha256(data_b64.encode("utf-8")).hexdigest()
        sig = self._sign(self._seq + len(data_b64), is_login)
        body = _serialize_params({"sign": sig, "data": data_b64})
        stok_part = "" if is_login else self.stok
        resp = self._raw_post(f"/cgi-bin/luci/;stok={stok_part}{path}", body)
        if "data" in resp and isinstance(resp["data"], str) and len(resp) <= 2:
            dec = aes128_cbc_decrypt_b64(resp["data"], self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8"))
            return json.loads(dec.decode("utf-8", "replace"))
        return resp

    def login(self) -> None:
        with self._lock:
            self._login_locked()

    def _login_locked(self) -> None:
        # Firmware locks admin login for 2 hours after 7 failed attempts.
        if self.auth_failed_permanently:
            raise AuthLockoutError("Authentication disabled after prior failed login to prevent 2h router lockout.")
        if not self._password:
            raise AuthLockoutError("Missing router password.")

        for attempt in range(2):
            self._jar.clear()
            self.stok = ""
            keys_resp = self._raw_post("/cgi-bin/luci/;stok=/login?form=keys", "operation=read")
            auth_resp = self._raw_post("/cgi-bin/luci/;stok=/login?form=auth", "operation=read")
            pw_n, pw_e = keys_resp["data"]["password"]
            self._auth_n, self._auth_e = auth_resp["data"]["key"]
            self._seq = int(auth_resp["data"]["seq"])
            self._aes_key = "".join(str(secrets.randbelow(10)) for _ in range(16))
            self._aes_iv = "".join(str(secrets.randbelow(10)) for _ in range(16))
            self._hash = hashlib.sha256(f"admin{self._password}".encode("utf-8")).hexdigest()

            enc_pw = rsa_pkcs1_v15_hex(self._password.encode("utf-8"), pw_n, pw_e)
            try:
                resp = self._encrypted_post("/login?form=login", {"password": enc_pw, "operation": "login"}, is_login=True)
                break
            except urllib.error.HTTPError as exc:
                # Concurrent /login?form=auth overwrites uhttpd's ephemeral RSA key and returns 500.
                if exc.code == 500 and attempt == 0:
                    time.sleep(0.6)
                    continue
                raise
        if not resp.get("success"):
            err = str(resp.get("errorcode") or resp.get("error") or "")
            data = resp.get("data")
            if err in ("login failed", "exceeded max attempts") or (isinstance(data, dict) and "failureCount" in data):
                self.auth_failed_permanently = True
                raise AuthLockoutError(f"Login failed ({err}); circuit breaker tripped.", error_code=err, data=data)
            raise TPLinkAPIError(f"Login rejected: {err}", error_code=err, data=data)

        stok = (resp.get("data") or {}).get("stok", "")
        if not stok:
            raise TPLinkAPIError("Login succeeded without stok token")
        self.stok = stok

    def logout(self) -> None:
        with self._lock:
            if not self.stok:
                return
            try:
                # AX72 web client sends an empty payload. A write leaves the session active.
                result = self._encrypted_post("/admin/system?form=logout", {})
                if not result.get("success"):
                    print("Router rejected logout", file=sys.stderr)
            except Exception as exc:
                print(f"Router logout failed ({type(exc).__name__})", file=sys.stderr)
            finally:
                self.stok = ""
                self._jar.clear()

    def __enter__(self) -> ArcherAX72Client:
        self.login()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.logout()

    def request(self, path: str, params: dict[str, Any], allow_relogin: bool = True) -> dict[str, Any]:
        if not path.startswith("/"):
            path = f"/{path}"
        with self._lock:
            if not self.stok:
                self._login_locked()
            try:
                resp = self._encrypted_post(path, params)
            except urllib.error.HTTPError as exc:
                if exc.code == 403 and allow_relogin:
                    self._login_locked()
                    resp = self._encrypted_post(path, params)
                else:
                    raise
            err = str(resp.get("errorcode") or resp.get("error") or "")
            if not resp.get("success") and err == "timeout" and allow_relogin:
                self._login_locked()
                resp = self._encrypted_post(path, params)
            return resp

    def read(self, path: str) -> dict[str, Any]:
        return self.request(path, {"operation": "read"})

    def write(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.request(path, {"operation": "write", **data})

    def load(self, path: str) -> dict[str, Any]:
        return self.request(path, {"operation": "load"})

    def insert(self, path: str, new_obj: dict[str, Any], index: int = 0) -> dict[str, Any]:
        return self.request(path, {"operation": "insert", "new": json.dumps(new_obj), "index": index})

    def update(self, path: str, key: str, new_obj: dict[str, Any], old_obj: dict[str, Any]) -> dict[str, Any]:
        return self.request(path, {
            "operation": "update",
            "key": key,
            "new": json.dumps(new_obj),
            "old": json.dumps(old_obj),
        })

    def remove(self, path: str, key: str, index: int = 0) -> dict[str, Any]:
        return self.request(path, {"operation": "remove", "key": key, "index": index})

    def _discover_upnp(self) -> dict[str, str]:
        if self._upnp_controls is not None:
            return self._upnp_controls
        req = urllib.request.Request(f"http://{self.host}:1900/atlif/rootDesc.xml", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            xml = resp.read().decode("utf-8", "replace")
        controls: dict[str, str] = {}
        for block in re.findall(r"<service>(.*?)</service>", xml, re.S):
            st = re.findall(r"<serviceType>(.*?)</serviceType>", block)
            ctl = re.findall(r"<controlURL>(.*?)</controlURL>", block)
            if st and ctl:
                controls[st[0].strip()] = ctl[0].strip()
        self._upnp_controls = controls
        return controls

    def _soap_call(self, control_url: str, service_type: str, action: str) -> dict[str, str]:
        body = (
            '<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{service_type}"></u:{action}></s:Body></s:Envelope>'
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://{self.host}:1900{control_url}",
            data=body,
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": f'"{service_type}#{action}"',
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            xml = resp.read().decode("utf-8", "replace")
        return {k: v.strip() for k, v in re.findall(r"<(New\w+)>([^<]*)</\1>", xml)}

    def upnp_wan_counters(self) -> dict[str, Any]:
        controls = self._discover_upnp()
        cif_svc = "urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1"
        ip_svc = "urn:schemas-upnp-org:service:WANIPConnection:1"
        out: dict[str, Any] = {}
        if cif_svc in controls:
            ctl = controls[cif_svc]
            for action, field, key in (
                ("GetTotalBytesReceived", "NewTotalBytesReceived", "rx_bytes"),
                ("GetTotalBytesSent", "NewTotalBytesSent", "tx_bytes"),
                ("GetTotalPacketsReceived", "NewTotalPacketsReceived", "rx_packets"),
                ("GetTotalPacketsSent", "NewTotalPacketsSent", "tx_packets"),
            ):
                try:
                    data = self._soap_call(ctl, cif_svc, action)
                    if field in data:
                        out[key] = int(data[field])
                except Exception:
                    pass
        if ip_svc in controls:
            ctl = controls[ip_svc]
            try:
                status = self._soap_call(ctl, ip_svc, "GetStatusInfo")
                out["connection_status"] = status.get("NewConnectionStatus", "")
                if status.get("NewUptime", "").isdigit():
                    out["uptime_seconds"] = int(status["NewUptime"])
            except Exception:
                pass
            try:
                ext = self._soap_call(ctl, ip_svc, "GetExternalIPAddress")
                out["external_ip"] = ext.get("NewExternalIPAddress", "")
            except Exception:
                pass
        return out

    def syslog_entries(self) -> list[dict[str, str]]:
        resp = self.load("/admin/syslog?form=log")
        data = resp.get("data")
        return data if isinstance(data, list) else []


def parse_gdpr_parm(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r'var\s+(\w+)\s*=\s*(?:"([^"]*)"|([^;\r\n]+))', text):
        out[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3).strip()
    return out


def parse_dm_frames(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[") and "]" in line:
            stack, _, rest = line[1:].partition("]")
            if stack == "error":
                code = int(rest) if rest.lstrip("-").isdigit() else 0
                if code != 0:
                    raise TPLinkAPIError(f"EX1500 DM error code {code}", error_code=str(code))
                current = None
                continue
            current = {"__stack": stack, "__index": rest}
            frames.append(current)
        elif current is not None and "=" in line:
            k, v = line.split("=", 1)
            current[k] = v
    return frames


def _tcp_open(ip: str, port: int, timeout: float = 1.0) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((ip, port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


class EX1500SatelliteClient:
    def __init__(self, ip: str, password: str = "", username: str = "admin", timeout: float = 4.0) -> None:
        self.ip = ip
        self.base_url = f"http://{ip}"
        self.password = password
        self.username = username
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._nn = ""
        self._ee = ""
        self._seq = 0
        self._aes_key = ""
        self._aes_iv = ""
        self._hash = ""
        self._token_id = ""

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        # EX1500 httpd returns HTTP 406 without a matching Referer header.
        hdr = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/",
            "Origin": self.base_url,
            "Content-Type": "text/plain",
        }
        if extra:
            hdr.update(extra)
        return hdr

    def _post_text(self, path: str, body: str = "", extra_headers: dict[str, str] | None = None) -> str:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body.encode("utf-8"),
            headers=self._headers(extra_headers),
            method="POST",
        )
        with self._opener.open(req, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    @classmethod
    def probe_posture(cls, ip: str, timeout: float = 2.0) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ip": ip,
            "http_up": False,
            "password_initialized": None,
            "admin_setting": None,
            "user_setting": None,
            "is_logged_in": None,
            "is_busy": None,
            "ssh_open": _tcp_open(ip, 22, timeout=min(timeout, 1.0)),
            "telnet_open": _tcp_open(ip, 23, timeout=min(timeout, 1.0)),
            "model": "EX1500",
            "hw_version": "",
        }
        client = cls(ip, timeout=timeout)
        try:
            gdpr_txt = client._post_text("/cgi/getGDPRParm")
            parm = parse_gdpr_parm(gdpr_txt)
            result["http_up"] = True
            admin_s = int(parm["adminSetting"]) if parm.get("adminSetting", "").isdigit() else 0
            user_s = int(parm["userSetting"]) if parm.get("userSetting", "").isdigit() else 0
            result["admin_setting"] = admin_s
            result["user_setting"] = user_s
            result["password_initialized"] = bool(admin_s or user_s)
        except Exception:
            pass
        try:
            busy_txt = client._post_text("/cgi/getBusy")
            busy = parse_gdpr_parm(busy_txt)
            if busy.get("isLogined", "").isdigit():
                result["is_logged_in"] = bool(int(busy["isLogined"]))
            if busy.get("isBusy", "").isdigit():
                result["is_busy"] = bool(int(busy["isBusy"]))
        except Exception:
            pass
        return result

    def login(self) -> None:
        parm = parse_gdpr_parm(self._post_text("/cgi/getGDPRParm"))
        self._nn = parm["nn"]
        self._ee = parm["ee"]
        self._seq = int(parm["seq"])
        self._aes_key = "".join(str(secrets.randbelow(10)) for _ in range(16))
        self._aes_iv = "".join(str(secrets.randbelow(10)) for _ in range(16))
        self._hash = hashlib.md5(f"{self.username}{self.password}".encode("utf-8")).hexdigest()

        payload = json.dumps({
            "operation": "cgi",
            "oid": "/cgi/login",
            "data": {
                "UserName": base64.b64encode(self.username.encode("utf-8")).decode("ascii"),
                "Passwd": base64.b64encode(self.password.encode("utf-8")).decode("ascii"),
                "Action": "1",
                "LoginStatus": "0",
            },
        })
        enc_data = aes128_cbc_encrypt_b64(payload.encode("utf-8"), self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8"))
        sig_plain = f"key={self._aes_key}&iv={self._aes_iv}&h={self._hash}&s={self._seq + len(enc_data)}"
        sig = rsa_nopadding_hex(sig_plain, self._nn, self._ee)
        resp_text = self._post_text("/cgi_gdpr", f"sign={sig}\r\ndata={enc_data}\r\n")
        try:
            dec = aes128_cbc_decrypt_b64(resp_text.strip(), self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8")).decode("utf-8", "replace")
        except Exception:
            dec = resp_text
        if "$.ret=0" not in dec and '"errorcode":"0"' not in dec and "errorcode=0" not in dec:
            raise TPLinkAPIError(f"EX1500 login failed on {self.ip}: {dec[:200]}")
        home_html = self._post_text("/")
        m = re.search(r'token\s*=\s*"([0-9a-fA-F]+)"', home_html)
        if m:
            self._token_id = m.group(1)

    def dm_call(self, action: int, oid: str, stack: str = "0,0,0,0,0,0", attrs: dict[str, str] | None = None) -> list[dict[str, Any]]:
        body_lines = "".join(f"{k}={v}\r\n" for k, v in (attrs or {}).items())
        header = f"{action}\r\n[{oid}#{stack}#0,0,0,0,0,0]0,{len(attrs or {})}\r\n{body_lines}"
        enc_data = aes128_cbc_encrypt_b64(header.encode("utf-8"), self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8"))
        sig_plain = f"h={self._hash}&s={self._seq + len(enc_data)}"
        sig = rsa_nopadding_hex(sig_plain, self._nn, self._ee)
        extra = {"TokenID": self._token_id} if self._token_id else None
        resp_text = self._post_text("/cgi_gdpr", f"sign={sig}\r\ndata={enc_data}\r\n", extra_headers=extra)
        dec = aes128_cbc_decrypt_b64(resp_text.strip(), self._aes_key.encode("utf-8"), self._aes_iv.encode("utf-8")).decode("utf-8", "replace")
        return parse_dm_frames(dec)


def syslog_entry_hash(entry: dict[str, Any]) -> str:
    raw = f"{entry.get('time', '')}|{entry.get('type', '')}|{entry.get('level', '')}|{entry.get('content', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class SyslogDeduper:
    def __init__(self, state_path: os.PathLike[str] | str, max_entries: int = 2000) -> None:
        self.state_path = pathlib.Path(state_path)
        self.max_entries = max_entries
        self._seen: list[str] = []
        self._seen_set: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._seen = [str(x) for x in data[-self.max_entries:]]
                self._seen_set = set(self._seen)
        except Exception:
            pass

    def filter_new(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        fresh: list[dict[str, Any]] = []
        for entry in entries:
            h = syslog_entry_hash(entry)
            if h not in self._seen_set:
                fresh.append(entry)
        return fresh

    def mark_sent(self, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            h = syslog_entry_hash(entry)
            if h not in self._seen_set:
                self._seen.append(h)
                self._seen_set.add(h)
        if len(self._seen) > self.max_entries:
            overflow = len(self._seen) - self.max_entries
            for old in self._seen[:overflow]:
                self._seen_set.discard(old)
            self._seen = self._seen[overflow:]
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._seen), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_path)


def format_loki_timestamp_ns(
    raw_time: str,
    tz_offset_seconds: int = -3 * 3600,
    max_age_seconds: int = 6 * 86400,
    now_ns: int | None = None,
) -> tuple[int, bool]:
    # Pre-NTP boot logs carry 1970 or firmware build dates that Loki would reject.
    ref_ns = time.time_ns() if now_ns is None else now_ns
    ref_sec = ref_ns // 1_000_000_000
    try:
        tm = time.strptime(raw_time.strip(), "%Y-%m-%d %H:%M:%S")
        import calendar
        epoch_sec = calendar.timegm(tm) - tz_offset_seconds
    except Exception:
        return ref_ns, True
    if epoch_sec < ref_sec - max_age_seconds or epoch_sec > ref_sec + 3600:
        return ref_ns, True
    return epoch_sec * 1_000_000_000, False
