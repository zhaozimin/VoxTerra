#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 os/re/datetime/threading/pathlib；依赖 storage 的 atomic_write_text / data_dir / file_lock / volume_ready
[OUTPUT]: 对外提供 DEFAULT_VAULT / LOG_LINE_RE / note_path / note_title / live_line / clean_label / parse_log_time /
          is_log_line / note_lock / append_line / insert_by_time / merge_back / LiveNotebook
[POS]: 当天笔记 YYYY-MM-DD.md 的行格式与写入口。实时引擎追加、离线合并重写都从这里过，
       同一把锁保证两个进程轮流改同一份笔记；外置盘离线时的备用笔记也由它并回。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
from pathlib import Path
from typing import Callable

from storage import atomic_write_text, data_dir, file_lock, volume_ready

log = logging.getLogger("voicelog")

DEFAULT_VAULT = "~/Desktop/言壤语音日志"        # 用户没有选过保存位置时

# 两代行格式：实时行「- **14:15** 内容」；合并行「- **14:15:08** [我] 内容」
LOG_LINE_RE = re.compile(
    r"^- \*\*(\d{1,2}):(\d{2})(?::(\d{2}))?\*\*\s*(?:\[([^\]]+)\]\s*)?(.*)$"
)


def note_path(base: Path | str, date_key: str) -> Path:
    return Path(base) / f"{date_key}.md"


def note_title(date_key: str) -> str:
    return f"# {date_key} 语音日志\n\n"


def live_line(when: dt.datetime, text: str) -> str:
    """一句实时记录对应的一行。换行会把一句拆成两行、下半句失去时间，故压成空格。"""
    return f"- **{when:%H:%M}** {' '.join(text.split())}"


def clean_label(name: str) -> str:
    """人名写进行内「[说话人]」之前去掉方括号与换行，否则整行再也读不回来。"""
    return " ".join(re.sub(r"[\[\]]", " ", name or "").split())


def parse_log_time(line: str) -> int | None:
    """记录行 → 当天第几秒(无秒的行按该分钟第 0 秒)；没有内容、时刻不合法或根本不是记录行时返回 None。"""
    m = LOG_LINE_RE.match(line.strip())
    if not m or not m.group(5).strip():
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    return h * 3600 + mi * 60 + s if h < 24 and mi < 60 and s < 60 else None


def is_log_line(line: str) -> bool:
    return parse_log_time(line) is not None


def note_lock(timeout: float = 30.0):
    """改写任何一天笔记前要拿的锁。锁文件在本机数据目录，与笔记放在哪块盘无关。"""
    return file_lock(data_dir() / "day-note.lock", timeout=timeout)


def _append(note: Path, date_key: str, lines: list[str]) -> None:
    note.parent.mkdir(parents=True, exist_ok=True)
    size = note.stat().st_size if note.exists() else 0
    lead = "" if size else note_title(date_key)
    if size:
        with note.open("rb") as f:                      # 手工编辑常会去掉文件末尾的换行
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                lead = "\n"
    with note.open("a", encoding="utf-8") as f:
        f.write(lead + "".join(ln + "\n" for ln in lines))
        f.flush()
        os.fsync(f.fileno())


def append_line(base: Path | str, date_key: str, line: str) -> None:
    """往某天的笔记追加一行；base 所在外置卷未挂载时抛 OSError。拿不到锁也照写：宁可乱序，不可丢句。"""
    if not volume_ready(base):
        raise OSError(f"磁盘未连接：{base}")
    with note_lock():
        _append(note_path(base, date_key), date_key, [line])


# ---------------- 备用笔记并回 ----------------
def insert_by_time(note_text: str, lines: list[str]) -> str:
    """把若干行按时刻插进已有笔记，已有内容一字不动。记录行落在「最后一个不晚于它的记录行」及其后附文字之后；
    夹在其中的手写文字紧跟它原来的上一行。"""
    out = note_text.splitlines()
    follow: int | None = None
    for line in lines:
        t = parse_log_time(line)
        if t is None:
            at = len(out) if follow is None else follow
        else:
            logs = [(i, c) for i, c in ((i, parse_log_time(cur)) for i, cur in enumerate(out)) if c is not None]
            earlier = [i for i, c in logs if c <= t]
            floor = earlier[-1] if earlier else -1
            at = next((i for i, _ in logs if i > floor), len(out))
        out.insert(at, line)
        follow = at + 1
    return "\n".join(out) + "\n"


def merge_back(fallback: Path | str, vault: Path | str) -> int:
    """外置盘恢复后，把备用目录里各天的笔记并回主目录，返回并回的行数。
    写完重新读出核对，确认每一行都在主笔记里才删除备用文件；任何一步失败都保留备用文件，下次再并。"""
    fallback, vault = Path(fallback), Path(vault)
    if not fallback.is_dir() or not volume_ready(vault) or fallback.resolve() == vault.resolve():
        return 0
    moved = 0
    for src in sorted(fallback.glob("????-??-??.md")):
        with note_lock() as locked:
            if not locked:
                return moved
            lines = [ln.rstrip() for ln in src.read_text(encoding="utf-8").splitlines()]
            title = note_title(src.stem).strip()
            body = [ln for ln in lines if ln.strip() and ln.strip() != title]
            dest = note_path(vault, src.stem)
            old = dest.read_text(encoding="utf-8") if dest.exists() else ""
            if body:
                new = insert_by_time(old, body) if old.strip() else note_title(src.stem) + "\n".join(body) + "\n"
                atomic_write_text(dest, new)
                now_lines = dest.read_text(encoding="utf-8").splitlines()
                if any(now_lines.count(ln) < old.splitlines().count(ln) + body.count(ln) for ln in set(body)):
                    continue
            src.unlink()
            moved += len(body)
    return moved


class LiveNotebook:
    """实时引擎写当天笔记的那支笔。保存位置写不进就写备用目录，两处都写不进先记在内存里，一句不丢、次序不乱；
    settle 定时把欠着的补上，并在保存位置恢复后把备用笔记并回去。"""

    def __init__(self, places: Callable[[], tuple[Path, Path]]):
        """places() 给出此刻的 (保存位置, 备用目录)；用户随时可能换保存位置，所以每次现取。"""
        self._places = places
        self._lock = threading.Lock()
        self._owed: list[tuple[str, str]] = []      # 还没写进任何地方的 (日期, 行)
        self._where = "vault"

    def write(self, when: dt.datetime, text: str) -> str:
        """记一句。返回写到了哪里：vault 保存位置、fallback 备用目录、memory 暂存内存。"""
        with self._lock:
            self._owed.append((f"{when:%Y-%m-%d}", live_line(when, text)))
            return self._pay()

    def settle(self) -> str:
        """补写欠着的，把备用笔记并回保存位置。返回此刻的落点，含义同 write。"""
        with self._lock:
            where = self._pay() if self._owed else self._where
            vault, fallback = self._places()
            if where != "memory" and volume_ready(vault):
                merge_back(fallback, vault)
                where = "fallback" if any(fallback.glob("????-??-??.md")) else "vault"
            self._where = where
            return where

    def _pay(self) -> str:
        where = self._where
        while self._owed:
            where = self._put(*self._owed[0])
            if where == "memory":
                break
            self._owed.pop(0)
        self._where = where
        return where

    def _put(self, day: str, line: str) -> str:
        for base, where in zip(self._places(), ("vault", "fallback")):
            try:
                append_line(base, day, line)
                return where
            except OSError as e:
                if self._where == "vault":              # 掉线期间每句都会失败，只在刚出问题时记一次
                    log.error("写不进 %s：%s", base, e)
        return "memory"
