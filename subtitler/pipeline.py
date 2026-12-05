"""把 擷取 → 斷句 → 辨識 → 翻譯 串起來，三條執行緒互不阻塞。

callbacks（都可能在背景執行緒被呼叫）：
  on_partial(seg_id, text)              講話中的即時原文
  on_final(seg_id, text, lang)          一句確定的原文
  on_translation(seg_id, text)          該句的譯文
  on_status(msg)                        狀態/錯誤訊息
"""
from __future__ import annotations

import queue
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from .asr import WhisperASR
from .capture import SAMPLE_RATE
from .segmenter import Segmenter


def _noop(*_a, **_k):
    pass


@dataclass
class Callbacks:
    on_partial: Callable[[int, str], None] = _noop
    on_final: Callable[[int, str, str], None] = _noop
    on_translation: Callable[[int, str], None] = _noop
    on_status: Callable[[str], None] = _noop


@dataclass
class _Jobs:
    """final 一定要做；partial 只保留最新一個（來不及就丟掉）。"""
    finals: deque = field(default_factory=deque)
    partial: tuple | None = None
    cv: threading.Condition = field(default_factory=threading.Condition)


class Pipeline:
    def __init__(self, source, asr: WhisperASR, translator, cb: Callbacks,
                 context_lines: int = 3) -> None:
        self.source = source
        self.asr = asr
        self.translator = translator
        self.cb = cb
        self.context: deque[tuple[str, str]] = deque(maxlen=context_lines)
        self.jobs = _Jobs()
        self.tq: queue.Queue = queue.Queue()
        self.stop_evt = threading.Event()
        self.current_seg = -1
        self.translate_enabled = True
        self.threads: list[threading.Thread] = []

    # ---------- 對外 ----------
    def start(self) -> None:
        for fn in (self._capture_loop, self._asr_loop, self._translate_loop):
            t = threading.Thread(target=self._guard(fn), daemon=True, name=fn.__name__)
            t.start()
            self.threads.append(t)

    def stop(self) -> None:
        self.stop_evt.set()
        try:
            self.source.close()
        except Exception:
            pass
        with self.jobs.cv:
            self.jobs.cv.notify_all()
        self.tq.put(None)

    def set_translator(self, translator) -> None:
        self.translator = translator

    def wait_idle(self, timeout: float = 60.0) -> None:
        """等所有已送出的工作完成（給檔案模式用）。"""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            with self.jobs.cv:
                busy = bool(self.jobs.finals) or self._asr_busy
            if not busy and self.tq.unfinished_tasks == 0:
                return
            time.sleep(0.1)

    # ---------- 內部 ----------
    def _guard(self, fn):
        def run():
            try:
                fn()
            except Exception as e:
                if not self.stop_evt.is_set():
                    traceback.print_exc()
                    self.cb.on_status(f"錯誤（{fn.__name__}）：{e}")
        return run

    def _on_segment(self, kind: str, seg_id: int, audio: np.ndarray) -> None:
        with self.jobs.cv:
            if kind == "final":
                self.jobs.finals.append((seg_id, audio, time.monotonic()))
                if self.jobs.partial and self.jobs.partial[0] == seg_id:
                    self.jobs.partial = None
            else:
                self.jobs.partial = (seg_id, audio)
            self.jobs.cv.notify()

    def _capture_loop(self) -> None:
        seg = Segmenter(self._on_segment)
        self.cb.on_status("開始收音")
        for chunk in self.source.stream():
            if self.stop_evt.is_set():
                break
            seg.feed(chunk)
        self.source_done = True

    _asr_busy = False
    source_done = False

    def _asr_loop(self) -> None:
        last_text, last_lang = None, None
        seg_lang: dict[int, str] = {}  # 預覽時偵測到的語言，final 直接沿用
        while not self.stop_evt.is_set():
            with self.jobs.cv:
                while not self.jobs.finals and not self.jobs.partial and not self.stop_evt.is_set():
                    self.jobs.cv.wait()
                if self.stop_evt.is_set():
                    return
                if self.jobs.finals:
                    job, final = self.jobs.finals.popleft(), True
                else:
                    job, final = self.jobs.partial, False
                    self.jobs.partial = None
                self._asr_busy = True
            try:
                if final:
                    seg_id, audio, t_end = job
                    lang_hint = seg_lang.pop(seg_id, None)
                    # 只有確定和上一句同語言時才給提示詞，否則會把模型帶偏
                    prompt = last_text if (lang_hint or self.asr.language) == last_lang else None
                    text, lang = self.asr.transcribe(audio, final=True, prompt=prompt, language=lang_hint)
                    if text:
                        last_text, last_lang = text[-100:], lang
                        dur = len(audio) / SAMPLE_RATE
                        self.cb.on_status(f"辨識 {dur:.1f}s 語音，延遲 {time.monotonic() - t_end:.2f}s")
                        self.cb.on_final(seg_id, text, lang)
                        if self.translate_enabled:
                            self.tq.put((seg_id, text, lang))
                else:
                    seg_id, audio = job
                    # 翻譯還在排隊時跳過預覽，把 GPU 讓給翻譯（預覽最不重要）
                    if self.tq.unfinished_tasks > 0 and seg_id in seg_lang:
                        continue
                    text, lang = self.asr.transcribe(audio, final=False, language=seg_lang.get(seg_id))
                    if text and lang:
                        seg_lang[seg_id] = lang
                        for k in [k for k in seg_lang if k < seg_id - 5]:
                            del seg_lang[k]
                    # 這句已經 final 了就不要再顯示舊的預覽
                    with self.jobs.cv:
                        stale = any(f[0] == seg_id for f in self.jobs.finals)
                    if text and not stale:
                        self.cb.on_partial(seg_id, text)
            finally:
                self._asr_busy = False

    def _translate_loop(self) -> None:
        while True:
            item = self.tq.get()
            try:
                if item is None:
                    return
                seg_id, text, lang = item
                t0 = time.monotonic()
                try:
                    out = self.translator.translate(text, lang, list(self.context))
                except Exception as e:
                    self.cb.on_status(f"翻譯失敗（{self.translator.name}）：{e}")
                    continue
                if out:
                    self.context.append((text, out))
                    self.cb.on_translation(seg_id, out)
                    self.cb.on_status(f"翻譯 {time.monotonic() - t0:.2f}s（{self.translator.name}）")
            finally:
                self.tq.task_done()
