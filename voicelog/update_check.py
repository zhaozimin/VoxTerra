#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 urllib/json/re；GitHub Releases API
[OUTPUT]: 对外提供 latest_version()/is_newer()/same_version()/parse_version()/RELEASES_PAGE/REPO
[POS]: 查有没有新版，由 engine 与 voicelog_win 在后台线程里调用。只查不装，安装由 auto_update 或下载页完成。
       版本比较是纯函数。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md

设计哲学：更新检查器只能帮到「已装了它的版本」，所以越早上线越值钱。本模块只负责
  ① 拉一次最新版本号(失败静默，不打扰)  ② 纯函数比大小。装与不装由用户在下载页决定。
"""
import re
import json
import urllib.request

REPO = "zhaozimin/VoxTerra"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"   # 列出全部:mac/win 用户各取所需


def parse_version(v: str):
    """'v0.9.3' / '0.9.3' / '0.9.3-win-beta' → (0, 9, 3)。取主段前三个数字，忽略后缀。"""
    head = (v or "").strip().lstrip("vV").split("-")[0]
    nums = [int(n) for n in re.findall(r"\d+", head)[:3]]
    return tuple(nums) if nums else (0,)


def _pad_pair(a: str, b: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    va, vb = parse_version(a), parse_version(b)
    n = max(len(va), len(vb))
    return va + (0,) * (n - len(va)), vb + (0,) * (n - len(vb))


def is_newer(latest: str, current: str) -> bool:
    """latest 是否严格新于 current（按数字元组比较，长度不齐补零）。"""
    a, b = _pad_pair(latest, current)
    return a > b


def same_version(a: str, b: str) -> bool:
    """两个版本号在数值上是否相等（如 '2.1' 与 'v2.1.0'）。"""
    va, vb = _pad_pair(a, b)
    return va == vb


def latest_version(timeout: float = 8.0) -> str | None:
    """查 GitHub 最新正式 release 的 tag(去 v 前缀)；任何失败都静默返回 None，绝不打扰用户。"""
    try:
        req = urllib.request.Request(
            API_LATEST,
            headers={"User-Agent": "VoiceLog", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            tag = (json.load(r).get("tag_name") or "").strip()
        return tag.lstrip("vV") or None
    except Exception:
        return None
