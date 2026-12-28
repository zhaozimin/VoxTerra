#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 json/time/pathlib；依赖 storage 的 atomic_write_text
[OUTPUT]: 对外提供 Bridge
[POS]: 引擎与 SwiftUI 界面之间的两条单向通道，都在数据目录里：state.json 由引擎写、界面读；
       commands/ 由界面每条命令写一个文件、引擎按文件名顺序取走。对面的实现是 mac/Sources/YanRang/Engine.swift。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from storage import atomic_write_text

# 只在当下有意义的动作：引擎没在运行时点的，过了这么久再执行只会吓人一跳(比如开机就开始注册声纹)
_MOMENTARY = {"enroll", "cancel_enroll", "model_cancel", "check_update", "open_config"}
_MOMENTARY_SEC = 60.0


class Bridge:
    def __init__(self, root: Path | str):
        self.state_path = Path(root) / "state.json"
        self.commands_dir = Path(root) / "commands"
        self.commands_dir.mkdir(parents=True, exist_ok=True)

    def last_state(self) -> dict[str, Any]:
        """上一次写出的状态；没有或读不懂时为空。"""
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def publish(self, state: dict[str, Any]) -> None:
        atomic_write_text(self.state_path, json.dumps(state, ensure_ascii=False), durable=False)

    def take(self) -> list[tuple[str, dict[str, Any]]]:
        """取走全部待办命令。先删文件再交出，保证一条命令至多执行一次。"""
        out: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(self.commands_dir.glob("[!.]*.json")):
            try:
                text = path.read_text(encoding="utf-8")
                path.unlink()
                order = json.loads(text)
                name, args = str(order["cmd"]).strip(), order.get("args") or {}
                sent_at = float(order.get("ts") or time.time())
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if name in _MOMENTARY and time.time() - sent_at > _MOMENTARY_SEC:
                continue
            if isinstance(args, dict):
                out.append((name, args))
        return out
