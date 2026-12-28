#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 json/pathlib；读 tests/contract/ 里的样例
[OUTPUT]: 对外提供 sample(取一份样例)、gaps(约定里有而实际没有、或类型不同的地方)
[POS]: 界面与 Python 之间约定的 Python 侧对照工具，test_engine / test_pipeline / test_writeback 使用；
       界面那一侧由 mac/Tests/YanRangUITests 读同一批样例
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_CONTRACT = Path(__file__).resolve().parent / "contract"


def sample(name: str) -> Any:
    return json.loads((_CONTRACT / name).read_text(encoding="utf-8"))


def _kind(value: Any) -> str:
    return "number" if type(value) in (int, float) else type(value).__name__


def gaps(actual: Any, agreed: Any, at: str = "") -> list[str]:
    """数组只看第一个元素，数字不分整数小数。实际多出来的字段不算，界面不读它们。"""
    if _kind(actual) != _kind(agreed):
        return [f"{at}：约定是 {_kind(agreed)}，实际是 {_kind(actual)}"]
    if isinstance(agreed, dict):
        return [g for k, v in agreed.items()
                for g in (gaps(actual[k], v, f"{at}/{k}") if k in actual else [f"{at}/{k}：没有"])]
    if isinstance(agreed, list) and agreed:
        return gaps(actual[0], agreed[0], f"{at}[0]") if actual else [f"{at}：是空的，没法对照"]
    return []
