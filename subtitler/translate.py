"""翻譯後端：Claude API 與本地 MLX LLM（Qwen），介面相同、可隨時切換。

translate()        一次一句（即時模式用）
translate_batch()  一次多句（擴充功能模式用，整段 30 秒一起翻，比較快也比較連貫）
"""
from __future__ import annotations

import os
import re
import threading

LANG_NAMES = {
    "ja": "日文", "en": "英文", "ko": "韓文", "zh": "中文", "fr": "法文", "de": "德文",
    "es": "西班牙文", "ru": "俄文", "th": "泰文", "vi": "越南文", "it": "義大利文",
}

_RULES = (
    "- 口語自然、簡潔，適合當字幕閱讀。\n"
    "- 語音辨識可能有錯字或斷句不完整，請依上下文合理推測原意。\n"
    "- 人名、專有名詞照常見譯法；沒有通行譯名的保留原文。\n"
    "- 如果原文已經是中文，轉成繁體並修正明顯錯字即可。"
)

SYSTEM_PROMPT = (
    "你是影片字幕的翻譯員。把使用者給的語音辨識結果翻譯成台灣慣用的繁體中文。\n"
    "規則：\n- 只輸出譯文本身，不要加引號、註解、原文或任何說明。\n" + _RULES
)

BATCH_SYSTEM_PROMPT = (
    "你是影片字幕的翻譯員。使用者會給你一段影片的語音辨識字幕，每行一句、有編號。"
    "把每一行翻譯成台灣慣用的繁體中文。\n"
    "規則：\n"
    "- 輸出格式：每行「編號. 譯文」，編號和行數必須和輸入完全一樣，一行對一行，不可合併或拆開。\n"
    "- 不要輸出其他任何文字。\n" + _RULES
)

_KANA = re.compile(r"[぀-ヿ]+[。、！？!?,，]?")
_WORDS = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def _context_lines(context: list[tuple[str, str]]) -> list[str]:
    if not context:
        return []
    return ["前文（僅供參考，不要翻譯）："] + [f"- {s} → {t}" for s, t in context] + [""]


def _user_prompt(text: str, src_lang: str, context: list[tuple[str, str]]) -> str:
    lang = LANG_NAMES.get(src_lang, src_lang or "外語")
    return "\n".join(_context_lines(context) + [f"請翻譯這句{lang}：\n{text}"])


def _batch_prompt(lines: list[str], src_lang: str, context: list[tuple[str, str]]) -> str:
    lang = LANG_NAMES.get(src_lang, src_lang or "外語")
    body = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines))
    return "\n".join(_context_lines(context) + [f"請逐行翻譯以下{lang}字幕（共 {len(lines)} 行）：", body])


def _parse_numbered(out: str, n: int) -> list[str] | None:
    got: dict[int, str] = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s*[.．、:：)]\s*(.*)", line)
        if m:
            got[int(m.group(1))] = m.group(2).strip()
    if all(i in got for i in range(1, n + 1)):
        return [got[i] for i in range(1, n + 1)]
    return None


class _Base:
    name = "base"
    calls = 0  # 呼叫模型的次數（用來看有沒有一直重翻）

    def _complete(self, system: str, user: str, max_tokens: int) -> str:
        raise NotImplementedError

    def _post(self, s: str) -> str:
        return s.strip()

    def translate(self, text: str, src_lang: str, context: list[tuple[str, str]]) -> str:
        self.calls += 1
        out = self._complete(SYSTEM_PROMPT, _user_prompt(text, src_lang, context), 512)
        return self._post(out.strip().split("\n")[0])

    def translate_batch(self, lines: list[str], src_lang: str,
                        context: list[tuple[str, str]]) -> list[str]:
        if not lines:
            return []
        if len(lines) == 1:
            return [self.translate(lines[0], src_lang, context)]
        self.calls += 1
        out = self._complete(BATCH_SYSTEM_PROMPT, _batch_prompt(lines, src_lang, context),
                             120 * len(lines) + 200)
        parsed = _parse_numbered(out, len(lines))
        if parsed is None:  # 格式跑掉就退回一句一句翻
            res, ctx = [], list(context)
            for t in lines:
                z = self.translate(t, src_lang, ctx[-3:])
                res.append(z)
                ctx.append((t, z))
            return res
        out = [self._post(x) for x in parsed]
        # 譯文殘留日文假名、或根本不是正常文字（例如「*/」）→ 那一句單獨重翻
        for i, z in enumerate(out):
            if _KANA.search(z) or not _WORDS.search(z) or "請翻譯" in z:
                out[i] = self.translate(lines[i], src_lang, context)
        return out


