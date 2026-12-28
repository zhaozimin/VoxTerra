#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 argparse/base64/hashlib/json/os/pathlib/zipfile；依赖 voicelog/ed25519 的签名与规范化 JSON
[OUTPUT]: 发布签名命令行工具：keygen(生成离线私钥)、pack-patch(打包并签名热补丁 zip)、sign-manifest(签名 manifest.json)
[POS]: packaging/macos 的热更新与强更策略签发入口；私钥只存在本机 ~/.config/voicelog/，绝不入库
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
VOICELOG = ROOT / "voicelog"
sys.path.insert(0, str(VOICELOG))

import ed25519  # noqa: E402

DEFAULT_KEY = Path.home() / ".config" / "voicelog" / "release-ed25519.key"
ALLOWED_SUFFIXES = {".py", ".json"}


def _read_seed(key_path: Path) -> bytes:
    if not key_path.exists():
        raise SystemExit(f"私钥不存在：{key_path}（先运行 keygen）")
    raw = key_path.read_text(encoding="utf-8").strip()
    seed = base64.b64decode(raw, validate=True)
    if len(seed) != 32:
        raise SystemExit(f"私钥长度无效：{key_path}")
    return seed


def cmd_keygen(args: argparse.Namespace) -> int:
    key_path = Path(args.key).expanduser()
    if key_path.exists() and not args.force:
        seed = _read_seed(key_path)
        pub_b64 = base64.b64encode(ed25519.derive_public_key(seed)).decode("ascii")
        print(f"已存在私钥：{key_path}")
        print(f"PUBLIC_KEY={pub_b64}")
        return 0
    key_path.parent.mkdir(parents=True, exist_ok=True)
    seed, pub = ed25519.generate_keypair()
    seed_b64 = base64.b64encode(seed).decode("ascii")
    pub_b64 = base64.b64encode(pub).decode("ascii")
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(seed_b64 + "\n")
    print(f"已生成私钥（chmod 600）：{key_path}")
    print(f"PUBLIC_KEY={pub_b64}")
    return 0


def cmd_pack_patch(args: argparse.Namespace) -> int:
    seed = _read_seed(Path(args.key).expanduser())
    out = Path(args.output).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)

    rel_files: list[Path] = []
    for raw in args.files:
        p = Path(raw)
        full = p if p.is_absolute() else (p if p.is_file() else (VOICELOG / p))
        if not full.is_file():
            raise SystemExit(f"找不到要打包的文件：{full}")
        try:
            rel = full.resolve().relative_to(VOICELOG.resolve())
        except ValueError:
            raise SystemExit(f"补丁文件必须位于 voicelog/ 目录内：{full}") from None
        if rel.suffix not in ALLOWED_SUFFIXES:
            raise SystemExit(f"补丁只允许 .py / .json 文件：{rel}")
        if rel.suffix == ".py":
            compile(full.read_text(encoding="utf-8"), str(rel), "exec")
        rel_files.append(rel)

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(set(rel_files)):
            info = zipfile.ZipInfo(rel.as_posix(), date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, (VOICELOG / rel).read_bytes())

    blob = out.read_bytes()
    sha256 = hashlib.sha256(blob).hexdigest()
    sig = base64.b64encode(ed25519.sign(seed, blob)).decode("ascii")
    snippet = {
        "id": args.id,
        "target_app": args.target_app,
        "url": args.url or f"https://voxterra.zhaozimin.cn/updates/patches/{args.id}.zip",
        "fallback_urls": [f"https://voxterra.zhaozimin.com/updates/patches/{args.id}.zip"],
        "sha256": sha256,
        "sig": sig,
        "notes": args.notes,
    }
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def cmd_sign_manifest(args: argparse.Namespace) -> int:
    seed = _read_seed(Path(args.key).expanduser())
    path = Path(args.manifest).expanduser()
    doc = json.loads(path.read_text(encoding="utf-8"))
    payload = doc["payload"] if isinstance(doc, dict) and "payload" in doc else doc
    if not isinstance(payload, dict):
        raise SystemExit("manifest.json 的 payload 必须是 JSON 对象")
    canonical = ed25519.canonical_json(payload)
    sig = base64.b64encode(ed25519.sign(seed, canonical)).decode("ascii")
    pub = ed25519.derive_public_key(seed)
    assert ed25519.verify(pub, canonical, base64.b64decode(sig))
    signed = {"payload": payload, "key_id": args.key_id, "signature": sig}
    path.write_text(json.dumps(signed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已签名：{path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="言壤热补丁与更新策略清单签名工具")
    p.add_argument("--key", default=str(DEFAULT_KEY), help="Ed25519 私钥路径（仅本机保存，绝不入库）")
    sub = p.add_subparsers(dest="cmd", required=True)

    kg = sub.add_parser("keygen", help="生成或查看 Ed25519 发布密钥对")
    kg.add_argument("--force", action="store_true", help="覆盖已有私钥")
    kg.set_defaults(func=cmd_keygen)

    pk = sub.add_parser("pack-patch", help="打包并签名纯 Python 热更新补丁 zip")
    pk.add_argument("--id", required=True, help="补丁编号，如 2.2-p1")
    pk.add_argument("--target-app", required=True, help="适用的宿主版本号，如 2.2")
    pk.add_argument("--notes", default="", help="补丁说明")
    pk.add_argument("--url", default="", help="补丁主下载地址")
    pk.add_argument("-o", "--output", required=True, help="输出 zip 路径")
    pk.add_argument("files", nargs="+", help="voicelog/ 内的 .py / .json 文件路径")
    pk.set_defaults(func=cmd_pack_patch)

    sm = sub.add_parser("sign-manifest", help="为 manifest.json 生成或更新 Ed25519 签名")
    sm.add_argument("manifest", help="manifest.json 文件路径")
    sm.add_argument("--key-id", default="v1", help="公钥编号")
    sm.set_defaults(func=cmd_sign_manifest)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
