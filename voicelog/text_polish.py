#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 re/functools/zlib，可选 pypinyin 与 hot_patch 的运行时规则热更(extra_junk_phrases/extra_watermarks)
[OUTPUT]: 对外提供 clean_rules / clean_terms / ascii_elastic_pat / apply_replace_rules / apply_terms / polish_transcript /
          norm_text / is_looped / is_junk / clean_transcript
[POS]: voicelog 唯一的转写后处理真相源，被实时记录(recorder)与离线转写(diarize/pipeline)共用；asr 借用 norm_text 比较两次识别。
       先剪掉识别器凭空写出的部分(字幕水印、复读)，剩下的再做「精确纠错(错词 = 正词)」与「专有名称关键词(单写词条自动同音/大小写归正)」。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import functools
import re
import zlib
from typing import Any, Iterable, Mapping, Sequence

try:
    from pypinyin import Style as _PinyinStyle
    from pypinyin import pinyin as _pypinyin_fn
except Exception:  # pragma: no cover - 极简无 pypinyin 环境优雅降级
    _PinyinStyle = None
    _pypinyin_fn = None

_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def clean_rules(raw: Any) -> dict[str, str]:
    """配置里的纠错表 → {错词: 正词}。YAML 会把 9、true、空值解析成数字、布尔与 None，这里统一成文字。"""
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): "" if v is None else str(v) for k, v in raw.items() if k is not None and str(k).strip()}


def clean_terms(raw: Any) -> list[str]:
    """配置里的词库 → 去空、去重、保序的文字列表。"""
    if isinstance(raw, str) or not isinstance(raw, Iterable):
        raw = [raw] if raw else []
    return list(dict.fromkeys(str(t).strip() for t in raw if t is not None and str(t).strip()))


def ascii_elastic_pat(k: str) -> str:
    """ASCII 键 → 弹性词边界正则。字母数字按序匹配，字符间容忍空白与连字符；
    夹在中间的符号可有可无(Node.js 也认 nodejs)，首尾的符号必须出现(C++ 不认单独的 C，.NET 不认 NET)。
    首尾再用非字母数字零宽断言守住词边界，防止 Cloud→Claude 误伤 iCloud/Cloudflare。"""
    key = k.strip()
    if not re.search(r"[A-Za-z0-9]", key):
        return re.escape(k)
    lead, core, tail = re.fullmatch(r"([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)", key, re.S).groups()
    pieces: list[str] = []
    between = ""
    for ch in core:
        if not ch.isalnum():
            between += ch
            continue
        if pieces:
            symbols = "".join(sorted(set(between) - set(" \t-")))
            pieces.append(rf"[\s\-{re.escape(symbols)}]*")
        pieces.append(re.escape(ch))
        between = ""
    head = "".join(re.escape(c) + r"\s*" for c in lead if not c.isspace())
    foot = "".join(r"\s*" + re.escape(c) for c in tail if not c.isspace())
    return rf"(?<![A-Za-z0-9]){head}(?:{''.join(pieces)}){foot}(?![A-Za-z0-9])"


def apply_replace_rules(text: str, rules: Mapping[str, str] | None) -> str:
    """精确纠错（错词 = 正词）：ASCII 全小写键忽略大小写、含大写键区分大小写；中文精确替换。"""
    if not rules or not text:
        return text
    out = text
    for k, v in clean_rules(rules).items():
        if k == v:
            continue
        if k.isascii():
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
    # 长词优先，避免「Claude」抢先盖掉「Claude Code」
    cleaned_terms = sorted(clean_terms(terms), key=len, reverse=True)

    out = text
    cjk_terms: list[str] = []
    for t in cleaned_terms:
        if t.isascii():
            solid = re.findall(r"[^\s\-]", t)
            # 防误伤：跳过单字母与纯小写两字母短词(如 in/to/on)，放行 AI/UI/MCP/C++/Claude Code
            if len(solid) < 2 or (len(solid) == 2 and t == t.lower()):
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


