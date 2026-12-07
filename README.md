# voice-memos-to-meeting-notes

把語音筆記轉成逐字稿，摘要後寫進 Notion。

```
音檔 -> 本地 Whisper 逐字稿 -> LLM 摘要 -> Notion（REST API 或 MCP）
```

## 需求

- Apple Silicon Mac（轉錄用 `mlx-whisper`）
- Python 3.11 以上、ffmpeg（`setup.sh` 會用 Homebrew 安裝）
- 一個 Notion 帳號
- 摘要用其中一種：[Claude Code](https://claude.com/claude-code)（已登入）或 `ANTHROPIC_API_KEY`
- Optional：[Ollama](https://ollama.com) 本地模型。Claude 額度用完時，改用本地模型做摘要

## 隱私

- 轉錄在本機執行，音檔不會上傳。
- 逐字稿全文會送給摘要用的 LLM 服務與 Notion。
- 如果想完全在本機處理，轉錄時加 `--no-notion`：`python scripts/stt_watch.py --no-notion`。這樣只產生逐字稿，不會呼叫 LLM，也不會寫 Notion。
- 目前沒有「純本地摘要」的選項。Ollama 只在 Claude 額度用完時當備援。
- `inbox/`、`transcripts/`、`logs/`、`.env`、`eval/runs/` 都在 `.gitignore`。不要 commit 它們。
- 錄音前請先取得所有與會者同意，並遵守當地法律與你所屬組織的規定。

## 安裝

```bash
git clone https://github.com/ninacheng222/voice-memos-to-meeting-notes.git
cd voice-memos-to-meeting-notes
./setup.sh                 # 建 venv、裝 requirements.txt、下載模型、設定 launchd
cp .env.example .env       # 填入設定
chmod 600 .env
```

`setup.sh` 會建立 `inbox/`、`transcripts/`、`logs/`。launchd 部分只適用 macOS。其他平台請手動執行 `scripts/stt_watch.py`。

## 設定 Notion

1. 到 <https://www.notion.so/profile/integrations> 建立 internal integration，複製 token，填進 `.env` 的 `NOTION_TOKEN`。
2. 在 Notion 建立一個 database，欄位如下（名稱要完全一致）：

   | 欄位 | 型別 | 說明 |
   |---|---|---|
   | `Meeting name` | Title | 會議標題 |
   | `Date` | Date | 同步當下時間 |
   | `type` | Multi-select | 選項加入 `Mock interview`（模擬面試才會填） |

3. 打開 database 頁面，右上角 `...` -> Connections，加入剛建立的 integration。
4. 取得 database ID：網址格式為 `https://www.notion.so/<workspace>/<DATABASE_ID>?v=...`，取 `?v=` 前面那段 32 字元，填進 `NOTION_DATABASE_ID`。

沒有填 `NOTION_TOKEN` 時，程式改走 `claude -p` + Notion MCP。這條路還要設定 `NOTION_DATA_SOURCE_ID`，且逐字稿全文會經過 LLM、被計 token，不建議。

## `.env` 欄位

見 `.env.example`。

| 變數 | 必填 | 說明 |
|---|---|---|
| `NOTION_TOKEN` | 建議 | Notion integration token |
| `NOTION_DATABASE_ID` | 是（REST） | 目標 database |
| `NOTION_DATA_SOURCE_ID` | 只有 MCP 路徑 | 目標 data source |
| `ANTHROPIC_API_KEY` | 否 | 有填走 API；沒填用本機 `claude -p` |
| `STT_SUMMARY_MODEL` | 否 | `sonnet` / `haiku` / `opus`，自動用該等級最新版 |
| `STT_MINUTES_LANG` | 否 | 紀錄語言，預設繁體中文 |
| `STT_FALLBACK_MODEL` | 否 | Claude 額度用完時改用的 Ollama 模型；填 `off` 關閉。備援摘要品質較差，會在 stderr 印警告 |
| `STT_OLLAMA_URL` | 否 | Ollama 位址 |

## 使用流程

1. 把音檔放進 `inbox/`。資料夾決定語言：

   | 資料夾 | 語言 |
   |---|---|
   | `inbox/en/` | 英文 |
   | `inbox/zh/` | 中文 |
   | `inbox/mix/` | 中英夾雜 |
   | `inbox/` | 自動偵測 |

2. 轉錄：`setup.sh` 已設定 launchd，`inbox/` 有新檔就自動執行。或手動：

   ```bash
   source .venv/bin/activate
   python scripts/stt_watch.py          # 持續監看
   python scripts/stt_watch.py --once   # 處理現有檔案後結束（--force 重轉）
   ```

   轉錄完成後，`stt_watch.py` 會自動摘要並同步到 Notion。只想轉錄就加 `--no-notion`。
   處理完的原始音檔預設移到垃圾桶。用 `STT_ORIGINAL=keep`（保留）或 `delete`（刪除）改變行為。

   輸出在 `transcripts/<名稱>.md`（含 `## 時間軸`）與 `.txt`。
3. 先預覽摘要，不寫 Notion：

   ```bash
   python scripts/notion_sync.py "<名稱>" --dry-run
   ```

4. 同步到 Notion：

   ```bash
   python scripts/notion_sync.py "<名稱>"     # 單一逐字稿
   python scripts/notion_sync.py --pending    # 所有尚未同步的逐字稿
   python scripts/notion_sync.py --baseline   # 把現有逐字稿標記為已處理（不上傳）
   ```

   同步記錄在 `logs/notion_synced.json`，同一檔案不會重複建頁。

## Notion 頁面長相

![Notion 頁面範例：一段 Mock interview（模擬面試）錄音的摘要](screenshot.png)

*範例：一段模擬面試（Mock interview）錄音，人名與公司皆為虛構。*

- 主頁：Action items（沒有就寫「無」）、Meeting minutes（每段 3–5 個重點，標題帶時間點）
- 子頁「逐字稿 Transcript」：帶時間戳的原文

## 客製化

- 摘要規則在 `scripts/notion_sync.py` 的 `PROMPT`。
- Whisper 的詞彙提示可用 `STT_PROMPT_EN` 等環境變數調整（見 `scripts/stt_watch.py`）。

## 測試

```bash
python3 -m unittest discover -s tests
```

## 摘要模型比較（選用）

`eval/` 可以用同一份 prompt 比較不同模型的摘要。見 `eval/README.md`。

## License

MIT
