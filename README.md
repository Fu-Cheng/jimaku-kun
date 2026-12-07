# jimaku-kun（字幕君）

幫沒有字幕的影片自動產生中文字幕。全部在你的 Mac 上跑：用 Whisper 辨識語音，再用本地模型或 Claude 翻譯。

有兩種模式：

| | **A. 瀏覽器擴充功能（建議）** | **B. 擷取系統聲音** |
|---|---|---|
| 適用 | Chrome 裡播放的網頁影片（YouTube、Bilibili、大多數影片網站） | 任何會發出聲音的東西，包括 Netflix 這類有 DRM 的平台、影片 App |
| 原理 | 讀取影片**預先緩衝**的聲音，在播到之前先辨識、翻譯好 | 擷取喇叭／耳機正在播的聲音，邊聽邊辨識 |
| 字幕時間 | 準確對上影片時間，暫停、快轉都對得上 | 一定會比聲音慢幾秒 |
| 啟動 | `./run_server.sh` ＋ 安裝擴充功能 | `./run.sh` |

## A. 瀏覽器擴充功能

```
影片播放器把聲音塞進 MSE buffer ──► extension/inject.js 複製一份（附帶它在影片中的時間）
        ──► background.js ──► 本機伺服器 subtitler/server.py
                                 ├─ whisper 一次辨識 30 秒（領先播放）
                                 └─ 依急迫程度翻譯：快播到的句子優先
        ◄── content.js 依 video.currentTime 把字幕畫在影片上（全螢幕也可以）
```

**安裝擴充功能（只要做一次）**
1. Chrome 網址列輸入 `chrome://extensions`
2. 打開右上角的「開發人員模式」
3. 按「載入未封裝項目」，選這個資料夾裡的 `extension`
4. 建議把它釘選到工具列（拼圖圖示 → 字幕君 → 圖釘）

**每次使用**
```bash
./run_server.sh            # 開著這個終端機視窗不要關
./run_server.sh --lang ja  # 指定影片語言會比較準
./run_server.sh --translator claude  # 改用 Claude 翻譯（預設是本地模型，完全離線）
```
然後在 Chrome **自己按播放**就好。點工具列上的「字幕君」圖示，可以切換顯示模式（原文＋中文／只中文／只原文）、字體大小、影片語言、翻譯引擎，也能看到處理速度、目前已經處理到影片的哪裡。

**運作方式**
- **只處理你自己按播放的影片**：網頁自動播放的影片（廣告、角落的小視窗、推薦影片預覽）不會被處理。
  如果打開網頁時主影片就自動開始播了，畫面上會提示，按一下暫停再播放就會開始產生字幕。
  不想要這個限制，可以在選單取消「只處理我自己按播放的影片」。
- **自動暫停廣告影片**（選單打開「自動暫停不是我按播放的影片」，預設關閉）：網頁自己開始播的影片會直接被暫停，不吵也不佔頻寬；
  滑鼠移過去的預覽照常播。主影片如果是自動播放的也會被停住，自己按一下播放就好。要完整擋廣告建議另外裝 uBlock Origin Lite。
- **字幕還沒好就先暫停**：開頭和快轉到沒處理過的地方時，影片會先停住，等字幕準備好（預設 15 秒，選單裡的「開始播放前先準備」可以調）才自動繼續播，期間按播放也不會動。
  字幕君會依處理速度和影片長度估算要先準備多久，之後盡量不再中途停下來。不想等可以在選單取消。
- **廣告**：YouTube 播廣告時、廣告公司網域的框框、名稱看起來像廣告的播放器、角落浮動的小視窗和直播廣告都會跳過。
- **閒置省電**：30 分鐘沒有人在看影片，伺服器會把模型從記憶體釋放；再開始看時自動重新載入（約 5–10 秒，畫面上會提示）。
  終端機和選單裡都看得到模型目前是「已載入／已釋放／載入中」。用 `--idle-minutes 60` 改時間，`--idle-minutes 0` 永遠不釋放。

**限制**
- Netflix、Disney+、Prime Video、YouTube 付費電影這類 DRM 加密的內容讀不到，請改用模式 B
- 用本地翻譯時，對話很密集的片段可能需要多等一下（處理速度在選單裡看得到）；用 Claude 翻譯會快很多

### 用別台電腦的 Chrome（例如 Linux），Mac 當伺服器

1. Mac 上用 `--lan` 啟動：`./run_server.sh --lang ja --lan`
   終端機會顯示「伺服器位址」（例如 `http://192.168.0.195:8765`）和「連線密碼」。
   第一次 macOS 可能會問「是否允許 Python 接受連線」，選**允許**。
2. 把 `extension` 資料夾複製到那台電腦，用同樣方法載入（開發人員模式 → 載入未封裝項目）。
3. 點字幕君圖示 →「伺服器設定」→ 填入位址和密碼 → 儲存（Chrome 會問是否允許連線，選允許）。

兩台要在同一個網路；Mac 要開著、不能睡眠。密碼存在 `server_key.txt`，想換密碼就刪掉這個檔案再重開。

## B. 擷取系統聲音（即時模式）

