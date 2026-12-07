# eval：摘要模型比較工具

比較不同 LLM（例如 Claude vs 本機 Ollama）對同一份逐字稿的摘要品質。不屬於正式流程

## 檔案

| 檔案 | 說明 |
|---|---|
| `eval.py` | 比較工具（gen / check / pack / judge / report） |
| `glossary.json` | `tw_map`：大陸用語 → 台灣用語（出現就算違規）；`keep_english`：應保留英文的術語及不該出現的中文譯法（軟性警告） |
| `runs/` | 所有產出。**含逐字稿與摘要全文，已被 `.gitignore` 排除，不要 commit** |

## 流程

```bash
PY=.venv/bin/python
$PY eval/eval.py gen --tag claude --backend claude                           # 摘要（用 --stems 指定逐字稿檔名）
$PY eval/eval.py gen --tag qwen27b --backend ollama --model qwen3.8:27b
$PY eval/eval.py check                                                       # 第 1 層：自動檢查
$PY eval/eval.py pack --a claude --b qwen27b                                 # 產生盲測評分包（A/B 兩種順序都評）
$PY eval/eval.py judge --judge codex                                         # 第 2 層：judge 打分
$PY eval/eval.py report                                                      # 彙整 -> eval/runs/report.md
```

兩邊用同一份 prompt（取自 `scripts/notion_sync.py` 的 `PROMPT`），才公平

## 第 1 層：自動檢查

JSON 可解析、title 用半形冒號、每段 3–5 點、`start` 時間戳真的存在於逐字稿、台灣用語違規（`glossary.json`）、英文術語被翻成中文、數字與英文專有名詞逐字稿查無（疑似幻覺，需人工看）
OpenCC 來回轉換只當參考：單字誤報多，且「存取→訪問」這類其實是台灣用法。

## 第 2 層：judge

`--judge` 可選：

- `codex`：`codex exec`
- `claude`：`claude -p`
- `ollama`：本機模型（`--model` 指定）
- `manual`：自己貼評分包給任何工具，把回覆存成 `eval/runs/responses/<id>.txt`

評分包在 `eval/runs/pack/*.prompt.txt`；「A 是誰」只存在 `answer_key.json`，judge 看不到。每份逐字稿以 AB、BA 兩種順序各評一次，順序不同結果不同代表有位置偏差
評分包含逐字稿全文，會送到 judge 所用的服務。

## 限制

- 樣本只有兩份逐字稿，且同時是 glossary 的參考來源，結論只能當方向
- judge 若與受測模型同一家，可能偏袒；建議用不同家的 judge，或多個 judge 對照
