"""Tests for the /summary command: recap of the last 60 messages.

Covers the pure helpers behind it — last-60 selection, prompt
granularity, speaker-name extraction, mention stripping, deterministic
name bolding, and the closed-toggle wrap. There is no coverage footnote:
the summary is exactly the last 60 history entries, or fewer if that is
all there is.

Run with: python -m unittest discover -s tests -t .
"""

import os
import unittest

os.environ.setdefault("BOT_TOKEN", "000000000:TESTTOKENPLACEHOLDER0000000000")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sen.config import HISTORY_MAX_ENTRIES  # noqa: E402
from sen.handlers import (  # noqa: E402
    SUMMARY_TITLE,
    _bold_summary_names,
    _build_summary_prompt,
    _last_summary_entries,
    _strip_summary_mentions,
    _summary_speaker_names,
    _wrap_summary_toggle,
    clean_ai_output,
    sanitize_rich_html,
)


class LastSixtyTest(unittest.TestCase):
    def test_only_last_60_entries_are_summarized(self):
        entries = [f"Speaker{i}: entry-{i:03d}" for i in range(1, 76)]
        kept = _last_summary_entries(entries)
        self.assertEqual(len(kept), HISTORY_MAX_ENTRIES)
        self.assertEqual(kept[0], "Speaker16: entry-016")
        self.assertEqual(kept[-1], "Speaker75: entry-075")
        prompt = _build_summary_prompt(entries)
        self.assertIn("entry-016", prompt)
        self.assertIn("entry-075", prompt)
        self.assertNotIn("entry-015", prompt)
        self.assertNotIn("entry-001", prompt)

    def test_fewer_than_60_summarizes_what_there_is(self):
        entries = ["A: one", "B: two"]
        self.assertEqual(_last_summary_entries(entries), entries)
        self.assertEqual(_last_summary_entries([]), [])


class SummaryPromptTest(unittest.TestCase):
    def test_granularity_and_name_wording(self):
        prompt = _build_summary_prompt(["A: hello", "B: weather debate"])
        self.assertIn("last 60 messages", prompt)
        self.assertNotIn("24 hours", prompt)
        # Middle ground: not the vague 3 bullets, not name-by-name detail.
        self.assertIn("6-10 bullets", prompt)
        self.assertIn("Group related messages into one bullet", prompt)
        self.assertIn("Name people only when who did it actually matters", prompt)
        self.assertIn("Paraphrase instead of quoting exactly", prompt)
        self.assertIn("never @username", prompt)
        self.assertIn("no t.me or tg:// links", prompt)
        self.assertIn("Bold every person name", prompt)
        self.assertIn("<b>Name</b>", prompt)
        self.assertIn("EXACTLY", prompt)
        self.assertIn("never normalize or transliterate stylized unicode names", prompt)
        self.assertNotIn("[<b>Name</b>", prompt)
        self.assertIn("Do not merge unrelated topics", prompt)
        self.assertNotIn("At least 10 bullets", prompt)
        self.assertNotIn("exact jokes", prompt)


class SpeakerNamesTest(unittest.TestCase):
    def test_extracts_speakers_and_bot_addressees_not_the_bot(self):
        entries = [
            "Bonewrai†h: missing persons lol",
            "Bot (to Bonewrai†h): a reply",
            "Echebase | Temporary: tags are buried",
            "Bot: [summarized 2 photo(s)] label: a summary",
            "Cannabis: birthday tomorrow",
            "Cannabis: again",
            "no colon here",
        ]
        self.assertEqual(
            _summary_speaker_names(entries),
            ["Bonewrai†h", "Echebase | Temporary", "Cannabis"],
        )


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

    def test_every_user_link_form_becomes_plain_name_text(self):
        # The live bug: a t.me profile link survived stripping and shipped
        # as an underlined tag ("echebases", not bold). Every form that
        # can tag a person must collapse to plain label text.
        forms = [
            '<a href="https://t.me/echebases">echebases</a>',
            '<a href="https://telegram.me/echebases">echebases</a>',
            "<a href='tg://resolve?domain=echebases'>echebases</a>",
            "<a href=tg://user?id=123456>echebases</a>",
            '<a href="https://t.me/echebases">@echebases</a>',
            "[echebases](https://t.me/echebases)",
            "[echebases](tg://resolve?domain=echebases)",
            "[echebases](t.me/echebases)",
            "https://t.me/echebases",
            "t.me/echebases",
            "tg://resolve?domain=echebases",
            "<https://t.me/echebases>",
            "<u>echebases</u>",
            "@echebases",
        ]
        for form in forms:
            with self.subTest(form=form):
                out = _strip_summary_mentions(f"verify that {form} had not been tagged")
                self.assertEqual(out, "verify that echebases had not been tagged")
                self.assertNotIn("<a", out)
                self.assertNotIn("t.me", out)
                self.assertNotIn("tg://", out)
                self.assertNotIn("@echebases", out)

    def test_ordinary_links_unwrap_to_their_label(self):
        body = 'see <a href="https://example.com/x">the article</a> and [the notes](https://example.com/y)'
        self.assertEqual(_strip_summary_mentions(body), "see the article and the notes")

    def test_emails_urls_and_code_are_left_alone(self):
        body = "mail a@b.com, see https://example.com/@someone, run <code>@decorator</code>"
        self.assertEqual(_strip_summary_mentions(body), body)


