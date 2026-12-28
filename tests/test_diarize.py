#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 标准库 unittest/tempfile/datetime/types；被测模块 voicelog/diarize/* 与 voicelog/batch_worker
[OUTPUT]: 可执行测试套件——覆盖录音时刻推断、时钟锁定、重叠区合并、声纹匹配与聚类、句段几何、笔记渲染与改名、跨午夜重算
[POS]: tests/ 的离线转写纯逻辑测试；不触网，不加载模型
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import datetime as dt
import os
import random
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "voicelog"))

import batch_worker  # noqa: E402
from diarize.align_merge import (  # noqa: E402
    LiveLine,
    OfflineTurn,
    align_with_live_anchors,
    merge_live_and_offline,
    parse_live_lines,
)
from diarize.media_time import (  # noqa: E402
    TimeResolution,
    epoch_to_bj,
    parse_filename_time,
    resolve_media_time,
)
from diarize.audio_io import fast_file_fingerprint, write_wav_16k  # noqa: E402
from diarize.pipeline import (  # noqa: E402
    BatchPipeline,
    FilePipelineSummary,
    PipelineConfig,
    PipelineOutput,
)
from diarize.turns import compact_speech_regions, map_compact_to_original  # noqa: E402
from diarize.voiceprint_db import (  # noqa: E402
    VoiceprintDB,
    cluster_unknown_embeddings,
    index_to_letters,
    normalize_embedding,
)
from diarize.writer import (  # noqa: E402
    commit_batch_to_vault,
    day_md_path,
    hide_speaker_in_session,
    live_backup_path,
    load_session,
    recalibrate_file_time,
    rename_speaker_in_session,
)

BJ = ZoneInfo("Asia/Shanghai")


def _bj_epoch(y: int, mo: int, d: int, hh: int, mm: int, ss: int = 0) -> float:
    return dt.datetime(y, mo, d, hh, mm, ss, tzinfo=BJ).timestamp()


def setUpModule():
    """写回要在数据目录里拿锁，换成临时目录，不碰本机的真实数据。"""
    data = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"VOICELOG_DATA_DIR": data}))


class TestMediaTime(unittest.TestCase):
    def test_filename_patterns(self):
        t1 = parse_filename_time("DJI_01_20261225_083015.WAV")
        self.assertEqual(t1, _bj_epoch(2026, 12, 25, 8, 30, 15))
        t2 = parse_filename_time("REC20261225141508.mp3")
        self.assertEqual(t2, _bj_epoch(2026, 12, 25, 14, 15, 8))
        t3 = parse_filename_time("261225_235510.MP3")
        self.assertEqual(t3, _bj_epoch(2026, 12, 25, 23, 55, 10))
        self.assertIsNone(parse_filename_time("meeting_audio_final.mp3"))

    def test_birthtime_and_mtime_cross_verify(self):
        start = _bj_epoch(2026, 12, 25, 8, 0, 0)
        dur = 16 * 3600.0
        # 模拟录音笔：birthtime=开始时刻，mtime=结束时刻(相差 16 小时)
        fake_stat = types.SimpleNamespace(st_mtime=start + dur + 12.0, st_birthtime=start)
        res = resolve_media_time(
            Path("AUDIO001.MP3"),
            duration_sec=dur,
            now_epoch=_bj_epoch(2026, 12, 26, 1, 0, 0),
            probe_fn=lambda _: {"duration_sec": dur, "creation_raw": ""},
            stat_result=fake_stat,
        )
        self.assertEqual(res.source, "birthtime_verified")
        self.assertEqual(res.confidence, "high")
        self.assertAlmostEqual(res.start_epoch, start, delta=1.0)

    def test_fat32_mtime_only_subtracts_duration(self):
        # FAT32 U 盘常见情况：无有效 birthtime，mtime 是结束时刻 → 必须减去时长
        start = _bj_epoch(2026, 12, 25, 7, 30, 0)
        dur = 18 * 3600.0
        fake_stat = types.SimpleNamespace(st_mtime=start + dur, st_birthtime=0.0)
        res = resolve_media_time(
            Path("REC009.MP3"),
            duration_sec=dur,
            now_epoch=_bj_epoch(2026, 12, 26, 2, 0, 0),
            probe_fn=lambda _: {"duration_sec": dur, "creation_raw": ""},
            stat_result=fake_stat,
        )
        self.assertEqual(res.source, "mtime_minus_duration")
        self.assertAlmostEqual(res.start_epoch, start, delta=1.0)

    def test_ffprobe_utc_converts_to_beijing(self):
        # UTC 00:30:00 = 北京 08:30:00
        res = resolve_media_time(
            Path("clip.mp4"),
            duration_sec=600.0,
            now_epoch=_bj_epoch(2026, 12, 26, 1, 0, 0),
            probe_fn=lambda _: {"duration_sec": 600.0, "creation_raw": "2026-12-25T00:30:00Z"},
            stat_result=types.SimpleNamespace(st_mtime=_bj_epoch(2026, 12, 25, 8, 40, 0), st_birthtime=0.0),
        )
        self.assertEqual(res.source, "ffprobe")
        self.assertEqual(epoch_to_bj(res.start_epoch), ("2026-12-25", "08:30:00", "08:30"))

    def test_stale_clock_warning(self):
        res = resolve_media_time(
            Path("REC_20200101_000000.mp3"),
            duration_sec=100.0,
            now_epoch=_bj_epoch(2026, 12, 26, 1, 0, 0),
            probe_fn=lambda _: {},
            stat_result=types.SimpleNamespace(st_mtime=_bj_epoch(2020, 1, 1, 0, 1, 40), st_birthtime=0.0),
        )
        self.assertEqual(res.confidence, "low")
        self.assertIn("年份异常", res.warning)


