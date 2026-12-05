"""音訊來源：全部統一輸出 16kHz 單聲道 float32，每塊 CHUNK 個取樣點。"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Iterator

import numpy as np

SAMPLE_RATE = 16000
CHUNK = 512  # 32ms，Silero VAD 在 16kHz 下要求的區塊大小

TAP_BIN = Path(__file__).resolve().parent.parent / "audiotap" / "SystemAudioTap"


class _Rechunker:
    """把任意長度的 float32 陣列切成固定 CHUNK 大小。"""

    def __init__(self) -> None:
        self.buf = np.zeros(0, dtype=np.float32)

    def push(self, x: np.ndarray) -> Iterator[np.ndarray]:
        self.buf = np.concatenate([self.buf, x.astype(np.float32, copy=False)])
        while len(self.buf) >= CHUNK:
            yield self.buf[:CHUNK]
            self.buf = self.buf[CHUNK:]


class SystemTapSource:
    """透過 Core Audio Process Tap 擷取系統輸出（耳機/喇叭正在播的聲音）。"""

    def __init__(self) -> None:
        if not TAP_BIN.exists():
            raise FileNotFoundError(f"找不到 {TAP_BIN}，請先執行 audiotap/build.sh")
        self.proc: subprocess.Popen | None = None

    def stream(self) -> Iterator[np.ndarray]:
        import soxr

        self.proc = subprocess.Popen(
            [str(TAP_BIN), "--exclude-pid", str(os.getpid())],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        rate = None
        for raw in self.proc.stderr:  # 第一行 "RATE 48000"
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("RATE "):
                rate = int(line.split()[1])
                break
            if line.startswith("ERROR"):
                raise RuntimeError(f"SystemAudioTap: {line}")
        if rate is None:
            raise RuntimeError("SystemAudioTap 沒有回報取樣率就結束了")

        # 背景把剩下的 stderr 讀掉，避免 pipe 塞滿
        threading.Thread(target=lambda: [None for _ in self.proc.stderr], daemon=True).start()

        resampler = soxr.ResampleStream(rate, SAMPLE_RATE, 1, dtype="float32")
        rc = _Rechunker()
        block_bytes = 4 * (rate // 50)  # ~20ms
        pending = b""
        while True:
            data = self.proc.stdout.read(block_bytes)
            if not data:
                break
            data = pending + data
            usable = len(data) - len(data) % 4
            pending = data[usable:]
            x = np.frombuffer(data[:usable], dtype=np.float32)
            yield from rc.push(resampler.resample_chunk(x))

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class DeviceSource:
    """從某個輸入裝置收音（例如 BlackHole 或麥克風），主要給測試用。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self._stop = threading.Event()

    def stream(self) -> Iterator[np.ndarray]:
        import queue

        import sounddevice as sd

        q: queue.Queue[np.ndarray] = queue.Queue()
        with sd.InputStream(device=self.name, channels=1, samplerate=SAMPLE_RATE,
                            blocksize=CHUNK, dtype="float32",
                            callback=lambda d, *_: q.put(d[:, 0].copy())):
            rc = _Rechunker()
            while not self._stop.is_set():
                yield from rc.push(q.get())

    def close(self) -> None:
        self._stop.set()


class FileSource:
    """用 ffmpeg 解碼影音檔，依實際播放速度送出（測試用）。"""

    def __init__(self, path: str, realtime: bool = True) -> None:
        self.path = path
        self.realtime = realtime
        self._stop = threading.Event()

    def stream(self) -> Iterator[np.ndarray]:
        pcm = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", self.path,
             "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
            check=True, capture_output=True,
        ).stdout
        audio = np.frombuffer(pcm, dtype=np.float32)
        # 結尾補 1.5 秒靜音，讓最後一句能被斷句送出
        audio = np.concatenate([audio, np.zeros(int(1.5 * SAMPLE_RATE), np.float32)])
        t0 = time.monotonic()
        for i in range(0, len(audio) - CHUNK + 1, CHUNK):
            if self._stop.is_set():
                return
            if self.realtime:
                delay = t0 + i / SAMPLE_RATE - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            yield audio[i:i + CHUNK]

    def close(self) -> None:
        self._stop.set()


def open_source(spec: str):
    """spec: 'system' | 'device:<名稱>' | 'file:<路徑>'"""
    if spec == "system":
        return SystemTapSource()
    if spec.startswith("device:"):
        return DeviceSource(spec[len("device:"):])
    if spec.startswith("file:"):
        return FileSource(spec[len("file:"):])
    raise ValueError(f"未知的音訊來源：{spec}")
