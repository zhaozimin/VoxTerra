#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 silero_vad(人声检测)、numpy；依赖 microphone 采集、capture 切句、speaker 判定本人、asr 识别、text_polish 清洗、
         diarize 的 rms_dbfs 与离线声纹库；设置来自 settings.Settings，落笔交给 day_note.LiveNotebook，计数交给调用方
[OUTPUT]: 对外提供 Recorder
[POS]: 实时引擎的录音线程：听 → 切句 → 时长、响度、声纹三道门 → 识别 → 写进当天笔记。注册本人声音也借它的麦克风。
       声音只在内存里流转，识别完即丢弃。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable

import numpy as np
from silero_vad import VADIterator, load_silero_vad

import asr
import i18n
from capture import Sentence, SentenceCutter
from day_note import LiveNotebook
from diarize.audio_io import SR, rms_dbfs
from microphone import MicLost, Microphone
from settings import Settings
from speaker import SpeakerGate
from text_polish import clean_transcript

log = logging.getLogger("voicelog")

_SILENT_MIC_SEC = 60.0          # 真麦克风总有底噪；这么久全是纯零，多半是麦克风端静音了或没有权限
_RETRY_SEC = 3.0
_LEAST_ENROLL_SEC = 8.0         # 注册时有效朗读少于此，声纹靠不住，宁可请用户重来


