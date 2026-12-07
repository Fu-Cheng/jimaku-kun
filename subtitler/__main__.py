"""python -m subtitler [選項]"""
from __future__ import annotations

import argparse
import sys
import time

from .asr import WhisperASR
from .capture import open_source
from .pipeline import Callbacks, Pipeline
from .translate import has_claude_credentials, make_translator


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="subtitler", description="字幕君：系統聲音即時字幕與翻譯")
    p.add_argument("--source", default="system",
                   help="system（預設，擷取系統聲音）| device:<輸入裝置名稱> | file:<影音檔路徑>")
    p.add_argument("--lang", default="auto", help="來源語言：auto / ja / en / ko …（指定會比較準）")
    p.add_argument("--mode", default="both", choices=["both", "zh", "src"],
                   help="字幕顯示：both 原文＋中文 / zh 只中文 / src 只原文")
    p.add_argument("--translator", default="local", choices=["auto", "claude", "local", "off"],
                   help="auto：有 Claude 憑證就用 Claude，否則用本地模型")
    p.add_argument("--claude-model", default="claude-opus-5-5",
                   help="例如 claude-opus-5-5（預設）或 claude-haiku-5-5（更快更便宜）")
    p.add_argument("--local-model", default="mlx-community/Qwen3.5-4B-MLX-4bit")
    p.add_argument("--asr-model", default="mlx-community/whisper-large-v3-turbo")
    p.add_argument("--font-size", type=int, default=30)
    p.add_argument("--no-ui", action="store_true", help="不開字幕視窗，只在終端機印出")
    return p.parse_args()


def main() -> int:
    a = parse_args()
    kind = a.translator
    if kind == "auto":
        kind = "claude" if has_claude_credentials() else "local"
        print(f"翻譯引擎：{kind}（auto）")

    asr = WhisperASR(a.asr_model, a.lang)
    print(f"載入語音辨識模型 {a.asr_model}…", flush=True)
    asr.warmup()

    def translator_factory(k: str):
        return make_translator(k, a.claude_model, a.local_model)

    translator = translator_factory(kind) if kind != "off" else None
    if kind == "local":
        print(f"載入本地翻譯模型 {a.local_model}…", flush=True)
        translator.load()

    source = open_source(a.source)

    if a.no_ui:
        return run_console(a, source, asr, translator, kind)

    from .overlay import App

    def pipeline_factory(bridge):
        cb = Callbacks(
            on_partial=bridge.partial.emit,
            on_final=bridge.final.emit,
            on_translation=bridge.translation.emit,
            on_status=bridge.status.emit,
        )
        pl = Pipeline(source, asr, translator, cb)
        pl.translate_enabled = kind != "off" and a.mode != "src"
        return pl

    app = App(pipeline_factory, translator_factory, kind, a.mode, a.font_size)
    print("字幕君已啟動。選單列的「字」圖示可以切換顯示模式/翻譯引擎、調整位置。", flush=True)
    return app.run(kind)


def run_console(a, source, asr, translator, kind) -> int:
    t0 = time.monotonic()

    def ts() -> str:
        return f"{time.monotonic() - t0:7.2f}s"

    cb = Callbacks(
        on_partial=lambda i, t: print(f"{ts()}  …  [{i}] {t}", flush=True),
        on_final=lambda i, t, l: print(f"{ts()}  原 [{i}] ({l}) {t}", flush=True),
        on_translation=lambda i, t: print(f"{ts()}  譯 [{i}] {t}", flush=True),
        on_status=lambda m: print(f"{ts()}  ## {m}", flush=True),
    )
    pl = Pipeline(source, asr, translator, cb)
    pl.translate_enabled = kind != "off" and a.mode != "src"
    pl.start()
    try:
        while pl.threads[0].is_alive():
            time.sleep(0.2)
        pl.wait_idle()  # 檔案模式：等最後幾句處理完
    except KeyboardInterrupt:
        pass
    finally:
        pl.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