```
系統聲音 ──► SystemAudioTap (Swift, Core Audio Process Tap)
              │  48kHz float32
              ▼
           soxr 重取樣 16kHz ─► Silero VAD 斷句 ─► mlx-whisper (large-v3-turbo)
                                                     │ 原文
                                                     ▼
                                       翻譯：Claude API ／ 本地 Qwen (mlx-lm)
                                                     │ 譯文
                                                     ▼
                                          PyQt6 透明置頂字幕 + 選單列控制
```

## 需求
- Apple Silicon Mac，macOS 14.2 以上（Process Tap API）
- Xcode Command Line Tools（`swiftc`）、Homebrew Python 3.12、ffmpeg（只有檔案測試模式需要）

## 安裝
```bash
./setup.sh
```
（這台電腦已經裝好了，包括模型。）換到新電腦時，第一次執行會自動下載模型：whisper-large-v3-turbo 約 1.6GB；如果用本地翻譯，Qwen3.5-4B-4bit 約 3GB（想要翻得更自然可以加 `--local-model mlx-community/gemma-4-e4b-it-4bit`，但比較慢）。

## 模式 B 的使用方式
```bash
./run.sh                       # 擷取系統聲音，用本地模型翻譯（預設）
./run.sh --lang ja             # 指定來源語言：比較準，也比較快（省掉語言偵測）
./run.sh --mode zh             # 只顯示中文（both / zh / src）
./run.sh --translator claude --claude-model claude-haiku-5-5   # 用 Haiku：延遲最低、最便宜
./run.sh --translator auto     # 有 Claude 登入資料就用 Claude，沒有就用本地模型
./run.sh --no-ui               # 不開視窗，在終端機印字幕
./run.sh --source file:影片.mp4 --no-ui   # 用檔案測試
```

**第一次執行**時，macOS 會詢問「系統音訊錄製」權限，請允許。如果不小心按了拒絕，到「系統設定 → 隱私權與安全性 → 螢幕與系統錄音 → 僅系統錄音」把你的終端機（Terminal / VS Code）打開。沒有權限的話不會報錯，只會收到靜音。

### 選單列「字」圖示
- **顯示模式**：原文＋中文／只中文／只原文（可以隨時切換）
- **翻譯引擎**：Claude API／本地模型／不翻譯（可以隨時切換）
- **鎖定字幕位置**：取消勾選後可以拖曳字幕條、拖右下角調整大小；勾回去以後滑鼠會穿透字幕，不會擋到影片操作
- 字體放大／縮小、清除字幕、結束

### Claude API
在環境變數設定 `ANTHROPIC_API_KEY`。預設模型是 `claude-opus-5-5`（effort=low），每句大約送出 200–400 tokens；想要更快、更便宜可以改用 `--claude-model claude-haiku-5-5`。程式會把前 3 句的原文和譯文一起送出當上下文，翻譯會比較連貫。

## 模式 B 的延遲
一句話講完之後：
- 原文：約 **1.6–3 秒**出現（Whisper 每次最少約 1.3s，因為 mlx-whisper 會補滿 30 秒的視窗；用 `--lang` 指定語言可以省掉語言偵測）
- 譯文：
  - 本地 Qwen：再等約 **3–6 秒**。單獨跑一句約 2.6s，但要跟 Whisper 輪流用 M1 的 GPU，連續講話時會變慢
  - Claude：預估約 1–2 秒（翻譯在雲端跑，不搶 GPU；尚未實測）

優先順序：完整句子的辨識 > 翻譯 > 即時預覽。GPU 忙不過來時會先跳過預覽。
如果影片在同一句裡切換語言、中間沒有停頓（很少見），後半段可能會被漏掉。

講話的過程中，原文會以灰字即時預覽。

## 檔案說明
| 路徑 | 用途 |
|---|---|
| `audiotap/SystemAudioTap.swift` | Core Audio Process Tap，把系統輸出混成單聲道 PCM 送到 stdout |
| `subtitler/capture.py` | 音訊來源（system／device／file）與重取樣 |
| `subtitler/segmenter.py` | Silero VAD 斷句：停頓 0.5s 算一句、最長 8s 時從最安靜處切開 |
| `subtitler/asr.py` | mlx-whisper，加上過濾幻覺句子（「ご視聴ありがとうございました」之類） |
| `subtitler/translate.py` | Claude／本地 LLM 翻譯 |
| `subtitler/pipeline.py` | 三條執行緒串接；即時預覽來不及做就丟掉，不會拖慢完整句子 |
| `subtitler/overlay.py` | 字幕視窗、選單列 |
| `subtitler/server.py` | 擴充功能用的本機伺服器：時間軸、排程、30 秒批次辨識、依急迫程度翻譯 |
| `extension/` | Chrome 擴充功能（inject.js 攔截 MSE、content.js 顯示字幕、popup 設定） |
| `legacy/` | 舊版原型（BlackHole 錄音、攔截影片網址） |

## 之後可以改進的方向
- 專門處理日文：把 ASR 換成 `kotoba-whisper`，或用 `--lang ja` 固定語言
- 存成 SRT 字幕檔
- 偵測預設輸出裝置切換（例如插拔耳機）時自動重建 tap，目前需要重新啟動
