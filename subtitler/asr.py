"""語音辨識：mlx-whisper（Apple Silicon GPU）。"""
from __future__ import annotations

import threading

import numpy as np

# 所有 MLX GPU 呼叫共用一把鎖（whisper 與本地翻譯模型在不同執行緒）
MLX_LOCK = threading.Lock()

# Whisper 在音樂/靜音上常見的「幻覺」句子
HALLUCINATIONS = [
    "ご視聴ありがとうございました", "ご視聴ありがとうございます", "チャンネル登録",
    "最後までご視聴", "おやすみなさい", "Thank you for watching", "Thanks for watching",
    "Please subscribe", "Subtitles by", "字幕by", "字幕由", "请不吝点赞", "請不吝點贊",
    "訂閱", "订阅", "明鏡與點點", "Amara.org",
]


def _is_hallucination(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    for h in HALLUCINATIONS:
        if h.lower() in t.lower() and len(t) <= len(h) + 12:
            return True
    return False


class WhisperASR:
    def __init__(self, model: str = "mlx-community/whisper-large-v3-turbo",
                 language: str | None = None) -> None:
        self.model = model
        self.language = None if language in (None, "", "auto") else language

    def warmup(self) -> None:
        self.transcribe(np.zeros(16000, dtype=np.float32), final=True)

    def unload(self) -> None:
        """把 whisper 模型從記憶體（GPU）拿掉；下次辨識時會自動重新載入。"""
        from mlx_whisper.transcribe import ModelHolder

        with MLX_LOCK:
            ModelHolder.model = None
            ModelHolder.model_path = None

    def _run(self, audio: np.ndarray, final: bool, prompt: str | None,
             language: str | None) -> dict:
        import mlx_whisper

        with MLX_LOCK:
            return mlx_whisper.transcribe(
                audio,
                path_or_hf_repo=self.model,
                language=self.language or language,
                task="transcribe",
                # 預覽只跑一次貪婪解碼；完整句子允許溫度回退以提高品質
                temperature=(0.0, 0.4) if final else 0.0,
                condition_on_previous_text=False,
                initial_prompt=prompt if final else None,
                no_speech_threshold=0.6,
                logprob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                verbose=None,
            )

    @staticmethod
    def _keep(seg: dict) -> bool:
        if seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -0.8:
            return False
        if seg.get("compression_ratio", 0) > 2.4:
            return False
        return not _is_hallucination(seg.get("text", ""))

    def transcribe(self, audio: np.ndarray, final: bool, prompt: str | None = None,
                   language: str | None = None) -> tuple[str, str]:
        """回傳 (文字, 語言代碼)。language 可覆寫（例如沿用同一句預覽時偵測到的語言，省掉一次偵測）。"""
        r = self._run(audio, final, prompt, language)
        parts = [seg["text"].strip() for seg in r.get("segments", []) if self._keep(seg)]
        lang = r.get("language") or self.language or ""
        sep = "" if lang in ("ja", "zh", "ko", "th") else " "
        text = sep.join(p for p in parts if p).strip()
        return ("" if _is_hallucination(text) else text), lang

    def transcribe_segments(self, audio: np.ndarray, prompt: str | None = None,
                            language: str | None = None) -> tuple[list[dict], list[dict], str]:
        """整段辨識，回傳 (保留的句子, 全部句子, 語言)。句子格式 {start, end, text}，時間相對於 audio 開頭。"""
        r = self._run(audio, True, prompt, language)
        raw = [{"start": float(s["start"]), "end": float(s["end"]), "text": s["text"].strip(),
                "keep": self._keep(s) and bool(s["text"].strip())} for s in r.get("segments", [])]
        kept = [x for x in raw if x["keep"]]
        return kept, raw, r.get("language") or self.language or ""
