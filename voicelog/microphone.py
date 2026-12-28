#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[INPUT]: 依赖 sounddevice(PortAudio 采集)；macOS 上经 ctypes 直读 CoreAudio 的设备属性，经 AVFoundation 查询麦克风授权
[OUTPUT]: 对外提供 MicLost、Microphone、ask_permission / permission_denied
[POS]: 实时引擎的麦克风：开哪一支、断了怎么发现、系统换了麦要不要跟过去。只交出带时刻的声音块，不懂内容。
[PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
"""
from __future__ import annotations

import contextlib
import ctypes
import functools
import struct
import sys
import time
from typing import Any, Callable

import numpy as np
import sounddevice as sd

from capture import BLOCK
from diarize.audio_io import SR


class MicLost(Exception):
    """这一路声音不能再用，需要重新打开麦克风。"""


# ---------------- CoreAudio 属性：只读，不开流，不会触发授权弹窗 ----------------
_SYSTEM_OBJECT = 1
_BLUETOOTH = ("blue", "blea")


class _Address(ctypes.Structure):
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("element", ctypes.c_uint32)]


@functools.lru_cache(maxsize=1)
def _core_audio() -> Any:
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    except OSError:
        return None
    address, u32 = ctypes.POINTER(_Address), ctypes.c_uint32
    lib.AudioObjectGetPropertyDataSize.argtypes = [u32, address, u32, ctypes.c_void_p, ctypes.POINTER(u32)]
    lib.AudioObjectGetPropertyData.argtypes = [
        u32, address, u32, ctypes.c_void_p, ctypes.POINTER(u32), ctypes.c_void_p]
    return lib


def _read(obj: int, selector: str) -> tuple[int, ...]:
    """读一个整数或整数数组类型的属性；读不到返回空元组。"""
    lib = _core_audio()
    if lib is None:
        return ()
    fourcc = struct.unpack(">I", selector.encode())[0]
    address = _Address(fourcc, struct.unpack(">I", b"glob")[0], 0)
    size = ctypes.c_uint32(0)
    if lib.AudioObjectGetPropertyDataSize(obj, ctypes.byref(address), 0, None, ctypes.byref(size)):
        return ()
    values = (ctypes.c_uint32 * (size.value // 4))()
    if lib.AudioObjectGetPropertyData(obj, ctypes.byref(address), 0, None, ctypes.byref(size), values):
        return ()
    return tuple(values)


def default_input() -> int:
    """系统当前默认输入设备的编号；没有或读不到时为 0。"""
    return (_read(_SYSTEM_OBJECT, "dIn ") or (0,))[0]


def all_devices() -> frozenset[int]:
    return frozenset(_read(_SYSTEM_OBJECT, "dev#"))


def is_bluetooth(device: int) -> bool:
    kind = _read(device, "tran")
    return bool(kind) and struct.pack(">I", kind[0]).decode("latin-1") in _BLUETOOTH


# ---------------- 设备表 ----------------
def _refresh_devices() -> None:
    """PortAudio 只在初始化时读一次设备表，不重来一遍就看不到后来插上的麦克风。"""
    with contextlib.suppress(sd.PortAudioError):
        sd._terminate()
    sd._initialize()


def _find(wanted: Any) -> int | None:
    """配置里的 input_device(编号，或名字里的一段) → 设备编号；没指定或没插着时返回 None，即系统默认。"""
    if wanted is None or str(wanted).strip() == "":
        return None
    with contextlib.suppress(TypeError, ValueError):
        return int(wanted)
    name = str(wanted).strip().lower()
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and name in d["name"].lower():
            return i
    return None


class Microphone:
    """打开一路 16kHz 单声道输入，用 with 使用。on_block(时刻, 声音块) 在音频线程里被调用，要尽快返回。"""

    def __init__(self, wanted: Any, on_block: Callable[[float, np.ndarray], None], stall_sec: float = 5.0):
        self._wanted = wanted
        self._on_block = on_block
        self._stall = stall_sec
        self._stream: Any = None

    def __enter__(self) -> Microphone:
        _refresh_devices()
        index = _find(self._wanted)
        self._on_default = index is None
        self.missing = str(self._wanted or "").strip() if self._on_default else ""    # 指定了却没插着的那支
        self._using, self._declined, self._devices = default_input(), 0, all_devices()
        self.heard_at = self.sound_at = time.monotonic()      # 最近一次收到声音块、最近一次收到非纯零声音
        self.delivering = False                               # 真的有声音块送来，才算在听
        self._stream = sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=BLOCK,
                                      device=index, callback=self._callback)
        try:
            self._stream.start()
        except BaseException:
            self._stream.close()
            raise
        return self

    def __exit__(self, *_: Any) -> None:
        self.delivering = False
        self._stream.stop()
        self._stream.close()

    def _callback(self, indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        self.heard_at, self.delivering = time.monotonic(), True
        block = indata[:, 0].copy()             # 取单声道；PortAudio 返回后会复用这块缓冲
        if block.any():
            self.sound_at = self.heard_at
        self._on_block(time.time(), block)

    def check(self) -> None:
        """每隔一两秒调用一次。麦克风断了、或者该换到另一支时抛 MicLost。
        掉线时 CoreAudio 只是不再送声音，不报错，所以靠多久没收到声音块来判断。"""
        if time.monotonic() - self.heard_at > self._stall:
            raise MicLost(f"麦克风已 {self._stall:.0f} 秒没有送来声音")
        if not self._on_default:
            return
        if self.missing and all_devices() != self._devices:
            raise MicLost(f"设备有变化，重新寻找「{self.missing}」")
        now = default_input()
        if now and now not in (self._using, self._declined):
            # 戴上蓝牙耳机，系统会自动把它设成默认麦克风；跟过去会让耳机里的音乐变成通话音质，所以不跟
            if is_bluetooth(now):
                self._declined = now
            else:
                raise MicLost("系统默认麦克风换了一支")


# ---------------- 麦克风授权 ----------------
def ask_permission() -> None:
    """主动申请麦克风权限。没有权限时 CoreAudio 对本应用隐藏全部输入设备，PortAudio 走不到会弹授权窗的那一步。"""
    try:
        import AVFoundation as av

        if av.AVCaptureDevice.authorizationStatusForMediaType_(av.AVMediaTypeAudio) == 0:      # 0 = 还没问过
            av.AVCaptureDevice.requestAccessForMediaType_completionHandler_(av.AVMediaTypeAudio, lambda granted: None)
    except Exception:       # 没有 AVFoundation 的平台不需要申请
        pass


def permission_denied() -> bool:
    try:
        import AVFoundation as av

        return av.AVCaptureDevice.authorizationStatusForMediaType_(av.AVMediaTypeAudio) in (1, 2)   # 受限、已拒绝
    except Exception:
        return False
