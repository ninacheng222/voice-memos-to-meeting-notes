#!/usr/bin/env python3
"""轉錄完成後：LLM 產生 meeting minutes -> 寫入你的 Notion meeting notes database。

每場會議一頁：
  Meeting name = LLM 自動產生的標題      Date = 執行當下時間      type = 模擬面試填 Mock interview，其他留空
  內容： ✅ Action items  ->  📝 Meeting minutes（分段落重點，標題帶時間點）  ->  子頁面「逐字稿 Transcript」（帶時間戳）
  資料來源：transcripts/<名稱>.md 的「## 時間軸」；缺少時退回 .txt

寫入 Notion 的方式（自動選擇）：
  .env 有 NOTION_TOKEN -> 走 Notion REST API（格式固定、逐字稿原樣寫入）
  沒有 NOTION_TOKEN   -> 走 `claude -p` + 已連線的 Notion MCP（免 token；內容由 LLM 照抄寫入）

設定放在同資料夾的 .env（launchd 不會繼承 shell 環境變數）：
  NOTION_TOKEN=secret_xxx            # 選填：有填就走 REST API
  ANTHROPIC_API_KEY=sk-ant-xxx       # 選填：有就走 API，沒有就用本機 `claude -p`
  NOTION_DATABASE_ID=...             # REST 必填：Notion database ID
  NOTION_DATA_SOURCE_ID=...          # MCP 路徑必填：data source ID
  STT_MINUTES_LANG=繁體中文          # 選填：紀錄語言
  STT_SUMMARY_MODEL=sonnet           # 選填：模型等級 sonnet / haiku / opus，不綁版本，永遠用該等級最新版
  STT_FALLBACK_MODEL=<ollama-model>      # 選填：Claude 額度用完 / 被限流時改用本機 Ollama 模型；填 off 關閉
  STT_OLLAMA_URL=http://localhost:11434  # 選填：Ollama 位址

用法：
  python scripts/notion_sync.py --baseline        # 把目前 transcripts/ 內既有逐字稿標記為已處理（不上傳）
  python scripts/notion_sync.py --pending         # 補傳所有尚未同步的逐字稿
  python scripts/notion_sync.py "my-meeting"          # 手動同步單一逐字稿（檔名不含副檔名）
  python scripts/notion_sync.py "my-meeting" --dry-run  # 只呼叫 LLM 並印出將寫入的內容，不碰 Notion
"""
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(os.environ.get("STT_HOME", Path(__file__).resolve().parent.parent))
STATE_FILE = ROOT / "logs" / "notion_synced.json"
NOTION_VERSION = "2022-06-28"

PROMPT = """你是會議紀錄助理。下面是一段會議錄音的逐字稿（自動語音辨識產生，可能有錯字，沒有講者標記）。
請只輸出一個 JSON 物件，不要 markdown 圍欄、不要任何說明文字，格式：
{"title": "...", "type": "", "action_items": ["..."], "sections": [{"heading": "...", "start": "H:MM:SS", "points": ["..."]}]}

規則：
- 紀錄語言：__LANG__
- title：簡短具體的會議標題，20 字左右，不要加日期。若 type 是 Mock interview，格式固定為「主題 角色 階段:細節」（冒號用半形 :），例如「Demo Data Analyst Practice round:SQL 與 A/B test」；主題、角色、階段、細節都只用逐字稿提到的資訊，沒提到的部分省略，不要猜。
- type：若這是模擬面試練習（一人扮演面試官、一人作答的對話）填 "Mock interview"，其他一律填空字串 ""。
- action_items：只列逐字稿中「明確提到」的待辦 / 後續動作，能判斷時附上負責人與期限；沒有就回傳空陣列，不要編造。
- sections：依討論順序分段，每段 heading 是主題，points 為 3~5 個重點；寫具體內容（數字、決定、理由、結論），不要空泛。
- 逐字稿每行開頭的 [H:MM:SS] 是該句開始的時間；section 的 start 填該段開始討論處的時間戳，從逐字稿照抄，不要自己編。
- 用語：使用台灣慣用的繁體中文詞彙（例如 資料、品質、資訊、軟體、預設、演算法、專案、使用者、資料庫），不要用大陸用語；stakeholder 等技術術語保留英文不翻譯；資料搬移不要寫成資料遷移。
- 辨識可能有錯，專有名詞不確定時保持原樣，不要猜。

逐字稿：
"""


