#!/usr/bin/env python3
"""Claude vs Ollama 摘要比較工具（不屬於正式流程；產出放 eval/runs/，已被 git 忽略）。

流程：gen -> check -> pack -> judge -> report
  .venv/bin/python eval/eval.py gen --tag claude --backend claude
  .venv/bin/python eval/eval.py gen --tag qwen27b --backend ollama --model qwen3.8:27b
  .venv/bin/python eval/eval.py check
  .venv/bin/python eval/eval.py pack --a claude --b qwen27b
  .venv/bin/python eval/eval.py judge --judge codex          # codex | claude | ollama | manual
  .venv/bin/python eval/eval.py report

需要 opencc（setup.sh 已安裝在 .venv）。詳見 eval/README.md。
"""
import argparse
import difflib
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "scripts"))
import notion_sync as n  # noqa: E402

RUNS = HERE / "runs"  # 產出（含逐字稿與摘要，已被 .gitignore 排除）
OUT, PACK, SCORES, WORK = RUNS / "out", RUNS / "pack", RUNS / "scores", RUNS / "work"
STEMS = []  # 用 --stems 指定逐字稿檔名（不含副檔名）
GLOSSARY = json.loads((HERE / "glossary.json").read_text(encoding="utf-8"))
OLLAMA = "http://localhost:11434/api/chat"
LANG = "繁體中文（專有名詞與英文術語保留英文）"


# ---------- 共用 prompt（兩邊都用同一份，才公平） ----------
def eval_prompt():
    p = n.PROMPT
    new_title = ("格式固定為「公司名 職稱 關卡名稱:細節」（冒號用半形 :），"
                 "例如「Acme Data Analyst Technical screen:SQL 與 A/B test」；")
    p2 = re.sub(r"格式固定為「.*?」，例如.*?；", new_title, p, count=1, flags=re.S)
    assert p2 != p, "title 範例替換失敗"
    rule = ("- 用語：使用台灣慣用的繁體中文詞彙（例如 資料、品質、資訊、軟體、預設、演算法、專案、使用者、資料庫），"
            "不要用大陸用語；stakeholder 等技術術語保留英文不翻譯；資料搬移不要寫成資料遷移。\n")
    marker = "- 辨識可能有錯"
    assert marker in p2
    return p2.replace(marker, rule + marker).replace("__LANG__", LANG)


def load(stem):
    segs = n.load_segments(stem)
    return segs, n.timestamped_text(segs)


def slug(s):
    return re.sub(r"\W+", "_", s).strip("_")


def parse_json(raw):
    return n.parse_json(raw)


# ---------- gen ----------
def ollama_chat(model, prompt, num_ctx=32768, timeout=1800):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
            "think": False, "format": "json", "options": {"temperature": 0.2, "num_ctx": num_ctx}}
    req = urllib.request.Request(OLLAMA, json.dumps(body).encode())
    return json.load(urllib.request.urlopen(req, timeout=timeout))["message"]["content"]


