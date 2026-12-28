#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 sqlite3/time/uuid/pathlib、numpy、scipy.cluster.hierarchy；依赖上级 storage 的 data_dir
[OUTPUT]: 对外提供 VoiceprintDB、ContactMatch、UnknownClusterResult、index_to_letters、cluster_unknown_embeddings
[POS]: voicelog/diarize 的本地声纹名录与未知人全局聚类引擎。
       用 SQLite 按模型空间隔离持久化「我 + 常联系人」多样本声纹质心，支持已知人优先锁定(含 Margin 保护)、
       未知人跨全天凝聚层次聚类(AHC)及熟人改名/合并增量进化。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np

_VOICELOG_DIR = str(Path(__file__).resolve().parent.parent)
if _VOICELOG_DIR not in sys.path:
    sys.path.insert(0, _VOICELOG_DIR)
from storage import data_dir  # noqa: E402

DEFAULT_MODEL_TAG = "campplus-zh-en-16k"
MAX_SAMPLES_PER_SPEAKER = 30
SELF_SPEAKER_ID = "me"
SELF_SPEAKER_NAME = "我"


@dataclass(frozen=True)
class ContactMatch:
    """已知声纹库匹配结果。"""
    matched: bool
    speaker_id: str | None = None
    name: str | None = None
    role: str | None = None
    score: float = 0.0
    runner_up_score: float = 0.0


@dataclass(frozen=True)
class UnknownClusterResult:
    """跨全天未知说话人聚类结果。"""
    cluster_ids: list[str]            # 与输入等长，如 "cluster:A" / "ambient"
    labels: dict[str, str]            # cluster_id → 展示名，如 {"cluster:A": "说话人 A"}
    durations: dict[str, float]       # cluster_id → 总有效时长(秒)
    centroids: dict[str, np.ndarray]  # cluster_id → L2 归一化质心向量


def default_voiceprint_db_path() -> Path:
    return data_dir() / "voiceprints.sqlite"


def normalize_embedding(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return arr
    return arr / norm


def index_to_letters(idx: int) -> str:
    """0→A, 1→B, ..., 25→Z, 26→AA，符合人类直觉的未知说话人编号。"""
    if idx < 0:
        return "A"
    out = []
    n = idx
    while True:
        out.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(out))