# ---------- 設定 / 狀態 ----------

def require_env(name):
    """必填設定；沒有就明確報錯（不提供預設值，避免寫到別人的 database）。"""
    v = os.environ.get(name, "").strip()
    if not v:
        raise RuntimeError(f"缺少 {name}：請在 .env 設定（見 .env.example 與 README）")
    return v


def load_env():
    f = ROOT / ".env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except ValueError as e:
        # 不要靜默重置：否則下次同步會把所有逐字稿當新檔而重複建頁。先備份再中止，讓使用者處理。
        bak = STATE_FILE.with_name(STATE_FILE.name + ".corrupt")
        shutil.copyfile(STATE_FILE, bak)
        raise RuntimeError(f"{STATE_FILE.name} 已損毀（已備份到 {bak.name}）：請修復或還原後再執行") from e


def save_state(state):
    STATE_FILE.parent.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")  # 先寫暫存檔再替換，避免寫到一半損毀
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


# ---------- 時間軸 ----------

TL_RE = re.compile(r"^- `(\d+:\d{2}:\d{2})`\s*(.*)$")


def load_segments(stem, fallback_text=None):
    """讀 transcripts/<stem>.md 的 `## 時間軸` -> [(時間戳, 文字)]；沒有時間軸就退回純文字（時間戳為 None）。"""
    md = ROOT / "transcripts" / f"{stem}.md"
    segs = []
    if md.exists():
        body = md.read_text(encoding="utf-8")
        if "## 時間軸" in body:
            for line in body.split("## 時間軸", 1)[1].splitlines():
                m = TL_RE.match(line.strip())
                if m and m.group(2).strip():
                    segs.append((m.group(1), m.group(2).strip()))
    if not segs:
        text = fallback_text
        if text is None:
            txt = ROOT / "transcripts" / f"{stem}.txt"
            text = txt.read_text(encoding="utf-8") if txt.exists() else ""
        segs = [(None, c) for c in chunk_text(text)]
    return segs


def group_segments(segs, limit=900):
    """把相鄰句子合併成段落（每段不超過 limit 字），每段保留起始時間戳，避免一句一個 block。"""
    groups, ts, buf = [], None, ""
    for t, text in segs:
        if buf and len(buf) + 1 + len(text) > limit:
            groups.append((ts, buf))
            buf, ts = "", None
        if not buf:
            ts = t
        buf = f"{buf} {text}".strip()
    if buf:
        groups.append((ts, buf))
    return groups


def timestamped_text(segs):
    return "\n".join(f"[{t}] {x}" if t else x for t, x in segs)


# ---------- LLM ----------

class QuotaError(RuntimeError):
    """Claude 額度用完 / 被限流 / 服務過載：這類錯誤才會 fallback 到本機 Ollama。"""


QUOTA_RE = re.compile(r"usage limit|rate.?limit|quota|credit balance|overloaded|limit reached|too many requests"
                      r"|\b429\b|\b529\b", re.I)


