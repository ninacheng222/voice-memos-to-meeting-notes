import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import stt_watch as sw  # noqa: E402


class TestDecideMode(unittest.TestCase):
    def test_all_english(self):
        self.assertEqual(sw.decide_mode(["en"] * 8)[0], "en")

    def test_all_chinese_and_yue(self):
        self.assertEqual(sw.decide_mode(["zh", "yue", "zh"])[0], "zh")

    def test_mixed(self):
        self.assertEqual(sw.decide_mode(["en"] * 5 + ["zh"] * 5)[0], "mix")

    def test_minor_language_is_noise(self):
        self.assertEqual(sw.decide_mode(["en"] * 20 + ["zh"])[0], "en")
        self.assertEqual(sw.decide_mode(["zh"] * 20 + ["en"])[0], "zh")

    def test_other_languages_fall_back_to_auto(self):
        self.assertEqual(sw.decide_mode(["ja", "ko"])[0], "auto")
        self.assertEqual(sw.decide_mode([])[0], "auto")

    def test_stats(self):
        self.assertEqual(sw.decide_mode(["en", "zh", "ja"])[1], {"windows": 3, "en": 1, "zh": 1})


class TestCleanSegments(unittest.TestCase):
    def seg(self, text, **kw):
        return {"text": text, "no_speech_prob": 0, "avg_logprob": 0, "compression_ratio": 1, **kw}

    def test_keeps_normal(self):
        kept, dropped = sw.clean_segments([self.seg("你好")])
        self.assertEqual((len(kept), dropped), (1, 0))

    def test_drops_silence_hallucination(self):
        kept, dropped = sw.clean_segments([self.seg("x", no_speech_prob=0.9, avg_logprob=-2)])
        self.assertEqual((kept, dropped), ([], 1))

    def test_drops_high_compression(self):
        self.assertEqual(sw.clean_segments([self.seg("x", compression_ratio=5)])[1], 1)

    def test_removes_known_hallucination_text(self):
        kept, dropped = sw.clean_segments([self.seg("謝謝 Thanks for watching!"), self.seg("请不吝点赞")])
        self.assertEqual([s["text"].strip() for s in kept], ["謝謝"])
        self.assertEqual(dropped, 1)

    def test_collapses_repeats(self):
        kept, _ = sw.clean_segments([self.seg("嗯" * 20 + "好")])
        self.assertEqual(kept[0]["text"], "嗯好")

    def test_does_not_mutate_input(self):
        s = self.seg("A" * 10)
        sw.clean_segments([s])
        self.assertEqual(s["text"], "A" * 10)


class TestMisc(unittest.TestCase):
    def test_ts(self):
        self.assertEqual(sw.ts(0), "0:00:00")
        self.assertEqual(sw.ts(3725.9), "1:02:05")

    def test_resolve_forced_mode_by_folder(self):
        inbox = Path("/x/inbox")
        self.assertEqual(sw.resolve_forced_mode(inbox / "en" / "a.mp4", inbox), "en")
        self.assertEqual(sw.resolve_forced_mode(inbox / "ZH" / "a.mp4", inbox), "zh")
        self.assertEqual(sw.resolve_forced_mode(inbox / "mix" / "a.mp4", inbox), "mix")

    def test_resolve_forced_mode_root_is_auto(self):
        inbox = Path("/x/inbox")
        orig = sw.LANG
        try:
            sw.LANG = "auto"
            self.assertIsNone(sw.resolve_forced_mode(inbox / "a.mp4", inbox))
            sw.LANG = "en"
            self.assertEqual(sw.resolve_forced_mode(inbox / "a.mp4", inbox), "en")
        finally:
            sw.LANG = orig

    def test_iter_inbox_filters(self):
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d)
            (inbox / "en").mkdir()
            for n in ("a.mp4", "en/b.M4A", ".hidden.mp4", "c.txt"):
                (inbox / n).write_text("x")
            self.assertEqual([p.name for p in sw.iter_inbox(inbox)], ["a.mp4", "b.M4A"])

    def test_to_traditional_without_opencc_is_identity_or_converts(self):
        self.assertIsInstance(sw.to_traditional("软件"), str)


if __name__ == "__main__":
    unittest.main()
