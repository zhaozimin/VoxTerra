#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 json/os/time/urllib/pathlib；依赖 ed25519、hot_patch、update_check、auto_update、storage
[OUTPUT]: 对外提供 MANIFEST_URLS / verify_manifest / fetch_manifest / evaluate_policy / check_policy /
          load_cached_policy / save_cached_policy
[POS]: 远程更新策略与强更版本管理控制面。按 .cn → .com → GitHub Raw 顺次拉取带 Ed25519 签名的 manifest.json，
       计算强更/推荐更新/热补丁决策并缓存到本地（断网沿用已收到的强更指令，升级新包后自动清空旧缓存）。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

import auto_update
import ed25519
import hot_patch
import update_check
from storage import atomic_write_text, data_dir

MANIFEST_URLS: tuple[str, ...] = (
    "https://voxterra.zhaozimin.cn/updates/manifest.json",
    "https://voxterra.zhaozimin.com/updates/manifest.json",
    "https://raw.githubusercontent.com/zhaozimin/voxterra.zhaozimin.com/main/updates/manifest.json",
)
_CACHE_FILE = "update_policy.json"


def _cache_path(root: Path | None = None) -> Path:
    return (root or data_dir()) / _CACHE_FILE


def verify_manifest(
    doc: Any,
    *,
    public_keys: dict[str, str] = hot_patch.PUBLIC_KEYS,
) -> dict[str, Any] | None:
    """验证 manifest.json 的 Ed25519 签名与结构；只认签名完整且 schema=1 的清单。"""
    if not isinstance(doc, dict):
        return None
    payload = doc.get("payload")
    key_id = str(doc.get("key_id") or "")
    sig = str(doc.get("signature") or "")
    pub = public_keys.get(key_id)
    if not isinstance(payload, dict) or not pub or not sig:
        return None
    if payload.get("schema") != 1:
        return None
    if not ed25519.verify_b64(pub, ed25519.canonical_json(payload), sig):
        return None
    return payload


def fetch_manifest(
    urls: tuple[str, ...] | list[str] | None = None,
    *,
    timeout: float = 8.0,
    public_keys: dict[str, str] = hot_patch.PUBLIC_KEYS,
) -> tuple[dict[str, Any] | None, str]:
    """顺次拉取并验签 manifest.json；返回 (payload, 错误原因)。VOICELOG_MANIFEST_URL 可覆盖地址供演练。"""
    override = os.environ.get("VOICELOG_MANIFEST_URL", "").strip()
    candidates = [override] if override else list(urls or MANIFEST_URLS)
    last_err = "没有可用的更新清单地址"
    for url in candidates:
        if not url:
            continue
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "VoiceLog", "Accept": "application/json", "Cache-Control": "no-cache"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            payload = verify_manifest(doc, public_keys=public_keys)
            if payload is not None:
                return payload, ""
            last_err = "更新清单签名校验未通过"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    return None, last_err


def _dedupe_urls(urls: list[str]) -> list[str]:
    out: list[str] = []
    for u in urls:
        u = str(u or "").strip()
        if u and u not in out:
            out.append(u)
    return out


def evaluate_policy(
    payload: dict[str, Any],
    current_app: str,
    *,
    installed_patch: str = "",
    rolled_back_patch: str = "",
) -> dict[str, Any]:
    """纯函数：根据已验签的 manifest payload 与当前版本，裁决更新形态（none / hot_patch / optional / force）。"""
    app = payload.get("app") if isinstance(payload.get("app"), dict) else {}
    latest = str(app.get("version") or "").strip().lstrip("vV")
    min_supported = str(app.get("min_supported") or "").strip().lstrip("vV")
    blocked = [str(v).strip().lstrip("vV") for v in (app.get("blocked") or []) if str(v).strip()]
    mac = app.get("mac") if isinstance(app.get("mac"), dict) else {}

    below_min = bool(min_supported) and update_check.is_newer(min_supported, current_app)
    is_blocked = any(update_check.same_version(b, current_app) for b in blocked)
    force_required = below_min or is_blocked
    has_app_update = bool(latest) and update_check.is_newer(latest, current_app)

    matched_patch: dict[str, Any] | None = None
    if not force_required and not has_app_update:
        for item in payload.get("hot_patches") or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            target = str(item.get("target_app") or "").strip()
            if not pid or not target:
                continue
            if not update_check.same_version(target, current_app):
                continue
            if pid == installed_patch or pid == rolled_back_patch:
                continue
            patch_urls = _dedupe_urls([str(item.get("url") or ""), *(item.get("fallback_urls") or [])])
            if not patch_urls or not item.get("sha256") or not item.get("sig"):
                continue
            matched_patch = {
                "id": pid,
                "target_app": target,
                "urls": patch_urls,
                "sha256": str(item["sha256"]).strip().lower(),
                "sig": str(item["sig"]).strip(),
                "key_id": str(item.get("key_id") or "v1"),
                "notes": str(item.get("notes") or "").strip(),
            }
            break

    if force_required:
        mode = "force"
    elif has_app_update:
        mode = "optional"
    elif matched_patch is not None:
        mode = "hot_patch"
    else:
        mode = "none"

    target_for_dmg = latest if (has_app_update or force_required) and latest else current_app
    dmg_urls = _dedupe_urls([
        str(mac.get("url") or ""),
        *(mac.get("fallback_urls") or []),
        auto_update.asset_url(target_for_dmg, "mac") if target_for_dmg else "",
    ])
    force_title = str(app.get("force_title") or "").strip() or (
        f"当前版本 v{current_app} 已停止支持" if force_required else ""
    )
    force_message = str(app.get("force_message") or "").strip() or (
        f"言壤已完成架构升级，请更新至 v{latest or min_supported} 后继续使用。你的本地笔记文件完好无损。"
        if force_required else ""
    )
    return {
        "seq": int(payload.get("seq") or 0),
        "mode": mode,
        "latest": latest if (has_app_update or force_required) and latest else None,
        "app_notes": str(app.get("notes") or "").strip(),
        "force_title": force_title,
        "force_message": force_message,
        "dmg_urls": dmg_urls,
        "dmg_sha256": str(mac.get("sha256") or "").strip().lower(),
        "hot_patch": matched_patch,
        "rules": payload.get("rules") if isinstance(payload.get("rules"), dict) else {},
        "release_url": str(app.get("release_url") or f"https://github.com/{update_check.REPO}/releases/latest"),
    }