def find_claude():
    candidates = [shutil.which("claude"), str(Path.home() / ".local/bin/claude"),
                  "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    c = next((c for c in candidates if c and Path(c).exists()), None)
    if not c:
        raise RuntimeError("找不到 claude CLI，也沒有設定 ANTHROPIC_API_KEY")
    return c


def run_claude(prompt, allowed=None, timeout=900):
    cmd = [find_claude(), "-p", "--no-session-persistence", "--disable-slash-commands",
           "--model", os.environ.get("STT_SUMMARY_MODEL", "sonnet")]
    if allowed:
        cmd += ["--allowedTools", ",".join(allowed)]
    else:  # 純摘要：不需要任何工具 / MCP，省掉 tool 定義的 input tokens
        cmd += ["--tools", "", "--strict-mcp-config"]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=str(ROOT))
    msg = (r.stderr or "") + (r.stdout or "")
    if r.returncode or (len(r.stdout.strip()) < 300 and QUOTA_RE.search(r.stdout)):
        err = f"claude -p 失敗: {(r.stderr or r.stdout)[:400]}"
        raise (QuotaError if QUOTA_RE.search(msg) else RuntimeError)(err)
    return r.stdout


def api_model(key):
    """等級名（sonnet/haiku/opus）-> 該等級最新的完整 model id（/v1/models 由新到舊）；給完整 id 就直接用。"""
    tier = os.environ.get("STT_SUMMARY_MODEL", "sonnet")
    if tier.startswith("claude-"):
        return tier
    req = urllib.request.Request("https://api.anthropic.com/v1/models", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=30) as r:
        ids = [m["id"] for m in json.load(r)["data"]]
    return next((i for i in ids if tier in i), tier)


def call_claude(prompt):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        body = json.dumps({"model": api_model(key),
                           "max_tokens": 8000,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)["content"][0]["text"]
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 529) or QUOTA_RE.search(detail):
                raise QuotaError(f"Anthropic API {e.code}: {detail}") from e
            raise
    return run_claude(prompt)


def ollama_llm(prompt, model):
    """本機 Ollama：關 thinking（否則慢 2 倍以上且沒有更好）、要求 JSON、context 開夠大。"""
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
                       "think": False, "format": "json",
                       "options": {"temperature": 0.2, "num_ctx": 32768}}).encode()
    url = os.environ.get("STT_OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/chat"
    with urllib.request.urlopen(urllib.request.Request(url, body), timeout=1800) as r:
        return json.load(r)["message"]["content"]


def call_llm(prompt):
    """預設用 Claude；只有額度 / 限流類錯誤才 fallback 到本機 Ollama（STT_FALLBACK_MODEL，off 關閉）。"""
    try:
        return call_claude(prompt)
    except QuotaError as e:
        model = os.environ.get("STT_FALLBACK_MODEL", "qwen3.8:27b")
        if model.lower() in ("", "off"):
            raise
        print(f"[警告] Claude 額度或限流（{str(e)[:120]}），改用本機 Ollama {model}；"
              f"品質通常較差，請檢查摘要", file=sys.stderr)
        try:
            return ollama_llm(prompt, model)
        except Exception as oe:  # noqa: BLE001
            raise RuntimeError(f"Claude 額度用完，且 Ollama fallback 也失敗：{oe}（原錯誤：{e}）") from oe


def parse_json(raw):
    s, e = raw.find("{"), raw.rfind("}")
    if s < 0 or e < s:
        raise ValueError(f"LLM 沒有回傳 JSON: {raw[:200]!r}")
    return json.loads(raw[s:e + 1])


def summarize(text):
    lang = os.environ.get("STT_MINUTES_LANG", "繁體中文（專有名詞與英文術語保留英文）")
    return parse_json(call_llm(PROMPT.replace("__LANG__", lang) + text))


# ---------- Notion blocks ----------

def rt(text):
    return [{"type": "text", "text": {"content": text[:2000]}}]


def rt_full(text, limit=2000):
    """逐字稿用：超過單一 rich_text 上限時切成多段，不截斷。"""
    return [{"type": "text", "text": {"content": text[i:i + limit]}} for i in range(0, len(text), limit)] or rt("")


def heading(level, text):
    return {"object": "block", "type": f"heading_{level}", f"heading_{level}": {"rich_text": rt(text)}}


def para(text):
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt(text)}}


def bullet(text):
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rt(text)}}


def todo(text):
    return {"object": "block", "type": "to_do", "to_do": {"rich_text": rt(text), "checked": False}}


