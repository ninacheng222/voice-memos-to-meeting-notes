#!/usr/bin/env python3
"""監看 inbox/：放進 mp4/m4a/mov/mp3/wav... 就用本地 Whisper 轉成 .md + .txt。

語言策略（解決「全英文被當中文轉」的問題）：
  1. 每個檔案單獨偵測語言：沿整段音檔均勻取樣多個 30 秒視窗投票，
     不像 Whisper 預設只看開頭 30 秒（開頭常是靜音/寒暄，容易判錯）。
  2. 判定結果 -> en（純英文）/ zh（純中文）/ mix（中英夾雜）。
  3. 可用子資料夾強制指定，優先於自動偵測：
       inbox/en/   一律英文
       inbox/zh/   一律中文
       inbox/mix/  一律中英夾雜
       inbox/      自動偵測
  4. 全域覆寫：STT_LANG=en|zh|mix|auto（預設 auto）

用法:
  python scripts/stt_watch.py            # 持續監看
  python scripts/stt_watch.py --once     # 處理 inbox 現有檔案後結束
  python scripts/stt_watch.py --once --force   # 忽略既有逐字稿，全部重轉
"""
import argparse
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

EXTS = {".mp4", ".m4a", ".mov", ".m4v", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".webm", ".mkv"}
ROOT = Path(os.environ.get("STT_HOME", Path(__file__).resolve().parent.parent))
MODEL = os.environ.get("STT_MODEL", "mlx-community/whisper-large-v3-turbo")
LANG = os.environ.get("STT_LANG", "auto").lower()  # auto / en / zh / mix
ORIGINAL = os.environ.get("STT_ORIGINAL", "trash")  # trash / delete / keep
FOLDER_MODES = {"en": "en", "zh": "zh", "mix": "mix"}

# 各模式的 prompt：只放術語表，不放敘述句，避免模型把 prompt 內容「念」出來
PROMPTS = {
    "en": os.environ.get("STT_PROMPT_EN", "Technical discussion. Terms: Python, LLM, RAG, API, PyTorch, embeddings, fine-tuning."),
    "zh": os.environ.get("STT_PROMPT_ZH", "以下是繁體中文的逐字稿。"),
    "mix": os.environ.get("STT_PROMPT_MIX", "以下是繁體中文會議逐字稿，夾雜 English 術語，例如 Python、LLM、RAG、API。"),
}

# Whisper 在靜音/片頭常見的幻覺字串（字幕組、頻道片頭等）
HALLUCINATIONS = [
    r"优优独播剧场.*", r"優優獨播劇場.*", r"YoYo Television.*", r"字幕志愿者", r"字幕志願者", r"中文字幕由.*?提供",
    r"请不吝点赞", r"請不吝點贊", r"訂閱.*?頻道", r"订阅.*?频道", r"明鏡與點點", r"Amara\.org",
    r"Thanks for watching[.!]?", r"Thank you for watching[.!]?", r"Please subscribe[^.]*\.?",
]
HALLU_RE = re.compile("|".join(HALLUCINATIONS), re.IGNORECASE | re.DOTALL)
# 連續重複：同一個 1~8 字元片段重複 6 次以上（如 "C.C.C.C..."、"嗯嗯嗯嗯..."）
REPEAT_RE = re.compile(r"(.{1,8}?)\1{5,}", re.DOTALL)


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def ts(sec):
    return str(timedelta(seconds=int(sec)))


# ---------- 語言判定（純函式，可單獨測試） ----------

def decide_mode(window_langs, min_minor=0.12):
    """window_langs: 每個有語音的視窗的 top 語言代碼列表（如 ['en','en','zh']）。
    只看 en / zh（含 yue 視為 zh）；少數語言占比 < min_minor 視為雜訊。回傳 (mode, stats)。"""
    norm = ["zh" if l in ("zh", "yue") else l for l in window_langs]
    n_en, n_zh = norm.count("en"), norm.count("zh")
    total = n_en + n_zh
    stats = {"windows": len(window_langs), "en": n_en, "zh": n_zh}
    if total == 0:  # 都不是中英：交給 Whisper 自己偵測
        return "auto", stats
    zh_ratio = n_zh / total
    if zh_ratio < min_minor:
        return "en", stats
    if zh_ratio > 1 - min_minor:
        return "zh", stats
    return "mix", stats


