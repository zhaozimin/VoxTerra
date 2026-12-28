#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 json/re/pathlib、pyyaml；依赖 storage 的 atomic_write_text / file_lock
[OUTPUT]: 对外提供 ConfigError / load / save / number
[POS]: config.yaml 的唯一读写口，实时引擎与离线 Worker 共用。读：写坏了退回上次可用的一份并说明第几行有误；
       写：只替换指定顶层项，其余文字与注释原样保留，落盘前先解析验证。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

import yaml

from storage import atomic_write_text, file_lock


class ConfigError(Exception):
    """配置文件无法解析，或改写后无法得到预期内容。"""


def _parse(text: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"第 {mark.line + 1} 行附近" if mark is not None else "某处"
        raise ConfigError(f"配置文件{where}格式有误") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("配置文件应为「名称: 值」的形式")
    return data


def _last_good(path: Path) -> Path:
    return path.with_name(path.name + ".last-good")


def load(path: Path | str) -> tuple[dict[str, Any], str]:
    """返回 (配置, 错误说明)。绝不抛异常：手工改错一个符号不应让录音停摆。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, ""
    except (OSError, UnicodeDecodeError) as e:
        return _load_last_good(path), f"配置文件读取失败：{type(e).__name__}"
    try:
        data = _parse(text)
    except ConfigError as e:
        return _load_last_good(path), f"{e}，暂用上次可用的配置"
    backup = _last_good(path)
    try:
        if not backup.is_file() or backup.read_text(encoding="utf-8") != text:
            atomic_write_text(backup, text)
    except (OSError, UnicodeDecodeError):
        pass
    return data, ""


def _load_last_good(path: Path) -> dict[str, Any]:
    try:
        return _parse(_last_good(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ConfigError):
        return {}


def number(cfg: dict[str, Any], key: str, default: float, cast: Callable[[Any], Any] = float) -> Any:
    """取数值项；缺失、写成文字或 nan/inf 时用默认值。"""
    try:
        value = float(cfg.get(key, default))
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(key)
        return cast(value)
    except (TypeError, ValueError, OverflowError):
        return cast(default)


# ---------------- 写：值 → YAML 文本 ----------------
def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)                               # JSON 字符串即合法的 YAML 双引号写法
    exotic = re.search("[\x85\u2028\u2029]", text)   # YAML 把这几个字符当换行，须写成 \u 转义
    return json.dumps(text, ensure_ascii=bool(exotic))


def _dump(key: str, value: Any) -> str:
    if isinstance(value, dict):
        if not value:
            return f"{key}: {{}}\n"
        return f"{key}:\n" + "".join(f"  {_scalar(str(k))}: {_scalar(v)}\n" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        if not value:
            return f"{key}: []\n"
        return f"{key}:\n" + "".join(f"  - {_scalar(v)}\n" for v in value)
    return f"{key}: {_scalar(value)}\n"


_INLINE_COMMENT_RE = re.compile(
    r"""^[^:\s][^:]*:[ \t]*(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^#"'\n]*?)([ \t]+\#[^\n]*)\n?$"""
)


def _splice(text: str, key: str, value: Any) -> str:
    """替换一个顶层项占据的全部行；不存在则追加到文件尾。"""
    block = _dump(key, value)
    lines = re.findall(r"[^\n]*\n|[^\n]+", text)
    head = re.compile(rf"{re.escape(key)}[ \t]*:")
    start = next((i for i, ln in enumerate(lines) if head.match(ln)), None)
    if start is None:
        base = text if not text or text.endswith("\n") else text + "\n"
        return base + block
    end = start + 1
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):   # 空行与注释：后面还有本项内容才算本项的
            continue
        if ln[0] in " \t" or re.match(r"-(\s|$)", ln):      # 缩进行、顶格写的列表项都属于本项
            end = i + 1
        else:                                               # 下一个顶层项
            break
    if end == start + 1 and block.count("\n") == 1:
        m = _INLINE_COMMENT_RE.match(lines[start])
        if m:                                           # 单行项：保住行尾说明
            block = block.rstrip("\n") + m.group(1) + "\n"
    return "".join(lines[:start]) + block + "".join(lines[end:])


def save(path: Path | str, values: dict[str, Any]) -> None:
    """改写若干顶层项并原子落盘。原文件写坏、或改写会波及其他项时抛 ConfigError，文件保持原样。"""
    path = Path(path)
    with file_lock(path.with_name(path.name + ".lock"), timeout=10.0):
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        before = _parse(text)
        new = text
        for key, value in values.items():
            new = _splice(new, key, value)
        after = _parse(new)
        expected = {**before, **{k: list(v) if isinstance(v, tuple) else v for k, v in values.items()}}
        if after != expected:
            raise ConfigError("改写后的配置与预期不符，已放弃写入")
        if new != text:
            atomic_write_text(path, new)
            atomic_write_text(_last_good(path), new)