class Recorder(threading.Thread):
    def __init__(self, settings: Settings, state: dict[str, Any], notebook: LiveNotebook,
                 model: Callable[[], str], count: Callable[[float, bool], None]):
        """model() 给出正在用的识别模型；count(时刻, 记下了吗) 在每句话记下或滤掉时调用。"""
        super().__init__(daemon=True, name="recorder")
        self.settings, self.state, self._notebook = settings, state, notebook
        self._model, self._count = model, count
        self._queue: queue.Queue[tuple[float, np.ndarray]] = queue.Queue()
        self._leave = threading.Event()
        self._mic: Microphone | None = None
        self.muted = False

        self._vad = load_silero_vad()
        self._tuning: tuple[Any, ...] = ()
        self._cutter: SentenceCutter
        self.speaker = SpeakerGate(settings.speaker_profile, settings.params.speaker_threshold)
        self.speaker_on = settings.speaker_gate
        state.update(err="", mic_missing="", last="", last_score=None, asr_error="", sink="vault",
                     enrolled=self.speaker.enrolled, enrolling=False, enroll_result="", enroll_error="",
                     enroll_progress=0.0, enroll_voiced=0.0, enroll_elapsed=0, enroll_quality=None)
        self.retune()

        self._enroll_lock = threading.Lock()
        self._enroll_turn = 0                                   # 第几次注册；取消或重来都换号，旧的一轮随即作废
        self._reading: list[np.ndarray] | None = None           # 正在注册：声音进这里，不进日志

    # ---------------- 界面要知道的 ----------------
    @property
    def live(self) -> bool:
        """麦克风真的在送声音来。"""
        mic = self._mic
        return mic is not None and mic.delivering and time.monotonic() - mic.heard_at < 3.0

    @property
    def mic_silent(self) -> bool:
        mic = self._mic
        return mic is not None and mic.delivering and time.monotonic() - mic.sound_at > _SILENT_MIC_SEC

    @property
    def backlog_sec(self) -> float:
        """说完了还没来得及识别的声音有多长。"""
        return self._queue.qsize() * 0.032

    def retune(self) -> None:
        """设置有变化时调用：切句参数在下一块声音生效，换麦克风会重开一次输入流。"""
        s, p = self.settings, self.settings.params
        self.speaker.threshold = p.speaker_threshold
        self.speaker_on = s.speaker_gate
        self._wanted = (p.vad_threshold, p.min_silence_ms, p.max_utterance_sec, s.input_device)

    def close(self, timeout: float) -> bool:
        """关掉麦克风，把已经听到的识别完、写完。返回是否在时限内做完。"""
        self._leave.set()
        self.join(timeout)
        return not self.is_alive()

    # ---------------- 听 ----------------
    def run(self) -> None:
        self._rebuild_cutter()
        while not self._leave.is_set():
            pause = 0.0
            try:
                with Microphone(self.settings.input_device, self._on_block, self.settings.stall_sec) as mic:
                    self._mic = mic
                    self.state.update(err="", mic_missing=mic.missing)
                    self._listen(mic)
            except MicLost as e:
                log.warning("%s，重新打开麦克风", e)
            except Exception as e:
                trouble = f"{type(e).__name__}: {e}"
                if trouble != self.state["err"]:        # 每三秒重试一次，同样的原因只记一回
                    log.exception("麦克风打不开或中途出错")
                self.state["err"] = trouble
                pause = _RETRY_SEC
            self._mic = None
            self._finish_queue()
            self._leave.wait(pause)

    def _on_block(self, when: float, block: np.ndarray) -> None:
        """音频线程。"""
        reading = self._reading                 # 先取到手里：别的线程随时会把它置空
        if reading is not None:
            reading.append(block)
        elif not self.muted:
            self._queue.put((when, block))

    def _listen(self, mic: Microphone) -> None:
        checked = time.monotonic()
        while not self._leave.is_set():
            if self._wanted != self._tuning:
                changed_mic = self._wanted[-1] != self._tuning[-1]
                self._finish_queue()
                self._rebuild_cutter()
                if changed_mic:
                    raise MicLost("换了指定的麦克风")
            try:
                when, block = self._queue.get(timeout=1.0)
            except queue.Empty:
                self._take_down(self._cutter.flush() if self._cutter.speaking else [])     # 暂停了或正在注册：半句也算一句
            else:
                self._take_down(self._cutter.push(when, block))
            if time.monotonic() - checked >= 2.0:
                checked = time.monotonic()
                mic.check()

    def _rebuild_cutter(self) -> None:
        threshold, silence_ms, max_sec, _ = self._tuning = self._wanted
        vad = VADIterator(self._vad, threshold=threshold, sampling_rate=SR,
                          min_silence_duration_ms=silence_ms, speech_pad_ms=100)
        self._cutter = SentenceCutter(vad, max_sec)

    def _finish_queue(self) -> None:
        """声音流到此为止：队列里剩下的听完，没说完的半句也交出去。"""
        while True:
            try:
                when, block = self._queue.get_nowait()
            except queue.Empty:
                break
            self._take_down(self._cutter.push(when, block))
        self._take_down(self._cutter.flush())

    # ---------------- 一句话：三道门 → 识别 → 落笔 ----------------
    def _take_down(self, sentences: list[Sentence]) -> None:
        for s in sentences:
            if asr.model_missing(self._model()):        # 模型还没下载，界面会提示去下
                continue
            try:
                text = self._recognise(s.wav) if self._accept(s) else None
                if text:
                    self.state["sink"] = self._notebook.write(self.settings.at(s.start), text)
                    self.state["last"] = text
                if text != "":                          # 空串是识别成了空白或套话，既不算记下也不算滤掉
                    self._count(s.start, bool(text))
            except Exception:                           # 一句话出错不能连累后面的
                log.exception("这句话没能记下")

    def _accept(self, s: Sentence) -> bool:
        """便宜的先查：太短是杂音，太轻是远处的外放，声音不像本人是旁人。"""
        p = self.settings.params
        if s.speech_sec * 1000 < p.min_speech_ms:
            return False
        if self.settings.energy_gate and rms_dbfs(s.wav) < p.min_rms_dbfs:
            return False
        if self.speaker_on and self.speaker.enrolled and s.speech_sec >= p.speaker_min_verify_sec:
            accepted, score = self.speaker.verify(s.wav)
            self.state["last_score"] = round(score, 3)
            return accepted
        return True

    def _recognise(self, wav: np.ndarray) -> str:
        """识别并清洗；没有内容返回空串。出错重试一次，仍不行就抛出，界面据 asr_error 提示。"""
        s = self.settings
        prompt = asr.build_prompt(s.prompt, s.terms)
        for attempt in (1, 2):
            try:
                raw = asr.transcribe(wav, self._model(), i18n.whisper_lang(), prompt)
                break
            except Exception as e:
                if attempt == 2:
                    self.state["asr_error"] = f"{type(e).__name__}: {e}"
                    raise
        self.state["asr_error"] = ""
        return clean_transcript(raw, s.rules, s.terms, s.drop_phrases)

    # ---------------- 注册本人声音 ----------------
    def enroll(self) -> None:
        """开始朗读注册：只数真正在朗读的时间，听够 enroll_voiced_sec 秒为止，中途发呆不影响。再次调用即重来。"""
        with self._enroll_lock:
            self._enroll_turn += 1
            turn, reading = self._enroll_turn, []
            self._reading = reading
            self.state.update(enrolling=True, enroll_voiced=0.0, enroll_progress=0.0, enroll_elapsed=0,
                              enroll_quality=None, enroll_result="", enroll_error="")
        threading.Thread(target=self._enroll, args=(turn, reading), daemon=True, name="enroll").start()

    def cancel_enroll(self) -> None:
        with self._enroll_lock:
            if self._reading is not None or self.state["enrolling"]:
                self._enroll_turn += 1
                self._reading = None
                self.state.update(enrolling=False, enroll_result="cancelled")

    def _enroll(self, turn: int, reading: list[np.ndarray]) -> None:
        error = "出错了，请重试"
        try:
            voice = self._collect_voice(turn, reading)
            if voice is None:
                return
            error = self._save_voice(voice)
        except Exception:
            log.exception("注册声音出错")
        finally:
            with self._enroll_lock:
                if self._enroll_turn == turn:
                    self._reading = None
                    self.state.update(enrolling=False, enroll_result="fail" if error else "ok", enroll_error=error,
                                      enroll_quality=self.speaker.last_quality, enrolled=self.speaker.enrolled)

    def _collect_voice(self, turn: int, reading: list[np.ndarray]) -> np.ndarray | None:
        """等到朗读够长或超时，返回其中有声的部分；这一轮被取消时返回 None。"""
        s = self.settings
        voiced: list[np.ndarray] = []
        seen, sec, began = 0, 0.0, time.monotonic()
        while sec < s.enroll_voiced_sec and time.monotonic() - began < s.enroll_max_sec:
            time.sleep(0.2)
            fresh = reading[seen:]
            seen += len(fresh)
            loud = [b for b in fresh if rms_dbfs(b) > s.enroll_floor_dbfs]
            voiced += loud
            sec += sum(b.size for b in loud) / SR
            with self._enroll_lock:
                if self._enroll_turn != turn:
                    return None
                self.state.update(enroll_voiced=round(sec, 1), enroll_progress=min(1.0, sec / s.enroll_voiced_sec),
                                  enroll_elapsed=round(time.monotonic() - began))
        with self._enroll_lock:
            if self._enroll_turn != turn:
                return None
            self._reading = None                        # 听够了，日志立刻恢复，不等声纹算完
        return np.concatenate(voiced) if voiced else np.zeros(0, np.float32)

    def _save_voice(self, voice: np.ndarray) -> str:
        """存成实时门控用的声纹，再同步给离线转写。返回失败原因，成功为空。"""
        if voice.size < min(_LEAST_ENROLL_SEC, self.settings.enroll_voiced_sec) * SR:
            return "没有听到足够的朗读声，请靠近麦克风再试"
        if not self.speaker.enroll(voice):
            log.error("声纹没能存下：%s", self.speaker.last_err)
            return "声纹模型没能加载，请检查网络后重试"
        try:
            from diarize.models import diarize_models_ready
            from diarize.speaker_model import SherpaDiarizer, voice_windows
            from diarize.voiceprint_db import DEFAULT_MODEL_TAG, VoiceprintDB

            if diarize_models_ready():
                prints = voice_windows(voice, SherpaDiarizer())
                if prints:
                    VoiceprintDB().enroll_self(prints, model_tag=DEFAULT_MODEL_TAG)
        except Exception:                               # 离线那份只是顺带，没存成不影响实时门控
            log.exception("声纹没能同步给离线转写")
        return ""