def transcript_block(ts, text):
    rich = ([{"type": "text", "text": {"content": ts}, "annotations": {"code": True}},
             {"type": "text", "text": {"content": " "}}] if ts else []) + rt_full(text)
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rich}}


def chunk_text(text, limit=700):
    """逐字稿切成約 limit 字的段落（盡量在句尾切），每段遠低於 Notion 2000 字上限。"""
    parts, buf = [], ""
    for s in re.split(r"(?<=[.!?。！？])\s+", text.strip()):
        while len(s) > limit:
            if buf:
                parts.append(buf)
                buf = ""
            parts.append(s[:limit])
            s = s[limit:]
        if buf and len(buf) + 1 + len(s) > limit:
            parts.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}".strip()
    if buf:
        parts.append(buf)
    return parts


def minutes_blocks(summary):
    blocks = [heading(2, "✅ Action items")]
    items = [i for i in (summary.get("action_items") or []) if str(i).strip()]
    blocks += [todo(str(i)) for i in items] or [para("無")]
    blocks.append(heading(2, "📝 Meeting minutes"))
    for sec in summary.get("sections") or []:
        start = str(sec.get("start") or "").strip()
        head = str(sec.get("heading", "")) or "重點"
        blocks.append(heading(3, f"{head}（{start}）" if re.fullmatch(r"\d+:\d{2}:\d{2}", start) else head))
        blocks += [bullet(str(p)) for p in sec.get("points") or []]
    return blocks


# ---------- Notion API ----------

