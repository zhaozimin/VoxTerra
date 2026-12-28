#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 hashlib/json/sqlite3/time/contextlib/pathlib
[OUTPUT]: 对外提供 CheckpointStore、recipe_of
[POS]: voicelog/diarize 的断点存储。长录音处理到一半中断后，已切好的窗口与已转写的句子不必重算。
       每条记录都带「配方」(切分参数，或模型 + 语言 + 提示词)：换了配方就是另一条记录，不会拿旧结果充数。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

KEEP_DAYS = 30


def recipe_of(**params: Any) -> str:
    """把影响结果的全部参数压成一个短标识。"""
    return hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


class CheckpointStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as c:
            c.executescript(
                """
                DROP TABLE IF EXISTS window_done;       -- 早期表没有配方列，换参数后会读到旧结果
                DROP TABLE IF EXISTS asr_done;
                CREATE TABLE IF NOT EXISTS windows (
                    file_id TEXT NOT NULL, recipe TEXT NOT NULL, idx INTEGER NOT NULL,
                    payload TEXT NOT NULL, saved_at REAL NOT NULL,
                    PRIMARY KEY (file_id, recipe, idx)
                );
                CREATE TABLE IF NOT EXISTS texts (
                    file_id TEXT NOT NULL, recipe TEXT NOT NULL, span TEXT NOT NULL,
                    text TEXT NOT NULL, saved_at REAL NOT NULL,
                    PRIMARY KEY (file_id, recipe, span)
                );
                """
            )
            for table in ("windows", "texts"):
                c.execute(f"DELETE FROM {table} WHERE saved_at < ?", (time.time() - KEEP_DAYS * 86400,))

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:                                  # 成功提交，异常回滚；关闭由外层负责
                yield conn
        finally:
            conn.close()

    def window(self, file_id: str, recipe: str, idx: int) -> dict[str, Any] | None:
        with self._db() as c:
            row = c.execute(
                "SELECT payload FROM windows WHERE file_id = ? AND recipe = ? AND idx = ?", (file_id, recipe, idx)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_window(self, file_id: str, recipe: str, idx: int, payload: dict[str, Any]) -> None:
        with self._db() as c:
            c.execute(
                "INSERT OR REPLACE INTO windows VALUES (?, ?, ?, ?, ?)",
                (file_id, recipe, idx, json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def texts(self, file_id: str, recipe: str) -> dict[str, str]:
        with self._db() as c:
            return dict(c.execute("SELECT span, text FROM texts WHERE file_id = ? AND recipe = ?", (file_id, recipe)))

    def save_texts(self, file_id: str, recipe: str, items: dict[str, str]) -> None:
        with self._db() as c:
            c.executemany(
                "INSERT OR REPLACE INTO texts VALUES (?, ?, ?, ?, ?)",
                [(file_id, recipe, span, text, time.time()) for span, text in items.items()],
            )

    def forget(self, file_ids: list[str]) -> None:
        """原始录音已删除：断点再也用不上，连同其中的文字一起清掉。"""
        with self._db() as c:
            for table in ("windows", "texts"):
                c.executemany(f"DELETE FROM {table} WHERE file_id = ?", [(fid,) for fid in file_ids])