class VoiceprintDB:
    """SQLite 本地声纹名录：持久化「我 + 常联系人」多样本声纹并支持增量更新。"""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else default_voiceprint_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """一次操作一个事务：成功提交，异常回滚，用完关闭。"""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS speakers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    role TEXT NOT NULL CHECK(role IN ('self', 'contact')),
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    speaker_id TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
                    model_tag TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vector BLOB NOT NULL,
                    quality REAL NOT NULL DEFAULT 1.0,
                    source_date TEXT NOT NULL DEFAULT '',
                    clip_path TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_samples_speaker_model
                    ON samples(speaker_id, model_tag);
                """
            )

    def upsert_speaker(
        self,
        name: str,
        *,
        role: str = "contact",
        speaker_id: str | None = None,
        note: str = "",
    ) -> str:
        """创建或获取说话人记录，返回稳定 speaker_id。"""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("说话人名称不能为空")
        now = time.time()
        with self._connect() as conn:
            if role == "self":
                sid = SELF_SPEAKER_ID
                row = conn.execute("SELECT id FROM speakers WHERE id = ?", (sid,)).fetchone()
                if row:
                    conn.execute(
                        "UPDATE speakers SET name = ?, note = ?, updated_at = ? WHERE id = ?",
                        (clean_name, note, now, sid),
                    )
                    return sid
            else:
                row = conn.execute("SELECT id FROM speakers WHERE name = ?", (clean_name,)).fetchone()
                if row:
                    return str(row["id"])
                sid = speaker_id or f"contact:{uuid.uuid4().hex[:8]}"

            conn.execute(
                "INSERT INTO speakers(id, name, role, note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, clean_name, role, note, now, now),
            )
            return sid

    def add_samples(
        self,
        speaker_id: str,
        embeddings: list[np.ndarray],
        *,
        model_tag: str = DEFAULT_MODEL_TAG,
        qualities: list[float] | None = None,
        source_date: str = "",
        clip_paths: list[str] | None = None,
    ) -> int:
        """向指定说话人追加声纹样本，并按质量上限裁剪到 MAX_SAMPLES_PER_SPEAKER 防无限膨胀。"""
        if not embeddings:
            return 0
        now = time.time()
        added = 0
        with self._connect() as conn:
            for i, raw_vec in enumerate(embeddings):
                vec = normalize_embedding(raw_vec)
                if vec.size == 0 or float(np.linalg.norm(vec)) <= 1e-6:
                    continue
                q = float(qualities[i]) if qualities and i < len(qualities) else 1.0
                cp = str(clip_paths[i]) if clip_paths and i < len(clip_paths) else ""
                conn.execute(
                    """
                    INSERT INTO samples(speaker_id, model_tag, dim, vector, quality, source_date, clip_path, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (speaker_id, model_tag, int(vec.size), vec.astype("<f4").tobytes(), q, source_date, cp, now),
                )
                added += 1
            conn.execute("UPDATE speakers SET updated_at = ? WHERE id = ?", (now, speaker_id))
            # 超出上限时保留最高质量 + 最新的样本
            rows = conn.execute(
                """
                SELECT id FROM samples
                WHERE speaker_id = ? AND model_tag = ?
                ORDER BY quality DESC, created_at DESC
                """,
                (speaker_id, model_tag),
            ).fetchall()
            if len(rows) > MAX_SAMPLES_PER_SPEAKER:
                drop_ids = [r["id"] for r in rows[MAX_SAMPLES_PER_SPEAKER:]]
                conn.executemany("DELETE FROM samples WHERE id = ?", [(i,) for i in drop_ids])
        return added

    def enroll_self(
        self,
        embeddings: list[np.ndarray],
        *,
        name: str = SELF_SPEAKER_NAME,
        model_tag: str = DEFAULT_MODEL_TAG,
        source_date: str = "",
    ) -> str:
        """注册或增量更新机主「我」的声纹样本。"""
        sid = self.upsert_speaker(name, role="self", speaker_id=SELF_SPEAKER_ID)
        self.add_samples(sid, embeddings, model_tag=model_tag, source_date=source_date)
        return sid

    def rename_speaker(self, speaker_id: str, new_name: str) -> str:
        """改名，返回改名后的 id。改成名录里另一位熟人的名字，等于说两份是同一个人：声纹并过去，返回那一位的 id。"""
        clean = new_name.strip()
        if not clean:
            raise ValueError("新名称不能为空")
        with self._connect() as conn:
            names = {str(r["id"]): str(r["name"]) for r in conn.execute("SELECT id, name FROM speakers")}
            if speaker_id not in names:
                raise KeyError("名录里已经没有这个人了")
            namesake = next((sid for sid, name in names.items() if name == clean and sid != speaker_id), None)
            if namesake is None:
                conn.execute("UPDATE speakers SET name = ?, updated_at = ? WHERE id = ?", (clean, time.time(), speaker_id))
                return speaker_id
        if SELF_SPEAKER_ID in (speaker_id, namesake):   # 本人与别人的声纹混在一起，之后谁都认不准
            raise ValueError(f"「{clean}」已经是名录里另一个人的名字，请换一个")
        self.merge_speakers(speaker_id, namesake)
        return namesake

    def merge_speakers(self, from_speaker_id: str, into_speaker_id: str) -> None:
        """把重复建档的联系人样本合并到目标联系人下并删除旧档案。"""
        if from_speaker_id == into_speaker_id:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE samples SET speaker_id = ? WHERE speaker_id = ?",
                (into_speaker_id, from_speaker_id),
            )
            conn.execute("DELETE FROM speakers WHERE id = ?", (from_speaker_id,))
            conn.execute("UPDATE speakers SET updated_at = ? WHERE id = ?", (time.time(), into_speaker_id))

    def delete_speaker(self, speaker_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM speakers WHERE id = ?", (speaker_id,))

    def list_speakers(self, model_tag: str | None = None) -> list[dict]:
        """列出全部已注册说话人及样本数。"""
        with self._connect() as conn:
            if model_tag:
                rows = conn.execute(
                    """
                    SELECT s.id, s.name, s.role, s.note, s.updated_at,
                           COUNT(p.id) AS sample_count
                    FROM speakers s
                    LEFT JOIN samples p ON p.speaker_id = s.id AND p.model_tag = ?
                    GROUP BY s.id
                    ORDER BY CASE WHEN s.role = 'self' THEN 0 ELSE 1 END, s.updated_at DESC
                    """,
                    (model_tag,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT s.id, s.name, s.role, s.note, s.updated_at,
                           COUNT(p.id) AS sample_count
                    FROM speakers s
                    LEFT JOIN samples p ON p.speaker_id = s.id
                    GROUP BY s.id
                    ORDER BY CASE WHEN s.role = 'self' THEN 0 ELSE 1 END, s.updated_at DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def load_profiles(self, model_tag: str = DEFAULT_MODEL_TAG) -> list[dict]:
        """加载指定模型空间下每个说话人的质心向量与样本矩阵，供高速批量匹配。"""
        with self._connect() as conn:
            speakers = conn.execute("SELECT id, name, role FROM speakers").fetchall()
            profiles = []
            for sp in speakers:
                rows = conn.execute(
                    "SELECT dim, vector FROM samples WHERE speaker_id = ? AND model_tag = ?",
                    (sp["id"], model_tag),
                ).fetchall()
                if not rows:
                    continue
                vecs = [
                    normalize_embedding(np.frombuffer(r["vector"], dtype="<f4", count=r["dim"]))
                    for r in rows
                ]
                mat = np.stack(vecs, axis=0)
                centroid = normalize_embedding(mat.mean(axis=0))
                profiles.append(
                    {
                        "id": str(sp["id"]),
                        "name": str(sp["name"]),
                        "role": str(sp["role"]),
                        "centroid": centroid,
                        "matrix": mat,
                    }
                )
            return profiles

    def identify(
        self,
        embedding: np.ndarray,
        *,
        model_tag: str = DEFAULT_MODEL_TAG,
        threshold: float = 0.60,
        self_threshold: float | None = None,
        margin: float = 0.07,
        profiles: list[dict] | None = None,
    ) -> ContactMatch:
        """将单条声纹与已知声纹名录比对；需同时满足绝对阈值与领先第二名的 Margin 才锁定。"""
        profs = profiles if profiles is not None else self.load_profiles(model_tag=model_tag)
        if not profs:
            return ContactMatch(matched=False)
        q = normalize_embedding(embedding)
        if q.size == 0 or float(np.linalg.norm(q)) <= 1e-6:
            return ContactMatch(matched=False)

        scored: list[tuple[float, dict]] = []
        for p in profs:
            if p["centroid"].size != q.size:
                continue
            c_sim = float(p["centroid"] @ q)
            max_sim = float(np.max(p["matrix"] @ q))
            # 多样本融合评分：兼顾全局质心稳定性与特定场景(近场/远场)高相似度
            score = (0.70 * c_sim + 0.30 * max_sim) if p["matrix"].shape[0] >= 2 else c_sim
            scored.append((score, p))

        if not scored:
            return ContactMatch(matched=False)
        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_prof = scored[0]
        second_score = scored[1][0] if len(scored) >= 2 else -1.0

        req_thresh = self_threshold if (self_threshold is not None and best_prof["role"] == "self") else threshold
        ok_thresh = best_score >= req_thresh
        ok_margin = (len(scored) == 1) or ((best_score - second_score) >= margin)

        if ok_thresh and ok_margin:
            return ContactMatch(
                matched=True,
                speaker_id=best_prof["id"],
                name=best_prof["name"],
                role=best_prof["role"],
                score=round(best_score, 4),
                runner_up_score=round(max(0.0, second_score), 4),
            )
        return ContactMatch(
            matched=False,
            speaker_id=best_prof["id"],
            name=best_prof["name"],
            role=best_prof["role"],
            score=round(best_score, 4),
            runner_up_score=round(max(0.0, second_score), 4),
        )


def cluster_unknown_embeddings(
    embeddings: list[np.ndarray],
    durations: list[float],
    *,
    sim_threshold: float = 0.48,
    min_cluster_sec: float = 15.0,
) -> UnknownClusterResult:
    """对当天全部未命中熟人的语音段做跨文件凝聚层次聚类(AHC, cosine average linkage)。
    按总发言时长降序赋予「说话人 A / B / C...」；零散低于 min_cluster_sec 的路人声归入「环境人声」。"""
    n = len(embeddings)
    if n == 0:
        return UnknownClusterResult(cluster_ids=[], labels={}, durations={}, centroids={})

    mat = np.stack([normalize_embedding(e) for e in embeddings], axis=0)
    if n == 1:
        raw_groups = [1]
    else:
        from scipy.cluster.hierarchy import fcluster, linkage
        from scipy.spatial.distance import squareform

        sim_mat = np.clip(mat @ mat.T, -1.0, 1.0)
        dist_mat = np.clip(1.0 - sim_mat, 0.0, 2.0)
        np.fill_diagonal(dist_mat, 0.0)
        condensed = squareform(dist_mat, checks=False)
        z = linkage(condensed, method="average")
        dist_thresh = max(0.05, min(1.5, 1.0 - sim_threshold))
        raw_groups = fcluster(z, t=dist_thresh, criterion="distance").tolist()

    # 汇总每个原始簇的总时长与成员索引
    group_indices: dict[int, list[int]] = {}
    group_dur: dict[int, float] = {}
    for idx, gid in enumerate(raw_groups):
        group_indices.setdefault(gid, []).append(idx)
        group_dur[gid] = group_dur.get(gid, 0.0) + max(0.0, float(durations[idx]))

    # 按总发言时长降序排，长发言者优先拿到 A/B/C
    ordered_gids = sorted(group_indices.keys(), key=lambda g: group_dur[g], reverse=True)

    gid_to_cid: dict[int, str] = {}
    labels: dict[str, str] = {}
    cid_durations: dict[str, float] = {}
    centroids: dict[str, np.ndarray] = {}

    letter_idx = 0
    ambient_indices: list[int] = []
    ambient_dur = 0.0

    for gid in ordered_gids:
        dur = group_dur[gid]
        idxs = group_indices[gid]
        if dur < min_cluster_sec:
            gid_to_cid[gid] = "ambient"
            ambient_indices.extend(idxs)
            ambient_dur += dur
            continue
        code = index_to_letters(letter_idx)
        letter_idx += 1
        cid = f"cluster:{code}"
        gid_to_cid[gid] = cid
        labels[cid] = f"说话人 {code}"
        cid_durations[cid] = round(dur, 2)
        centroids[cid] = normalize_embedding(mat[idxs].mean(axis=0))

    if ambient_indices:
        labels["ambient"] = "环境人声"
        cid_durations["ambient"] = round(ambient_dur, 2)
        centroids["ambient"] = normalize_embedding(mat[ambient_indices].mean(axis=0))

    cluster_ids = [gid_to_cid[gid] for gid in raw_groups]
    return UnknownClusterResult(
        cluster_ids=cluster_ids,
        labels=labels,
        durations=cid_durations,
        centroids=centroids,
    )