def notion(method, path, payload=None):
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path,
        json.dumps(payload).encode() if payload is not None else None, method=method,
        headers={"Authorization": f"Bearer {os.environ['NOTION_TOKEN']}",
                 "Notion-Version": NOTION_VERSION, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Notion {e.code}: {e.read().decode()[:400]}") from None


def append_rest(block_id, blocks, start=100, progress=None):
    """從 start 起每 100 個 block 一批附加；每批成功後呼叫 progress(下一個 index)，讓失敗可從該處續傳。"""
    for i in range(start, len(blocks), 100):
        notion("PATCH", f"/blocks/{block_id}/children", {"children": blocks[i:i + 100]})
        if progress:
            progress(min(i + 100, len(blocks)))


# ---------- Notion MCP 後端（沒有 NOTION_TOKEN 時使用：claude -p + 已連線的 Notion connector） ----------

_server = None

CARRIER = """你是搬運工，不是編輯。請依序呼叫下列 Notion MCP 工具，參數（尤其 content）逐字照抄：不要改寫、翻譯、修正錯字、增刪或重新排版。
參數中的 <STEP1_PAGE_ID> 請換成步驟 1 回傳的頁面 id。
全部完成後，只回覆一行 JSON：{"id": "<步驟 1 建立的頁面 id>", "url": "<該頁面 url>"}，不要任何其他文字。任何一步失敗就回覆 {"error": "原因"}。

__STEPS__
"""

_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>#|$~:&])")


def md_escape(text, collapse=True):
    """Notion-flavored markdown 跳脫：逐字稿裡的 < * _ ` : 等字元否則會被當成語法。
    collapse=False 時保留原本的空白（逐字稿用）。"""
    t = _MD_SPECIAL.sub(r"\\\1", " ".join(str(text).split()) if collapse else str(text))
    t = re.sub(r"^([-+])", r"\\\1", t)
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", t)


def section_heading(sec):
    start = str(sec.get("start") or "").strip()
    head = str(sec.get("heading", "")) or "重點"
    return f"{head}（{start}）" if re.fullmatch(r"\d+:\d{2}:\d{2}", start) else head


def minutes_markdown(summary):
    parts = ["## ✅ Action items"]
    items = [str(i) for i in (summary.get("action_items") or []) if str(i).strip()]
    parts.append("\n".join(f"- [ ] {md_escape(i)}" for i in items) if items else "無")
    parts.append("## 📝 Meeting minutes")
    for sec in summary.get("sections") or []:
        parts.append(f"### {md_escape(section_heading(sec))}")
        pts = [str(p) for p in sec.get("points") or [] if str(p).strip()]
        if pts:
            parts.append("\n".join(f"- {md_escape(p)}" for p in pts))
    return "\n\n".join(parts) + "\n"


def transcript_md_chunks(groups, budget=12000):
    chunks, cur, size = [], [], 0
    for ts, text in groups:
        para = (f"`{ts}` " if ts else "") + md_escape(text, collapse=False)
        if cur and size + len(para) > budget:
            chunks.append("\n\n".join(cur))
            cur, size = [], 0
        cur.append(para)
        size += len(para) + 2
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def notion_server():
    """找出 Claude Code 裡已連線的 Notion MCP server 名稱（例如 claude.ai Notion -> claude_ai_Notion）。"""
    global _server
    if _server:
        return _server
    name = os.environ.get("STT_NOTION_MCP_SERVER")
    if not name:
        r = subprocess.run([find_claude(), "mcp", "list"], capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        for line in r.stdout.splitlines():
            head = line.split(": ", 1)[0]
            if "notion" in head.lower() and "connected" in line.lower() and "failed" not in line.lower():
                name = head.strip()
                break
    if not name:
        raise RuntimeError("`claude mcp list` 裡找不到已連線的 Notion；請連線 Notion，或在 .env 設 NOTION_TOKEN")
    _server = re.sub(r"[^A-Za-z0-9_-]", "_", name)
    return _server


def run_notion_steps(steps):
    server = notion_server()
    allowed = [f"mcp__{server}__notion-create-pages", f"mcp__{server}__notion-update-page"]
    rendered = "\n\n".join(f"步驟 {i}：呼叫 {tool}，參數：\n{json.dumps(args, ensure_ascii=False)}"
                           for i, (tool, args) in enumerate(steps, 1))
    out = parse_json(run_claude(CARRIER.replace("__STEPS__", rendered), allowed, timeout=1800))
    if out.get("error") or not out.get("id"):
        raise RuntimeError(f"Notion MCP 寫入失敗: {out}")
    return out


def mcp_create_main(title, now, summary, is_mock=False):
    ds = require_env("NOTION_DATA_SOURCE_ID")
    return run_notion_steps([("notion-create-pages", {
        "parent": {"data_source_id": ds},
        "pages": [{"properties": {"Meeting name": title, "date:Date:start": now, "date:Date:is_datetime": 1,
                                  **({"type": json.dumps(["Mock interview"])} if is_mock else {})},
                   "content": minutes_markdown(summary)}]})])


def mcp_create_transcript(page_id, segs):
    chunks = transcript_md_chunks(group_segments(segs))
    steps = [("notion-create-pages", {"parent": {"page_id": page_id},
                                      "pages": [{"properties": {"title": "逐字稿 Transcript"}, "icon": "🎙️",
                                                 "content": chunks[0]}]})]
    steps += [("notion-update-page", {"page_id": "<STEP1_PAGE_ID>", "command": "insert_content",
                                      "content": c, "position": {"type": "end"}}) for c in chunks[1:]]
    return run_notion_steps(steps)


# ---------- 主流程 ----------

def publish(stem, text=None, dry_run=False, include_skipped=False):
    load_env()
    segs = load_segments(stem, text)
    if not segs:
        raise RuntimeError("逐字稿為空")
    state = load_state()
    st = state.get(stem, {})
    if st.get("skipped") and include_skipped:  # 手動指定的檔名：即使先前被 --baseline 略過也照做
        st = {}
    if st.get("done") or st.get("skipped"):
        return st
    backend = "api" if os.environ.get("NOTION_TOKEN") else "mcp"  # 有 token 走 REST（0 token）；否則 MCP 要再花 LLM tokens
    if backend == "mcp" and not dry_run:
        print("警告: 未設定 NOTION_TOKEN，寫入 Notion 會經過 LLM，逐字稿全文會被當成 tokens 計費；建議設定 NOTION_TOKEN", file=sys.stderr)

    if not st.get("page_id"):
        summary = summarize(timestamped_text(segs))
        title = (str(summary.get("title") or stem).strip())[:100]
        is_mock = str(summary.get("type", "")).strip() == "Mock interview"
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        if dry_run:
            print(json.dumps({"backend": backend, "title": title, "date": now, "summary": summary},
                             ensure_ascii=False, indent=2))
            return {}
        if backend == "api":
            blocks = minutes_blocks(summary)
            page = notion("POST", "/pages", {
                "parent": {"database_id": require_env("NOTION_DATABASE_ID")},
                "properties": {"Meeting name": {"title": rt(title)}, "Date": {"date": {"start": now}},
                               **({"type": {"multi_select": [{"name": "Mock interview"}]}} if is_mock else {})},
                "children": blocks[:100]})
            # 先記下 page_id 與尚未附加的 blocks，再續傳；中途失敗時下次不會重複建頁
            st = {"page_id": page["id"], "url": page.get("url"), "main_rest": blocks[100:]}
        else:
            page = mcp_create_main(title, now, summary, is_mock)
            st = {"page_id": page["id"], "url": page.get("url")}
        state[stem] = st
        save_state(state)

    if st.get("main_rest"):  # 主頁剩餘 blocks（>100 個時）
        rest = st["main_rest"]

        def main_progress(n):
            st["main_rest"] = rest[n:]
            save_state(state)
        append_rest(st["page_id"], rest, start=0, progress=main_progress)
        st.pop("main_rest")
        state[stem] = st
        save_state(state)

    if dry_run:  # 已有 page_id 時，預覽模式也不可建立子頁或寫入 state
        print(f"[dry-run] {stem}: 主頁已存在，待補建逐字稿子頁")
        return st

    if not st.get("done"):  # 逐字稿子頁面（獨立步驟：失敗時重試不會重複建立主頁）
        if backend == "api":
            tblocks = [transcript_block(t, x) for t, x in group_segments(segs)]
            if not st.get("sub_id"):
                sub = notion("POST", "/pages", {"parent": {"page_id": st["page_id"]}, "icon": {"type": "emoji", "emoji": "🎙️"},
                                                "properties": {"title": {"title": rt("逐字稿 Transcript")}},
                                                "children": tblocks[:100]})
                # 先記下子頁 id 與已附加的位置，附加中途失敗時從斷點續傳，不重複建頁
                st.update(sub_id=sub["id"], sub_off=min(100, len(tblocks)), sub_url=sub.get("url"))
                state[stem] = st
                save_state(state)

            def sub_progress(n):
                st["sub_off"] = n
                save_state(state)
            append_rest(st["sub_id"], tblocks, start=st.get("sub_off", 100), progress=sub_progress)
            sub = {"url": st.get("sub_url")}
        else:
            sub = mcp_create_transcript(st["page_id"], segs)
        st["transcript_url"] = sub.get("url")
        for k in ("sub_id", "sub_off", "sub_url"):
            st.pop(k, None)
        st["done"] = True
        state[stem] = st
        save_state(state)
    return st


def pending_stems():
    state = load_state()
    for p in sorted((ROOT / "transcripts").glob("*.txt")):
        s = state.get(p.stem, {})
        if not (s.get("done") or s.get("skipped")):
            yield p.stem


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if "--baseline" in flags:
        state = load_state()
        for stem in pending_stems():
            state[stem] = {"skipped": True}
            print("標記為已處理（不上傳）:", stem)
        save_state(state)
        return
    stems = list(pending_stems()) if "--pending" in flags else args
    if not stems:
        print(__doc__)
        return
    for stem in stems:
        try:
            r = publish(stem, dry_run="--dry-run" in flags, include_skipped="--pending" not in flags)
            print("完成:", stem, r.get("url", ""))
        except Exception as e:  # noqa: BLE001
            print(f"失敗: {stem}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
