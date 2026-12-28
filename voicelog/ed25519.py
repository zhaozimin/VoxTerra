#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 hashlib/base64/secrets
[OUTPUT]: 对外提供 generate_keypair / derive_public_key / sign / verify / verify_b64 / sign_b64 / canonical_json
[POS]: 纯 Python RFC 8032 Ed25519 签名与验签底座，零第三方依赖；供 release_policy、hot_patch 与打包签名脚本共用。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Any

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y: int, sign_bit: int) -> int | None:
    if y >= _P:
        return None
    y2 = (y * y) % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x = pow(u * pow(v, _P - 2, _P), (_P + 3) // 8, _P)
    if (v * x * x - u) % _P != 0:
        x = (x * _I) % _P
    if (v * x * x - u) % _P != 0:
        return None
    if x == 0 and sign_bit:
        return None
    return _P - x if (x & 1) != sign_bit else x


_GY = (4 * pow(5, _P - 2, _P)) % _P
_GX = _recover_x(_GY, 0)
assert _GX is not None
_G = (_GX, _GY, 1, (_GX * _GY) % _P)
_ZERO = (0, 1, 1, 0)


def _point_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P


def _point_mul(scalar: int, point: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    acc = _ZERO
    cur = point
    s = scalar
    while s > 0:
        if s & 1:
            acc = _point_add(acc, cur)
        cur = _point_add(cur, cur)
        s >>= 1
    return acc


def _point_compress(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    zinv = pow(z, _P - 2, _P)
    px = (x * zinv) % _P
    py = (y * zinv) % _P
    return (py | ((px & 1) << 255)).to_bytes(32, "little")


def _point_decompress(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    raw = int.from_bytes(data, "little")
    sign_bit = raw >> 255
    y = raw & ((1 << 255) - 1)
    x = _recover_x(y, sign_bit)
    if x is None:
        return None
    return x, y, 1, (x * y) % _P


def _expand_seed(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 私钥种子必须为 32 字节")
    digest = hashlib.sha512(seed).digest()
    clamped = bytearray(digest[:32])
    clamped[0] &= 248
    clamped[31] &= 127
    clamped[31] |= 64
    return int.from_bytes(clamped, "little"), digest[32:]


def generate_keypair() -> tuple[bytes, bytes]:
    """生成 (32 字节私钥种子, 32 字节公钥)。"""
    seed = secrets.token_bytes(32)
    return seed, derive_public_key(seed)


def derive_public_key(seed: bytes) -> bytes:
    scalar, _ = _expand_seed(seed)
    return _point_compress(_point_mul(scalar, _G))


def sign(seed: bytes, message: bytes) -> bytes:
    scalar, prefix = _expand_seed(seed)
    pub = _point_compress(_point_mul(scalar, _G))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_enc = _point_compress(_point_mul(r, _G))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little") % _L
    s = (r + k * scalar) % _L
    return r_enc + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if not isinstance(public_key, (bytes, bytearray)) or not isinstance(signature, (bytes, bytearray)):
        return False
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_pt = _point_decompress(bytes(public_key))
    r_pt = _point_decompress(bytes(signature[:32]))
    s_val = int.from_bytes(signature[32:], "little")
    if a_pt is None or r_pt is None or s_val >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(bytes(signature[:32]) + bytes(public_key) + message).digest(), "little") % _L
    lhs = _point_compress(_point_mul(s_val, _G))
    rhs = _point_compress(_point_add(r_pt, _point_mul(k, a_pt)))
    return lhs == rhs


def sign_b64(seed_b64: str, message: bytes) -> str:
    seed = base64.b64decode(seed_b64.strip(), validate=True)
    return base64.b64encode(sign(seed, message)).decode("ascii")


def verify_b64(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        pub = base64.b64decode(public_key_b64.strip(), validate=True)
        sig = base64.b64decode(signature_b64.strip(), validate=True)
    except Exception:
        return False
    return verify(pub, message, sig)


def canonical_json(obj: Any) -> bytes:
    """规范化 JSON 字节串，确保跨平台签名与验签逐字节一致。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
