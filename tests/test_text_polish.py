#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest；被测模块 voicelog/text_polish
[OUTPUT]: 可执行测试套件——覆盖凭空内容(复读、水印、套话)的剪除，以及判废与专名纠错在正常内容上的不误伤
[POS]: tests/ 的转写后处理行为锚点测试；实时与离线共用这一份规则，误判一次两边都会丢句子
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

from text_polish import (  # noqa: E402
    apply_replace_rules,
    apply_terms,
    clean_rules,
    clean_terms,
    clean_transcript,
    is_junk,
    is_looped,
)


class TestJunk(unittest.TestCase):
    def test_real_speech_is_kept(self):
        for text in (
            "I think we should go to the store because the kids are asking for the same thing again and again today",
            "The meeting is at ten, then the team will take the train to the city and meet the rest of the team there",
            "这个预算是100000000元，不是10000000元",
            "慢慢慢慢慢，别急",
            "好好好好，我知道了",
            "谢谢大家今天过来，我们先看一下上周的数据",
            "感谢观看这一段的同学给我提了意见",
            "哈哈哈哈哈",
            "我当过两年字幕志愿者",
            "字幕志愿者招募的事你跟进一下",
            "明镜高悬四个字挂在正中间",
            "对",
            "3.14",
        ):
            with self.subTest(text=text):
                self.assertEqual(clean_transcript(text), text)

    def test_noise_is_dropped(self):
        for text in (
            "", "。。。", "……", "慢慢慢慢慢慢慢慢慢慢", "谢谢观看", "谢谢大家！", "Thank you for watching.",
            "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目", "字幕由Amara.org社区提供", "最 " * 9,
            "请不吝点赞 订阅 转发 打赏支持明镜与点点\ufffd", "字幕志愿者 李宗盛", "明镜需要您的支持 欢迎订阅明镜。",
            "我们走吧" * 12, "the the the the the the the the the the the the",
        ):
            with self.subTest(text=text):
                self.assertEqual(clean_transcript(text), "")

    def test_words_next_to_a_made_up_part_are_kept(self):
        for raw, kept in {
            "明天下午三点之前发给我。请不吝点赞 订阅 转发 打赏支持明镜与点点栏目": "明天下午三点之前发给我。",
            "好，字幕由Amara.org社区提供。": "好，",
            "本字幕由观众提供 我们开始吧": "我们开始吧",
            "先去看场地 中文字幕志愿者 李宗盛": "先去看场地",
            "先去看场地，然后慢慢慢慢慢慢慢慢慢慢": "先去看场地，然后",
        }.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_transcript(raw), kept)

    def test_user_phrases(self):
        self.assertTrue(is_junk("点个关注", ["点个关注"]))
        self.assertFalse(is_junk("你给他点个关注", ["点个关注"]))
        self.assertTrue(is_junk("好的，欢迎收听本期节目的内容", ["欢迎收听本期节目"]))
        self.assertFalse(is_junk("今天天气不错", [None, 5, "", "  "]))

    def test_looping_is_judged_by_words_in_english(self):
        self.assertFalse(is_looped("we need to talk to the people who need to know that we need to go"))
        self.assertTrue(is_looped("okay okay okay okay okay okay okay okay okay okay okay okay"))


class TestTerms(unittest.TestCase):
    def test_symbols_at_the_edge_are_required(self):
        self.assertEqual(apply_terms("用 c++ 写，拿到 C 级", ["C++"]), "用 C++ 写，拿到 C 级")
        self.assertEqual(apply_terms("用 .net 写 net 工具", [".NET"]), "用 .NET 写 net 工具")

    def test_symbols_in_the_middle_are_optional(self):
        self.assertEqual(apply_terms("用 nodejs 和 node js", ["Node.js"]), "用 Node.js 和 Node.js")
        self.assertEqual(apply_terms("gpt 4.1 比 gpt-4 好", ["GPT-4.1"]), "GPT-4.1 比 gpt-4 好")

    def test_replacement_text_is_literal(self):
        self.assertEqual(apply_replace_rules("打开 abc", {"abc": r"C:\1\g<0>"}), r"打开 C:\1\g<0>")

    def test_yaml_scalars_do_not_crash(self):
        self.assertEqual(clean_rules({9: "九", "a": None, None: "x", True: 1}), {"9": "九", "a": "", "True": "1"})
        self.assertEqual(clean_terms(["言壤", None, 5, " 言壤 ", ""]), ["言壤", "5"])
        self.assertEqual(clean_rules(["不是表"]), {})
        self.assertEqual(clean_terms(None), [])


if __name__ == "__main__":
    unittest.main()