class TestLiveAnchorAndOverlapMerge(unittest.TestCase):
    def test_ransac_locks_8h_utc_error_and_clock_drift(self):
        # 真实录音从北京 09:00:00 开始，但录音笔时钟错偏了 -8 小时(写成 01:00:00)
        true_start = _bj_epoch(2026, 12, 25, 9, 0, 0)
        wrong_start = true_start - 8 * 3600.0

        live_md = "\n".join([
            "# 2026-12-25 语音日志",
            "",
            "- **09:15** 今天先把言壤离线声纹分离架构理清楚。",
            "- **10:42** 实时引擎和离线批处理必须物理拆成两个进程。",
            "- **14:20** 白天实时言壤的重叠部分正好拿来做时间戳锚点。",
            "- **16:05** 这条是录音笔没录到的纯桌面记录。",
        ])
        live_lines = parse_live_lines(live_md, "2026-12-25")

        offline_turns = [
            OfflineTurn("t1", "f1", 900.0, 908.0, wrong_start + 900.0, "me", "我", "今天先把言壤离线声纹分离的架构理清楚", is_self=True),
            OfflineTurn("t2", "f1", 6120.0, 6129.0, wrong_start + 6120.0, "me", "我", "实时引擎和离线批处理必须物理拆成两进程", is_self=True),
            OfflineTurn("t3", "f1", 19205.0, 19215.0, wrong_start + 19205.0, "me", "我", "白天实时言壤的重叠部分正好拿来做时间戳锚点", is_self=True),
            OfflineTurn("t4", "f1", 19218.0, 19225.0, wrong_start + 19218.0, "cluster:A", "说话人 A", "对，这样录音笔时钟不准也能自动校正", is_self=False),
        ]

        cal = align_with_live_anchors(offline_turns, live_lines, wrong_start)
        self.assertTrue(cal.locked)
        self.assertEqual(cal.inlier_count, 3)
        # 允许因 live 行仅 HH:MM（中点 +30s）带来的 ±35s 内误差，成功把 28800s(8小时) 偏差拉回
        self.assertAlmostEqual(cal.offset_sec, 8 * 3600.0, delta=45.0)

    def test_overlap_merge_1to1_1toN_preserves_others_and_unmatched_live(self):
        base = _bj_epoch(2026, 12, 25, 14, 0, 0)
        live = [
            # 1:1 重叠
            LiveLine("l1", "2026-12-25", base + 60, False, None, "这个方案必须把实时和离线拆开", "- **14:01** 这个方案必须把实时和离线拆开"),
            # 1:N（实时切碎成 2 句，对应离线 1 整句）
            LiveLine("l2", "2026-12-25", base + 180, False, None, "晚上睡前把录音笔插上电脑", "- **14:03** 晚上睡前把录音笔插上电脑"),
            LiveLine("l3", "2026-12-25", base + 185, False, None, "拷贝完一分钟就能拔走充电", "- **14:03** 拷贝完一分钟就能拔走充电"),
            # 纯实时独有（录音笔没录清/不在身旁）
            LiveLine("l4", "2026-12-25", base + 900, False, None, "刚才在书桌前想到一个新标题", "- **14:15** 刚才在书桌前想到一个新标题"),
        ]
        offline = [
            OfflineTurn("o1", "f1", 62, 69, base + 62, "me", "我", "这个方案必须把实时和离线拆开跑。", is_self=True),
            OfflineTurn("o2", "f1", 72, 79, base + 72, "contact:lw", "老王", "赞成，不然 GPU 冲突会掉帧。", is_self=False),
            OfflineTurn("o3", "f1", 182, 195, base + 182, "me", "我", "晚上睡前把录音笔插上电脑，拷贝完一分钟就能拔走充电。", is_self=True),
            OfflineTurn("o4", "f1", 500, 508, base + 500, "me", "我", "刚出门拿快递顺便想通了数据结构。", is_self=True),
        ]

        merged, stats = merge_live_and_offline(live, offline)
        self.assertEqual(stats.overlap_merged, 2)
        self.assertEqual(stats.live_only_kept, 1)
        self.assertEqual(stats.offline_self_added, 1)
        self.assertEqual(stats.offline_other_added, 1)
        self.assertEqual(len(merged), 5)

        labels = [m.speaker_label for m in merged]
        self.assertEqual(labels, ["我", "老王", "我", "我", "我"])
        # 确认他人发言和纯实时独有句都在，且无双份重复
        texts = "\n".join(m.text for m in merged)
        self.assertIn("赞成，不然 GPU 冲突会掉帧", texts)
        self.assertIn("刚才在书桌前想到一个新标题", texts)
        self.assertEqual(texts.count("这个方案必须把实时和离线拆开"), 1)


    def test_small_talk_never_locks_the_clock(self):
        """白天录音与晚上的实时记录毫不重叠，只有「好的」「没问题」之类口头语相同：不许据此改时间。"""
        rng = random.Random(7)
        phrases = ["好的没问题", "我看看再说", "可以可以", "差不多就这样", "明天再说吧", "先吃饭吧", "你先看一下", "我知道了"]
        start = _bj_epoch(2026, 12, 25, 9, 0, 0)
        offline = [
            OfflineTurn(f"o{i}", "f", r := rng.uniform(0, 28800), r + 3, start + r, "me", "我", rng.choice(phrases), is_self=True)
            for i in range(200)
        ]
        live = [
            LiveLine(f"l{i}", "2026-12-25", start + rng.uniform(-2, 1) * 86400, False, None, rng.choice(phrases), "")
            for i in range(300)
        ]
        self.assertFalse(align_with_live_anchors(offline, live, start).locked)

    def _merge(self, live: list[tuple[int, str]], offline: list[tuple[int, str, str]]) -> list[tuple[str, str]]:
        base = _bj_epoch(2026, 12, 25, 14, 0, 0)
        lines = [LiveLine(f"l{i}", "2026-12-25", base + t, False, None, text, "") for i, (t, text) in enumerate(live)]
        turns = [
            OfflineTurn(f"o{i}", "f", t, t + 3, base + t, sid, "我" if sid == "me" else "说话人 A", text, is_self=sid == "me")
            for i, (t, sid, text) in enumerate(offline)
        ]
        return [(e.source, e.text) for e in merge_live_and_offline(lines, turns)[0]]

    def test_different_sentence_cuts_leave_no_duplicates(self):
        self.assertEqual(
            self._merge([(10, "今天我们先把方案过一遍，然后再讨论预算，最后确定时间。")],
                        [(5, "me", "今天我们先把方案过一遍"), (9, "me", "然后再讨论预算"), (13, "me", "最后确定时间")]),
            [("merged", "今天我们先把方案过一遍"), ("offline", "然后再讨论预算"), ("offline", "最后确定时间")],
        )
        self.assertEqual(
            self._merge([(10, "今天我们先把方案过一遍"), (11, "然后再讨论预算")], [(5, "me", "今天我们先把方案过一遍，然后再讨论预算")]),
            [("merged", "今天我们先把方案过一遍，然后再讨论预算")],
        )

    def test_part_missed_offline_is_filled_from_the_live_line(self):
        self.assertEqual(
            self._merge([(10, "今天我们先把方案过一遍然后再讨论预算最后确定时间")],
                        [(5, "me", "今天我们先把方案过一遍"), (13, "me", "最后确定时间")]),
            [("offline", "今天我们先把方案过一遍"), ("live", "然后再讨论预算"), ("offline", "最后确定时间")],
        )

    def test_other_wording_of_the_same_sentence_is_not_a_missing_part(self):
        self.assertEqual(
            self._merge([(10, "明天下午三点去找老王聊一下合作的事情")], [(5, "me", "明天下午三点去照老汪了一下合作的事情")]),
            [("merged", "明天下午三点去照老汪了一下合作的事情")],
        )

    def test_what_others_said_never_replaces_my_line(self):
        self.assertEqual(
            self._merge([(10, "明天下午三点见")], [(12, "cluster:A", "明天下午三点见")]),
            [("live", "明天下午三点见"), ("offline", "明天下午三点见")],
        )

    def test_shared_opening_words_do_not_swallow_a_sentence(self):
        merged = self._merge([(10, "我觉得这个方案不行")], [(40, "me", "我觉得今天挺累的")])
        self.assertEqual(merged, [("live", "我觉得这个方案不行"), ("offline", "我觉得今天挺累的")])


