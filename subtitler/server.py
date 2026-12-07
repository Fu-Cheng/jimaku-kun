"""python -m subtitler.server — 給 Chrome 擴充功能用的本機伺服器。

擴充功能把影片 buffer 裡的聲音片段（含它在影片中的時間範圍）送過來，
這裡在影片「還沒播到」之前就先辨識、翻譯好，擴充功能再依播放時間顯示。

API（只聽 127.0.0.1）：
  POST /chunk?sid=&mime=&start=&end=&align=   body = 原始媒體片段（init 或 media segment）
  GET  /subs?sid=&t=&paused=                  回報播放位置，取回附近的字幕
  GET  /status                                伺服器狀態
  POST /config   {"translator": "claude|local|off", "lang": "auto|ja|en|..."}
"""
from __future__ import annotations

import argparse
import gc
import hmac
import json
import re
import secrets
from pathlib import Path
import subprocess
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

from .asr import WhisperASR
from .translate import LocalTranslator, has_claude_credentials, make_translator

SR = 16000
WINDOW = 30.0        # whisper 一次看 30 秒（反正它本來就會補滿 30 秒）
QUICK_WINDOW = 8.0   # 剛開始播放時先處理的短視窗
GAP_TOL = 0.3        # 片段之間小於這個間隔視為連續
WAIT_AHEAD = 20.0    # 已經領先播放超過這麼多秒，就等 buffer 湊滿 30 秒再處理
KEEP_BEHIND = 90.0   # 播放位置之前超過這麼久的音訊丟掉省記憶體


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- 媒體解析
def split_init(data: bytes) -> tuple[bytes, bytes]:
    """把 init segment 和 media 資料分開（YouTube 有時會把兩者一起 append）。"""
    if data[:4] == b"\x1a\x45\xdf\xa3":  # WebM / Matroska EBML header
        i = data.find(b"\x1f\x43\xb6\x75")  # 第一個 Cluster
        return (data, b"") if i < 0 else (data[:i], data[i:])
    if data[4:8] in (b"ftyp", b"moov"):  # fragmented MP4 的 init（ftyp + moov）
        pos = 0
        while pos + 8 <= len(data):
            size = int.from_bytes(data[pos:pos + 4], "big")
            box = data[pos + 4:pos + 8]
            if box in (b"moof", b"mdat", b"sidx", b"emsg", b"styp"):
                return data[:pos], data[pos:]
            if size == 1 and pos + 16 <= len(data):
                size = int.from_bytes(data[pos + 8:pos + 16], "big")
            if size < 8:
                break
            pos += size
        return data, b""
    return b"", data


def _vint(b: bytes, i: int, keep_marker: bool = False) -> tuple[int, int] | None:
    """讀 EBML 可變長度整數，回傳 (值, 長度)。"""
    if i >= len(b) or b[i] == 0:
        return None
    n = 8 - b[i].bit_length() + 1
    if i + n > len(b):
        return None
    v = b[i] if keep_marker else b[i] & (0xFF >> n)
    for k in range(1, n):
        v = (v << 8) | b[i + k]
    return v, n


