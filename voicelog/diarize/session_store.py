#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 base64/hashlib/json/sys/time/pathlib、numpy；依赖上级 storage 的 atomic_write_text、day_note 的 note_path
[OUTPUT]: 对外提供 SESSION_SCHEMA、meta_dir / session_path / live_backup_path / previous_note_path / day_md_path、
          new_session / load_session / save_session / stage_session / settle_session、
          days_with_file、encode_vec / decode_vec
[POS]: voicelog/diarize 的单日会话档案读写口。.meta/YYYY-MM-DD.session.json 是离线句段、说话人与实时原话的结构化真相源，
       笔记 YYYY-MM-DD.md 由它渲染而来；本模块只管「存在哪、怎样存取」，不懂合并规则。
       档案与笔记是两个文件：先把新档案写成 .next 并记下它对应的笔记摘要，笔记换新后再转正，中途断电也能判断停在哪一步。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
from day_note import note_path  # noqa: E402
from storage import atomic_write_text  # noqa: E402

SESSION_SCHEMA = 3


# ---------------- 路径 ----------------
def meta_dir(vault_dir: Path | str) -> Path:
    return Path(vault_dir) / ".meta"


def session_path(vault_dir: Path | str, date_key: str) -> Path:
    return meta_dir(vault_dir) / f"{date_key}.session.json"


def live_backup_path(vault_dir: Path | str, date_key: str) -> Path:
    """首次合并之前的实时原稿，只写一次。"""
    return meta_dir(vault_dir) / f"{date_key}.live-backup.md"


def previous_note_path(vault_dir: Path | str, date_key: str) -> Path:
    """最近一次改写之前的笔记全文，供误操作后找回。"""
    return meta_dir(vault_dir) / f"{date_key}.previous.md"


def day_md_path(vault_dir: Path | str, date_key: str) -> Path:
    return note_path(vault_dir, date_key)


def _staged_path(vault_dir: Path | str, date_key: str) -> Path:
    return meta_dir(vault_dir) / f"{date_key}.session.next.json"


# ---------------- 声纹向量 ⇄ 文本 ----------------
def encode_vec(vec: Any) -> str:
    """声纹向量存成半精度 base64：512 维约 1.4 KB，是逐个小数写法的十分之一，余弦误差 <0.001。"""
    arr = np.asarray(vec, dtype="<f2").reshape(-1)
    return base64.b64encode(arr.tobytes()).decode("ascii") if arr.size else ""


def decode_vec(raw: Any) -> np.ndarray:
    """还原声纹向量；兼容旧档案里逐个小数的列表写法。无内容时返回空数组。"""
    if isinstance(raw, str):
        return np.frombuffer(base64.b64decode(raw), dtype="<f2").astype(np.float32)
    return np.asarray(raw or [], dtype=np.float32).reshape(-1)


# ---------------- 读写 ----------------
def new_session(date_key: str, tz_name: str) -> dict[str, Any]:
    return {
        "schema": SESSION_SCHEMA,
        "date_key": date_key,
        "tz_name": tz_name,
        "files": {},
        "speakers": {},
        "live_lines": [],
        "offline_turns": [],
        "turn_embeddings": {},
        "rendered": [],
        "merge_stats": {},
    }


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:                                  # JSON 或 UTF-8 损坏
        data = None
    if isinstance(data, dict):
        if int(data.get("schema") or 0) > SESSION_SCHEMA:
            raise RuntimeError(f"{path.name} 由更新版本的言壤写入，请先升级言壤")
        data = {**new_session(path.name[:10], "Asia/Shanghai"), **data}
        embeddings = data["turn_embeddings"]
        data["turn_embeddings"] = {k: v if isinstance(v, str) else encode_vec(v) for k, v in embeddings.items()}
        for info in data["speakers"].values():
            if not isinstance(info.get("centroid"), str):
                info["centroid"] = encode_vec(info.get("centroid") or [])
        return data
    aside = path.with_name(f"{path.stem}.broken-{int(time.time())}.json")
    path.replace(aside)
    print(f"[会话档案] {path.name} 已损坏，改名留存为 {aside.name}；当天按没有档案继续", file=sys.stderr)
    return None


def load_session(vault_dir: Path | str, date_key: str) -> dict[str, Any] | None:
    return _read(session_path(vault_dir, date_key))


def _dump(path: Path, session: dict[str, Any]) -> Path:
    session["schema"] = SESSION_SCHEMA
    session["updated_at"] = time.time()
    atomic_write_text(path, json.dumps(session, ensure_ascii=False, separators=(",", ":")))
    return path


def save_session(vault_dir: Path | str, date_key: str, session: dict[str, Any]) -> Path:
    return _dump(session_path(vault_dir, date_key), session)


def _digest(note_text: str) -> str:
    return hashlib.sha256(note_text.encode("utf-8")).hexdigest()


def stage_session(vault_dir: Path | str, date_key: str, session: dict[str, Any], note_text: str) -> None:
    """写笔记之前先存下新档案，并记明它对应哪一版笔记。"""
    session["note"] = {"length": len(note_text), "sha256": _digest(note_text)}
    _dump(_staged_path(vault_dir, date_key), session)


def settle_session(vault_dir: Path | str, date_key: str, note_text: str) -> None:
    """有待转正的档案时：笔记已是它对应的那一版(其后可能又追加了几行)就转正，否则说明笔记没写成，丢弃它、沿用旧档案。"""
    staged = _staged_path(vault_dir, date_key)
    if not staged.is_file():
        return
    want = (_read(staged) or {}).get("note") or {}
    if want and _digest(note_text[:want["length"]]) == want["sha256"]:
        staged.replace(session_path(vault_dir, date_key))
    else:
        staged.unlink(missing_ok=True)


def days_with_file(vault_dir: Path | str, file_id: str) -> list[str]:
    """哪些天的档案里有这个音频文件。只按字节查找，不逐个解析，几百天也只需片刻。"""
    needle = json.dumps(file_id).encode("ascii")
    return sorted(
        p.name[: -len(".session.json")]
        for p in meta_dir(vault_dir).glob("????-??-??.session.json")
        if needle in p.read_bytes()
    )