def clean_segments(segments, no_speech_thr=0.6, logprob_thr=-1.0, comp_thr=2.4):
    """丟掉幻覺/重複段落，並壓縮殘留的連續重複。回傳 (kept_segments, dropped_count)。"""
    kept, dropped = [], 0
    for s in segments:
        text = s.get("text", "")
        if s.get("no_speech_prob", 0) > no_speech_thr and s.get("avg_logprob", 0) < logprob_thr:
            dropped += 1
            continue
        if s.get("compression_ratio", 0) > comp_thr + 1.0:  # 明顯在鬼打牆
            dropped += 1
            continue
        text = HALLU_RE.sub("", text)
        text = REPEAT_RE.sub(r"\1", text)
        if not text.strip():
            dropped += 1
            continue
        kept.append({**s, "text": text})
    return kept, dropped


_opencc = None


def to_traditional(text):
    """簡轉繁（台灣用語）。沒裝 opencc 就原樣返回。"""
    global _opencc
    if _opencc is None:
        try:
            from opencc import OpenCC
            _opencc = OpenCC("s2twp")
        except Exception:  # noqa: BLE001
            _opencc = False
    return _opencc.convert(text) if _opencc else text


# ---------- 轉錄 ----------

def detect_mode(audio, max_windows=8):
    """沿整段音檔均勻取樣視窗，逐窗偵測語言後投票。audio 為 16k mono float32 mx.array。"""
    import mlx.core as mx
    import numpy as np
    from mlx_whisper.audio import N_FRAMES, N_SAMPLES, SAMPLE_RATE, log_mel_spectrogram, pad_or_trim
    from mlx_whisper.transcribe import ModelHolder

    model = ModelHolder.get_model(MODEL, mx.float16)
    wav = np.array(audio)
    dur = len(wav) / SAMPLE_RATE
    if dur <= 30:
        starts = [0.0]
    else:
        n = min(max_windows, max(2, int(dur // 30)))
        starts = np.linspace(min(5.0, dur / 4), max(5.0, dur - 35), n).tolist()
    langs = []
    for st in starts:
        chunk = wav[int(st * SAMPLE_RATE): int(st * SAMPLE_RATE) + N_SAMPLES]
        if len(chunk) < SAMPLE_RATE * 3 or float(np.sqrt(np.mean(chunk ** 2))) < 0.004:
            continue  # 太短或幾乎靜音，語言判斷不可靠
        mel = pad_or_trim(log_mel_spectrogram(chunk, n_mels=model.dims.n_mels), N_FRAMES, axis=-2).astype(mx.float16)
        _, probs = model.detect_language(mel)
        langs.append(max(probs, key=probs.get))
    return decide_mode(langs)


def transcribe(path: Path, forced_mode=None):
    import mlx_whisper
    from mlx_whisper.audio import load_audio

    audio = load_audio(str(path))  # 只解碼一次，偵測與轉錄共用
    mode, stats = (forced_mode, None) if forced_mode else detect_mode(audio)
    log(f"語言模式: {mode}" + (f"  (偵測視窗 {stats})" if stats else "  (手動指定)"))

    kwargs = dict(path_or_hf_repo=MODEL, condition_on_previous_text=False, verbose=False)
    if mode in PROMPTS:
        kwargs["initial_prompt"] = PROMPTS[mode]
    kwargs["language"] = {"en": "en", "zh": "zh", "mix": "zh"}.get(mode)  # auto -> None
    result = mlx_whisper.transcribe(audio, **kwargs)
    return result, mode


def resolve_forced_mode(path: Path, inbox: Path):
    """子資料夾 > STT_LANG；都沒有則回傳 None（自動偵測）。"""
    rel = path.relative_to(inbox).parts
    if len(rel) > 1 and rel[0].lower() in FOLDER_MODES:
        return FOLDER_MODES[rel[0].lower()]
    return LANG if LANG in ("en", "zh", "mix") else None


def process(path: Path, inbox: Path, out_dir: Path, notion=True):
    log(f"轉錄中: {path.name}")
    t0 = time.time()
    result, mode = transcribe(path, resolve_forced_mode(path, inbox))
    segs, dropped = clean_segments(result.get("segments", []))
    if mode in ("zh", "mix"):
        for s in segs:
            s["text"] = to_traditional(s["text"])
    text = "".join(s["text"] for s in segs).strip()
    if dropped:
        log(f"已過濾 {dropped} 個疑似幻覺/重複段落")

    stem = path.stem
    (out_dir / f"{stem}.txt").write_text(text + "\n", encoding="utf-8")
    lines = [f"# {stem}", "", f"- 來源檔案: {path.name}", f"- 轉錄時間: {datetime.now():%Y-%m-%d %H:%M}",
             f"- 模型: {MODEL}", f"- 語言模式: {mode}", "", "## 逐字稿", "", text, "", "## 時間軸", ""]
    lines += [f"- `{ts(s['start'])}` {s['text'].strip()}" for s in segs]
    (out_dir / f"{stem}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    notion_ok = True
    if text and notion:  # 轉錄完 -> 產生 meeting minutes 並寫入 Notion（失敗不影響逐字稿；下次觸發會補傳）
        try:
            import notion_sync
            res = notion_sync.publish(stem, text)
            log(f"已寫入 Notion: {res.get('url', '')}")
        except Exception as e:  # noqa: BLE001
            notion_ok = False
            log(f"Notion 同步失敗（逐字稿已保存，之後可執行 scripts/notion_sync.py --pending 補傳）: {e}")

    if not text:
        log(f"警告: {path.name} 轉錄結果為空，保留原檔")
    elif not notion_ok:
        log(f"Notion 尚未成功，保留原檔 {path.name} 以免遺失")
    elif ORIGINAL == "delete":
        path.unlink()
    elif ORIGINAL == "trash":
        trash = Path.home() / ".Trash"
        dest = trash / path.name
        if dest.exists():
            dest = trash / f"{path.stem}_{int(time.time())}{path.suffix}"
        shutil.move(str(path), str(dest))
    log(f"完成: {stem}.md ({time.time() - t0:.0f}s)")


def iter_inbox(inbox: Path):
    for p in sorted(inbox.rglob("*")):
        if p.is_file() and p.suffix.lower() in EXTS and not p.name.startswith("."):
            yield p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--no-notion", action="store_true", help="只轉錄，不呼叫 LLM、不寫 Notion（逐字稿與摘要都留在本機）")
    ap.add_argument("--force", action="store_true", help="忽略既有逐字稿，重新轉錄")
    ap.add_argument("--interval", type=float, default=5)
    args = ap.parse_args()

    inbox, out_dir = ROOT / "inbox", ROOT / "transcripts"
    inbox.mkdir(exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    for m in FOLDER_MODES:
        (inbox / m).mkdir(exist_ok=True)
    log(f"監看中: {inbox}  (輸出 -> {out_dir})  語言: {LANG}")

    def todo(p):
        return args.force or not (out_dir / f"{p.stem}.md").exists()

    sizes, failed = {}, set()
    while True:
        for p in iter_inbox(inbox):
            if p in failed or not todo(p):
                continue
            size = p.stat().st_size
            if sizes.get(p) != size:  # 大小連續兩次相同才視為複製完成
                sizes[p] = size
                continue
            try:
                process(p, inbox, out_dir, notion=not args.no_notion)
            except Exception as e:  # noqa: BLE001
                log(f"失敗: {p.name}: {e}")
                failed.add(p)
            sizes.pop(p, None)
            if args.force and ORIGINAL != "keep":
                failed.add(p)  # --force 下避免同一檔重複處理
        if args.once:
            pending = [p for p in iter_inbox(inbox) if p not in failed and todo(p)]
            if not pending:
                break
            time.sleep(1)
        else:
            time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