class TestVoiceprintDBAndClustering(unittest.TestCase):
    def test_enroll_identify_margin_and_ahc(self):
        rng = np.random.default_rng(42)
        v_me = normalize_embedding(rng.normal(size=512))
        v_lw = normalize_embedding(rng.normal(size=512))
        v_stranger_a = normalize_embedding(rng.normal(size=512))
        v_stranger_b = normalize_embedding(rng.normal(size=512))
        v_passerby = normalize_embedding(rng.normal(size=512))

        def perturb(base: np.ndarray, scale: float = 0.25) -> np.ndarray:
            return normalize_embedding(base + scale * normalize_embedding(rng.normal(size=512)))

        with tempfile.TemporaryDirectory() as td:
            db = VoiceprintDB(Path(td) / "vp.sqlite")
            db.enroll_self([v_me, perturb(v_me, 0.18)])
            lw_id = db.upsert_speaker("老王", role="contact")
            db.add_samples(lw_id, [v_lw, perturb(v_lw, 0.18)])

            # 机主命中
            q_me = perturb(v_me, 0.22)
            m1 = db.identify(q_me)
            self.assertTrue(m1.matched)
            self.assertEqual(m1.role, "self")
            self.assertEqual(m1.name, "我")

            # 熟人命中
            q_lw = perturb(v_lw, 0.22)
            m2 = db.identify(q_lw)
            self.assertTrue(m2.matched)
            self.assertEqual(m2.name, "老王")

            # 陌生人拒绝
            m3 = db.identify(v_stranger_a)
            self.assertFalse(m3.matched)

            # 模糊中间向量被 Margin 拦截
            ambiguous = normalize_embedding(v_me + v_lw)
            m4 = db.identify(ambiguous, threshold=0.50, margin=0.10)
            self.assertFalse(m4.matched)

        # 未知人 AHC 聚类：按时长降序给 A/B，短于 15s 路人归环境人声
        embs = [
            perturb(v_stranger_b, 0.15),  # B 总时长 40s → 拿 A!
            perturb(v_stranger_a, 0.15),  # A 总时长 22s → 拿 B!
            perturb(v_stranger_b, 0.18),
            perturb(v_stranger_a, 0.18),
            v_passerby,                   # 路人 4s → 环境人声
        ]
        durs = [20.0, 12.0, 20.0, 10.0, 4.0]
        res = cluster_unknown_embeddings(embs, durs, sim_threshold=0.48, min_cluster_sec=15.0)
        self.assertEqual(res.cluster_ids[0], "cluster:A")
        self.assertEqual(res.cluster_ids[2], "cluster:A")
        self.assertEqual(res.cluster_ids[1], "cluster:B")
        self.assertEqual(res.cluster_ids[3], "cluster:B")
        self.assertEqual(res.cluster_ids[4], "ambient")
        self.assertEqual(res.labels["cluster:A"], "说话人 A")
        self.assertEqual(res.labels["ambient"], "环境人声")

    def test_index_to_letters(self):
        self.assertEqual(index_to_letters(0), "A")
        self.assertEqual(index_to_letters(25), "Z")
        self.assertEqual(index_to_letters(26), "AA")