class BoldNamesTest(unittest.TestCase):
    def test_known_names_are_bolded_including_stylized_ones(self):
        body = "<ul><li>Bonewrai†h and Echebase | Temporary debated tags; Necro Lussion joked.</li></ul>"
        out = _bold_summary_names(body, ["Bonewrai†h", "Echebase | Temporary", "Necro Lussion"])
        self.assertIn("<b>Bonewrai†h</b>", out)
        self.assertIn("<b>Echebase | Temporary</b>", out)
        self.assertIn("<b>Necro Lussion</b>", out)

    def test_longest_name_wins_without_nesting(self):
        out = _bold_summary_names("Necro Lussion and Necro both spoke.", ["Necro", "Necro Lussion"])
        self.assertEqual(out, "<b>Necro Lussion</b> and <b>Necro</b> both spoke.")

    def test_no_double_wrap_and_tags_code_links_untouched(self):
        body = (
            "<ul><li><b>Cannabis</b> announced a birthday; Cannabis again.</li>"
            "<li><code>Cannabis</code> in code, "
            '<a href="https://example.com/Cannabis">a link</a>, '
            '<span title="Cannabis">attributed</span>.</li></ul>'
        )
        out = _bold_summary_names(body, ["Cannabis"])
        self.assertEqual(out.count("<b>Cannabis</b>"), 2)
        self.assertNotIn("<b><b>", out)
        self.assertIn("<code>Cannabis</code>", out)
        self.assertIn('href="https://example.com/Cannabis"', out)
        self.assertIn('title="Cannabis"', out)

    def test_common_word_names_only_match_exact_case(self):
        out = _bold_summary_names("Will said it will rain; cannabis jokes, Cannabis replied.", ["Will", "Cannabis"])
        self.assertEqual(out, "<b>Will</b> said it will rain; cannabis jokes, <b>Cannabis</b> replied.")

    def test_model_brackets_around_known_names_are_stripped(self):
        body = "[Cannabis] spoke, [<b>Necro Lussion</b>] joked, and Cannabis again."
        out = _bold_summary_names(body, ["Cannabis", "Necro Lussion"])
        self.assertEqual(
            out,
            "<b>Cannabis</b> spoke, <b>Necro Lussion</b> joked, and <b>Cannabis</b> again.",
        )
        self.assertNotIn("[", out)

    def test_possessive_and_punctuation_still_bold(self):
        out = _bold_summary_names("Bonewrai†h's point, (Cannabis).", ["Bonewrai†h", "Cannabis"])
        self.assertEqual(out, "<b>Bonewrai†h</b>'s point, (<b>Cannabis</b>).")


class StylizedNameExactnessTest(unittest.TestCase):
    EXACT = "𝗕𝘰𝙣𝚎𝘄𝘳𝙖𝚒⸸𝗵"

    def test_normalized_variants_become_exact_stylized_name(self):
        for variant in ("Bonewrai†h", "Bonewraith", "bonewraith", "BONEWRAI†H"):
            with self.subTest(variant=variant):
                out = _bold_summary_names(f"{variant} pinned the summary.", [self.EXACT])
                self.assertEqual(out, f"<b>{self.EXACT}</b> pinned the summary.")
                self.assertNotIn(variant, out.replace(self.EXACT, ""))

    def test_exact_name_bolds_as_itself(self):
        out = _bold_summary_names(f"{self.EXACT} pinned it; [Bonewraith] joked.", [self.EXACT])
        self.assertEqual(out, f"<b>{self.EXACT}</b> pinned it; <b>{self.EXACT}</b> joked.")

    def test_accented_name_variant_becomes_exact(self):
        out = _bold_summary_names("Jose replied.", ["José"])
        self.assertEqual(out, "<b>José</b> replied.")

    def test_plain_ascii_names_get_no_fuzzy_variants(self):
        out = _bold_summary_names("cannabis jokes and Cannabiss typos.", ["Cannabis"])
        self.assertEqual(out, "cannabis jokes and Cannabiss typos.")


