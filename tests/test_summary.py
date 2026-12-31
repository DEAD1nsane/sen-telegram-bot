"""Tests for the /summary command: last-24-hours recap in a closed toggle.

Covers the pure helpers behind it — summary-log encode/parse, the 24h
filter, legacy-vs-log source choice, the coverage footer, prompt
granularity, mention stripping, and the deterministic closed-toggle wrap.

Run with: python -m unittest discover -s tests -t .
"""

import os
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.setdefault("BOT_TOKEN", "000000000:TESTTOKENPLACEHOLDER0000000000")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sen import storage  # noqa: E402
from sen.handlers import (  # noqa: E402
    SUMMARY_MAX_HISTORY_CHARS,
    SUMMARY_TITLE,
    _build_summary_prompt,
    _choose_summary_source,
    _filter_summary_entries,
    _strip_summary_mentions,
    _summary_coverage_footer,
    _wrap_summary_toggle,
)
from sen.storage import encode_summary_entry, parse_summary_entry  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 3600.0


class SummaryLogEntryTest(unittest.TestCase):
    def test_encode_parse_roundtrip(self):
        raw = encode_summary_entry("Bonewraith: missing persons lol", NOW)
        self.assertEqual(parse_summary_entry(raw), (NOW, "Bonewraith: missing persons lol"))
        self.assertEqual(parse_summary_entry(raw.encode()), (NOW, "Bonewraith: missing persons lol"))

    def test_parse_rejects_malformed(self):
        for raw in ("", "not json", "{}", '{"ts": "soon", "entry": "x"}', '{"ts": 1, "entry": ""}', None):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_summary_entry(raw))


class FakeRedis:
    def __init__(self):
        self.lists: dict[str, list] = {}

    async def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(values)

    async def ltrim(self, key, start, stop):
        items = self.lists.get(key, [])
        self.lists[key] = items[start:] if stop == -1 else items[start : stop + 1]

    async def lindex(self, key, index):
        items = self.lists.get(key, [])
        return items[index] if items else None

    async def lpop(self, key):
        return self.lists[key].pop(0)


class RecordSummaryEntriesTest(unittest.IsolatedAsyncioTestCase):
    async def test_records_caps_and_prunes_by_age(self):
        fake = FakeRedis()
        original = storage.redis_client
        storage.redis_client = fake
        try:
            old = NOW - 49 * HOUR
            await storage.record_summary_entries(-1001, ["Old: stale"], ts=old)
            await storage.record_summary_entries(-1001, ["New: fresh", "Bot (to New): reply"], ts=NOW)
        finally:
            storage.redis_client = original
        items = fake.lists["summary_history:-1001"]
        parsed = [parse_summary_entry(item) for item in items]
        self.assertEqual(parsed, [(NOW, "New: fresh"), (NOW, "Bot (to New): reply")])


class FilterAndChooseTest(unittest.TestCase):
    def test_filter_keeps_only_last_24_hours(self):
        parsed = [(NOW - 25 * HOUR, "old"), (NOW - HOUR, "recent"), (NOW, "now"), (NOW + HOUR, "future")]
        self.assertEqual(_filter_summary_entries(parsed, NOW), [(NOW - HOUR, "recent"), (NOW, "now")])

    def test_legacy_fallback_when_log_incomplete_and_legacy_has_more(self):
        log = [(NOW - HOUR, "New: hi")]
        legacy = ["A: one", "B: two", "C: three"]
        entries, coverage_start, used_legacy = _choose_summary_source(log, legacy, NOW)
        self.assertEqual(entries, legacy)
        self.assertIsNone(coverage_start)
        self.assertTrue(used_legacy)

    def test_log_wins_once_it_covers_the_window(self):
        log = [(NOW - 30 * HOUR, "Old: before window"), (NOW - HOUR, "New: hi")]
        legacy = ["A: one", "B: two", "C: three"]
        entries, coverage_start, used_legacy = _choose_summary_source(log, legacy, NOW)
        self.assertEqual(entries, ["New: hi"])
        self.assertEqual(coverage_start, NOW - 24 * HOUR)
        self.assertFalse(used_legacy)

    def test_log_wins_when_legacy_has_nothing_extra(self):
        log = [(NOW - 2 * HOUR, "A: one"), (NOW - HOUR, "B: two")]
        entries, coverage_start, used_legacy = _choose_summary_source(log, ["A: one"], NOW)
        self.assertEqual(entries, ["A: one", "B: two"])
        self.assertEqual(coverage_start, NOW - 2 * HOUR)
        self.assertFalse(used_legacy)

    def test_empty_everywhere(self):
        self.assertEqual(_choose_summary_source([], [], NOW), ([], None, False))


