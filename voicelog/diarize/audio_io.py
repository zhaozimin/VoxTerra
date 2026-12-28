#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖标准库 hashlib/wave/pathlib/dataclasses、numpy；依赖 av(PyAV，自带 FFmpeg 解码库，用户无需另装)
[OUTPUT]: 对外提供 SR、AudioUnreadable、DecodeReport、decode_blocks / iter_audio_windows / iter_spans / quietest_moment、
          write_wav_16k / rms_dbfs / fast_file_fingerprint
[POS]: voicelog/diarize 的音频读写口。所有读取都走 decode_blocks 这一条从头顺序解码的路，
       分窗(切说话人)与取段(转写、试听)因此共用同一条时间轴；坏掉的数据包以等长静音补位，后面的时间不错位。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import hashlib
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np

SR = 16000
_BLOCK_SEC = 10.0           # 每次交出约 10 秒，内存占用与文件长短无关
_GAP_SEC = 0.10             # 时间戳比已解出的内容超前这么多，说明中间有内容丢了
_UNKNOWN_DURATION_GAP = 600.0


class AudioUnreadable(Exception):
    """文件里没有音轨，或完全解不出声音。"""


@dataclass
class DecodeReport:
    """一次解码的完整度，决定原始录音能不能放心删除。"""
    duration_sec: float = 0.0       # 文件头写明的时长；没写、或只是按文件大小估出来的，记 0
    decoded_sec: float = 0.0        # 实际解到的位置
    bad_packets: int = 0            # 损坏跳过的数据包
    filled_sec: float = 0.0         # 用静音补上的时长
    cut_short: str = ""             # 中途无法继续读取的原因

    @property
    def problem(self) -> str:
        """有内容没解出来时给一句说明；完好时为空。"""
        if self.cut_short:
            return f"只读到 {self.decoded_sec / 60:.1f} 分钟处，后面无法读取"
        missing = self.duration_sec - self.decoded_sec
        if missing > max(5.0, 0.01 * self.duration_sec):
            return f"时长 {self.duration_sec / 60:.1f} 分钟，只解出 {self.decoded_sec / 60:.1f} 分钟"
        if self.bad_packets >= 3 or self.filled_sec >= 0.5:     # 拼接处、结尾偶有一两个残包，不算损坏
            return f"有 {self.bad_packets} 处数据损坏，缺 {self.filled_sec:.1f} 秒"
        return ""


def _states_duration(path: Path | str, fmt: str) -> bool:
    """裸 AAC、没有 Xing/VBRI 头的 MP3，时长是解码库按文件大小估的，不能用来判断内容缺没缺。"""
    if fmt == "mp3":
        with open(path, "rb") as f:
            head = f.read(1 << 16)
        return any(tag in head for tag in (b"Xing", b"Info", b"VBRI"))
    return fmt != "aac"


def decode_blocks(path: Path | str, report: DecodeReport | None = None, sr: int = SR) -> Iterator[np.ndarray]:
    """从头顺序解码 MP4/MP3/M4A/WAV 等，逐块交出首尾相接的 16kHz 单声道 float32；第 n 个采样就是录音的第 n/sr 秒。"""
    import av

    rep = report if report is not None else DecodeReport()
    pending: list[np.ndarray] = []
    held = 0                                            # pending 里的采样数
    emitted = 0                                         # 已放进时间轴的采样总数

    def put(arr: np.ndarray) -> None:
        nonlocal held, emitted
        if arr.size:
            pending.append(arr)
            held += arr.size
            emitted += arr.size

    def drain(resampler: "av.AudioResampler", frame: "av.AudioFrame | None") -> None:
        for out in resampler.resample(frame):
            put(out.to_ndarray().reshape(-1).astype(np.float32, copy=False))

    try:
        container = av.open(str(path))
    except (av.error.FFmpegError, OSError) as e:
        raise AudioUnreadable("文件打不开：可能没有录完整、没有拷贝完整，或者不是音频") from e
    with container:
        if not container.streams.audio:
            raise AudioUnreadable("文件里没有音轨")
        stream = container.streams.audio[0]
        origin = float(stream.start_time * stream.time_base) if stream.start_time is not None else 0.0
        if _states_duration(path, container.format.name):
            if stream.duration:
                rep.duration_sec = float(stream.duration * stream.time_base)
            elif container.duration:
                rep.duration_sec = container.duration / av.time_base

        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
        fed = 0.0                                       # 已送进时间轴的秒数(含补的静音)
        packets = container.demux(stream)
        while True:
            try:
                packet = next(packets, None)
            except av.error.FFmpegError as e:
                rep.cut_short = e.strerror or type(e).__name__
                break
            if packet is None:
                break
            try:
                frames = packet.decode()
            except av.error.FFmpegError:
                rep.bad_packets += 1
                continue
            for frame in frames:
                if frame.pts is not None and frame.time_base:
                    gap = float(frame.pts * frame.time_base) - origin - fed
                    limit = rep.duration_sec - fed if rep.duration_sec else _UNKNOWN_DURATION_GAP
                    if _GAP_SEC < gap <= limit:         # 超出总时长的时间戳是坏的，不理会
                        drain(resampler, None)
                        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
                        fed += gap
                        rep.filled_sec += gap
                        lack = round(fed * sr) - emitted
                        while lack > 0:                 # 长空档也分块补，不一次占满内存
                            put(np.zeros(min(lack, sr * 10), dtype=np.float32))
                            lack = round(fed * sr) - emitted
                            yield np.concatenate(pending)
                            pending.clear()
                            held = 0
                try:
                    drain(resampler, frame)
                except ValueError:                      # 中途换了采样率或声道数(拼接而成的文件)：换一个重采样器接着来
                    drain(resampler, None)
                    resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
                    drain(resampler, frame)
                fed += frame.samples / frame.sample_rate
                if held >= sr * _BLOCK_SEC:
                    yield np.concatenate(pending)
                    pending.clear()
                    held = 0
        drain(resampler, None)
    rep.decoded_sec = emitted / sr
    if not emitted:
        raise AudioUnreadable("一段声音也没解出来，文件可能已损坏")
    if pending:
        yield np.concatenate(pending)