class ClaudeTranslator(_Base):
    name = "claude"

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "low") -> None:
        import anthropic

        self.client = anthropic.Anthropic(timeout=30.0, max_retries=1)
        self.model = model
        self.effort = effort

    def _complete(self, system: str, user: str, max_tokens: int) -> str:
        kwargs = dict(
            model=self.model,
            max_tokens=max(1024, max_tokens),
            output_config={"effort": self.effort},
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        if self.model.startswith(("claude-opus-5", "claude-sonnet-5-5", "claude-fable")):
            # 遇到安全分類器誤擋時，伺服器自動改用備援模型重跑
            r = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            r = self.client.messages.create(**kwargs)
        if r.stop_reason == "refusal":
            return "（翻譯被拒絕）"
        return "".join(b.text for b in r.content if b.type == "text")


class LocalTranslator(_Base):
    """mlx-lm 跑本地 LLM（模型已下載在 ~/.cache/huggingface）。"""

    name = "local"

    def __init__(self, model: str = "mlx-community/Qwen3.5-4B-MLX-4bit") -> None:
        self.model_name = model
        self._model = None
        self._tok = None
        self._load_lock = threading.Lock()
        try:
            import opencc
            self._cc = opencc.OpenCC("s2twp")  # 簡轉繁（台灣用語）
        except Exception:
            self._cc = None

    def load(self) -> None:
        with self._load_lock:
            if self._model is None:
                from mlx_lm import load

                from .asr import MLX_LOCK
                with MLX_LOCK:
                    self._model, self._tok = load(self.model_name)

    def unload(self) -> None:
        from .asr import MLX_LOCK

        with self._load_lock, MLX_LOCK:
            self._model = self._tok = None

    def _complete(self, system: str, user: str, max_tokens: int) -> str:
        from mlx_lm import stream_generate

        from .asr import MLX_LOCK

        self.load()
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:  # Qwen3 / 3.5 預設會先「思考」很久，翻字幕不需要，關掉
            prompt = self._tok.apply_chat_template(msgs, add_generation_prompt=True, enable_thinking=False)
        except TypeError:
            prompt = self._tok.apply_chat_template(msgs, add_generation_prompt=True)
        single = system is SYSTEM_PROMPT
        # 每產生一個 token 就放開一次鎖，讓 whisper 可以插隊
        gen = stream_generate(self._model, self._tok, prompt=prompt, max_tokens=max_tokens)
        out = ""
        while not (single and "\n" in out.strip()):
            with MLX_LOCK:
                try:
                    out += next(gen).text
                except StopIteration:
                    break
        gen.close()
        return out

    def translate(self, text: str, src_lang: str, context: list[tuple[str, str]]) -> str:
        z = super().translate(text, src_lang, context)
        if _KANA.search(z):  # 小模型偶爾會把假名原封不動留下：不帶前文再試一次
            z2 = super().translate(text, src_lang, [])
            z = z2 if not _KANA.search(z2) else (_KANA.sub("", z2).strip() or z2)
        return z

    def _post(self, s: str) -> str:
        s = re.sub(r"<think>.*?</think>", "", s, flags=re.S).strip()
        return self._cc.convert(s) if self._cc else s


def has_claude_credentials() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    # `ant auth login` 會把設定存在這裡
    return os.path.isdir(os.path.expanduser("~/.config/anthropic"))


def make_translator(kind: str, claude_model: str, local_model: str):
    if kind == "auto":
        kind = "claude" if has_claude_credentials() else "local"
    if kind == "claude":
        return ClaudeTranslator(claude_model)
    if kind == "local":
        return LocalTranslator(local_model)
    raise ValueError(f"未知的翻譯後端：{kind}")
