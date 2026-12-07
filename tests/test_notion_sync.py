import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import notion_sync as ns  # noqa: E402

SEGS = [("0:00:01", "你好"), ("0:00:05", "今天討論 RAG"), ("0:00:09", "結束")]


class TempRoot(unittest.TestCase):
    """把 ROOT / STATE_FILE 指到暫存資料夾，避免碰到真實 .env 與 logs。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "transcripts").mkdir()
        for target, val in (("ROOT", self.root), ("STATE_FILE", self.root / "logs" / "notion_synced.json")):
            p = mock.patch.object(ns, target, val)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("NOTION_TOKEN", "ANTHROPIC_API_KEY", "STT_SUMMARY_MODEL"):
            os.environ.pop(k, None)
        os.environ["NOTION_DATABASE_ID"] = "test-db-id"
        os.environ["NOTION_DATA_SOURCE_ID"] = "test-ds-id"
        self.addCleanup(self.tmp.cleanup)

    def write_md(self, stem, lines):
        body = "# x\n\n## 逐字稿\n\nfoo\n\n## 時間軸\n\n" + "\n".join(f"- `{t}` {x}" for t, x in lines) + "\n"
        (self.root / "transcripts" / f"{stem}.md").write_text(body, encoding="utf-8")


class TestSegments(TempRoot):
    def test_load_from_timeline(self):
        self.write_md("a", SEGS)
        self.assertEqual(ns.load_segments("a"), SEGS)

    def test_ignores_text_before_timeline(self):
        self.write_md("a", SEGS)
        self.assertNotIn("foo", [t for _, t in ns.load_segments("a")])

    def test_fallback_to_txt(self):
        (self.root / "transcripts" / "a.txt").write_text("Hello. World.", encoding="utf-8")
        segs = ns.load_segments("a")
        self.assertTrue(segs and all(t is None for t, _ in segs))

    def test_fallback_text_arg(self):
        self.assertEqual(ns.load_segments("missing", "Hi there."), [(None, "Hi there.")])

    def test_group_keeps_first_timestamp_and_limit(self):
        g = ns.group_segments([("0:00:01", "a" * 500), ("0:00:02", "b" * 500), ("0:00:03", "c")], limit=900)
        self.assertEqual([t for t, _ in g], ["0:00:01", "0:00:02"])
        self.assertTrue(all(len(x) <= 900 for _, x in g))

    def test_group_merges_short(self):
        g = ns.group_segments(SEGS)
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0][0], "0:00:01")

    def test_timestamped_text(self):
        self.assertEqual(ns.timestamped_text([("0:00:01", "a"), (None, "b")]), "[0:00:01] a\nb")

    def test_chunk_text_limits(self):
        parts = ns.chunk_text("句子一。" * 500 + "x" * 3000, limit=700)
        self.assertTrue(all(len(p) <= 700 for p in parts))
        self.assertEqual(ns.chunk_text(""), [])


class TestParseJson(unittest.TestCase):
    def test_strips_fences_and_prose(self):
        self.assertEqual(ns.parse_json('好的\n```json\n{"a": 1}\n```'), {"a": 1})

    def test_no_json_raises(self):
        with self.assertRaises(ValueError):
            ns.parse_json("沒有 json")


class TestBlocks(unittest.TestCase):
    SUMMARY = {"title": "t", "action_items": ["寄信"],
               "sections": [{"heading": "主題", "start": "0:01:00", "points": ["p1", "p2"]},
                            {"heading": "", "start": "bad", "points": []}]}

    def test_blocks_structure(self):
        b = ns.minutes_blocks(self.SUMMARY)
        self.assertEqual(b[0]["type"], "heading_2")
        self.assertEqual(b[1]["type"], "to_do")
        heads = [x["heading_3"]["rich_text"][0]["text"]["content"] for x in b if x["type"] == "heading_3"]
        self.assertEqual(heads, ["主題（0:01:00）", "重點"])

    def test_no_action_items_says_wu(self):
        for s in ({"action_items": []}, {"action_items": ["  "]}, {}):
            b = ns.minutes_blocks(s)
            self.assertEqual(b[1]["paragraph"]["rich_text"][0]["text"]["content"], "無")
            self.assertIn("\n無\n", ns.minutes_markdown(s))

    def test_rt_truncates_2000(self):
        self.assertEqual(len(ns.rt("x" * 5000)[0]["text"]["content"]), 2000)

    def test_transcript_block_has_code_timestamp(self):
        b = ns.transcript_block("0:00:01", "hi")
        self.assertTrue(b["paragraph"]["rich_text"][0]["annotations"]["code"])
        self.assertEqual(len(ns.transcript_block(None, "hi")["paragraph"]["rich_text"]), 1)

    def test_section_heading(self):
        self.assertEqual(ns.section_heading({"heading": "A", "start": "1:02:03"}), "A（1:02:03）")
        self.assertEqual(ns.section_heading({"heading": "A", "start": "x"}), "A")

    def test_markdown_shape(self):
        md = ns.minutes_markdown(self.SUMMARY)
        self.assertIn("## ✅ Action items", md)
        self.assertIn("- [ ] 寄信", md)
        self.assertIn("### 主題（0\\:01\\:00）", md)  # md_escape 會跳脫冒號

    def test_transcript_keeps_whitespace_and_long_text(self):
        self.assertEqual(ns.md_escape("a  b", collapse=False), "a  b")
        self.assertEqual("".join(r["text"]["content"] for r in ns.rt_full("字" * 4500)), "字" * 4500)

    def test_md_escape(self):
        self.assertEqual(ns.md_escape("a <b> *c*"), r"a \<b\> \*c\*")
        self.assertEqual(ns.md_escape("- x"), r"\- x")
        self.assertEqual(ns.md_escape("1. x"), r"1\. x")
        self.assertEqual(ns.md_escape("a\n  b"), "a b")

    def test_transcript_md_chunks_budget(self):
        groups = [("0:00:01", "x" * 100)] * 10
        chunks = ns.transcript_md_chunks(groups, budget=250)
        self.assertGreater(len(chunks), 1)
        self.assertIn("`0:00:01`", chunks[0])


class TestLLM(TempRoot):
    def test_summarize_prompt_has_lang_and_text(self):
        with mock.patch.object(ns, "call_llm", return_value='{"title": "x"}') as m:
            self.assertEqual(ns.summarize("[0:00:01] hi"), {"title": "x"})
        prompt = m.call_args[0][0]
        self.assertIn("繁體中文", prompt)
        self.assertTrue(prompt.endswith("[0:00:01] hi"))
        self.assertNotIn("__LANG__", prompt)

    def test_prompt_rules(self):
        for s in ("20 字", "3~5", "Mock interview"):
            self.assertIn(s, ns.PROMPT)

    def test_run_claude_summary_flags(self):
        ok = subprocess.CompletedProcess([], 0, stdout="out", stderr="")
        with mock.patch.object(ns, "find_claude", return_value="claude"), \
                mock.patch.object(ns.subprocess, "run", return_value=ok) as run:
            self.assertEqual(ns.run_claude("p"), "out")
        cmd = run.call_args[0][0]
        for f in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(f, cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")

    def test_run_claude_with_allowed_keeps_mcp(self):
        ok = subprocess.CompletedProcess([], 0, stdout="out", stderr="")
        with mock.patch.object(ns, "find_claude", return_value="claude"), \
                mock.patch.object(ns.subprocess, "run", return_value=ok) as run:
            ns.run_claude("p", allowed=["mcp__x__y"])
        cmd = run.call_args[0][0]
        self.assertNotIn("--strict-mcp-config", cmd)
        self.assertIn("mcp__x__y", cmd)

    def test_run_claude_model_env_and_failure(self):
        os.environ["STT_SUMMARY_MODEL"] = "haiku"
        bad = subprocess.CompletedProcess([], 1, stdout="", stderr="boom")
        with mock.patch.object(ns, "find_claude", return_value="claude"), \
                mock.patch.object(ns.subprocess, "run", return_value=bad) as run:
            with self.assertRaises(RuntimeError):
                ns.run_claude("p")
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")

    def test_run_claude_quota_error_is_classified(self):
        for out, err in (("", "Claude AI usage limit reached|1700000000"), ("5-hour limit reached", "")):
            code = 1 if err else 0
            r = subprocess.CompletedProcess([], code, stdout=out, stderr=err)
            with mock.patch.object(ns, "find_claude", return_value="claude"), \
                    mock.patch.object(ns.subprocess, "run", return_value=r):
                with self.assertRaises(ns.QuotaError):
                    ns.run_claude("p")

    def test_run_claude_other_failure_is_not_quota(self):
        bad = subprocess.CompletedProcess([], 1, stdout="", stderr="boom")
        with mock.patch.object(ns, "find_claude", return_value="claude"), \
                mock.patch.object(ns.subprocess, "run", return_value=bad):
            with self.assertRaises(RuntimeError) as cm:
                ns.run_claude("p")
        self.assertNotIsInstance(cm.exception, ns.QuotaError)

    def test_call_llm_falls_back_to_ollama_on_quota(self):
        os.environ.pop("STT_FALLBACK_MODEL", None)
        with mock.patch.object(ns, "call_claude", side_effect=ns.QuotaError("usage limit")), \
                mock.patch.object(ns, "ollama_llm", return_value="local") as ol:
            self.assertEqual(ns.call_llm("p"), "local")
        self.assertEqual(ol.call_args[0], ("p", "qwen3.8:27b"))

    def test_call_llm_no_fallback_on_other_errors(self):
        with mock.patch.object(ns, "call_claude", side_effect=RuntimeError("boom")), \
                mock.patch.object(ns, "ollama_llm") as ol:
            with self.assertRaises(RuntimeError):
                ns.call_llm("p")
        ol.assert_not_called()

    def test_call_llm_fallback_off(self):
        os.environ["STT_FALLBACK_MODEL"] = "off"
        with mock.patch.object(ns, "call_claude", side_effect=ns.QuotaError("usage limit")), \
                mock.patch.object(ns, "ollama_llm") as ol:
            with self.assertRaises(ns.QuotaError):
                ns.call_llm("p")
        ol.assert_not_called()

    def test_call_llm_reports_both_failures(self):
        os.environ["STT_FALLBACK_MODEL"] = "m"
        with mock.patch.object(ns, "call_claude", side_effect=ns.QuotaError("usage limit")), \
                mock.patch.object(ns, "ollama_llm", side_effect=OSError("connection refused")):
            with self.assertRaises(RuntimeError) as cm:
                ns.call_llm("p")
        self.assertIn("connection refused", str(cm.exception))
        self.assertIn("usage limit", str(cm.exception))

    def test_ollama_llm_request_shape(self):
        class Resp:
            def __enter__(s): return s
            def __exit__(s, *a): pass
            def read(s): return json.dumps({"message": {"content": "{}"}}).encode()
        with mock.patch.object(ns.urllib.request, "urlopen", return_value=Resp()) as u, \
                mock.patch.object(ns.json, "load", return_value={"message": {"content": "{}"}}):
            self.assertEqual(ns.ollama_llm("p", "m"), "{}")
        req = u.call_args[0][0]
        body = json.loads(req.data)
        self.assertEqual((body["model"], body["think"], body["format"]), ("m", False, "json"))
        self.assertTrue(req.full_url.endswith("/api/chat"))

    def test_prompt_taiwan_wording_and_halfwidth_colon(self):
        self.assertIn("台灣慣用", ns.PROMPT)
        self.assertIn("階段:細節", ns.PROMPT)
        self.assertNotIn("GenAI case study", ns.PROMPT)

    def test_api_model_tier_and_full_id(self):
        class Resp:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return json.dumps({"data": [{"id": "claude-haiku-9"}, {"id": "claude-sonnet-9"},
                                                      {"id": "claude-sonnet-8"}]}).encode()
        with mock.patch.object(ns.urllib.request, "urlopen", return_value=Resp()):
            os.environ["STT_SUMMARY_MODEL"] = "sonnet"
            self.assertEqual(ns.api_model("k"), "claude-sonnet-9")
        os.environ["STT_SUMMARY_MODEL"] = "claude-custom-1"
        self.assertEqual(ns.api_model("k"), "claude-custom-1")  # 完整 id 不查 API


class TestPublish(TempRoot):
    def summary(self, typ=""):
        return {"title": "標題", "type": typ, "action_items": [], "sections": [{"heading": "h", "start": "0:00:01", "points": ["p"]}]}

    def setUp(self):
        super().setUp()
        self.write_md("a", SEGS)
        os.environ["NOTION_TOKEN"] = "secret_test"

    def run_api(self, typ, stem="a", **kw):
        calls = []

        def fake(method, path, payload=None):
            calls.append((method, path, payload))
            return {"id": f"id{len(calls)}", "url": f"u{len(calls)}"}
        with mock.patch.object(ns, "summarize", return_value=self.summary(typ)) as summ, \
                mock.patch.object(ns, "notion", side_effect=fake):
            res = ns.publish(stem, **kw)
        return res, calls, summ

    def test_api_creates_main_and_transcript_pages(self):
        res, calls, _ = self.run_api("")
        self.assertEqual(len(calls), 2)
        main, sub = calls[0][2], calls[1][2]
        self.assertNotIn("type", main["properties"])
        self.assertEqual(main["properties"]["Meeting name"]["title"][0]["text"]["content"], "標題")
        self.assertEqual(sub["parent"], {"page_id": "id1"})
        self.assertTrue(res["done"])

    def test_api_mock_sets_multi_select(self):
        _, calls, _ = self.run_api("Mock interview")
        self.assertEqual(calls[0][2]["properties"]["type"], {"multi_select": [{"name": "Mock interview"}]})

    def test_second_run_is_noop(self):
        self.run_api("")
        res, calls, summ = self.run_api("")
        self.assertEqual(calls, [])
        summ.assert_not_called()
        self.assertTrue(res["done"])

    def test_resume_after_transcript_failure_does_not_duplicate_main(self):
        n = {"i": 0}

        def flaky(method, path, payload=None):
            n["i"] += 1
            if n["i"] == 2:
                raise RuntimeError("boom")
            return {"id": f"id{n['i']}", "url": "u"}
        with mock.patch.object(ns, "summarize", return_value=self.summary()), \
                mock.patch.object(ns, "notion", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                ns.publish("a")
        self.assertEqual(ns.load_state()["a"]["page_id"], "id1")
        res, calls, summ = self.run_api("")
        self.assertEqual(len(calls), 1)  # 只補建逐字稿子頁
        summ.assert_not_called()
        self.assertTrue(res["done"])

    def test_dry_run_touches_nothing(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            res, calls, _ = self.run_api("", dry_run=True)
        self.assertEqual((res, calls), ({}, []))
        self.assertEqual(ns.load_state(), {})

    def test_skipped_respected_unless_include_skipped(self):
        ns.save_state({"a": {"skipped": True}})
        _, calls, _ = self.run_api("")
        self.assertEqual(calls, [])
        _, calls, _ = self.run_api("", include_skipped=True)
        self.assertEqual(len(calls), 2)

    def test_empty_transcript_raises(self):
        with self.assertRaises(RuntimeError):
            ns.publish("nothing")

    def test_mcp_backend_passes_mock_type(self):
        os.environ.pop("NOTION_TOKEN")
        with mock.patch.object(ns, "summarize", return_value=self.summary("Mock interview")), \
                mock.patch.object(ns, "run_notion_steps", return_value={"id": "p", "url": "u"}) as steps:
            ns.publish("a")
        first_call = steps.call_args_list[0][0][0][0]
        props = first_call[1]["pages"][0]["properties"]
        self.assertEqual(props["type"], '["Mock interview"]')

    def test_pending_and_baseline(self):
        (self.root / "transcripts" / "a.txt").write_text("x", encoding="utf-8")
        (self.root / "transcripts" / "b.txt").write_text("x", encoding="utf-8")
        ns.save_state({"a": {"done": True}})
        self.assertEqual(list(ns.pending_stems()), ["b"])

    def test_state_missing_returns_empty(self):
        self.assertEqual(ns.load_state(), {})

    def test_state_corrupt_aborts_and_backs_up(self):
        ns.STATE_FILE.parent.mkdir(exist_ok=True)
        ns.STATE_FILE.write_text("{bad", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            ns.load_state()
        bak = ns.STATE_FILE.with_name(ns.STATE_FILE.name + ".corrupt")
        self.assertEqual(bak.read_text(encoding="utf-8"), "{bad")
        self.assertEqual(ns.STATE_FILE.read_text(encoding="utf-8"), "{bad")  # 不覆蓋原檔

    def test_dry_run_with_existing_page_does_not_create_subpage(self):
        import contextlib
        import io
        ns.save_state({"a": {"page_id": "id1", "url": "u"}})
        with contextlib.redirect_stdout(io.StringIO()):
            res, calls, _ = self.run_api("", dry_run=True)
        self.assertEqual(calls, [])
        self.assertFalse(ns.load_state()["a"].get("done"))

    def test_append_failure_resumes_without_duplicate_pages(self):
        n = {"i": 0, "posts": 0}

        def flaky(method, path, payload=None):
            n["i"] += 1
            if method == "POST":
                n["posts"] += 1
            if n["i"] == 3:  # 第一次 PATCH 失敗
                raise RuntimeError("429")
            return {"id": f"id{n['i']}", "url": "u"}
        many = dict(self.summary(), sections=[{"heading": f"h{i}", "start": "0:00:01", "points": ["p"]}
                                              for i in range(120)])
        with mock.patch.object(ns, "summarize", return_value=many), \
                mock.patch.object(ns, "notion", side_effect=flaky), \
                mock.patch.object(ns, "load_segments", return_value=[("0:00:01", "x")]):
            with self.assertRaises(RuntimeError):
                ns.publish("a")
            self.assertEqual(ns.load_state()["a"]["page_id"], "id1")
            ns.publish("a")
        self.assertEqual(n["posts"], 2)  # 主頁 + 子頁各一次

    def test_load_env_does_not_override(self):
        (self.root / ".env").write_text("# c\nFOO_T=1\nBAR_T='2'\nNOTION_DATABASE_ID=zzz\n", encoding="utf-8")
        os.environ["NOTION_DATABASE_ID"] = "keep"
        os.environ.pop("FOO_T", None)
        os.environ.pop("BAR_T", None)
        ns.load_env()
        self.assertEqual((os.environ["FOO_T"], os.environ["BAR_T"], os.environ["NOTION_DATABASE_ID"]), ("1", "2", "keep"))
        os.environ.pop("FOO_T"), os.environ.pop("BAR_T")


class TestRequireEnv(unittest.TestCase):
    def test_missing_raises_with_name(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTION_DATABASE_ID", None)
            with self.assertRaises(RuntimeError) as cm:
                ns.require_env("NOTION_DATABASE_ID")
        self.assertIn("NOTION_DATABASE_ID", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
