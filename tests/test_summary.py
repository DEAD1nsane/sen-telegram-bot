"""Tests for the /summary command: recap of the last 60 messages.

Covers the pure helpers behind it — last-60 selection, prompt
granularity, speaker-name extraction, mention stripping, deterministic
name bolding, and the closed-toggle wrap — plus the ephemeral group
reply with its Post to group button. There is no coverage footnote:
the summary is exactly the last 60 history entries, or fewer if that is
all there is.

Run with: python -m unittest discover -s tests -t .
"""

import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "000000000:TESTTOKENPLACEHOLDER0000000000")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sen import handlers as handlers_module  # noqa: E402
from sen.config import HISTORY_MAX_ENTRIES  # noqa: E402
from sen.handlers import (  # noqa: E402
    SUMMARY_TITLE,
    _bold_summary_names,
    _build_summary_prompt,
    _claim_summary_post,
    _claim_summary_request,
    _handle_summary_post_callback,
    _last_summary_entries,
    _parse_summary_post_callback,
    _send_ephemeral_summary,
    _send_summary_notice,
    _store_summary_post,
    _strip_summary_mentions,
    _summary_post_callback_data,
    _summary_message_age_seconds,
    _summary_rich_message,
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
        self.assertIn('F.data.startswith("summary_post:")', handlers)
        self.assertNotIn("summary_history", handlers)
        # Cooldown is per user+chat: ephemeral summaries don't spam the
        # group, so several people can ask.
        self.assertIn('f"summary_cooldown:{cid}:{uid}"', handlers)
        with open(os.path.join(root, "main.py")) as f:
            main = f.read()
        # The command itself is ephemeral in group/admin scopes, exactly
        # like /memories and /del; the private scope stays non-ephemeral.
        for command in ("memories", "summary", "del"):
            self.assertEqual(main.count(f'command="{command}"'), 3, command)
        self.assertEqual(
            main.count('command="summary", description="Summarize the last 60 messages", is_ephemeral=True'),
            2,
        )
        self.assertEqual(main.count('command="summary", description="Summarize the last 60 messages"),'), 1)
        group_admin = main.split("private = [")[0] + main.split("admin = [")[1].split("]")[0]
        for command in ("memories", "summary", "del"):
            self.assertIn(f'command="{command}"', group_admin)
            self.assertEqual(group_admin.count(f'command="{command}"'), 2, command)
        private = main.split("private = [")[1].split("]")[0]
        self.assertIn('command="summary"', private)
        self.assertNotIn("is_ephemeral", private)
        self.assertNotIn("24 hours", main)


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def getdel(self, key):
        return self.store.pop(key, None)

    async def delete(self, key):
        self.store.pop(key, None)
        return 1


class FakeBot:
    def __init__(self, fail_first_rich=False):
        self.rich_calls = []
        self.message_calls = []
        self.edit_calls = []
        self.fail_first_rich = fail_first_rich

    async def send_rich_message(self, **kwargs):
        self.rich_calls.append(kwargs)
        if self.fail_first_rich and len(self.rich_calls) == 1:
            raise RuntimeError("blocks rejected")
        return SimpleNamespace(message_id=555, ephemeral_message_id=999)

    async def send_message(self, **kwargs):
        self.message_calls.append(kwargs)
        return SimpleNamespace(message_id=556, ephemeral_message_id=1000)

    async def edit_ephemeral_message_text(self, **kwargs):
        self.edit_calls.append(kwargs)
        return True


def fake_callback(data, user_id, chat_id=-1001, ephemeral_id=999):
    answers = []

    async def answer(text=None, show_alert=False):
        answers.append((text, show_alert))

    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="supergroup"),
            message_id=0,
            ephemeral_message_id=ephemeral_id,
        ),
        answer=answer,
        answers=answers,
    )


WRAPPED = (
    f"<details><summary>{SUMMARY_TITLE}</summary>\n"
    "<ul><li><b>Cannabis</b> has a birthday.</li><li>Weather debate.</li></ul>\n</details>"
)