def cmd_gen(a):
    OUT.mkdir(exist_ok=True)
    prompt_tpl = eval_prompt()
    for stem in a.stems:
        _, text = load(stem)
        prompt = prompt_tpl + text
        t = time.time()
        err = None
        try:
            raw = n.run_claude(prompt) if a.backend == "claude" else ollama_chat(a.model, prompt)
        except Exception as e:  # noqa: BLE001
            raw, err = "", str(e)
        secs = round(time.time() - t, 1)
        summary = None
        if raw:
            try:
                summary = parse_json(raw)
            except Exception as e:  # noqa: BLE001
                err = str(e)
        (OUT / f"{slug(stem)}.{a.tag}.json").write_text(json.dumps(
            {"stem": stem, "tag": a.tag, "backend": a.backend, "model": a.model, "seconds": secs,
             "error": err, "summary": summary, "raw": raw}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[gen] {stem} / {a.tag}: {secs}s {'OK' if summary else 'FAIL ' + str(err)}")


# ---------- check（第 1 層：自動檢查） ----------
def norm(s):
    return re.sub(r"[^0-9a-z]", "", s.lower())


def summary_texts(s):
    t = [s.get("title", "")] + list(s.get("action_items", []))
    for sec in s.get("sections", []):
        t.append(sec.get("heading", ""))
        t += sec.get("points", [])
    return [x for x in t if isinstance(x, str)]


def opencc_diffs(text):
    try:
        import opencc
    except ImportError:
        return None
    t2s, s2t = opencc.OpenCC("tw2sp"), opencc.OpenCC("s2twp")
    out = []
    for line in text.split("\n"):
        rt = s2t.convert(t2s.convert(line))
        if rt == line:
            continue
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, line, rt, autojunk=False).get_opcodes():
            if tag == "replace" and i2 - i1 >= 2 and re.search(r"[一-鿿]", line[i1:i2]):
                out.append(f"{line[i1:i2]}→{rt[j1:j2]}")
    return sorted(set(out))


def check_one(stem, summary):
    segs, _ = load(stem)
    transcript = " ".join(x for _, x in segs)
    tnorm, ts_set = norm(transcript), {t for t, _ in segs}
    r = {}
    if not summary:
        return {"json_ok": False}
    r["json_ok"] = True
    title = summary.get("title", "")
    r["title"] = title
    r["title_len"] = len(title)
    r["title_fmt_ok"] = ":" in title and "：" not in title
    r["type"] = summary.get("type")
    secs = summary.get("sections", [])
    r["n_sections"] = len(secs)
    r["points"] = [len(s.get("points", [])) for s in secs]
    r["points_ok"] = all(3 <= c <= 5 for c in r["points"])
    r["bad_ts"] = [s.get("start") for s in secs if s.get("start") not in ts_set]
    texts = summary_texts(summary)
    body = "\n".join(texts)
    nums = {m.replace(",", "") for m in re.findall(r"\d[\d,]*(?:\.\d+)?", body)}
    tnums = {m.replace(",", "") for m in re.findall(r"\d[\d,]*(?:\.\d+)?", transcript)}
    r["unverified_nums"] = sorted(x for x in nums if x not in tnums)
    toks = {m for m in re.findall(r"[A-Za-z][A-Za-z0-9]*", body) if len(m) >= 2}
    r["unverified_en"] = sorted(t for t in toks if norm(t) and norm(t) not in tnorm)
    tw = GLOSSARY["tw_map"]
    hits = []
    for bad, good in tw.items():
        for t in texts:
            if bad in t:
                hits.append(f"{bad}→{good}｜{t[max(0, t.index(bad) - 8):t.index(bad) + 12]}")
                break
    r["tw_hits"] = hits
    r["opencc_hits"] = opencc_diffs(body)
    low = transcript.lower()
    bad_tr = []
    for term, bads in GLOSSARY["keep_english"].items():
        if term.lower() in low:
            bad_tr += [f"{term}→{b}" for b in bads if b in body]
    r["en_translated"] = bad_tr
    r["seconds"] = None
    return r


def cmd_check(a):
    rows = {}
    for f in sorted(OUT.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        res = check_one(d["stem"], d["summary"])
        res["seconds"] = d["seconds"]
        rows[(d["stem"], d["tag"])] = res
    (RUNS / "checks.json").write_text(json.dumps({f"{k[0]}|{k[1]}": v for k, v in rows.items()},
                                                 ensure_ascii=False, indent=2), encoding="utf-8")
    for (stem, tag), r in rows.items():
        print(f"\n== {stem} / {tag} ==")
        for k, v in r.items():
            print(f"  {k}: {v}")
    return rows


# ---------- pack / judge（第 2 層：盲測 A/B） ----------
RUBRIC = """你是嚴格的會議紀錄評審。下面有一份會議逐字稿（自動語音辨識，可能有錯字、沒有講者標記），以及兩份根據它寫成的摘要 A 與 B。
請只依逐字稿判斷，不要用你自己的背景知識補充；不要因為篇幅較長就給高分；兩份摘要的來源你不知道，也不要猜。

評分維度（各 1~5 分，整數）：
- faithfulness：每個說法是否都有逐字稿依據。有推論、補充、張冠李戴（例如把 A 講者的話算成 B 講者）就扣分。5=完全忠實，1=多處捏造。
- coverage：逐字稿的重要主題是否都有涵蓋。5=沒有明顯遺漏，1=漏掉大半。
- specificity：是否保留具體內容（數字、決定、理由、結論）而不是空泛描述。
- concision：語氣是否簡短、條列清楚、沒有冗詞。

另外列出：
- unsupported_claims：摘要中逐字稿沒有依據的句子（逐字引用該句，並簡述原因）；沒有就給空陣列。
- missed_topics：該摘要漏掉的重要主題；沒有就給空陣列。

只輸出一個 JSON 物件，不要 markdown 圍欄、不要其他文字，格式：
{"A": {"faithfulness": 0, "coverage": 0, "specificity": 0, "concision": 0, "unsupported_claims": [{"text": "", "why": ""}], "missed_topics": []},
 "B": {"faithfulness": 0, "coverage": 0, "specificity": 0, "concision": 0, "unsupported_claims": [{"text": "", "why": ""}], "missed_topics": []},
 "preferred": "A 或 B 或 tie", "reason": "一句話"}
"""


def render(s):
    if not s:
        return "(無法解析的輸出)"
    lines = [f"標題：{s.get('title', '')}", f"類型：{s.get('type', '')}", "Action items：" +
             ("；".join(s.get("action_items", [])) or "無")]
    for sec in s.get("sections", []):
        lines.append(f"\n## {sec.get('heading', '')}（{sec.get('start', '')}）")
        lines += [f"- {p}" for p in sec.get("points", [])]
    return "\n".join(lines)


def cmd_pack(a):
    PACK.mkdir(exist_ok=True)
    key = {}
    for stem in a.stems:
        _, text = load(stem)
        summ = {t: json.loads((OUT / f"{slug(stem)}.{t}.json").read_text(encoding="utf-8"))["summary"]
                for t in (a.a, a.b)}
        for order, (ta, tb) in (("AB", (a.a, a.b)), ("BA", (a.b, a.a))):  # 兩種順序都評，抵消位置偏差
            pid = f"{slug(stem)}__{order}"
            prompt = (RUBRIC + f"\n===== 逐字稿 =====\n{text}\n\n===== 摘要 A =====\n{render(summ[ta])}"
                      f"\n\n===== 摘要 B =====\n{render(summ[tb])}\n")
            (PACK / f"{pid}.prompt.txt").write_text(prompt, encoding="utf-8")
            key[pid] = {"stem": stem, "A": ta, "B": tb}
    (PACK / "answer_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[pack] {len(key)} 份評分包 -> {PACK}（answer_key.json 不要給 judge）")


def j_codex(prompt, a):
    WORK.mkdir(exist_ok=True)
    of = WORK / "codex_last.txt"
    of.unlink(missing_ok=True)
    cmd = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
           "-C", str(WORK), "-o", str(of)]
    if a.model:
        cmd += ["-m", a.model]
    r = subprocess.run(cmd + ["-"], input=prompt, capture_output=True, text=True, timeout=1200)
    if not of.exists():
        raise RuntimeError(f"codex 失敗: {(r.stderr or r.stdout)[-400:]}")
    return of.read_text(encoding="utf-8")


def j_claude(prompt, a):
    WORK.mkdir(exist_ok=True)
    cmd = [n.find_claude(), "-p", "--no-session-persistence", "--disable-slash-commands",
           "--tools", "", "--strict-mcp-config", "--model", a.model or "sonnet"]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=1200, cwd=str(WORK))
    if r.returncode:
        raise RuntimeError(f"claude 失敗: {(r.stderr or r.stdout)[:400]}")
    return r.stdout