class CoverageFooterTest(unittest.TestCase):
    def test_no_footer_when_full_day_covered(self):
        self.assertIsNone(_summary_coverage_footer(NOW - 24 * HOUR, NOW, used_legacy=False))

    def test_legacy_footer_says_start_unknown(self):
        footer = _summary_coverage_footer(None, NOW, used_legacy=True)
        self.assertIn("trimmed", footer)
        self.assertIn("unknown", footer)

    def test_partial_coverage_footer_names_start_in_chicago_time(self):
        start = datetime(2026, 12, 31, 8, 0, tzinfo=ZoneInfo("America/Chicago"))
        now = start.timestamp() + 2 * HOUR
        footer = _summary_coverage_footer(start.timestamp(), now, used_legacy=False)
        self.assertIn("Thursday, December 31 at 08:00 AM CST", footer)

    def test_trimmed_note_appended(self):
        footer = _summary_coverage_footer(NOW - 24 * HOUR, NOW, used_legacy=False, trimmed=True)
        self.assertIn("trimmed to fit", footer)


class SummaryPromptTest(unittest.TestCase):
    def test_granularity_wording(self):
        prompt, trimmed = _build_summary_prompt(["A: hello", "B: weather debate"])
        self.assertFalse(trimmed)
        # Middle ground: not the vague 3 bullets, not name-by-name detail.
        self.assertIn("6-10 bullets", prompt)
        self.assertIn("Group related messages into one bullet", prompt)
        self.assertIn("Name people only when who did it actually matters", prompt)
        self.assertIn("Paraphrase instead of quoting exactly", prompt)
        self.assertIn("never @username", prompt)
        self.assertIn("Do not merge unrelated topics", prompt)
        self.assertNotIn("At least 10 bullets", prompt)
        self.assertNotIn("exact jokes", prompt)

    def test_prompt_caps_history_dropping_oldest(self):
        entries = [f"User{i}: " + "x" * 500 for i in range(100)]
        prompt, trimmed = _build_summary_prompt(entries)
        self.assertTrue(trimmed)
        history = prompt.split("<<<HISTORY>>>\n")[1].split("\n<<<END HISTORY>>>")[0]
        self.assertLessEqual(len(history), SUMMARY_MAX_HISTORY_CHARS)
        self.assertIn("User99:", history)
        self.assertNotIn("User0:", history)


class MentionStripTest(unittest.TestCase):
    def test_mentions_and_tg_links_become_plain_names(self):
        body = (
            "<ul><li>@MrCuntosaurus went radio silent.</li>"
            '<li><a href="tg://user?id=123456">Echebase</a> complained about tags, '
            "and [Cannabis](tg://user?id=789) has a birthday.</li></ul>"
        )
        out = _strip_summary_mentions(body)
        self.assertIn("MrCuntosaurus went radio silent", out)
        self.assertIn("Echebase complained", out)
        self.assertIn("Cannabis has a birthday", out)
        self.assertNotIn("@MrCuntosaurus", out)
        self.assertNotIn("tg://", out)

    def test_emails_urls_and_code_are_left_alone(self):
        body = "mail a@b.com, see https://example.com/@someone, run <code>@decorator</code>"
        self.assertEqual(_strip_summary_mentions(body), body)


class WrapToggleTest(unittest.TestCase):
    def test_wraps_in_exactly_one_closed_toggle(self):
        out = _wrap_summary_toggle("<ul><li>Weather debate.</li></ul>", footer="Coverage note.")
        self.assertTrue(out.startswith(f"<details><summary>{SUMMARY_TITLE}</summary>"))
        self.assertTrue(out.endswith("</details>"))
        self.assertEqual(out.count("<details"), 1)
        self.assertEqual(out.count("</details>"), 1)
        self.assertNotIn("open", out.split(">", 1)[0])
        self.assertIn("Coverage note.", out)

    def test_model_title_and_nested_toggle_are_stripped(self):
        body = (
            f"<details open><summary>{SUMMARY_TITLE}</summary>"
            f"<h3>{SUMMARY_TITLE}</h3><ul><li>@MrCuntosaurus is missing.</li></ul></details>"
        )
        out = _wrap_summary_toggle(body)
        self.assertEqual(out.count("<details"), 1)
        self.assertEqual(out.count(SUMMARY_TITLE), 1)
        self.assertNotIn("open", out)
        self.assertIn("MrCuntosaurus is missing", out)
        self.assertNotIn("@MrCuntosaurus", out)


class RegistrationTest(unittest.TestCase):
    def test_command_registered_and_in_menus(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "sen", "handlers.py")) as f:
            self.assertIn('Command("summary")', f.read())
        with open(os.path.join(root, "main.py")) as f:
            main = f.read()
        self.assertEqual(main.count('command="summary", description="Summarize the last 24 hours"'), 3)
        self.assertNotIn('command="summary", description="Summarize the last 24 hours", is_ephemeral', main)


if __name__ == "__main__":
    unittest.main()