def quietest_moment(wav: np.ndarray) -> int:
    """这段波形里最安静的 0.3 秒的中点(采样序号)。在那里切开，最不容易把一个字切成两半。"""
    hop, width = SR // 100, 30
    frames = wav.size // hop
    if frames <= width:
        return wav.size // 2
    power = np.square(wav[:frames * hop], dtype=np.float64).reshape(frames, hop).sum(axis=1)
    return (int(np.argmin(np.convolve(power, np.ones(width), mode="valid"))) + width // 2) * hop


def iter_audio_windows(
    path: Path | str, *, window_sec: float = 1800.0, report: DecodeReport | None = None
) -> Iterator[tuple[int, float, np.ndarray]]:
    """把录音切成首尾相接、互不重叠的窗，逐个产出 (序号, 起始秒, 波形)。
    每窗不超过 window_sec，在窗尾 10 秒内最安静处切开：不切断句子，也没有一句话被两窗各认一次的问题。"""
    size = int(window_sec * SR)
    tail = min(size // 2, 10 * SR)
    parts: list[np.ndarray] = []
    have = index = start = 0
    for block in decode_blocks(path, report):
        parts.append(block)
        have += block.size
        while have >= size:
            buf = np.concatenate(parts)
            cut = size - tail + quietest_moment(buf[size - tail:size])
            yield index, start / SR, buf[:cut].copy()
            index, start = index + 1, start + cut
            parts, have = [buf[cut:].copy()], buf.size - cut
    if have:
        yield index, start / SR, np.concatenate(parts)


def iter_spans(path: Path | str, spans: list[tuple[float, float]]) -> Iterator[np.ndarray]:
    """依次取出各个时间段(秒)的波形；spans 须按开始时刻排好。整个文件只顺序解一遍，不为每一段跳转一次。"""
    todo = [(max(0, int(a * SR)), max(0, int(b * SR))) for a, b in spans]
    buf = np.zeros(0, dtype=np.float32)
    base = i = 0                                        # buf 第一个采样在录音里的位置；下一个要取的段
    if not todo:
        return
    for block in decode_blocks(path):
        buf = np.concatenate([buf, block]) if buf.size else block
        while todo[i][1] <= base + buf.size:
            a, b = todo[i]
            yield buf[a - base:b - base].copy()
            i += 1
            if i == len(todo):
                return
        drop = min(buf.size, max(0, todo[i][0] - base))
        buf, base = buf[drop:], base + drop
    for a, b in todo[i:]:
        yield buf[max(0, a - base):max(0, b - base)].copy()


# ---------------- 小工具 ----------------
def write_wav_16k(dest: Path, wav: np.ndarray, sr: int = SR) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(wav * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def rms_dbfs(wav: np.ndarray) -> float:
    if wav.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(wav, dtype=np.float64))))
    return float(20.0 * np.log10(max(rms, 1e-6)))


def fast_file_fingerprint(path: Path | str) -> str:
    """头、中、尾各 64KB 加字节长度的内容指纹：2GB 的文件也只需几毫秒，改名、搬家都认得。"""
    p = Path(path)
    size = p.stat().st_size
    h = hashlib.sha256(str(size).encode("ascii"))
    chunk = 65536
    with p.open("rb") as f:
        h.update(f.read(chunk))
        if size > chunk * 2:
            f.seek(size // 2)
            h.update(f.read(chunk))
        if size > chunk:
            f.seek(size - chunk)
            h.update(f.read(chunk))
    return h.hexdigest()[:16]