class WrapToggleTest(unittest.TestCase):
    def test_wraps_in_exactly_one_closed_toggle_with_bold_names_no_footnote(self):
        out = _wrap_summary_toggle(
            "<ul><li>Cannabis has a birthday; @MrCuntosaurus is missing.</li></ul>",
            ["Cannabis"],
        )
        self.assertTrue(out.startswith(f"<details><summary>{SUMMARY_TITLE}</summary>"))
        self.assertIn("Last 60 Messages", SUMMARY_TITLE)
        self.assertTrue(out.endswith("</details>"))
        self.assertEqual(out.count("<details"), 1)
        self.assertEqual(out.count("</details>"), 1)
        self.assertNotIn("open", out.split(">", 1)[0])
        # Known speaker and stripped mention both end up plain bold names.
        self.assertIn("<b>Cannabis</b> has a birthday", out)
        self.assertIn("<b>MrCuntosaurus</b> is missing", out)
        self.assertNotIn("[<b>", out)
        self.assertNotIn("@MrCuntosaurus", out)
        self.assertNotIn("tg://", out)
        # No coverage footnote anymore.
        self.assertNotIn("trimmed", out)
        self.assertNotIn("coverage", out.lower())
        self.assertNotIn("24 hours", out)

    def test_tagged_username_becomes_bold_display_name_never_a_tag(self):
        # Exact live sentence, every tagging form the model might emit:
        # the username maps back to the known speaker's display name,
        # bold (the sanitizer adds underline at send), with no link,
        # no @, and no leftover username text.
        forms = [
            "@echebases",
            '<a href="https://t.me/echebases">echebases</a>',
            "[echebases](https://t.me/echebases)",
            '<a href="tg://resolve?domain=echebases">echebases</a>',
            "[echebases](tg://resolve?domain=echebases)",
            '<a href="tg://user?id=123456">echebases</a>',
            "https://t.me/echebases",
            "<u>echebases</u>",
            "<b>echebases</b>",
        ]
        for form in forms:
            with self.subTest(form=form):
                body = f"<ul><li>verify that {form} had not been tagged previously in the chat</li></ul>"
                out = _wrap_summary_toggle(body, ["Echebase | Temporary"])
                self.assertIn("<b>Echebase | Temporary</b> had not been tagged", out)
                self.assertNotIn("echebases", out)
                self.assertNotIn("<a", out)
                self.assertNotIn("t.me", out)
                self.assertNotIn("tg://", out)
                self.assertNotIn("@", out)

    def test_unknown_tagged_username_is_plain_bold_text(self):
        out = _wrap_summary_toggle(
            '<ul><li><a href="https://t.me/unknownperson">unknownperson</a> was absent; @someoneelse too.</li></ul>',
            ["Cannabis"],
        )
        self.assertIn("<b>unknownperson</b> was absent", out)
        self.assertIn("<b>someoneelse</b> too", out)
        self.assertNotIn("<a", out)
        self.assertNotIn("@", out)

    def test_full_pipeline_ships_no_tag_entity(self):
        # clean_ai_output runs before the wrap in the live handler and
        # turns markdown t.me links into <a> tags; sanitize_rich_html
        # runs again at send. The shipped HTML must contain no link.
        body = clean_ai_output("- verify that [echebases](https://t.me/echebases) had not been tagged")
        out = sanitize_rich_html(_wrap_summary_toggle(body, ["Echebase | Temporary"]))
        self.assertIn("<b><u>Echebase | Temporary</u></b> had not been tagged", out)
        self.assertNotIn("<a", out)
        self.assertNotIn("echebases", out)

    def test_model_title_and_nested_toggle_are_stripped(self):
        body = (
            f"<details open><summary>{SUMMARY_TITLE}</summary>"
            f"<h3>{SUMMARY_TITLE}</h3><ul><li>@MrCuntosaurus is missing.</li></ul></details>"
        )
        out = _wrap_summary_toggle(body)
        self.assertEqual(out.count("<details"), 1)
        self.assertEqual(out.count(SUMMARY_TITLE), 1)
        self.assertNotIn("open", out)
        self.assertIn("<b>MrCuntosaurus</b> is missing", out)
        self.assertNotIn("@MrCuntosaurus", out)


class RegistrationTest(unittest.TestCase):
    def test_command_registered_and_in_menus(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "sen", "handlers.py")) as f:
            handlers = f.read()
        self.assertIn('Command("summary")', handlers)
        self.assertNotIn("summary_history", handlers)
        with open(os.path.join(root, "main.py")) as f:
            main = f.read()
        self.assertEqual(main.count('command="summary", description="Summarize the last 60 messages"'), 3)
        self.assertNotIn('command="summary", description="Summarize the last 60 messages", is_ephemeral', main)
        self.assertNotIn("24 hours", main)


if __name__ == "__main__":
    unittest.main()
