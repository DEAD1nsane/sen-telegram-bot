"""Redis-backed storage helpers for interactions, menus, and caching."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

from .config import (
    INTERACTION_TTL,
    MENU_TTL,
    SUMMARY_HISTORY_MAX_ENTRIES,
    interaction_key,
    menu_identity_key,
    redis_client,
    summary_history_key,
)


async def set_interaction(chat_id: int, user_id: int, action: str) -> None:
    await redis_client.set(interaction_key(chat_id, user_id), action, ex=INTERACTION_TTL)


async def get_interaction(chat_id: int, user_id: int) -> str | None:
    value = await redis_client.get(interaction_key(chat_id, user_id))
    return value.decode() if isinstance(value, bytes) else value


async def clear_interaction(chat_id: int, user_id: int) -> None:
    await redis_client.delete(interaction_key(chat_id, user_id))


async def register_menu_identity(chat_id: int, user_id: int, message_id: int) -> None:
    await redis_client.set(menu_identity_key(chat_id, user_id), str(message_id), ex=MENU_TTL + 5)


async def get_menu_identity(chat_id: int, user_id: int) -> int | None:
    value = await redis_client.get(menu_identity_key(chat_id, user_id))
    if value is None:
        return None
    try:
        return int(value.decode() if isinstance(value, bytes) else value)
    except (TypeError, ValueError):
        return None


async def clear_menu_identity(chat_id: int, user_id: int) -> None:
    await redis_client.delete(menu_identity_key(chat_id, user_id))


async def get_memories(user_id_str: str, temp_forget: bool = False) -> list[str]:
    """Fetch saved memories for a user. Returns empty list if temp_forget is set."""
    if temp_forget:
        return []
    try:
        raw = await redis_client.lrange(f"memory_list:{user_id_str}", 0, -1)
        return [x.decode() if isinstance(x, bytes) else str(x) for x in raw]
    except Exception as e:
        print(f"Memory read error: {e}")
        return []


# ---------------------------------------------------------------------------
# Document follow-ups
#
# A document sent with no instruction gets a one-line description and a
# "what do you want done with it?" reply. The natural next step is replying
# to that bot message ("summarize it", "chop it up") — but that reply carries
# no document, and chat history only stores the description, so the model
# rightly said no source content was provided. Remember which Telegram
# file_id a bot reply was about (and the user's last document, for a tagged
# follow-up with no reply) so the file can be re-downloaded and re-attached.
# Only the file_id/metadata is stored, never the file contents, and this is
# deliberately separate from saved memories/history: "temporarily forget all
# memories and summarize it" must not throw the document away.
# ---------------------------------------------------------------------------

LAST_DOCUMENT_TTL = 60 * 60 * 2


def _document_payload(document: Any) -> dict[str, Any] | None:
    file_id = getattr(document, "file_id", None)
    if not file_id:
        return None
    return {
        "file_id": str(file_id),
        "file_name": getattr(document, "file_name", None),
        "mime_type": getattr(document, "mime_type", None),
        "file_size": getattr(document, "file_size", None),
    }


def _document_from_payload(raw: Any) -> SimpleNamespace | None:
    if not raw:
        return None
    try:
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("file_id"):
        return None
    return SimpleNamespace(
        file_id=str(data["file_id"]),
        file_name=data.get("file_name"),
        mime_type=data.get("mime_type"),
        file_size=data.get("file_size"),
    )


async def remember_document(chat_id: int, user_id: int, bot_message_id: int | None, document: Any) -> None:
    """Remember a processed document for follow-ups in this chat."""
    payload = _document_payload(document)
    if payload is None:
        return
    encoded = json.dumps(payload)
    try:
        await redis_client.set(f"last_document:{chat_id}:{user_id}", encoded, ex=LAST_DOCUMENT_TTL)
        if bot_message_id:
            await redis_client.set(
                f"bot_document:{chat_id}:{bot_message_id}", encoded, ex=LAST_DOCUMENT_TTL
            )
    except Exception as e:
        print(f"Last-document write failure: {e}")


async def fetch_document_for_bot_message(chat_id: int, bot_message_id: int) -> SimpleNamespace | None:
    """The document a bot reply was about, if the user replies to that reply."""
    try:
        raw = await redis_client.get(f"bot_document:{chat_id}:{bot_message_id}")
    except Exception as e:
        print(f"Bot-document read failure: {e}")
        return None
    return _document_from_payload(raw)


async def fetch_last_document(chat_id: int, user_id: int) -> SimpleNamespace | None:
    """The user's most recent document in this chat, for tagged follow-ups."""
    try:
        raw = await redis_client.get(f"last_document:{chat_id}:{user_id}")
    except Exception as e:
        print(f"Last-document read failure: {e}")
        return None
    return _document_from_payload(raw)


# ---------------------------------------------------------------------------
# Summary log
#
# A timestamped mirror of every chat-history entry, used only by /summary.
# The conversation history (chat_history:*) has no timestamps and trims at
# 60 entries, so it cannot answer "the last 24 hours" on its own. Entries
# here are JSON {"ts": epoch_seconds, "entry": "Name: text"}, capped by
# count and pruned to ~48 hours; /summary filters to the last 24.
# ---------------------------------------------------------------------------

SUMMARY_LOG_RETENTION_SECONDS = 48 * 60 * 60


def encode_summary_entry(entry: str, ts: float) -> str:
    return json.dumps({"ts": ts, "entry": entry}, ensure_ascii=False)


def parse_summary_entry(raw) -> tuple[float, str] | None:
    """One summary-log record as (epoch, entry), or None if malformed."""
    try:
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        ts = float(data["ts"])
        entry = data["entry"]
    except Exception:
        return None
    if not isinstance(entry, str) or not entry:
        return None
    return ts, entry


async def record_summary_entries(chat_id: int, entries: list[str], ts: float | None = None) -> None:
    """Mirror history entries into the timestamped summary log.

    Like history recording, failures are logged and swallowed: a lost
    summary entry is not worth a lost reply.
    """
    entries = [e for e in entries if e]
    if not entries:
        return
    now = time.time() if ts is None else ts
    try:
        key = summary_history_key(chat_id)
        await redis_client.rpush(key, *[encode_summary_entry(e, now) for e in entries])
        await redis_client.ltrim(key, -SUMMARY_HISTORY_MAX_ENTRIES, -1)
        # Prune by age from the head; entries are appended in time order.
        cutoff = now - SUMMARY_LOG_RETENTION_SECONDS
        for _ in range(SUMMARY_HISTORY_MAX_ENTRIES):
            head = await redis_client.lindex(key, 0)
            if head is None:
                break
            parsed = parse_summary_entry(head)
            if parsed is not None and parsed[0] >= cutoff:
                break
            await redis_client.lpop(key)
    except Exception as e:
        print(f"[summary] log record failed in chat {chat_id}: {type(e).__name__}: {e}")
