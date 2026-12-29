"""Regression tests for document follow-ups.

Bug: a PDF sent with no instruction got a one-line description and a
"what do you want done with it?" reply. Replying to that bot message with
"summarize it" / "chop it up" carried no document, and history only held
the description, so the bot answered that no source content was provided.
The document must be remembered against the bot reply (and as the user's
last document) so the follow-up re-attaches the actual file.

Run with: python -m unittest discover -s tests -t .
"""

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "000000000:TESTTOKENPLACEHOLDER0000000000")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sen.handlers import document_followup_request, document_reference_request  # noqa: E402
from sen.storage import (  # noqa: E402
    fetch_document_for_bot_message,
    fetch_last_document,
    remember_document,
)


class FakeRedis:
    def __init__(self):
        self.store: dict[str, bytes] = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value.encode() if isinstance(value, str) else value

    async def get(self, key):
        return self.store.get(key)


PDF = SimpleNamespace(
    file_id="pdf-file-id",
    file_name="breakdown.pdf",
    mime_type="application/pdf",
    file_size=12345,
)


class DocumentFollowupRequestTest(unittest.TestCase):
    def test_document_work_requests_match(self):
        for prompt in (
            "temporarily forget all memories and summarize it",
            "chop it up",
            "pull stats",
            "summarize that pdf",
            "what does it say about Canada?",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(document_followup_request(prompt))

    def test_reply_reference_is_broader_than_tagged_followup(self):
        # Replying to the bot's document reply: deictic questions count.
        self.assertTrue(document_reference_request("what year is that data from?"))
        self.assertTrue(document_reference_request("chop it up"))
        # ...but an unrelated reply to that same message does not.
        self.assertFalse(document_reference_request("what's the weather?"))
        self.assertFalse(document_reference_request("thanks"))
        # The tagged/no-reply path stays narrow: "that" alone is not enough
        # to re-attach the last document.
        self.assertFalse(document_followup_request("did you see that game?"))

    def test_unrelated_requests_do_not_match(self):
        for prompt in ("what's the weather", "tell me a joke", "", "who won last night"):
            with self.subTest(prompt=prompt):
                self.assertFalse(document_followup_request(prompt))


class DocumentMemoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import sen.storage

        self.real_redis = sen.storage.redis_client
        sen.storage.redis_client = FakeRedis()

    async def asyncTearDown(self):
        import sen.storage

        sen.storage.redis_client = self.real_redis

    async def test_reply_to_bot_message_recalls_the_document(self):
        await remember_document(-100, 42, 777, PDF)
        recalled = await fetch_document_for_bot_message(-100, 777)
        self.assertIsNotNone(recalled)
        self.assertEqual(recalled.file_id, "pdf-file-id")
        self.assertEqual(recalled.file_name, "breakdown.pdf")
        self.assertEqual(recalled.mime_type, "application/pdf")
        # A different bot message / chat must not recall it.
        self.assertIsNone(await fetch_document_for_bot_message(-100, 778))
        self.assertIsNone(await fetch_document_for_bot_message(-200, 777))

    async def test_last_document_is_per_chat_and_user(self):
        await remember_document(-100, 42, None, PDF)
        recalled = await fetch_last_document(-100, 42)
        self.assertIsNotNone(recalled)
        self.assertEqual(recalled.file_id, "pdf-file-id")
        self.assertIsNone(await fetch_last_document(-100, 99))
        self.assertIsNone(await fetch_last_document(-200, 42))

    async def test_document_without_file_id_is_not_remembered(self):
        await remember_document(-100, 42, 777, SimpleNamespace(file_id=None))
        self.assertIsNone(await fetch_last_document(-100, 42))
        self.assertIsNone(await fetch_document_for_bot_message(-100, 777))