# ---------------- 识别器在静音与噪声上凭空写出的内容 ----------------
# 它们常常接在真话后面。字幕水印与一个字的复读认得准，只剪掉那一截，剩下的话照留；
# 短套话真有人会说，只在整句恰好等于它时才判废。
_WATERMARKS = (
    "优优独播剧场YoYo Television Series Exclusive",
    "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
    "請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目",
    "明镜需要您的支持 欢迎订阅明镜",
    "字幕由Amara.org社区提供",
    "由Amara.org社群提供的字幕",
    "本字幕由观众提供",
)
_STOCK_PHRASES = (
    "明镜与点点栏目", "请订阅我的频道", "请订阅频道", "字幕制作", "下集再见",
    "谢谢观看", "感谢观看", "谢谢收看", "感谢收看", "谢谢大家",
    "Thank you for watching", "Thanks for watching",
)
_TOKEN_RE = re.compile(r"[a-z0-9]+|[^\W_]")


def norm_text(s: str) -> str:
    """只留字母数字汉字并转小写，抹掉标点与空白的差异。"""
    return "".join(ch.lower() for ch in s or "" if ch.isalnum())


def _loosely(watermark: str) -> str:
    """水印 → 正则。标点与空白可有可无；露出前 10 个字就算，后面的有多少剪多少(识别可能在半句上停下)。"""
    chars = [re.escape(ch) for ch in norm_text(watermark)]
    rest = ""
    for ch in reversed(chars[10:]):
        rest = rf"(?:\W*{ch}{rest})?"
    return r"\W*".join(chars[:10]) + rest + r"[\s。，.,！!]*"


_MADE_UP_RE = re.compile("|".join([
    *map(_loosely, _WATERMARKS),
    r"(?:中文)?字幕志愿者\s+\w{2,4}\W*$",         # 姓名每次不同
    r"([^\W\d])(?:\W*\1){7,}",                   # 一个字连说 8 次以上；「慢慢慢慢慢」是正常强调，一亿写出来就有 8 个 0
]), re.IGNORECASE)
_STOCK_PHRASES_N = frozenset(norm_text(s) for s in _STOCK_PHRASES)


def is_looped(text: str) -> bool:
    """识别器锁进自我复读(整句重复几十遍)。内容不可枚举，只能看文本自身的结构：
      · 12 个词以上而不同的词不到四分之一。汉字按字计，英文按单词计：字母只有 26 个，按字母计会把正常长句误判成复读；
      · 30 字以上且 zlib 压缩比超过 3(自然语言约 1.2~2.5)。"""
    tokens = _TOKEN_RE.findall((text or "").lower())
    if len(tokens) >= 12 and len(set(tokens)) / len(tokens) < 0.25:
        return True
    n = norm_text(text)
    if len(n) >= 30:
        raw = n.encode("utf-8")
        return len(raw) / len(zlib.compress(raw)) > 3.0
    return False


def _hot_rules() -> dict[str, Any]:
    try:
        import hot_patch

        return hot_patch.load_runtime_rules()
    except Exception:
        return {}


@functools.lru_cache(maxsize=16)
def _extra_watermark_re(items: tuple[str, ...]) -> re.Pattern[str] | None:
    patterns = [_loosely(w) for w in items if len(norm_text(w)) >= 10]
    return re.compile("|".join(patterns), re.IGNORECASE) if patterns else None


def is_junk(text: str, extra_phrases: Iterable[str] | None = None) -> bool:
    """这句转写是否应丢弃：只剩标点、复读、套话，或命中用户自填/热更下发的套话(8 字以上按包含判断)。"""
    n = norm_text(text)
    if not n or n in _STOCK_PHRASES_N or is_looped(text):
        return True
    hot_phrases = _hot_rules().get("extra_junk_phrases") or ()
    for raw in (*(extra_phrases or ()), *hot_phrases):
        p = norm_text(str(raw))
        if p and (n == p or (len(p) >= 8 and p in n)):
            return True
    return False


def clean_transcript(
    raw: str,
    rules: Mapping[str, str] | None = None,
    terms: Sequence[str] | None = None,
    drop_phrases: Iterable[str] | None = None,
) -> str:
    """识别器的原始输出 → 可以写进笔记的一句；该丢弃的返回空串。实时与离线都从这里过，结果一致。"""
    said = _MADE_UP_RE.sub("", raw or "")
    extra_wm = tuple(_hot_rules().get("extra_watermarks") or ())
    if extra_wm:
        extra_re = _extra_watermark_re(extra_wm)
        if extra_re is not None:
            said = extra_re.sub("", said)
    if is_junk(said, drop_phrases):
        return ""
    text = polish_transcript(said, rules, terms).strip()
    return text if norm_text(text) else ""              # 纠错表可以把一句话整个替换成空
