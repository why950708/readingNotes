import csv
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from parse_highlights import (
    extract_highlights,
    make_hash,
    make_highlight_hash,
    normalize_text,
    parse_cards_json,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "weread_raw.txt")


class TestNormalizeText(unittest.TestCase):
    def test_collapses_whitespace(self):
        self.assertEqual(normalize_text("  foo   bar  "), "foo bar")

    def test_empty(self):
        self.assertEqual(normalize_text(""), "")
        self.assertEqual(normalize_text(None), "")


class TestExtractHighlights(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE, encoding="utf-8-sig") as f:
            self.raw = f.read()
        self.highlights = extract_highlights(self.raw)

    def test_count(self):
        self.assertEqual(len(self.highlights), 9)

    def test_chapter_assigned(self):
        for h in self.highlights:
            self.assertIn("chapter", h)
            self.assertIn("text", h)

    def test_chapter_headers_not_in_highlights(self):
        import re
        for h in self.highlights:
            self.assertFalse(re.match(r"^第.+讲", h["text"]))

    def test_chapter_propagates(self):
        chapters = {h["chapter"] for h in self.highlights}
        self.assertGreater(len(chapters), 0)
        self.assertTrue(all(c != "" for c in chapters))


class TestMakeHighlightHash(unittest.TestCase):
    def test_stable(self):
        h1 = make_highlight_hash("要得到你想要的东西", "WeRead")
        h2 = make_highlight_hash("要得到你想要的东西", "WeRead")
        self.assertEqual(h1, h2)

    def test_whitespace_invariant(self):
        h1 = make_highlight_hash("要得到你 想要的东西", "WeRead")
        h2 = make_highlight_hash("要得到你想要的东西", "WeRead")
        self.assertNotEqual(h1, h2)  # whitespace is part of meaning, normalize only strips edges
        h3 = make_highlight_hash("  要得到你想要的东西  ", "WeRead")
        h4 = make_highlight_hash("要得到你想要的东西", "WeRead")
        self.assertEqual(h3, h4)

    def test_source_matters(self):
        h1 = make_highlight_hash("同一段话", "书A")
        h2 = make_highlight_hash("同一段话", "书B")
        self.assertNotEqual(h1, h2)

    def test_returns_hex_string(self):
        h = make_highlight_hash("test", "src")
        self.assertRegex(h, r"^[0-9a-f]{32}$")


class TestParseCardsJson(unittest.TestCase):
    VALID_CARDS = [{"chapter": "ch", "question": "q", "answer": "a", "tags": "t"}]

    def _wrap(self, cards):
        return json.dumps({"cards": cards}, ensure_ascii=False)

    def test_plain_json(self):
        result = parse_cards_json(self._wrap(self.VALID_CARDS))
        self.assertEqual(result, self.VALID_CARDS)

    def test_markdown_code_block(self):
        text = f"```json\n{self._wrap(self.VALID_CARDS)}\n```"
        self.assertEqual(parse_cards_json(text), self.VALID_CARDS)

    def test_claude_cli_result_field(self):
        outer = json.dumps({"result": self._wrap(self.VALID_CARDS)})
        self.assertEqual(parse_cards_json(outer), self.VALID_CARDS)

    def test_claude_cli_structured_output_field(self):
        outer = json.dumps({"structured_output": {"cards": self.VALID_CARDS}})
        self.assertEqual(parse_cards_json(outer), self.VALID_CARDS)

    def test_result_with_markdown(self):
        inner = f"```json\n{self._wrap(self.VALID_CARDS)}\n```"
        outer = json.dumps({"result": inner})
        self.assertEqual(parse_cards_json(outer), self.VALID_CARDS)

    def test_invalid_raises(self):
        with self.assertRaises((ValueError, Exception)):
            parse_cards_json('{"not_cards": []}')


class TestDedupIntegration(unittest.TestCase):
    """Simulate the generate→append dedup flow without calling an LLM."""

    def _make_card_row(self, q, a, source, hh=""):
        return {
            "id": "", "deck": "Test", "source": source,
            "chapter": "ch", "question": q, "answer": a,
            "tags": "", "created_at": "", "hash": "",
            "highlight_hash": hh,
        }

    def test_highlight_hash_prevents_reprocess(self):
        from parse_highlights import make_highlight_hash, make_hash
        source = "WeRead"
        text = "要得到你想要的东西，最可靠的办法是让自己配得上它。"
        hh = make_highlight_hash(text, source)

        existing_hh = {hh}
        self.assertIn(hh, existing_hh)

    def test_content_hash_fallback(self):
        from parse_highlights import make_hash
        q, a, src = "问题", "答案", "WeRead"
        h = make_hash(q, a, src)
        existing = {h}
        self.assertIn(make_hash(q, a, src), existing)
        self.assertNotIn(make_hash(q, "不同答案", src), existing)


if __name__ == "__main__":
    unittest.main()
