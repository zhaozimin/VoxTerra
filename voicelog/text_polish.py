#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 re/functools，及可选 pypinyin(纯 Python MIT，缺失时中文拼音纠偏优雅降级为跳过，ASCII 词仍生效)
[OUTPUT]: 对外提供 ascii_elastic_pat / apply_replace_rules / apply_terms / polish_transcript
[POS]: voicelog 唯一的转写后处理真相源，被实时引擎(voicelog_menubar.py)与离线批处理(diarize/pipeline.py)共用，
       同时承载「精确纠错(错词 = 正词)」与「专有名称关键词(单写词条自动同音/大小写归正)」两种模式。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import functools
import re
from typing import Mapping, Sequence

try:
    from pypinyin import Style as _PinyinStyle
    from pypinyin import pinyin as _pypinyin_fn
except Exception:  # pragma: no cover - 极简无 pypinyin 环境优雅降级
    _PinyinStyle = None
    _pypinyin_fn = None

_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def ascii_elastic_pat(k: str) -> str:
    """ASCII 键 → 弹性词边界正则：字母数字按序匹配，字符间容忍任意空白/连字符；
    首尾用非字母数字零宽断言守住词边界，防止 Cloud→Claude 误伤 iCloud/Cloudflare。"""
    chars = re.findall(r"[A-Za-z0-9]", k)
    if not chars:
        return re.escape(k)
    core = r"[\s\-]*".join(re.escape(c) for c in chars)
    return rf"(?<![A-Za-z0-9])(?:{core})(?![A-Za-z0-9])"


def apply_replace_rules(text: str, rules: Mapping[str, str] | None) -> str:
    """精确纠错（错词 = 正词）：ASCII 全小写键忽略大小写、含大写键区分大小写；中文精确替换。"""
    if not rules or not text:
        return text
    out = text
    for k, v in rules.items():
        if not k or k == v:
            continue
        if k.isascii() and k.strip():
            flags = re.IGNORECASE if k == k.lower() else 0
            out = re.sub(ascii_elastic_pat(k), lambda _m, val=v: val, out, flags=flags)
        else:
            out = out.replace(k, v)
    return out


def _fuzzy_syllable(s: str) -> str:
    """中文普通话常见平翘舌 / 前后鼻音 / 鼻边音归一化，用于 ≥3 字专有名称的容错匹配。"""
    if s.startswith(("zh", "ch", "sh")):
        s = s[0] + s[2:]
    elif s.startswith("l"):
        s = "n" + s[1:]
    if s.endswith(("ang", "eng", "ing")):
        s = s[:-1]
    return s


@functools.lru_cache(maxsize=4096)
def _char_syllables(ch: str, fuzzy: bool) -> frozenset[str]:
    if _pypinyin_fn is None or not ("\u4e00" <= ch <= "\u9fff"):
        return frozenset()
    res = _pypinyin_fn(ch, style=_PinyinStyle.NORMAL, heteronym=True)
    if not res or not res[0]:
        return frozenset()
    raw = [s.lower() for s in res[0] if s and s.isascii()]
    if fuzzy:
        return frozenset(_fuzzy_syllable(s) for s in raw)
    return frozenset(raw)


def _apply_cjk_terms(text: str, cjk_terms: Sequence[str]) -> str:
    """对中文专有名称(≥2字)做同音归正：2字词严格同音、≥3字词兼容平翘舌与前后鼻音；长词优先且锁定已匹配区间。"""
    if not cjk_terms or _pypinyin_fn is None:
        return text

    # 预计算句内每个字符的拼音集合(仅当句子含汉字时执行)
    n = len(text)
    if not any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text

    exact_text = [_char_syllables(ch, False) for ch in text]
    fuzzy_text = [_char_syllables(ch, True) for ch in text]
    locked = [False] * n
    replacements: list[tuple[int, int, str]] = []

    for term in cjk_terms:
        tlen = len(term)
        if tlen < 2 or tlen > n:
            continue
        use_fuzzy = tlen >= 3
        term_syls = [_char_syllables(ch, use_fuzzy) for ch in term]
        if any(not s for s in term_syls):
            continue
        text_syls = fuzzy_text if use_fuzzy else exact_text

        i = 0
        while i <= n - tlen:
            if any(locked[i : i + tlen]):
                i += 1
                continue
            matched = True
            for k in range(tlen):
                if not (text_syls[i + k] & term_syls[k]):
                    matched = False
                    break
            if matched:
                if text[i : i + tlen] != term:
                    replacements.append((i, i + tlen, term))
                for k in range(i, i + tlen):
                    locked[k] = True
                i += tlen
            else:
                i += 1

    if not replacements:
        return text
    replacements.sort(key=lambda item: item[0])
    pieces: list[str] = []
    cursor = 0
    for s, e, val in replacements:
        pieces.append(text[cursor:s])
        pieces.append(val)
        cursor = e
    pieces.append(text[cursor:])
    return "".join(pieces)


def apply_terms(text: str, terms: Sequence[str] | None) -> str:
    """专有名称关键词后处理（让 SenseVoice 与 Whisper 离线/实时都支持只写专有名称）：
      · ASCII 专名(≥3字符，或2字符且含大写如 AI)：按词边界与空白/连字符弹性匹配，归正大小写与拼写；
      · 中文专名(≥2汉字)：2字严格无调同音、≥3字兼容平翘舌/前后鼻音自动归正；
      · 长词优先匹配，绝不级联覆盖。"""
    if not terms or not text:
        return text

    cleaned_terms: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        t = str(raw).strip()
        if t and t not in seen:
            seen.add(t)
            cleaned_terms.append(t)
    if not cleaned_terms:
        return text

    # 长词优先，避免「Claude」抢先盖掉「Claude Code」
    cleaned_terms.sort(key=len, reverse=True)

    out = text
    cjk_terms: list[str] = []
    for t in cleaned_terms:
        if t.isascii():
            alnum = re.findall(r"[A-Za-z0-9]", t)
            # 防误伤：跳过单字母与纯小写两字母短词(如 in/to/on)，放行 AI/UI/MCP/Obsidian/Claude Code
            if len(alnum) < 2 or (len(alnum) == 2 and t == t.lower()):
                continue
            out = re.sub(ascii_elastic_pat(t), lambda _m, val=t: val, out, flags=re.IGNORECASE)
        elif _CJK_RE.match(t) and len(t) >= 2:
            cjk_terms.append(t)
        elif len(t) >= 2:
            # 中英混合专名(如 言壤App)：忽略英文大小写直接归一
            out = re.sub(re.escape(t), lambda _m, val=t: val, out, flags=re.IGNORECASE)

    if cjk_terms:
        out = _apply_cjk_terms(out, cjk_terms)
    return out


def polish_transcript(
    text: str,
    rules: Mapping[str, str] | None = None,
    terms: Sequence[str] | None = None,
) -> str:
    """统一转写润色管线：先跑精确纠错(错词 = 正词)，再跑专有名称关键词归正(terms)。"""
    if not text:
        return text
    out = apply_replace_rules(text, rules)
    out = apply_terms(out, terms)
    return out