def container_of(init: bytes) -> str:
    if init[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if b"moov" in init[:4096] or init[4:8] == b"ftyp":
        return "mp4"
    return ""


def timescale_of(init: bytes, kind: str) -> float:
    """每個時間單位幾秒。"""
    if kind == "webm":
        i = init.find(b"\x2a\xd7\xb1")  # TimecodeScale（奈秒），預設 1ms
        if i >= 0:
            sz = _vint(init, i + 3)
            if sz and sz[0] <= 8:
                v = int.from_bytes(init[i + 3 + sz[1]:i + 3 + sz[1] + sz[0]], "big")
                if v > 0:
                    return v / 1e9
        return 1e-3
    i = init.find(b"mdhd")  # 第一個音軌的 timescale
    if i >= 0:
        ver = init[i + 4]
        off = i + 8 + (16 if ver == 1 else 8)
        v = int.from_bytes(init[off:off + 4], "big")
        if v > 0:
            return 1.0 / v
    return 1.0 / 48000


def unit_starts(data: bytes, kind: str) -> list[tuple[int, int]]:
    """找出資料中每個完整單位（WebM Cluster / MP4 moof）的開頭位置與時間戳。"""
    out = []
    if kind == "webm":
        i = data.find(b"\x1f\x43\xb6\x75")
        while i >= 0:
            sz = _vint(data, i + 4)
            j = i + 4 + sz[1] if sz else -1
            # Cluster 的第一個子元素應該是 Timecode (0xE7)
            if sz and j < len(data) and data[j] == 0xE7:
                ln = _vint(data, j + 1)
                if ln and ln[0] <= 8 and j + 1 + ln[1] + ln[0] <= len(data):
                    k = j + 1 + ln[1]
                    out.append((i, int.from_bytes(data[k:k + ln[0]], "big")))
            i = data.find(b"\x1f\x43\xb6\x75", i + 4)
    else:
        i = data.find(b"moof")
        while i >= 0:
            p = i - 4
            if p >= 0:
                size = int.from_bytes(data[p:p + 4], "big")
                moof = data[p:p + size] if size >= 8 else data[p:p + 4096]
                t = moof.find(b"tfdt")
                if t >= 0 and t + 16 <= len(moof):
                    ver = moof[t + 4]
                    n = 8 if ver == 1 else 4
                    out.append((p, int.from_bytes(moof[t + 8:t + 8 + n], "big")))
            i = data.find(b"moof", i + 4)
    return out


def decode(blob: bytes) -> np.ndarray:
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "pipe:0",
         "-f", "f32le", "-ac", "1", "-ar", str(SR), "pipe:1"],
        input=blob, capture_output=True, timeout=30)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-200:] or "ffmpeg 失敗")
    return np.frombuffer(r.stdout, dtype=np.float32)


HAS_WORDS = re.compile(r"[0-9A-Za-z\u00C0-\u024F\u0400-\u04FF\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF\u0E00-\u0E7F]")


_BREAK = re.compile(r"(?<=[。！？!?、，,．.…])|(?<=[ 　])")


def split_long(seg: dict, max_dur: float = 8.0) -> list[dict]:
    """一句太長（例如 24 秒）字幕很難讀、翻譯也慢：在標點或空白處切開，時間依字數比例分配。"""
    dur = seg["end"] - seg["start"]
    text = seg["text"]
    if dur <= max_dur or len(text) < 12:
        return [seg]
    parts = [p for p in _BREAK.split(text) if p.strip()]
    if len(parts) < 2:
        return [seg]
    n = max(2, round(dur / 5.0))           # 大約每 5 秒一句
    goal = len(text) / n
    groups, cur = [], ""
    for p in parts:
        cur += p
        if len(cur) >= goal:
            groups.append(cur)
            cur = ""
    if cur:
        if groups and len(cur) < goal / 2:
            groups[-1] += cur
        else:
            groups.append(cur)
    if len(groups) < 2:
        return [seg]
    out, t, total = [], seg["start"], sum(len(g) for g in groups)
    for g in groups:
        d = dur * len(g) / total
        out.append({**seg, "start": t, "end": t + d, "text": g.strip()})
        t += d
    return out


class NoInit(RuntimeError):
    pass