class TestCompactionAndWriterLifecycle(unittest.TestCase):
    def test_compact_and_map_back_exact(self):
        sr = 16000
        wav = np.zeros(sr * 30, dtype=np.float32)
        # 在 [2s, 5s] 和 [20s, 24s] 放有效语音信号
        wav[sr * 2: sr * 5] = 0.2
        wav[sr * 20: sr * 24] = 0.2
        comp, mapping = compact_speech_regions(wav, [(sr * 2, sr * 5), (sr * 20, sr * 24)], sr=sr, gap_sec=0.6)
        self.assertEqual(len(mapping), 2)
        self.assertAlmostEqual(comp.size / sr, 3.0 + 0.6 + 4.0, delta=0.05)
        # 跨越 0.6s 静音桥的区间应拆回两个真实原区间
        back = map_compact_to_original(1.0, 5.0, mapping)
        self.assertEqual(len(back), 2)
        self.assertAlmostEqual(back[0][0], 3.0, delta=0.02)
        self.assertAlmostEqual(back[0][1], 5.0, delta=0.02)
        self.assertAlmostEqual(back[1][0], 20.0, delta=0.02)
        self.assertAlmostEqual(back[1][1], 21.4, delta=0.02)

    def test_commit_idempotent_rename_hide_recalibrate_and_d4_delete(self):
        rng = np.random.default_rng(7)
        emb_a = normalize_embedding(rng.normal(size=512)).tolist()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            vault.mkdir()
            db = VoiceprintDB(root / "vp.sqlite")

            # 预先写入白天实时言壤日志
            live_file = day_md_path(vault, "2026-12-25")
            live_file.write_text(
                "# 2026-12-25 语音日志\n\n"
                "- **14:15** 白天先测试一下合并逻辑。\n"
                "- **16:00** 这句只有白天电脑录到了。\n",
                encoding="utf-8",
            )

            # 构造一个临时假源音频文件，用于验证 D4 安全删除
            src_audio = root / "REC_20261225_141400.mp3"
            src_audio.write_bytes(b"fake-mp3-data" * 100)
            fid = fast_file_fingerprint(src_audio)
            start_ep = _bj_epoch(2026, 12, 25, 14, 14, 0)

            out = PipelineOutput(
                turns=[
                    OfflineTurn("t1", fid, 65.0, 72.0, start_ep + 65.0, "me", "我", "白天先测试一下合并逻辑。", is_self=True),
                    OfflineTurn("t2", fid, 75.0, 82.0, start_ep + 75.0, "cluster:A", "说话人 A", "我是老王，明天继续聊。", is_self=False),
                    OfflineTurn("t3", fid, 90.0, 95.0, start_ep + 90.0, "cluster:B", "说话人 B", "门口路人喊了一嗓子。", is_self=False),
                ],
                files=[
                    FilePipelineSummary(
                        file_id=fid,
                        source_path=str(src_audio),
                        time_resolution=TimeResolution(start_ep, 300.0, "filename", "high"),
                        raw_duration_sec=300.0,
                        speech_duration_sec=20.0,
                        turn_count=3,
                    )
                ],
                clusters={
                    "me": {"speaker_id": "me", "label": "我", "is_self": True, "turn_count": 1, "duration_sec": 7.0, "clips": [], "centroid": []},
                    "cluster:A": {"speaker_id": "cluster:A", "label": "说话人 A", "is_self": False, "turn_count": 1, "duration_sec": 7.0, "clips": [], "centroid": emb_a},
                    "cluster:B": {"speaker_id": "cluster:B", "label": "说话人 B", "is_self": False, "turn_count": 1, "duration_sec": 5.0, "clips": [], "centroid": []},
                },
                clips=[],
                turn_embeddings={"t2": emb_a},
            )

            # 1. 首次提交 + 幂等重复提交
            res1 = commit_batch_to_vault(out, vault, use_live_anchor=False)
            res2 = commit_batch_to_vault(out, vault, use_live_anchor=False)
            self.assertTrue(live_backup_path(vault, "2026-12-25").is_file())
            md1 = live_file.read_text(encoding="utf-8")
            self.assertIn("- **14:15:05** [我] 白天先测试一下合并逻辑。", md1)
            self.assertIn("- **14:15:15** [说话人 A] 我是老王，明天继续聊。", md1)
            self.assertIn("- **16:00** [我] 这句只有白天电脑录到了。", md1)
            self.assertEqual(md1.count("白天先测试一下合并逻辑"), 1)
            self.assertEqual(res1["days"]["2026-12-25"]["merge_stats"]["total_rendered"],
                             res2["days"]["2026-12-25"]["merge_stats"]["total_rendered"])

            # 2. 合并后模拟白天实时引擎又追加了一条新句，确认重渲染不丢失
            with live_file.open("a", encoding="utf-8") as f:
                f.write("- **19:30** 晚饭后实时言壤又补录了一句。\n")

            # 3. 改名：说话人 A → 老王（入声纹库 + 原子回写 + 保留 19:30 新实时行）
            rn = rename_speaker_in_session(vault, "2026-12-25", "cluster:A", "老王", voiceprint_db=db)
            self.assertEqual(rn["new_label"], "老王")
            self.assertGreaterEqual(rn["enrolled_samples"], 1)
            md2 = live_file.read_text(encoding="utf-8")
            self.assertIn("[老王] 我是老王，明天继续聊。", md2)
            self.assertNotIn("[说话人 A]", md2)
            self.assertIn("晚饭后实时言壤又补录了一句", md2)
            # 确认次日可直接识别老王
            self.assertTrue(db.identify(np.asarray(emb_a, dtype=np.float32)).matched)

            # 4. 隐藏路人 说话人 B
            hide_speaker_in_session(vault, "2026-12-25", "cluster:B", hidden=True)
            md3 = live_file.read_text(encoding="utf-8")
            self.assertNotIn("门口路人喊了一嗓子", md3)

            # 5. 0 秒跨午夜时间重算：把 14:14 改到 23:59:30 → t1/t2 自动迁移到 2026-12-26！
            new_start = _bj_epoch(2026, 12, 25, 23, 59, 30)
            rc = recalibrate_file_time(vault, "2026-12-25", fid, new_start)
            self.assertIn("2026-12-26", rc["affected_days"])
            md_next = day_md_path(vault, "2026-12-26").read_text(encoding="utf-8")
            self.assertIn("- **00:00:35** [我] 白天先测试一下合并逻辑。", md_next)
            self.assertIn("- **00:00:45** [老王] 我是老王，明天继续聊。", md_next)

            # 6. D4 安全清理：校验落盘完整后才删除源文件并打标
            deleted, kept = batch_worker.clean_sources(out.files, vault)
            self.assertEqual((deleted, kept), ([str(src_audio)], []))
            self.assertFalse(src_audio.exists())
            self.assertTrue(load_session(vault, "2026-12-26")["files"][fid]["source_deleted"])
            # 录音整段搬去了 26 日，25 日的档案里不再留它的空壳
            self.assertNotIn(fid, load_session(vault, "2026-12-25")["files"])

    def test_replace_and_junk_parity(self):
        from text_polish import apply_replace_rules, apply_terms, clean_transcript, polish_transcript

        rules = {"webcoding": "vibe-Coding", "Cloud": "Claude", "延绕": "言壤"}
        self.assertEqual(apply_replace_rules("用 web-coding 写 延绕 和 iCloud", rules), "用 vibe-Coding 写 言壤 和 iCloud")
        self.assertEqual(clean_transcript("谢谢观看"), "")
        self.assertEqual(clean_transcript("慢慢慢慢慢慢慢慢"), "")
        self.assertEqual(clean_transcript("今天把离线引擎跑通了"), "今天把离线引擎跑通了")

        # 专有名称关键词（单写词条）：2字严格同音 + ≥3字平翘舌/前后鼻音 + ASCII 大小写/连字符归一
        terms = ["言壤", "声纹", "赵子民", "柳比歇夫", "Obsidian", "Claude Code", "Claude", "MCP", "AI"]
        self.assertEqual(
            apply_terms("今天在 obsidian 里用 claude-code 和 mcp 调试延壤的声闻，照紫明推荐刘碧谢夫", terms),
            "今天在 Obsidian 里用 Claude Code 和 MCP 调试言壤的声纹，赵子民推荐柳比歇夫",
        )
        # 防误伤校验：非同音 2 字词与词内子串（iCloud / ai 在词中）不得被误改
        self.assertEqual(apply_terms("今天演讲很精彩，用 iCloud 备份 mail 里的 ai 总结", terms),
                         "今天演讲很精彩，用 iCloud 备份 mail 里的 AI 总结")
        # 双轨共存：精确纠错（错词=正词）优先于专有名称关键词
        self.assertEqual(
            polish_transcript("用 web-coding 把延绕同步到 obsidian", rules, ["言壤", "Obsidian"]),
            "用 vibe-Coding 把言壤同步到 Obsidian",
        )


