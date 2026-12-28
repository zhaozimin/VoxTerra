#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 datetime/json/shutil/pathlib；依赖 storage 的 atomic_write_text
[OUTPUT]: 对外提供 DATA_SCHEMA_VERSION / MIGRATIONS / check_and_migrate
[POS]: 本地数据目录架构版本守卫。架构升级前自动备份并按序迁移；若检测到目录已由更高架构版本写入，
       拒绝老版本继续读写并触发强更提示，防止跨架构降级损坏配置与声纹库。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from typing import Callable

from storage import atomic_write_text

DATA_SCHEMA_VERSION = 2
_STATE_FILE = "data_schema.json"
_BACKUP_ITEMS = ("config.yaml", "voiceprints.sqlite")

# 未来架构演进(如 2 -> 3)在此注册幂等迁移函数：MIGRATIONS[old_ver] = migrate_fn(data_root)
MIGRATIONS: dict[int, Callable[[Path], None]] = {}


def _read_stamp(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _backup(data_root: Path, old_ver: int) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = data_root / "backups" / f"schema-v{old_ver}-{stamp}"
    dst.mkdir(parents=True, exist_ok=True)
    for name in _BACKUP_ITEMS:
        src = data_root / name
        if src.is_file():
            shutil.copy2(src, dst / name)
    return dst


def check_and_migrate(
    data_root: Path | str,
    app_version: str,
    *,
    target_version: int = DATA_SCHEMA_VERSION,
    migrations: dict[int, Callable[[Path], None]] | None = None,
) -> tuple[bool, str]:
    """核对数据目录架构版本。兼容或迁移成功返回 (True, '')；检测到更高架构版本返回 (False, 原因)。"""
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)
    stamp_path = root / _STATE_FILE
    stamp = _read_stamp(stamp_path)
    disk_ver = int(stamp.get("schema_version") or 0) if str(stamp.get("schema_version") or "").isdigit() else 0

    if disk_ver > target_version:
        by = str(stamp.get("written_by") or "新版")
        return (
            False,
            f"本机数据已由新版言壤（v{by}）升级，当前版本（v{app_version}）无法安全读写，请更新至新版后继续使用。",
        )

    reg = MIGRATIONS if migrations is None else migrations
    if 0 < disk_ver < target_version:
        _backup(root, disk_ver)
        cur = disk_ver
        while cur < target_version:
            fn = reg.get(cur)
            if fn is not None:
                fn(root)
            cur += 1

    if disk_ver != target_version or stamp.get("written_by") != app_version:
        atomic_write_text(
            stamp_path,
            json.dumps(
                {"schema_version": target_version, "written_by": app_version},
                ensure_ascii=False,
                indent=2,
            ),
        )
    return True, ""