def j_ollama(prompt, a):
    return ollama_chat(a.model or "qwen3.8:27b", prompt)


def j_manual(prompt, a, pid=None):
    f = RUNS / "responses" / f"{pid}.txt"
    if not f.exists():
        raise FileNotFoundError(f"manual：請把 judge 回覆存到 {f}")
    return f.read_text(encoding="utf-8")


def cmd_judge(a):
    d = SCORES / (a.judge + (f"-{a.model}" if a.model else ""))
    d.mkdir(parents=True, exist_ok=True)
    key = json.loads((PACK / "answer_key.json").read_text(encoding="utf-8"))
    for pid in key:
        dest = d / f"{pid}.json"
        if dest.exists() and not a.force:
            print(f"[judge] {pid}: 已有，略過")
            continue
        prompt = (PACK / f"{pid}.prompt.txt").read_text(encoding="utf-8")
        parsed, raw, err = None, "", None
        for _ in range(2):  # 格式錯就重試一次
            try:
                raw = (j_manual(prompt, a, pid) if a.judge == "manual" else
                       {"codex": j_codex, "claude": j_claude, "ollama": j_ollama}[a.judge](prompt, a))
                parsed, err = parse_json(raw), None
                break
            except Exception as e:  # noqa: BLE001
                err = str(e)
                if a.judge == "manual":
                    break
        dest.write_text(json.dumps({"parsed": parsed, "raw": raw, "error": err}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        print(f"[judge] {pid}: {'OK' if parsed else 'FAIL ' + str(err)[:120]}")


# ---------- report ----------
DIMS = ["faithfulness", "coverage", "specificity", "concision"]


def cmd_report(a):
    key = json.loads((PACK / "answer_key.json").read_text(encoding="utf-8"))
    checks = json.loads((RUNS / "checks.json").read_text(encoding="utf-8")) if (RUNS / "checks.json").exists() else {}
    L = ["# Claude vs Ollama 摘要比較報告", ""]
    L += ["## 第 1 層：自動檢查", "", "| 逐字稿 | 版本 | JSON | title 冒號 | title 長度 | type | 段數 | 每段 3–5 點 | 錯誤時間戳 | 台灣用語違規 | OpenCC 可疑 | 英文被翻譯 | 逐字稿查無（數字/英文） |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, r in sorted(checks.items()):
        stem, tag = k.split("|")
        if not r.get("json_ok"):
            L.append(f"| {stem} | {tag} | ✗ | | | | | | | | | | |")
            continue
        L.append(f"| {stem} | {tag} | ✓ | {'✓' if r['title_fmt_ok'] else '✗'} | {r['title_len']} | {r['type']} | {r['n_sections']} | "
                 f"{'✓' if r['points_ok'] else '✗ ' + str(r['points'])} | {len(r['bad_ts'])} | {len(r['tw_hits'])} | "
                 f"{len(r['opencc_hits'] or [])} | {len(r['en_translated'])} | {len(r['unverified_nums'])}/{len(r['unverified_en'])} |")
    L += ["", "### 細節（需人工看）", ""]
    for k, r in sorted(checks.items()):
        if not r.get("json_ok"):
            continue
        L.append(f"**{k}**  title：`{r['title']}`")
        for name in ("tw_hits", "opencc_hits", "en_translated", "bad_ts", "unverified_nums", "unverified_en"):
            if r.get(name):
                L.append(f"- {name}：{', '.join(map(str, r[name]))}")
        L.append("")
    for jd in sorted(SCORES.glob("*")) if SCORES.exists() else []:
        agg, pref, claims, missed, posflip = {}, {}, {}, {}, {}
        for pid, kk in key.items():
            f = jd / f"{pid}.json"
            if not f.exists():
                continue
            p = json.loads(f.read_text(encoding="utf-8"))["parsed"]
            if not p:
                continue
            for slot in "AB":
                tag, sc = kk[slot], p.get(slot, {})
                for dm in DIMS:
                    if isinstance(sc.get(dm), (int, float)):
                        agg.setdefault(tag, {}).setdefault(dm, []).append(sc[dm])
                claims.setdefault((kk["stem"], tag), []).extend(sc.get("unsupported_claims", []))
                missed.setdefault((kk["stem"], tag), []).extend(sc.get("missed_topics", []))
            w = p.get("preferred")
            win = kk.get(w) if w in ("A", "B") else "tie"
            pref.setdefault(kk["stem"], {})[pid.split("__")[1]] = win
            pref_all = pref.setdefault("_all", {})
            pref_all[win] = pref_all.get(win, 0) + 1
        L += [f"## 第 2 層：judge = {jd.name}", "", "| 版本 | " + " | ".join(DIMS) + " |", "|---|" + "---|" * len(DIMS)]
        for tag, dd in agg.items():
            L.append(f"| {tag} | " + " | ".join(f"{sum(v) / len(v):.2f}" for v in (dd.get(x, [0]) for x in DIMS)) + " |")
        L += ["", f"偏好票數（共 {sum(pref.get('_all', {}).values())} 次判斷）：{pref.get('_all', {})}", ""]
        for stem in STEMS:
            if stem in pref:
                o = pref[stem]
                flag = "" if o.get("AB") == o.get("BA") else "  ⚠ 順序不同結果不同（位置偏差，不穩定）"
                L.append(f"- {stem}：AB 順序→{o.get('AB')}，BA 順序→{o.get('BA')}{flag}")
        L += ["", "### 被指出沒有依據的句子 / 漏掉的主題（去重，需人工查證）", ""]
        for (stem, tag), cl in sorted(claims.items()):
            seen = {c.get("text", "") if isinstance(c, dict) else str(c): c for c in cl}
            L.append(f"**{stem} / {tag}**：{len(seen)} 句有疑義")
            for t, c in seen.items():
                L.append(f"- 「{t}」— {c.get('why', '') if isinstance(c, dict) else ''}")
            ms = sorted({m for m in missed.get((stem, tag), [])})
            if ms:
                L.append(f"- 漏掉：{'；'.join(map(str, ms))}")
            L.append("")
    (RUNS / "report.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--tag", required=True)
    g.add_argument("--backend", choices=["claude", "ollama"], required=True)
    g.add_argument("--model")
    g.add_argument("--stems", nargs="*", default=STEMS)
    sub.add_parser("check")
    p = sub.add_parser("pack")
    p.add_argument("--a", required=True)
    p.add_argument("--b", required=True)
    p.add_argument("--stems", nargs="*", default=STEMS)
    j = sub.add_parser("judge")
    j.add_argument("--judge", choices=["codex", "claude", "ollama", "manual"], required=True)
    j.add_argument("--model")
    j.add_argument("--force", action="store_true")
    sub.add_parser("report")
    a = ap.parse_args()
    RUNS.mkdir(exist_ok=True)
    {"gen": cmd_gen, "check": cmd_check, "pack": cmd_pack, "judge": cmd_judge, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
