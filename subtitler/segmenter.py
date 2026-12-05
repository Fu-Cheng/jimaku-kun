"""用 Silero VAD 把連續音訊切成「一句一句」。

輸出兩種事件：
  ("partial", seg_id, audio)  講話中，每隔一段時間送出目前累積的音訊（給即時預覽用）
  ("final",   seg_id, audio)  一句講完（偵測到停頓或太長被切斷）
"""
from __future__ import annotations

from collections import deque
from typing import Callable

import numpy as np

from .capture import CHUNK, SAMPLE_RATE

CHUNK_SEC = CHUNK / SAMPLE_RATE


class Segmenter:
    def __init__(
        self,
        emit: Callable[[str, int, np.ndarray], None],
        start_threshold: float = 0.5,
        end_threshold: float = 0.35,
        min_silence: float = 0.5,      # 停頓多久算一句結束
        max_segment: float = 8.0,      # 一句最長幾秒，超過就找最安靜的地方切
        min_speech: float = 0.3,       # 太短的雜音丟掉
        pre_roll: float = 0.25,        # 句首往前多抓一點，避免吃字
        partial_every: float = 1.2,    # 每隔多久送一次即時預覽
    ) -> None:
        from silero_vad import load_silero_vad

        self.vad = load_silero_vad(onnx=True)
        self.emit = emit
        self.start_th, self.end_th = start_threshold, end_threshold
        self.silence_chunks = int(min_silence / CHUNK_SEC)
        self.max_chunks = int(max_segment / CHUNK_SEC)
        self.min_chunks = int(min_speech / CHUNK_SEC)
        self.partial_chunks = int(partial_every / CHUNK_SEC)

        self.pre = deque(maxlen=int(pre_roll / CHUNK_SEC))
        self.chunks: list[np.ndarray] = []
        self.probs: list[float] = []
        self.in_speech = False
        self.silent = 0
        self.since_partial = 0
        self.seg_id = 0

    def _prob(self, chunk: np.ndarray) -> float:
        import torch

        return float(self.vad(torch.from_numpy(chunk), SAMPLE_RATE).item())

    def feed(self, chunk: np.ndarray) -> None:
        p = self._prob(chunk)

        if not self.in_speech:
            if p >= self.start_th:
                self.in_speech = True
                self.chunks = list(self.pre)
                self.probs = [0.0] * len(self.chunks)
                self.silent = 0
                self.since_partial = 0
            else:
                self.pre.append(chunk)
                return

        self.chunks.append(chunk)
        self.probs.append(p)
        self.silent = self.silent + 1 if p < self.end_th else 0
        self.since_partial += 1

        if self.silent >= self.silence_chunks:
            # 去掉尾端大部分靜音，保留一點點
            keep = len(self.chunks) - self.silent + 4
            self._finalize(self.chunks[:keep])
            self.in_speech = False
            self.pre.clear()
            self.vad.reset_states()
            return

        if len(self.chunks) >= self.max_chunks:
            # 在最後 3 秒內找 VAD 機率最低的位置切開，剩下的留給下一句
            window = int(3.0 / CHUNK_SEC)
            lo = len(self.probs) - window
            cut = lo + int(np.argmin(self.probs[lo:]))
            head, tail = self.chunks[:cut], self.chunks[cut:]
            tail_probs = self.probs[cut:]
            self._finalize(head)
            self.chunks, self.probs = tail, tail_probs
            self.since_partial = 0
            return

        if self.since_partial >= self.partial_chunks and len(self.chunks) >= int(1.0 / CHUNK_SEC):
            self.since_partial = 0
            self.emit("partial", self.seg_id, np.concatenate(self.chunks))

    def _finalize(self, chunks: list[np.ndarray]) -> None:
        if len(chunks) >= self.min_chunks:
            self.emit("final", self.seg_id, np.concatenate(chunks))
        self.seg_id += 1