class TestMockedBatchPipelineCheckpoint(unittest.TestCase):
    def test_checkpoint_resume_skips_recompute(self):
        sr = 16000
        rng = np.random.default_rng(99)
        v1 = normalize_embedding(rng.normal(size=512))

        class FakeDiarizer:
            def __init__(self):
                self.seg_calls = 0

            def segment_window(self, wav):
                self.seg_calls += 1
                return [{"start": 0.0, "end": wav.size / sr, "local_speaker": 0}]

            def extract_embedding(self, wav):
                return v1

        asr_calls = {"n": 0}

        def fake_asr(wav, cfg):
            asr_calls["n"] += 1
            return "这是断点续跑验证语音"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wav_file = root / "REC_20261225_100000.wav"
            t = np.linspace(0, 4.0, sr * 4, endpoint=False, dtype=np.float32)
            write_wav_16k(wav_file, 0.25 * np.sin(2 * np.pi * 440 * t))

            db = VoiceprintDB(root / "vp.sqlite")
            db.enroll_self([v1])
            ckpt = root / "ckpt.sqlite"
            clips = root / "clips"
            cfg = PipelineConfig(
                whisper_model="unused",
                checkpoint_db=ckpt,
                clips_dir=clips,
                min_cluster_sec=0.0,
            )

            diar = FakeDiarizer()
            pipe1 = BatchPipeline(
                cfg,
                db,
                diarizer=diar,
                vad_fn=lambda w, *_: [(0, w.size)],
                asr_fn=fake_asr,
            )
            out1 = pipe1.process_files([wav_file])
            self.assertEqual(len(out1.turns), 1)
            self.assertEqual(out1.turns[0].speaker_label, "我")
            self.assertEqual(diar.seg_calls, 1)
            self.assertEqual(asr_calls["n"], 1)
            self.assertEqual(len(out1.clips), 1)
            self.assertTrue(Path(out1.clips[0].clip_path).is_file())

            # 第二次用同一 checkpoint 跑，应 0 次重新切分、0 次重新转写
            pipe2 = BatchPipeline(
                cfg,
                db,
                diarizer=diar,
                vad_fn=lambda w, *_: [(0, w.size)],
                asr_fn=fake_asr,
            )
            out2 = pipe2.process_files([wav_file])
            self.assertEqual(len(out2.turns), 1)
            self.assertEqual(diar.seg_calls, 1)
            self.assertEqual(asr_calls["n"], 1)

    def test_cluster_centroid_reid_cross_mic(self):
        """跨麦克风单句余弦 ~0.47 低于单句门槛(0.52)，但收敛簇质心 ≥0.48 时整簇自动归正为 [我]。"""
        sr = 16000
        rng = np.random.default_rng(123)
        me_base = normalize_embedding(rng.normal(size=512))
        other_base = normalize_embedding(rng.normal(size=512))

        def make_cross_mic(seed_offset: int) -> np.ndarray:
            r = np.random.default_rng(1000 + seed_offset)
            ortho = r.normal(size=512)
            ortho = ortho - np.dot(ortho, me_base) * me_base
            ortho = normalize_embedding(ortho)
            return normalize_embedding(0.47 * me_base + 0.88 * ortho)

        cross_vecs = [make_cross_mic(i) for i in range(4)]

        class CrossMicDiarizer:
            def __init__(self):
                self.idx = 0

            def segment_window(self, wav):
                # 间隔 2.0s(> 同人合并阈值) 保留为 4 条独立句段，验证跨麦簇质心复核
                return [
                    {"start": 0.0, "end": 3.0, "local_speaker": 0},
                    {"start": 5.0, "end": 8.0, "local_speaker": 0},
                    {"start": 10.0, "end": 13.0, "local_speaker": 0},
                    {"start": 15.0, "end": 18.0, "local_speaker": 0},
                    {"start": 20.0, "end": 23.0, "local_speaker": 1},
                ]

            def extract_embedding(self, wav):
                i = self.idx
                self.idx += 1
                return cross_vecs[i] if i < 4 else other_base

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wav_file = root / "REC_20261225_110000.wav"
            t = np.linspace(0, 23.0, sr * 23, endpoint=False, dtype=np.float32)
            write_wav_16k(wav_file, 0.25 * np.sin(2 * np.pi * 440 * t))

            db = VoiceprintDB(root / "vp.sqlite")
            db.enroll_self([me_base])
            cfg = PipelineConfig(
                whisper_model="dummy",
                clips_dir=root / "clips",
                min_cluster_sec=3.0,
                cluster_sim_threshold=0.15,
            )
            pipe = BatchPipeline(
                cfg,
                db,
                diarizer=CrossMicDiarizer(),
                vad_fn=lambda w, *_: [(0, w.size)],
                asr_fn=lambda w, c: "跨麦复核测试",
            )
            out = pipe.process_files([wav_file])
            me_turns = [t for t in out.turns if t.is_self]
            other_turns = [t for t in out.turns if not t.is_self]
            self.assertEqual(len(me_turns), 4)
            self.assertEqual(len(other_turns), 1)


class TestSenseVoiceIntegration(unittest.TestCase):
    def test_model_ready_detects_sensevoice_onnx_layout(self):
        import model_fetch
        import transcribe_sensevoice as sv

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sensevoice-small"
            sub = root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
            sub.mkdir(parents=True)
            self.assertFalse(model_fetch.model_ready(root))
            self.assertFalse(sv.sensevoice_ready(root))

            (sub / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
            (sub / "model.int8.onnx").write_bytes(b"0" * (2 << 20))
            self.assertTrue(model_fetch.model_ready(root))
            # sensevoice_ready 体积门限为 50MB，挡住截断包
            self.assertFalse(sv.sensevoice_ready(root))

        self.assertEqual(sv._TAG_RE.sub("", "<|zh|><|NEUTRAL|><|Speech|>你好世界").strip(), "你好世界")


if __name__ == "__main__":
    unittest.main()