# ---------------------------------------------------------------- 區間工具
def merge(iv: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for s, e in sorted(iv):
        if out and s <= out[-1][1] + 0.05:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


# ---------------------------------------------------------------- 每部影片的狀態
class Stream:
    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.lock = threading.Lock()
        self.init = b""
        self.chunks: dict[float, np.ndarray] = {}  # 開始秒數 → 16k PCM
        self.kind = ""            # "webm" / "mp4" / ""（不認得就用 buffer 時間推算）
        self.tscale = 1e-3
        self.unit_t: float | None = None  # 目前正在接收的 Cluster / moof 的開始秒數
        self.unit_bytes = b""
        self.done: list[list[float]] = []                 # 已辨識完的區間
        self.subs: list[dict] = []
        self.t = 0.0
        self.paused = False
        self.last_poll = 0.0
        self.error = ""
        self.last_text: str | None = None
        self.last_lang: str | None = None
        self.tr_retry_at = 0.0
        self.last_audio_at = 0.0  # 翻譯失敗後暫停到這個時間

    # ----- 音訊 -----
    def set_init(self, init: bytes) -> None:
        if init == self.init:  # 擴充功能每段都會附上同一個 init，相同就不用重設
            return
        self.init = init
        self.kind = container_of(init)
        self.tscale = timescale_of(init, self.kind) if self.kind else 1e-3
        self.unit_t, self.unit_bytes = None, b""

    def add_media(self, media: bytes, start: float | None, end: float | None,
                  align: str, tso: float = 0.0) -> None:
        if not self.init:
            raise NoInit("還沒收到影片的音訊格式資訊，請重新整理網頁")
        if self.kind:
            return self._add_units(media, tso)
        if start is None or end is None:
            return
        pcm = decode(self.init + media)
        if len(pcm) == 0:
            return
        dur = len(pcm) / SR
        # MSE 可能只收了片段的一部分（和已有的 buffer 重疊），依對齊方式擺到正確位置後裁掉多的
        s0 = end - dur if align == "end" else start
        a = max(0, int(round((start - s0) * SR)))
        b = min(len(pcm), int(round((end - s0) * SR)))
        if b - a < SR * 0.05:
            return
        with self.lock:
            self.chunks[round(s0 + a / SR, 3)] = pcm[a:b].copy()
            self.last_audio_at = time.monotonic()

    def _add_units(self, media: bytes, tso: float) -> None:
        """YouTube 等網站會把一個 Cluster 切成好幾段 append，甚至從中間切開。
        所以把資料依 Cluster / moof 接回完整單位，時間直接讀容器裡的時間戳。"""
        starts = unit_starts(media, self.kind)
        touched: list[tuple[float, bytes, bool]] = []  # (開始秒數, 資料, 是否已完整)
        head = media[:starts[0][0]] if starts else media
        if head and self.unit_t is not None:
            self.unit_bytes += head
            touched.append((self.unit_t, self.unit_bytes, bool(starts)))
        for k, (pos, ts) in enumerate(starts):
            last = k + 1 == len(starts)
            nxt = len(media) if last else starts[k + 1][0]
            self.unit_t = round(ts * self.tscale + tso, 3)
            self.unit_bytes = media[pos:nxt]
            touched.append((self.unit_t, self.unit_bytes, not last))
        for t0, data, complete in touched:
            try:
                pcm = decode(self.init + data)
            except RuntimeError:
                if complete:
                    raise
                continue  # 單位還沒收完（MP4 的 mdat 不完整時解不開），等下一段再試
            if len(pcm) >= SR * 0.05:
                with self.lock:
                    self.chunks[t0] = pcm
                    self.last_audio_at = time.monotonic()

    def buffered_end(self) -> float:
        """播放位置所在（或之後最近）那一段連續音訊的結尾。"""
        with self.lock:
            runs = self.runs()
        for a, b in runs:
            if b > self.t - 1:
                return b
        return 0.0

    def runs(self) -> list[list[float]]:
        """目前有音訊的連續區間。"""
        iv = [[s, s + len(p) / SR] for s, p in self.chunks.items()]
        out: list[list[float]] = []
        for s, e in sorted(iv):
            if out and s <= out[-1][1] + GAP_TOL:
                out[-1][1] = max(out[-1][1], e)
            else:
                out.append([s, e])
        return out

    def audio(self, a: float, b: float) -> np.ndarray:
        n = int(round((b - a) * SR))
        buf = np.zeros(n, dtype=np.float32)
        with self.lock:
            items = sorted(self.chunks.items())
        for s, p in items:
            e = s + len(p) / SR
            if e <= a or s >= b:
                continue
            i0 = int(round((max(s, a) - s) * SR))
            j0 = int(round((max(s, a) - a) * SR))
            m = min(len(p) - i0, n - j0)
            if m > 0:
                buf[j0:j0 + m] = p[i0:i0 + m]
        return buf

    def trim(self) -> None:
        with self.lock:
            cut = self.t - KEEP_BEHIND
            self.chunks = {s: p for s, p in self.chunks.items() if s + len(p) / SR > cut}

    # ----- 排程 -----
    def next_job(self) -> tuple[float, float, bool] | None:
        with self.lock:
            runs = self.runs()
            done = list(self.done)
        t = self.t
        x = max(0.0, t - 0.5)
        moved = True
        while moved:  # 跳過已處理的區間
            moved = False
            for s, e in done:
                if s - 0.05 <= x < e:
                    x, moved = e, True
        run = next((r for r in runs if r[0] - 0.05 <= x < r[1]), None)
        if run is None:  # x 落在空洞：如果下一段音訊很近就從那裡開始
            run = next((r for r in runs if x < r[0] <= x + 2.0), None)
            if run is None:
                return None
            x = run[0]
        # 全新的起點（剛開始播 / 快轉到沒處理過的地方）先辨識短短一段，讓字幕盡快出現；
        # 接續已處理的部分就一次 30 秒（whisper 每次呼叫有固定成本，大視窗效率最好）
        fresh = not any(abs(e0 - x) < 0.1 for _, e0 in done)
        win = QUICK_WINDOW if fresh and x - t < 3.0 else WINDOW
        e = min(x + win, run[1])
        for s, _ in done:  # 不要和後面已處理的區間重疊
            if x < s < e:
                e = s
        full = e - x >= win - 0.01
        if e - x < 0.5:
            return None
        # 已經夠領先 → 等 buffer 湊滿 30 秒再一起處理（whisper 每次不論長短都要 ~3 秒，切碎很浪費）。
        # 暫停等字幕時也一樣，除非 buffer 已經 3 秒沒長大（播放器暫停時不再下載），那就有多少先處理多少。
        stalled = self.paused and time.monotonic() - self.last_audio_at > 3.0
        if not full and x - t > WAIT_AHEAD and not stalled:
            return None  # 已經夠領先了，等 buffer 多一點再一起處理
        return x, e, full

    def mark_done(self, a: float, b: float) -> None:
        with self.lock:
            self.done = merge(self.done + [[a, b]])

    def ready(self, need_zh: bool) -> float:
        """從播放位置往後，原文和譯文「都」準備好了幾秒（用來決定要不要暫停影片等字幕）。"""
        a = self.ahead()
        if not need_zh:
            return a
        t = self.t
        with self.lock:
            for x in self.subs:
                if x["zh"] is None and x["end"] > t and x["start"] < t + a:
                    return max(0.0, x["start"] - t)
        return a

    def ahead(self) -> float:
        """從目前播放位置往後，已經處理好幾秒。"""
        t = self.t
        for s, e in self.done:
            if s - 0.6 <= t < e:
                return e - t
        return 0.0


# ---------------------------------------------------------------- 伺服器
class Server:
    def __init__(self, args) -> None:
        self.args = args
        self.streams: dict[str, Stream] = {}
        self.slock = threading.Lock()
        self.asr = WhisperASR(args.asr_model, args.lang)
        self.lang = args.lang
        self.translator_kind = args.translator
        if self.translator_kind == "auto":
            self.translator_kind = "claude" if has_claude_credentials() else "local"
        self.translator = None
        self._set_translator(self.translator_kind)
        self.wake = threading.Event()
        # 處理速度統計（最近的工作）：辨識花的時間 / 秒數 / 產生的句數；翻譯花的時間 / 句數
        self.stat_asr: list[tuple[float, float, int]] = []
        self.stat_tr: list[tuple[float, int]] = []
        # 模型狀態：loaded（在記憶體裡）/ loading（載入中）/ unloaded（閒置太久，已釋放省電）
        self.models = "unloaded"
        self.models_at = time.monotonic()  # 上次載入 / 釋放的時間
        self.last_used = time.monotonic()  # 上次收到影片的請求（/chunk、/subs）
        self.idle_sec = max(0.0, args.idle_minutes * 60)

    # ----- 模型載入 / 閒置釋放 -----
    def _local_tr(self):
        return self.translator if isinstance(self.translator, LocalTranslator) else None

    def load_models(self, reason: str = "") -> None:
        self.models, t0 = "loading", time.monotonic()
        log(f"載入模型中…{reason}")
        try:
            self.asr.warmup()
            if self._local_tr():
                self._local_tr().load()
        except Exception:
            self.models, self.models_at = "unloaded", time.monotonic()
            raise
        self.models, self.models_at = "loaded", time.monotonic()
        log(f"模型載入完成（{time.monotonic() - t0:.1f}s）")

    def unload_models(self) -> None:
        import mlx.core as mx

        self.asr.unload()
        if self._local_tr():
            self._local_tr().unload()
        gc.collect()
        mx.clear_cache()
        self.models, self.models_at = "unloaded", time.monotonic()
        log(f"已經 {self.idle_sec / 60:g} 分鐘沒有人在看影片，釋放模型省電（有新影片時會自動重新載入）")

    def _set_translator(self, kind: str) -> None:
        if kind == "off":
            self.translator = None
        else:
            self.translator = make_translator(kind, self.args.claude_model, self.args.local_model)
        self.translator_kind = kind
        log(f"翻譯引擎：{kind}")

    def stream(self, sid: str) -> Stream:
        with self.slock:
            st = self.streams.get(sid)
            if st is None:
                st = self.streams[sid] = Stream(sid)
            return st

    # ----- 背景工作：辨識 + 翻譯 -----
    def worker(self) -> None:
        while True:
            try:
                idle = time.monotonic() - self.last_used
                if self.models == "loaded" and self.idle_sec and idle > self.idle_sec:
                    self.unload_models()
                if self.models == "unloaded" and idle < 6.0 and time.monotonic() - self.models_at > 3.0:
                    self.load_models("（有人開始看影片了）")
                did = self.models == "loaded" and self._work_once()
            except Exception as e:
                traceback.print_exc()
                did = False
                log(f"錯誤：{e}")
            if not did:
                self.wake.wait(0.3)
                self.wake.clear()

    def _active_streams(self) -> list[Stream]:
        now = time.monotonic()
        with self.slock:
            sts = [s for s in self.streams.values() if now - s.last_poll < 6.0]
            for sid in [k for k, s in self.streams.items() if now - s.last_poll > 900 and s.last_poll]:
                del self.streams[sid]
        return sorted(sts, key=lambda s: -s.last_poll)

    def _work_once(self) -> bool:
        """工作優先順序：
        1. 12 秒內就要播到、還沒翻的句子 → 連同後面的句子一批翻（最多 8 句）
        2. 辨識下一段音訊（30 秒只要幾秒，很快就能領先）
        3. 更後面還沒翻的句子 → 大批翻譯（有效率）
        """
        streams = self._active_streams()
        for st in streams:  # 快播到了：連同後面的句子一起翻（一次翻多句比較有效率）
            if self._translate_pending(st, horizon=12.0, limit=8, extend=True):
                return True
        for st in streams:
            job = st.next_job()
            if job:
                self._process(st, *job)
                st.trim()
                return True
        for st in streams:  # 沒急事：後面的句子湊到 3 句以上（或 25 秒內要播到）再一批翻
            if self._translate_pending(st, horizon=180.0, limit=10, min_lines=3, urgent=25.0):
                return True
        return False

    def _process(self, st: Stream, a: float, b: float, full: bool) -> None:
        t0 = time.monotonic()
        audio = st.audio(a, b)
        # 只有語言固定時才拿上一句當提示詞（自動偵測時可能會把模型帶偏）
        prompt = st.last_text if self.asr.language and self.asr.language == st.last_lang else None
        kept, raw, lang = self.asr.transcribe_segments(audio, prompt=prompt)
        t_asr = time.monotonic() - t0

        end_mark = b
        tail = raw[-1] if raw else None
        touches_end = tail is not None and tail["end"] > (b - a) - 1.0
        if len(raw) >= 2 and tail["start"] > 2.0 and (touches_end or (full and b - a >= 20.0)):
            # 視窗尾端那句可能被切斷：丟掉，下一輪從它的開頭重新辨識
            end_mark = a + raw[-1]["start"]
            kept = [k for k in kept if k["start"] < raw[-1]["start"]]

        subs = []
        kept = [p for k in kept for p in split_long(k)]
        for k in kept:
            s, e = a + k["start"], min(a + k["end"], end_mark + 0.5)
            if e - s < 0.2 or not HAS_WORDS.search(k["text"]):  # 只有標點（例如「.」）的不要
                continue
            subs.append({"start": round(s, 2), "end": round(e, 2), "src": k["text"],
                         "zh": None, "lang": lang})
        if subs:
            st.last_text, st.last_lang = subs[-1]["src"][-100:], lang

        with st.lock:
            st.subs = [x for x in st.subs if not (a - 0.01 <= x["start"] < end_mark)] + subs
            st.subs.sort(key=lambda x: x["start"])
        st.mark_done(a, end_mark)
        if end_mark - a > 1.0:
            self.stat_asr = (self.stat_asr + [(t_asr, end_mark - a, len(subs))])[-20:]
        log(f"{st.sid} 辨識 [{a:7.1f}–{end_mark:7.1f}s] {len(subs)} 句 ({lang}) "
            f"{t_asr:.1f}s，原文領先播放 {st.ahead():.0f}s")

    def rate(self) -> float | None:
        """處理速度：每 1 秒真實時間能把幾秒影片的原文＋譯文都做好（> 1 代表比播放快）。"""
        if not self.stat_asr:
            return None
        asr_t = sum(x[0] for x in self.stat_asr)
        media = sum(x[1] for x in self.stat_asr)
        lines = sum(x[2] for x in self.stat_asr)
        cost = asr_t / media  # 每秒影片的辨識成本
        if self.translator is not None and lines:
            if not self.stat_tr:
                return None
            per_line = sum(x[0] for x in self.stat_tr) / max(1, sum(x[1] for x in self.stat_tr))
            cost += per_line * lines / media
        return round(1.0 / cost, 2) if cost > 0 else None

    def _translate_pending(self, st: Stream, horizon: float, limit: int, extend: bool = False,
                           min_lines: int = 1, urgent: float = 0.0) -> bool:
        """翻譯 [播放位置, 播放位置+horizon] 內還沒翻的句子，最近的優先。
        extend=True：只要範圍內有句子要翻，就順便把後面還沒翻的也湊進同一批（最多 limit 句）。"""
        tr = self.translator
        if not tr or time.monotonic() < st.tr_retry_at:
            return False
        t = st.t
        with st.lock:
            pending = [x for x in st.subs if x["zh"] is None and x["end"] > t - 0.5]
            todo = [x for x in pending if x["start"] < t + horizon]
            if todo and extend:
                todo = pending
            todo = todo[:limit]
            if not todo:
                return False
            if len(todo) < min_lines and todo[0]["start"] > t + urgent and not st.paused:
                return False
            # 前文：這批之前最近的 3 句已翻好的
            prev = [x for x in st.subs if x["start"] < todo[0]["start"] and x["zh"]][-3:]
            context = [(x["src"], x["zh"]) for x in prev]
        t0 = time.monotonic()
        calls0 = getattr(tr, "calls", 0)
        try:
            out = tr.translate_batch([x["src"] for x in todo], todo[0]["lang"], context)
        except Exception as e:
            st.error = f"翻譯失敗：{e}"
            st.tr_retry_at = time.monotonic() + 10.0
            log(st.error)
            return False
        st.error = ""
        with st.lock:
            for x, z in zip(todo, out):
                x["zh"] = z or "…"
        self.stat_tr = (self.stat_tr + [(time.monotonic() - t0, len(todo))])[-20:]
        calls = getattr(tr, "calls", 0) - calls0
        log(f"{st.sid} 翻譯 [{todo[0]['start']:7.1f}–{todo[-1]['end']:7.1f}s] {len(todo)} 句 "
            f"{time.monotonic() - t0:.1f}s（播放在 {st.t:.1f}s）" + (f"，重翻 {calls - 1} 次" if calls > 1 else ""))
        return True

    # ----- HTTP -----
    def touch(self) -> None:
        """有人真的在看影片：重設閒置計時，模型被釋放了就叫背景執行緒重新載入。
        只有 /subs 帶 active=1 才算；/chunk 不算（廣告影片在背景也會一直送聲音進來）。"""
        self.last_used = time.monotonic()
        if self.models == "unloaded":
            self.wake.set()

    def model_info(self) -> dict:
        return {"models": self.models, "models_since": round(time.monotonic() - self.models_at),
                "idle_minutes": self.idle_sec / 60}

    def handle_chunk(self, q: dict, body: bytes) -> dict:
        st = self.stream(q["sid"])
        n = int(q.get("initlen") or 0)
        init, media = (body[:n], body[n:]) if 0 < n <= len(body) else split_init(body)
        if init:
            st.set_init(init)
        num = lambda k: float(q[k]) if q.get(k) not in (None, "") else None
        if media:
            try:
                before = st.buffered_end()
                st.add_media(media, num("start"), num("end"), q.get("align", "end"), num("tso") or 0.0)
                st.error = ""
                after = st.buffered_end()
                if st.last_poll and after > before + 3.0:  # 只記錄明顯的進展，免得洗版
                    log(f"{st.sid} 收到聲音到 {after:7.1f}s（領先播放 {after - st.t:.0f}s）")
            except NoInit as e:
                st.error = str(e)
                log(f"{st.sid} {st.error}")
            except Exception as e:
                st.error = f"無法解碼音訊（可能是 DRM 加密內容）：{e}"
                log(f"{st.sid} {st.error}")
            self.wake.set()
        return {"ok": True}

    def handle_subs(self, q: dict) -> dict:
        if q.get("active", "1") == "1":  # 舊版擴充功能沒有這個欄位 → 當作在看
            self.touch()
        st = self.stream(q["sid"])
        if not st.last_poll:
            log(f"開始處理影片 {st.sid}（播放在 {float(q.get('t', 0)):.0f}s）")
        st.t = float(q.get("t", 0))
        st.paused = q.get("paused") == "1"
        st.last_poll = time.monotonic()
        self.wake.set()
        lo, hi = st.t - 3, st.t + 120
        with st.lock:
            subs = [s for s in st.subs if s["end"] > lo and s["start"] < hi]
        return {"subs": subs, "ahead": round(st.ahead(), 1),
                "ready": round(st.ready(self.translator is not None), 1), "rate": self.rate(),
                "error": st.error,
                "translator": self.translator_kind, **self.model_info()}

    def handle_status(self) -> dict:
        return {
            "ok": True, "rate": self.rate(), "translator": self.translator_kind, "lang": self.lang,
            **self.model_info(),
            "streams": [{"sid": s.sid, "t": round(s.t, 1), "ahead": round(s.ahead(), 1),
                         "subs": len(s.subs), "error": s.error,
                         "ready": round(s.ready(self.translator is not None), 1),
                         "untranslated": sum(1 for x in s.subs if x["zh"] is None)}
                        for s in self._active_streams()],
        }

    def handle_config(self, body: dict) -> dict:
        if "lang" in body:
            self.lang = body["lang"]
            self.asr.language = None if self.lang in ("", "auto", None) else self.lang
            log(f"來源語言：{self.lang}")
        if "translator" in body and body["translator"] != self.translator_kind:
            self._set_translator(body["translator"])
            if body["translator"] == "local" and self.models == "loaded":
                threading.Thread(target=self.translator.load, daemon=True).start()
        return self.handle_status()


def make_handler(srv: Server, key: str | None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 安靜一點
            pass

        def _allowed(self) -> bool:
            """Mac 自己連線不用密碼；區域網路裡其他電腦要帶正確的密碼。"""
            if self.client_address[0] in ("127.0.0.1", "::1"):
                return True
            if key and hmac.compare_digest(self.headers.get("X-Jimaku-Key", ""), key):
                return True
            self._send({"error": "密碼不對：請在字幕君選單填入伺服器顯示的連線密碼"}, 403)
            return False

        def _send(self, obj: dict, code: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Jimaku-Key")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()

        def _q(self):
            u = urlparse(self.path)
            return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}

        def _body(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def do_GET(self):
            if not self._allowed():
                return
            path, q = self._q()
            try:
                if path == "/subs" and "sid" in q:
                    return self._send(srv.handle_subs(q))
                if path == "/status":
                    return self._send(srv.handle_status())
                self._send({"error": "not found"}, 404)
            except Exception as e:
                self._send({"error": str(e)}, 500)

        def do_POST(self):
            if not self._allowed():
                return
            path, q = self._q()
            try:
                if path == "/chunk" and "sid" in q:
                    return self._send(srv.handle_chunk(q, self._body()))
                if path == "/config":
                    return self._send(srv.handle_config(json.loads(self._body() or b"{}")))
                self._send({"error": "not found"}, 404)
            except Exception as e:
                traceback.print_exc()
                self._send({"error": str(e)}, 500)

    return H


def lan_ips() -> list[str]:
    """這台 Mac 在區域網路上的 IP（給其他電腦連線用）。"""
    ips = []
    for ifc in ("en0", "en1", "en2", "en3", "en4", "en5"):
        r = subprocess.run(["ipconfig", "getifaddr", ifc], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            ips.append(r.stdout.strip())
    return ips or ["（找不到，請到「系統設定 → 網路」查看這台 Mac 的 IP）"]


def main() -> None:
    p = argparse.ArgumentParser(prog="subtitler.server", description="字幕君擴充功能用的本機伺服器")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--lang", default="auto")
    p.add_argument("--translator", default="local", choices=["auto", "claude", "local", "off"],
                   help="翻譯引擎：local 本地模型（預設）、claude、auto（有 Claude 登入資料就用 Claude）、off 不翻譯")
    p.add_argument("--claude-model", default="claude-opus-5-5")
    p.add_argument("--local-model", default="mlx-community/Qwen3.5-4B-MLX-4bit")
    p.add_argument("--asr-model", default="mlx-community/whisper-large-v3-turbo")
    p.add_argument("--lan", action="store_true",
                   help="讓同一個區域網路的其他電腦（例如 Linux 上的 Chrome）也能連進來，需要連線密碼")
    p.add_argument("--idle-minutes", type=float, default=30,
                   help="這麼多分鐘沒有人在看影片就把模型從記憶體釋放（省電），有新請求時自動重新載入；0 = 永不釋放")
    args = p.parse_args()

    key = None
    if args.lan:
        kf = Path(__file__).resolve().parent.parent / "server_key.txt"
        if not kf.exists():
            kf.write_text(secrets.token_urlsafe(9))
            kf.chmod(0o600)
        key = kf.read_text().strip()

    srv = Server(args)
    srv.load_models()
    if srv.idle_sec:
        log(f"閒置 {srv.idle_sec / 60:g} 分鐘沒有人在看影片會自動釋放模型（--idle-minutes 可調整，0 = 不釋放）")
    threading.Thread(target=srv.worker, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0" if args.lan else "127.0.0.1", args.port), make_handler(srv, key))
    log(f"字幕君伺服器就緒：http://127.0.0.1:{args.port}  （Ctrl+C 結束）")
    if args.lan:
        log("其他電腦的 Chrome 請在字幕君選單填入：")
        for ip in lan_ips():
            log(f"    伺服器位址：http://{ip}:{args.port}")
        log(f"    連線密碼：{key}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