def load_cached_policy(
    current_app: str,
    *,
    installed_patch: str = "",
    rolled_back_patch: str = "",
    data_root: Path | None = None,
) -> dict[str, Any] | None:
    """读取本机缓存的策略；升级了宿主版本时自动清空旧缓存，避免新包被老版本的强更锁死；
    同时剔除已安装或已回滚的热补丁，避免重载后重复提示。"""
    path = _cache_path(data_root)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    cached_app = str(doc.get("app_version") or "")
    if not cached_app or not update_check.same_version(cached_app, current_app):
        with contextlib.suppress(OSError):
            path.unlink()
        return None
    policy = doc.get("policy")
    if not isinstance(policy, dict):
        return None
    hp = policy.get("hot_patch") if isinstance(policy.get("hot_patch"), dict) else None
    if hp and str(hp.get("id") or "") in {p for p in (installed_patch, rolled_back_patch) if p}:
        policy = dict(policy)
        policy["hot_patch"] = None
        if policy.get("mode") == "hot_patch":
            policy["mode"] = "none"
    return policy


def save_cached_policy(current_app: str, policy: dict[str, Any], *, data_root: Path | None = None) -> None:
    path = _cache_path(data_root)
    atomic_write_text(
        path,
        json.dumps(
            {"app_version": current_app, "checked_at": time.time(), "policy": policy},
            ensure_ascii=False,
            indent=2,
        ),
    )


def check_policy(
    current_app: str,
    *,
    installed_patch: str = "",
    rolled_back_patch: str = "",
    data_root: Path | None = None,
    allow_github_fallback: bool = True,
    urls: tuple[str, ...] | list[str] | None = None,
    public_keys: dict[str, str] = hot_patch.PUBLIC_KEYS,
) -> tuple[dict[str, Any] | None, str]:
    """拉取并验签 manifest，防回滚检查后落盘缓存与规则热更；全部不可达时按需回落 GitHub Releases 仅查版本号。"""
    cached = load_cached_policy(
        current_app,
        installed_patch=installed_patch,
        rolled_back_patch=rolled_back_patch,
        data_root=data_root,
    )
    payload, err = fetch_manifest(urls=urls, public_keys=public_keys)
    if payload is not None:
        policy = evaluate_policy(
            payload,
            current_app,
            installed_patch=installed_patch,
            rolled_back_patch=rolled_back_patch,
        )
        # 防重放旧清单：新拉到的清单 seq 不能倒退
        if cached and int(policy.get("seq") or 0) < int(cached.get("seq") or 0):
            return cached, ""
        if policy.get("rules"):
            with contextlib.suppress(OSError):
                hot_patch.save_runtime_rules(policy["rules"], data_root=data_root)
        with contextlib.suppress(OSError):
            save_cached_policy(current_app, policy, data_root=data_root)
        return policy, ""

    # 离线或镜像暂不可达：若之前已收到强更指令，断网也持续拦截
    if cached and cached.get("mode") == "force":
        return cached, ""

    # 兼容手动查新：manifest 尚未部署或临时不可达时，仅查 GitHub 最新版本号（不授信热补丁/强更）
    if allow_github_fallback and not os.environ.get("VOICELOG_MANIFEST_URL"):
        latest = os.environ.get("VOICELOG_FAKE_LATEST") or update_check.latest_version()
        if latest:
            newer = latest if update_check.is_newer(latest, current_app) else None
            return {
                "seq": int(cached.get("seq") or 0) if cached else 0,
                "mode": "optional" if newer else "none",
                "latest": newer,
                "app_notes": "",
                "force_title": "",
                "force_message": "",
                "dmg_urls": [auto_update.asset_url(newer, "mac")] if newer else [],
                "dmg_sha256": "",
                "hot_patch": None,
                "rules": {},
                "release_url": f"https://github.com/{update_check.REPO}/releases/latest",
            }, ""

    return None, err