class EphemeralSummaryTest(unittest.IsolatedAsyncioTestCase):
    def test_rich_blocks_closed_toggle_button_and_bold_underlined_names(self):
        wrapped = _wrap_summary_toggle(
            '<ul><li><a href="https://t.me/echebases">echebases</a> complained about tags.</li></ul>',
            ["Echebase | Temporary"],
        )
        rich = _summary_rich_message(wrapped, callback_data="summary_post:42:0123456789abcdef")
        dump = rich.model_dump_json(exclude_none=True)
        self.assertIn('"type":"details"', dump)
        self.assertIn('"is_open":false', dump)
        self.assertIn(SUMMARY_TITLE, dump)
        self.assertIn('"type":"buttons"', dump)
        self.assertIn("Post to group", dump)
        self.assertIn("summary_post:42:0123456789abcdef", dump)
        # Bare linked username collapsed to plain bold+underlined name.
        self.assertIn('"type":"bold","text":{"type":"underline","text":"Echebase | Temporary"}', dump)
        self.assertNotIn("echebases", dump)
        self.assertNotIn("t.me", dump)
        # No button without a callback (private chat form).
        private_dump = _summary_rich_message(wrapped).model_dump_json(exclude_none=True)
        self.assertNotIn('"type":"buttons"', private_dump)
        self.assertNotIn("Post to group", private_dump)

    async def test_ephemeral_send_targets_requester_with_button(self):
        bot = FakeBot()
        await _send_ephemeral_summary(bot, -1001, 42, WRAPPED, "0123456789abcdef", source_ephemeral_id=777)
        (call,) = bot.rich_calls
        self.assertEqual(call["chat_id"], -1001)
        self.assertEqual(call["ephemeral_message_parameters"].receiver_user_id, 42)
        self.assertEqual(call["reply_parameters"].ephemeral_message_id, 777)
        self.assertIn("summary_post:42:0123456789abcdef", call["rich_message"].model_dump_json())

    async def test_manually_typed_command_still_replies_ephemerally(self):
        bot = FakeBot()
        await _send_ephemeral_summary(bot, -1001, 42, WRAPPED, "0123456789abcdef", source_ephemeral_id=None)
        (call,) = bot.rich_calls
        self.assertEqual(call["ephemeral_message_parameters"].receiver_user_id, 42)
        self.assertNotIn("reply_parameters", call)

    async def test_ephemeral_blocks_failure_falls_back_to_html_inline_keyboard(self):
        bot = FakeBot(fail_first_rich=True)
        await _send_ephemeral_summary(bot, -1001, 42, WRAPPED, "0123456789abcdef")
        self.assertEqual(len(bot.rich_calls), 2)
        fallback = bot.rich_calls[1]
        self.assertIn("<details>", fallback["rich_message"].html)
        self.assertIn("<b><u>Cannabis</u></b>", fallback["rich_message"].html)
        button = fallback["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "📢 Post to group")
        self.assertEqual(button.callback_data, "summary_post:42:0123456789abcdef")
        self.assertEqual(fallback["ephemeral_message_parameters"].receiver_user_id, 42)

    async def test_ephemeral_fallback_drops_reply_anchor(self):
        # A stale/redelivered command's ephemeral reply target is gone;
        # the fallback must not retry replying to it.
        bot = FakeBot(fail_first_rich=True)
        await _send_ephemeral_summary(bot, -1001, 42, WRAPPED, "0123456789abcdef", source_ephemeral_id=777)
        self.assertEqual(bot.rich_calls[0]["reply_parameters"].ephemeral_message_id, 777)
        self.assertNotIn("reply_parameters", bot.rich_calls[1])
        self.assertEqual(bot.rich_calls[1]["ephemeral_message_parameters"].receiver_user_id, 42)

    def test_summary_message_age(self):
        now = datetime(2026, 12, 31, 16, 43, tzinfo=UTC)
        fresh = SimpleNamespace(date=now - timedelta(seconds=20))
        stale = SimpleNamespace(date=now - timedelta(hours=1))
        self.assertEqual(_summary_message_age_seconds(fresh, now), 20)
        self.assertEqual(_summary_message_age_seconds(stale, now), 3600)
        self.assertIsNone(_summary_message_age_seconds(SimpleNamespace(date=None), now))

    async def test_summary_request_claimed_once(self):
        fake = FakeRedis()
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1001),
            from_user=SimpleNamespace(id=42),
            message_id=10,
            ephemeral_message_id=777,
        )
        with mock.patch.object(handlers_module, "redis_client", fake):
            self.assertTrue(await _claim_summary_request(message))
            # Same update redelivered: dropped.
            self.assertFalse(await _claim_summary_request(message))
            # A genuinely new command still runs.
            message.ephemeral_message_id = 778
            self.assertTrue(await _claim_summary_request(message))

    async def test_notice_ephemeral_in_group_plain_in_private(self):
        bot = FakeBot()
        group_message = SimpleNamespace(
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            message_id=10,
            message_thread_id=None,
        )
        await _send_summary_notice(bot, group_message, "wait a bit")
        self.assertEqual(bot.message_calls[0]["ephemeral_message_parameters"].receiver_user_id, 42)

        answered = []

        async def answer(text, reply_to_message_id=None):
            answered.append((text, reply_to_message_id))

        private_message = SimpleNamespace(
            chat=SimpleNamespace(id=42, type="private"),
            from_user=SimpleNamespace(id=42),
            message_id=11,
            message_thread_id=None,
            answer=answer,
        )
        await _send_summary_notice(bot, private_message, "nothing yet")
        self.assertEqual(answered, [("nothing yet", None)])

    async def test_store_claim_is_single_use(self):
        fake = FakeRedis()
        with mock.patch.object(handlers_module, "redis_client", fake):
            token = await _store_summary_post(-1001, 42, WRAPPED, None)
            self.assertEqual(_parse_summary_post_callback(_summary_post_callback_data(42, token)), (42, token))
            self.assertLessEqual(len(_summary_post_callback_data(42, token).encode()), 64)
            payload = await _claim_summary_post(-1001, 42, token)
            self.assertEqual(payload["html"], WRAPPED)
            self.assertIsNone(await _claim_summary_post(-1001, 42, token))

    async def test_only_requester_can_post_and_only_once(self):
        fake = FakeRedis()
        bot = FakeBot()
        with mock.patch.object(handlers_module, "redis_client", fake):
            token = await _store_summary_post(-1001, 42, WRAPPED, None)
            data = _summary_post_callback_data(42, token)

            other = fake_callback(data, user_id=99)
            await _handle_summary_post_callback(other, bot)
            self.assertEqual(bot.rich_calls, [])
            self.assertIn("Only the person who ran /summary", other.answers[0][0])

            owner = fake_callback(data, user_id=42)
            await _handle_summary_post_callback(owner, bot)
            self.assertEqual(len(bot.rich_calls), 1)
            public = bot.rich_calls[0]
            self.assertEqual(public["chat_id"], -1001)
            self.assertNotIn("ephemeral_message_parameters", public)
            self.assertIn("<details>", public["rich_message"].html)
            self.assertIn(SUMMARY_TITLE, public["rich_message"].html)
            self.assertIn("<b><u>Cannabis</u></b>", public["rich_message"].html)
            self.assertEqual(owner.answers, [("Posted to group!", False)])
            # Ephemeral original edited: button gone, posted footer in.
            self.assertEqual(len(bot.edit_calls), 1)
            edit_dump = bot.edit_calls[0]["rich_message"].model_dump_json(exclude_none=True)
            self.assertIn("Posted to group ✓", edit_dump)
            self.assertNotIn("summary_post:", edit_dump)
            self.assertEqual(bot.edit_calls[0]["reply_markup"].inline_keyboard, [])

            again = fake_callback(data, user_id=42)
            await _handle_summary_post_callback(again, bot)
            self.assertEqual(len(bot.rich_calls), 1)
            self.assertIn("expired", again.answers[0][0])

    async def test_expired_token_answers_and_posts_nothing(self):
        fake = FakeRedis()
        bot = FakeBot()
        with mock.patch.object(handlers_module, "redis_client", fake):
            callback = fake_callback(_summary_post_callback_data(42, "0123456789abcdef"), user_id=42)
            await _handle_summary_post_callback(callback, bot)
        self.assertEqual(bot.rich_calls, [])
        self.assertIn("That summary expired — run /summary again.", callback.answers[0][0])


if __name__ == "__main__":
    unittest.main()
