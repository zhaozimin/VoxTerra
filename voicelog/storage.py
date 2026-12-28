#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 os/sys/tempfile/time/contextlib/pathlib，及 fcntl(macOS/Linux；Windows 无此模块时锁退化为放行)
[OUTPUT]: 对外提供 data_dir / app_dir / atomic_write_text / file_lock / volume_ready
[POS]: voicelog 的落盘底座，实时引擎、离线 Worker 与各模型模块共用。它不认识任何业务格式，
       只回答三件事：数据放哪、怎样写才不会半截、两个进程怎样轮流写。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 无 fcntl
    fcntl = None  # type: ignore[assignment]


def data_dir() -> Path:
    """言壤的本机数据目录。VOICELOG_DATA_DIR 可整体改道(测试与多实例隔离用)，Swift 端读同一变量。"""
    env = os.environ.get("VOICELOG_DATA_DIR", "").strip()
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / "Library" / "Application Support" / "VoiceLog"


def app_dir() -> Path:
    """配置、日志、识别模型所在的文件夹，实时引擎与离线进程用同一个。安装版的应用包签名后只读，所以放数据目录；
    源码运行时就在代码旁边，除非用 VOICELOG_DATA_DIR 指定了别处。两个进程之间通信的文件不在此列，总在 data_dir()。"""
    if getattr(sys, "frozen", False) or os.environ.get("VOICELOG_DATA_DIR", "").strip():
        return data_dir()
    return Path(__file__).resolve().parent


def volume_ready(path: Path | str) -> bool:
    """path 若在外置卷 /Volumes/X 下，X 必须真的挂载着；内置路径恒为可用。
    未挂载时直接写会在 /Volumes 下建出幽灵目录，磁盘接回后内容不可见。"""
    parts = Path(path).parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return (Path("/Volumes") / parts[2]).is_mount()
    return True


def atomic_write_text(dest: Path | str, content: str, *, durable: bool = True) -> None:
    """写同目录临时文件 → fsync → 原子改名。读者只会看到旧的整份或新的整份；沿用原文件权限。
    每两秒重写一次、丢了也无妨的状态文件用 durable=False，免去逐次强制刷盘。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = dest.stat().st_mode & 0o777
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", dir=dest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def file_lock(path: Path | str, timeout: float = 30.0) -> Iterator[bool]:
    """跨进程互斥锁。产出是否真正拿到：超时仍放行(产出 False)，由调用方决定继续还是放弃。
    持锁进程退出或崩溃时由系统自动释放，不会留下死锁。锁文件必须放本机盘，外置卷未必支持 flock。"""
    if fcntl is None:
        yield True
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    got = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield got
    finally:
        if got:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
