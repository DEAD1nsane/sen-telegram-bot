"""Media handling: Telegram downloads, Gemini uploads, rich message detection."""

from __future__ import annotations

import asyncio
import contextlib
import html
import io
import os
import re
import tempfile
import zipfile
from contextvars import ContextVar
from typing import Any
from xml.etree import ElementTree

from aiogram.types import FSInputFile, Message, ReplyParameters
from google.genai import types

from .config import AUDIO_METADATA, gemini_client

_RAW_UPDATE: ContextVar[Any] = ContextVar("sen_raw_update", default=None)

# ---------------------------------------------------------------------------
# RichMessage video compatibility: expose Message.video from rich blocks
# ---------------------------------------------------------------------------

_ORIGINAL_MESSAGE_GETATTRIBUTE = Message.__getattribute__


def _find_rich_video(obj: Any, seen: set[int] | None = None) -> Any | None:
    """Recursively search for a video/animation media object in rich blocks."""
    if obj is None:
        return None
    if seen is None:
        seen = set()
    obj_id = id(obj)
    if obj_id in seen:
        return None
    seen.add(obj_id)
    if isinstance(obj, (list, tuple)):
        for item in obj:
            found = _find_rich_video(item, seen)
            if found is not None:
                return found
        return None
    if isinstance(obj, dict):
        block_type = str(obj.get("type", "")).lower()
        if block_type in {"video", "animation"}:
            media = obj.get("video") if block_type == "video" else obj.get("animation")
            if media and (media.get("file_id") if isinstance(media, dict) else getattr(media, "file_id", None)):
                return media
        for key in ("blocks", "items", "cells"):
            value = obj.get(key)
            found = _find_rich_video(value, seen)
            if found is not None:
                return found
        return None
    block_type = str(getattr(obj, "type", "")).lower()
    if block_type in {"video", "animation"}:
        media = getattr(obj, "video", None) if block_type == "video" else getattr(obj, "animation", None)
        if media is not None and getattr(media, "file_id", None):
            return media
    for attr in ("blocks", "items", "cells"):
        try:
            value = getattr(obj, attr, None)
        except Exception:
            value = None
        if value:
            found = _find_rich_video(value, seen)
            if found is not None:
                return found
    return None


def _message_getattribute(self: Message, name: str) -> Any:
    value = _ORIGINAL_MESSAGE_GETATTRIBUTE(self, name)
    if name != "video" or value is not None:
        return value
    try:
        rich_message = _ORIGINAL_MESSAGE_GETATTRIBUTE(self, "rich_message")
        rich_video = _find_rich_video(rich_message)
        if rich_video is not None:
            return rich_video
    except Exception:
        pass
    return value


Message.__getattribute__ = _message_getattribute

# ---------------------------------------------------------------------------
# Media tuple helpers
# ---------------------------------------------------------------------------


def _media_tuple(media: Any, mime: str, description: str) -> tuple | None:
    """Extract (file_id, mime, size, description) from a media object."""
    if media is None:
        return None
    if isinstance(media, dict):
        # Raw dumps carry media as plain dicts, not PhotoSize/Video objects.
        file_id = media.get("file_id")
        if file_id:
            return (file_id, media.get("mime_type") or mime, media.get("file_size"), description)
        return None
    file_id = getattr(media, "file_id", None)
    if file_id:
        return (
            file_id,
            getattr(media, "mime_type", None) or mime,
            getattr(media, "file_size", None),
            description,
        )
    return None


def _collect_rich_media(
    obj: Any,
    seen: set[int] | None = None,
    out: list[tuple] | None = None,
    seen_files: set[str] | None = None,
) -> list[tuple]:
    """Recursively collect every file-backed media item in a RichMessage tree.

    A rich ("advanced editor") post can carry several photo blocks in one
    message; each block contributes its largest rendition. Items are deduped
    by file_id — the same photo reachable via a block attribute and via a
    generic attribute/dump must only be collected once.
    """
    if out is None:
        out = []
        seen = set()
        seen_files = set()
    assert seen is not None and seen_files is not None
    if obj is None:
        return out
    oid = id(obj)
    if oid in seen:
        return out
    seen.add(oid)

    def _add(found: tuple | None) -> None:
        if found and found[0] not in seen_files:
            seen_files.add(found[0])
            out.append(found)

    block_type = str(getattr(obj, "type", "") or "").lower()
    if isinstance(obj, dict):
        block_type = str(obj.get("type", "") or "").lower()
    if block_type == "video":
        _add(
            _media_tuple(
                getattr(obj, "video", obj.get("video") if isinstance(obj, dict) else None),
                "video/mp4",
                "Advanced editor video",
            )
        )
    elif block_type == "animation":
        _add(
            _media_tuple(
                getattr(obj, "animation", obj.get("animation") if isinstance(obj, dict) else None),
                "video/mp4",
                "Advanced editor animation",
            )
        )
    elif block_type == "photo":
        photos = getattr(obj, "photo", obj.get("photo") if isinstance(obj, dict) else None)
        if isinstance(photos, (list, tuple)):
            for photo in reversed(photos):
                found = _media_tuple(photo, "image/jpeg", "Advanced editor photo")
                if found:
                    _add(found)
                    break
        else:
            _add(_media_tuple(photos, "image/jpeg", "Advanced editor photo"))
    elif block_type == "document":
        _add(
            _media_tuple(
                getattr(obj, "document", obj.get("document") if isinstance(obj, dict) else None),
                "application/octet-stream",
                "Advanced editor document",
            )
        )
    elif block_type == "audio":
        _add(
            _media_tuple(
                getattr(obj, "audio", obj.get("audio") if isinstance(obj, dict) else None),
                "audio/mpeg",
                "Advanced editor audio",
            )
        )
    elif block_type == "voice_note":
        _add(
            _media_tuple(
                getattr(obj, "voice_note", obj.get("voice_note") if isinstance(obj, dict) else None),
                "audio/ogg",
                "Advanced editor voice note",
            )
        )
    for key, mime, description in (
        ("video", "video/mp4", "Advanced editor video"),
        ("animation", "video/mp4", "Advanced editor animation"),
        ("document", "application/octet-stream", "Advanced editor document"),
        ("audio", "audio/mpeg", "Advanced editor audio"),
        ("voice_note", "audio/ogg", "Advanced editor voice note"),
    ):
        _add(_media_tuple(getattr(obj, key, obj.get(key) if isinstance(obj, dict) else None), mime, description))
    photo = getattr(obj, "photo", obj.get("photo") if isinstance(obj, dict) else None)
    if isinstance(photo, (list, tuple)):
        for item in reversed(photo):
            found = _media_tuple(item, "image/jpeg", "Advanced editor photo")
            if found:
                _add(found)
                break
    for key in ("blocks", "items", "children", "media", "content", "attachment", "cells", "model_extra", "api_kwargs"):
        value = getattr(obj, key, obj.get(key) if isinstance(obj, dict) else None)
        if value is not None:
            _collect_rich_media(value, seen, out, seen_files)
    if not out:
        try:
            dumped = obj.model_dump(mode="python", exclude_none=True)
        except Exception:
            dumped = None
        if dumped is not None and dumped is not obj:
            _collect_rich_media(dumped, seen, out, seen_files)
    if isinstance(obj, dict):
        for value in obj.values():
            _collect_rich_media(value, seen, out, seen_files)
    elif isinstance(obj, (list, tuple, set)):
        for value in obj:
            _collect_rich_media(value, seen, out, seen_files)
    return out


def _walk_rich_media(obj: Any, seen: set[int] | None = None) -> tuple | None:
    """Recursively find the first file-backed media in a RichMessage tree."""
    found = _collect_rich_media(obj, seen)
    return found[0] if found else None


def _find_message_by_id(obj: Any, message_id: int, seen: set[int] | None = None) -> Any | None:
    """Find a specific message by ID in a nested update structure."""
    if obj is None:
        return None
    if seen is None:
        seen = set()
    oid = id(obj)
    if oid in seen:
        return None
    seen.add(oid)
    candidate_id = getattr(obj, "message_id", None)
    if candidate_id == message_id:
        return obj
    if isinstance(obj, (list, tuple, set)):
        for value in obj:
            found = _find_message_by_id(value, message_id, seen)
            if found is not None:
                return found
    elif isinstance(obj, dict) or hasattr(obj, "items"):
        try:
            for value in obj.values():
                found = _find_message_by_id(value, message_id, seen)
                if found is not None:
                    return found
        except Exception:
            pass
    else:
        for attr in (
            "message",
            "edited_message",
            "channel_post",
            "edited_channel_post",
            "business_message",
            "edited_business_message",
        ):
            try:
                value = getattr(obj, attr, None)
            except Exception:
                value = None
            if value is not None:
                found = _find_message_by_id(value, message_id, seen)
                if found is not None:
                    return found
        try:
            dump = obj.model_dump(mode="python", exclude_none=True)
            if dump is not obj:
                found = _find_message_by_id(dump, message_id, seen)
                if found is not None:
                    return found
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Telegram media download
# ---------------------------------------------------------------------------


async def download_telegram_media(bot, file_id: str) -> bytes | None:
    """Download media from Telegram by file_id."""
    try:
        file_info = await bot.get_file(file_id)
        stream = await bot.download_file(file_info.file_path)
        return stream.read() if stream else None
    except Exception as e:
        print(f"Telegram media download error: {type(e).__name__}")
        return None


# ---------------------------------------------------------------------------
# Document handling
# ---------------------------------------------------------------------------

# Non-canonical spellings mapped onto the MIME names Gemini documents as supported.
MIME_ALIASES = {
    "application/rtf": "text/rtf",
    "application/xml": "text/xml",
    "application/xhtml+xml": "text/html",
    "application/x-javascript": "text/javascript",
    "application/x-zip-compressed": "application/zip",
    "multipart/x-zip": "application/zip",
}

# Archives Gemini cannot ingest directly. They are recognised as documents so
# they never fall through to the "unsupported file" reply; the member listing
# is extracted locally and sent as text (see prepare_document). Extracting and
# summarising the images inside stays the job of the batch photo path.
ARCHIVE_MIMES = frozenset({"application/zip"})

# Gemini ingests these application types directly; everything else that is not
# convertible below has to be rejected or the API call errors out.
NATIVE_DOCUMENT_MIMES = frozenset({"application/pdf", "application/json"})

# Office and ebook formats Gemini cannot read. They are all ZIP+XML containers,
# so the text is recovered with the standard library and sent as plain text.
# Note the legacy binary formats (.doc/.xls/.ppt) are NOT here: they are OLE2
# compound files and would need a third-party parser.
CONVERTIBLE_MIMES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/epub+zip": "epub",
}

# Telegram frequently reports application/octet-stream, so fall back to the
# filename extension when the declared type is not one Gemini understands.
EXTENSION_MIMES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".text": "text/plain",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/json",
    ".xml": "text/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".py": "text/x-python",
    ".rtf": "text/rtf",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".epub": "application/epub+zip",
    ".zip": "application/zip",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

DOCUMENT_LABELS = {
    "application/pdf": "PDF document",
    "text/plain": "Text file",
    "text/markdown": "Markdown file",
    "text/csv": "CSV file",
    "text/tab-separated-values": "TSV file",
    "text/html": "HTML file",
    "text/xml": "XML file",
    "text/css": "CSS file",
    "text/javascript": "JavaScript file",
    "text/x-python": "Python file",
    "text/yaml": "YAML file",
    "text/rtf": "RTF file",
    "application/json": "JSON file",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Spreadsheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "Presentation",
    "application/epub+zip": "eBook",
    "application/zip": "ZIP archive",
}

UNSUPPORTED_DOCUMENT_REPLY = (
    "I can't read that file type. Send a PDF, Word, Excel, PowerPoint, eBook, ZIP archive, plain text, Markdown, "
    "CSV, JSON, HTML, XML, CSS, JS, YAML, RTF, image, audio, or video file and tell me what to do with it."
)
DOCUMENT_DOWNLOAD_ERROR = "I couldn't download that file. Try sending it again."
DOCUMENT_EMPTY_ERROR = "I couldn't find any readable text in that file."

_MEDIA_FAMILY = {"image": "image", "audio": "audio clip", "video": "video"}


def _fallback_document_label(mime: str) -> str:
    """Name a document type that has no dedicated label, e.g. image/png -> PNG image."""
    family, _, subtype = mime.partition("/")
    if not subtype:
        return "file"
    if family == "text":
        return "text file"
    if family in _MEDIA_FAMILY:
        name = subtype.upper() if len(subtype) <= 4 else subtype
        return f"{name} {_MEDIA_FAMILY[family]}"
    return f"{subtype} file"


def is_readable_document_mime(mime: str) -> bool:
    """Check whether Gemini can ingest a MIME type, natively or after conversion."""
    if not mime:
        return False
    mime = MIME_ALIASES.get(mime, mime)
    if mime in NATIVE_DOCUMENT_MIMES or mime in CONVERTIBLE_MIMES or mime in ARCHIVE_MIMES:
        return True
    # text/* is extracted as plain text; media types go down the existing
    # image/audio/video pipelines. The documented lists are explicitly partial,
    # so accept the families rather than enumerating every subtype.
    return mime.startswith(("text/", "image/", "audio/", "video/"))


def document_mime_type(document: Any) -> str:
    """Resolve a document's MIME type: declared type first, then filename extension."""
    mime = (getattr(document, "mime_type", None) or "").split(";")[0].strip().lower()
    mime = MIME_ALIASES.get(mime, mime)
    if is_readable_document_mime(mime):
        return mime
    suffix = os.path.splitext(getattr(document, "file_name", None) or "")[1].lower()
    return EXTENSION_MIMES.get(suffix, "")


def is_readable_document(document: Any) -> bool:
    """Check whether a Telegram document is something the bot can read."""
    return document is not None and is_readable_document_mime(document_mime_type(document))


def describe_document(document: Any) -> str:
    """Describe a document for the model prompt, including its filename when known."""
    mime = document_mime_type(document)
    label = DOCUMENT_LABELS.get(mime) or _fallback_document_label(mime)
    name = re.sub(r"[\"'<>]", "", (getattr(document, "file_name", None) or "").strip())[:80]
    return f'{label} "{name}"' if name else label


def get_replied_document(message: Message) -> Any | None:
    """The readable document in the message the user replied to, if there is one."""
    replied = getattr(message, "reply_to_message", None)
    document = getattr(replied, "document", None) if replied is not None else None
    return document if is_readable_document(document) else None


def prepare_document(document: Any, data: bytes) -> tuple[bytes, str, str]:
    """Classify a document and convert it to plain text when it helps.

    Office/ebook formats are always converted (Gemini cannot read them).
    ZIP archives become their member listing, since Gemini cannot ingest
    archives either. PDFs are text-extracted locally with pypdf first —
    native Gemini PDF reading proved unreliable — falling back to native
    bytes only for scanned/image PDFs with no extractable text.

    Returns (data, mime, description) ready for ``Part.from_bytes``.
    """
    mime = document_mime_type(document)
    description = describe_document(document)
    if mime in ARCHIVE_MIMES:
        text = _zip_to_text(data)
        print(f"ZIP listing: {len(data)} bytes in, {len(text or '')} chars out")
        return (text.encode("utf-8"), "text/plain", description) if text else (data, mime, description)
    kind = CONVERTIBLE_MIMES.get(mime)
    if kind:
        text = _convert_document_to_text(data, kind) or ""
        return text.encode("utf-8"), "text/plain", description
    if mime == "application/pdf":
        text = _pdf_to_text(data)
        extracted = len((text or "").strip())
        print(f"PDF extraction: {len(data)} bytes in, {extracted} chars out")
        if text and extracted >= 50:
            if len(text) > _PDF_MAX_CHARS:
                text = text[:_PDF_MAX_CHARS] + "\n\n[truncated: PDF longer than limit]"
            return text.encode("utf-8"), "text/plain", description
        print(f"PDF fallback to native bytes (extracted={extracted})")
        return data, mime, description
    if not kind:
        return data, mime, description
    text = _convert_document_to_text(data, kind) or ""
    return text.encode("utf-8"), "text/plain", description


# ---------------------------------------------------------------------------
# Document -> text conversion
# ---------------------------------------------------------------------------

_ZIP_LISTING_MAX_MEMBERS = 200
_ZIP_LISTING_MAX_CHARS = 20_000

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_ZIP_NUMBERED_RE = re.compile(r"(\d+)\.xml$")


def _paragraph_text(paragraph: Any, tag: str) -> str:
    """Join every text run inside one paragraph element."""
    return "".join(node.text or "" for node in paragraph.iter(f"{tag}t"))


def _docx_to_text(data: bytes) -> str | None:
    """Extract paragraph text from a .docx body (ZIP + word/document.xml)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
    except Exception:
        return None
    lines = [text for text in (_paragraph_text(p, _W_NS).strip() for p in root.iter(f"{_W_NS}p")) if text]
    return "\n".join(lines) or None


def _xlsx_to_text(data: bytes) -> str | None:
    """Extract every non-empty cell as 'ref: value', grouped per worksheet."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                strings = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = ["".join(t.text or "" for t in si.iter(f"{_S_NS}t")) for si in strings.iter(f"{_S_NS}si")]
            sheets = sorted(
                (n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                key=lambda n: int(_ZIP_NUMBERED_RE.search(n).group(1)),
            )
            if not sheets:
                return None
            labels = _xlsx_sheet_labels(archive, len(sheets))
            out: list[str] = []
            for index, sheet in enumerate(sheets):
                rows = ElementTree.fromstring(archive.read(sheet))
                cells: list[str] = []
                for row in rows.iter(f"{_S_NS}row"):
                    for cell in row.iter(f"{_S_NS}c"):
                        value = _xlsx_cell_value(cell, shared)
                        if value:
                            cells.append(f"{cell.get('r') or '?'}: {value}")
                if cells:
                    out.append(f"### Sheet: {labels[index]}")
                    out.extend(cells)
            return "\n".join(out) or None
    except Exception:
        return None


def _xlsx_sheet_labels(archive: zipfile.ZipFile, count: int) -> list[str]:
    """Best-effort worksheet names; falls back to the sheet file names."""
    fallback = [n.rsplit("/", 1)[-1][:-4] for n in sorted(archive.namelist(), key=lambda n: n) if "worksheets/" in n]
    try:
        book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        names = [(s.get("name") or "").strip() for s in book.iter(f"{_S_NS}sheet")]
    except Exception:
        return fallback[:count]
    if len(names) != count:
        return fallback[:count]
    return names


def _xlsx_cell_value(cell: Any, shared: list[str]) -> str:
    """Read one cell, resolving shared-string and inline-string references."""
    kind = cell.get("t")
    if kind == "s":
        node = cell.find(f"{_S_NS}v")
        index = int(node.text) if node is not None and (node.text or "").lstrip("-").isdigit() else None
        return shared[index].strip() if index is not None and 0 <= index < len(shared) else ""
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S_NS}t")).strip()
    node = cell.find(f"{_S_NS}v")
    return (node.text or "").strip() if node is not None else ""


def _pptx_to_text(data: bytes) -> str | None:
    """Extract text from each slide of a .pptx deck (ZIP + ppt/slides/slideN.xml)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            slides = sorted(
                (n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda n: int(_ZIP_NUMBERED_RE.search(n).group(1)),
            )
            if not slides:
                return None
            out: list[str] = []
            for slide in slides:
                root = ElementTree.fromstring(archive.read(slide))
                lines = [t for t in (_paragraph_text(p, _A_NS).strip() for p in root.iter(f"{_A_NS}p")) if t]
                if lines:
                    out.append(f"### {slide.rsplit('/', 1)[-1][:-4]}")
                    out.extend(lines)
            return "\n".join(out) or None
    except Exception:
        return None


def _epub_to_text(data: bytes) -> str | None:
    """Extract text from an .epub (ZIP of XHTML documents), stripping markup."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            parts = [
                n
                for n in archive.namelist()
                if n.lower().endswith((".xhtml", ".html", ".htm")) and not n.startswith("__MACOSX")
            ]
            if not parts:
                return None
            out: list[str] = []
            for part in sorted(
                parts, key=lambda n: int(_ZIP_NUMBERED_RE.search(n).group(1)) if _ZIP_NUMBERED_RE.search(n) else 0
            ):
                markup = archive.read(part).decode("utf-8", "replace")
                markup = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", markup)
                text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", markup))
                text = re.sub(r"[ \t]*\n\s*", "\n", re.sub(r"[ \t]{2,}", " ", text)).strip()
                if text:
                    out.append(f"### {part.rsplit('/', 1)[-1]}")
                    out.append(text)
            return "\n".join(out) or None
    except Exception:
        return None


def _zip_to_text(data: bytes) -> str | None:
    """List a ZIP archive's members as text (Gemini cannot ingest archives).

    The batch photo path summarises the images inside; everywhere else the
    member listing is what lets the model answer "what is in this archive?".
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = [m for m in archive.infolist() if not m.is_dir()]
    except zipfile.BadZipFile:
        return None
    lines: list[str] = []
    for member in entries[:_ZIP_LISTING_MAX_MEMBERS]:
        if member.filename.startswith("__MACOSX/"):
            continue
        lines.append(f"{member.filename} ({member.file_size:,} bytes)")
    if not lines:
        return None
    header = f"ZIP archive containing {len(entries)} files:"
    text = f"{header}\n" + "\n".join(lines)
    if len(entries) > _ZIP_LISTING_MAX_MEMBERS:
        text += f"\n... and {len(entries) - _ZIP_LISTING_MAX_MEMBERS} more files"
    if len(text) > _ZIP_LISTING_MAX_CHARS:
        text = text[:_ZIP_LISTING_MAX_CHARS] + "\n[listing truncated]"
    return text


def _convert_document_to_text(data: bytes, kind: str) -> str | None:
    """Dispatch a convertible document kind to its text extractor."""
    if kind == "docx":
        return _docx_to_text(data)
    if kind == "xlsx":
        return _xlsx_to_text(data)
    if kind == "pptx":
        return _pptx_to_text(data)
    if kind == "epub":
        return _epub_to_text(data)
    return None


_PDF_MAX_CHARS = 80_000


def _pdf_to_text(data: bytes) -> str | None:
    """Extract text from a PDF with pypdf, marking page boundaries."""
    try:
        from pypdf import PdfReader
    except ImportError:
        print("PDF extraction unavailable: pypdf not installed")
        return None
    try:
        reader = PdfReader(io.BytesIO(data))
        print(f"PDF extraction: {len(reader.pages)} pages")
    except Exception as e:
        print(f"PDF parse error: {type(e).__name__}")
        return None
    pages: list[str] = []
    try:
        for index, page in enumerate(reader.pages):
            try:
                text = (page.extract_text() or "").strip()
            except Exception:
                text = ""
            if text:
                pages.append(f"--- Page {index + 1} ---\n{text}")
    except Exception:
        return "\n\n".join(pages).strip() or None
    return "\n\n".join(pages).strip() or None


# ---------------------------------------------------------------------------
# Replied-to media resolution
# ---------------------------------------------------------------------------


def get_replied_video_media(message: Message) -> tuple | None:
    """Resolve media from a replied-to message (video, photo, document, rich blocks)."""
    replied = getattr(message, "reply_to_message", None)
    if not replied:
        return None
    video = getattr(replied, "video", None)
    if video:
        return (
            video.file_id,
            getattr(video, "mime_type", None) or "video/mp4",
            getattr(video, "file_size", None),
            "Replied-to video",
        )
    video_note = getattr(replied, "video_note", None)
    if video_note:
        return video_note.file_id, "video/mp4", getattr(video_note, "file_size", None), "Replied-to video note"
    document = getattr(replied, "document", None)
    if document:
        mime = (getattr(document, "mime_type", None) or "").lower()
        name = (getattr(document, "file_name", None) or "").lower()
        if mime.startswith("video/") or name.endswith(
            (".mp4", ".mov", ".webm", ".avi", ".mkv", ".mpeg", ".mpg", ".wmv", ".3gp")
        ):
            return document.file_id, mime or "video/mp4", getattr(document, "file_size", None), "Replied-to video file"
    photo = getattr(replied, "photo", None)
    if photo:
        try:
            largest = photo[-1]
        except (IndexError, TypeError):
            largest = None
        found = _media_tuple(largest, "image/jpeg", "Replied-to photo")
        if found:
            return found
    animation = getattr(replied, "animation", None)
    if animation:
        found = _media_tuple(animation, "video/mp4", "Replied-to animation")
        if found:
            return found
    for attr in ("rich_message", "model_extra", "api_kwargs"):
        raw = getattr(replied, attr, None)
        found = _walk_rich_media(raw)
        if found:
            print(
                f"Advanced editor reply media found: message_id={getattr(replied, 'message_id', None)} description={found[3]} mime={found[1]}"
            )
            return found
    try:
        dumped = replied.model_dump(mode="python", exclude_none=True)
        found = _walk_rich_media(dumped)
        if found:
            print(
                f"Advanced editor reply media found in dump: message_id={getattr(replied, 'message_id', None)} description={found[3]}"
            )
            return found
    except Exception:
        pass
    raw_update = _RAW_UPDATE.get()
    if raw_update is not None:
        raw_replied = _find_message_by_id(raw_update, getattr(replied, "message_id", None))
        if raw_replied is not None:
            found = _walk_rich_media(raw_replied)
            if found:
                print(
                    f"Advanced editor reply media found in raw update: message_id={getattr(replied, 'message_id', None)} description={found[3]}"
                )
                return found
    return None


def extract_rich_text(obj: Any) -> str:
    """Collect the human-readable text carried by a RichMessage tree.

    Rich ("advanced editor") messages keep their text in blocks, not in
    Message.text/caption — a quote-reply to one therefore arrived with an
    empty replied-to context and the bot answered that it saw a blank
    feed. Walk the tree (via model_dump where available) gathering the
    text/content strings in order: paragraphs, headings, list items,
    table cells, blockquotes, and code blocks all count.
    """
    parts: list[str] = []
    seen: set[int] = set()

    def walk(value: Any, key_hint: str = "") -> None:
        if value is None:
            return
        if isinstance(value, str):
            if key_hint in ("text", "content") and value.strip():
                parts.append(value.strip())
            return
        oid = id(value)
        if oid in seen:
            return
        seen.add(oid)
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k))
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                walk(item, key_hint)
            return
        dumped = None
        try:
            dumped = value.model_dump(mode="python", exclude_none=True)
        except Exception:
            dumped = None
        if isinstance(dumped, dict):
            for k, v in dumped.items():
                walk(v, str(k))
            return
        for attr in ("text", "content", "blocks", "items", "children", "cells", "caption", "header", "footer"):
            walk(getattr(value, attr, None), attr)

    walk(obj)
    return "\n".join(parts).strip()


def get_replied_media_list(message: Message) -> list[tuple]:
    """Resolve ALL media from a replied-to message, in post order.

    Rich ("advanced editor") posts carry several photo blocks inside
    ``rich_message`` while their direct attributes stay empty, so the rich
    tree is collected first; a plain message falls back to the single-media
    attributes (video, video note, video document, photo, animation).
    Returns ``[(file_id, mime, size, description), ...]``, possibly empty.
    """
    replied = getattr(message, "reply_to_message", None)
    if not replied:
        return []
    rich = getattr(replied, "rich_message", None)
    if rich is not None:
        found = _collect_rich_media(rich)
        if found:
            print(
                f"Advanced editor reply media found: message_id={getattr(replied, 'message_id', None)} "
                f"count={len(found)} description={found[0][3]} mime={found[0][1]}"
            )
            return found
    video = getattr(replied, "video", None)
    if video:
        return [
            (
                video.file_id,
                getattr(video, "mime_type", None) or "video/mp4",
                getattr(video, "file_size", None),
                "Replied-to video",
            )
        ]
    video_note = getattr(replied, "video_note", None)
    if video_note:
        return [(video_note.file_id, "video/mp4", getattr(video_note, "file_size", None), "Replied-to video note")]
    document = getattr(replied, "document", None)
    if document:
        mime = (getattr(document, "mime_type", None) or "").lower()
        name = (getattr(document, "file_name", None) or "").lower()
        if mime.startswith("video/") or name.endswith(
            (".mp4", ".mov", ".webm", ".avi", ".mkv", ".mpeg", ".mpg", ".wmv", ".3gp")
        ):
            return [
                (document.file_id, mime or "video/mp4", getattr(document, "file_size", None), "Replied-to video file")
            ]
    photo = getattr(replied, "photo", None)
    if photo:
        try:
            largest = photo[-1]
        except (IndexError, TypeError):
            largest = None
        found = _media_tuple(largest, "image/jpeg", "Replied-to photo")
        if found:
            return [found]
    animation = getattr(replied, "animation", None)
    if animation:
        found = _media_tuple(animation, "video/mp4", "Replied-to animation")
        if found:
            return [found]
    for attr in ("model_extra", "api_kwargs"):
        found = _collect_rich_media(getattr(replied, attr, None))
        if found:
            print(
                f"Advanced editor reply media found: message_id={getattr(replied, 'message_id', None)} "
                f"count={len(found)} description={found[0][3]} mime={found[0][1]}"
            )
            return found
    try:
        dumped = replied.model_dump(mode="python", exclude_none=True)
        found = _collect_rich_media(dumped)
        if found:
            print(
                f"Advanced editor reply media found in dump: message_id={getattr(replied, 'message_id', None)} count={len(found)}"
            )
            return found
    except Exception:
        pass
    raw_update = _RAW_UPDATE.get()
    if raw_update is not None:
        raw_replied = _find_message_by_id(raw_update, getattr(replied, "message_id", None))
        if raw_replied is not None:
            found = _collect_rich_media(raw_replied)
            if found:
                print(
                    f"Advanced editor reply media found in raw update: message_id={getattr(replied, 'message_id', None)} count={len(found)}"
                )
                return found
    return []


# ---------------------------------------------------------------------------
# Gemini video upload
# ---------------------------------------------------------------------------


async def get_gemini_video_file(media_bytes: bytes, media_mime: str, media_description: str):
    """Upload video to Gemini and wait for processing."""
    suffix = ".mp4" if media_mime == "video/mp4" else ".bin"
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(media_bytes)
            temp_path = tmp.name
        print(
            f"Gemini video upload starting: {len(media_bytes)} bytes, mime={media_mime}, description={media_description}"
        )
        uploaded = await asyncio.to_thread(
            gemini_client.files.upload,
            file=temp_path,
            config=types.UploadFileConfig(mime_type=media_mime),
        )
        print(
            f"Gemini video uploaded: name={getattr(uploaded, 'name', None)} state={getattr(getattr(uploaded, 'state', None), 'name', getattr(uploaded, 'state', None))}"
        )
        for _attempt in range(60):
            state = getattr(uploaded, "state", None)
            state_name = str(getattr(state, "name", state) or "").upper()
            if state_name == "ACTIVE":
                return uploaded
            if state_name == "FAILED":
                error = getattr(uploaded, "error", None)
                raise RuntimeError(f"Gemini video processing failed: {error or 'unknown processing error'}")
            await asyncio.sleep(1)
            uploaded = await asyncio.to_thread(gemini_client.files.get, name=uploaded.name)
        raise RuntimeError("Gemini video processing timed out after 60 seconds")
    finally:
        if temp_path:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)


async def delete_gemini_file(uploaded) -> None:
    """Clean up a temporary Gemini file."""
    if not uploaded or not getattr(uploaded, "name", None):
        return
    try:
        await asyncio.to_thread(gemini_client.files.delete, name=uploaded.name)
    except Exception as e:
        print(f"Gemini temporary video cleanup error: {type(e).__name__}")


async def _get_custom_emoji_input(bot, message: Message) -> tuple[bytes, str, str] | tuple[None, None, None]:
    """Resolve the first premium custom emoji in a message to downloadable bytes.

    Telegram only sends the fallback character in text; the artwork must be
    fetched via getCustomEmojiStickers with the entity's custom_emoji_id.
    """
    entities = list(getattr(message, "entities", None) or []) + list(getattr(message, "caption_entities", None) or [])
    ids: list[str] = []
    for e in entities:
        cid = getattr(e, "custom_emoji_id", None)
        if getattr(e, "type", "") == "custom_emoji" and cid and cid not in ids:
            ids.append(cid)
    if not ids:
        return None, None, None
    try:
        stickers = await bot.get_custom_emoji_stickers(ids[:1])
    except Exception as e:
        print(f"Custom emoji resolve error: {type(e).__name__}")
        return None, None, None
    if not stickers:
        return None, None, None
    sticker = stickers[0]
    file_id = sticker.file_id
    mime = "image/webp"
    if getattr(sticker, "is_video", False):
        mime = "video/mp4"
    elif getattr(sticker, "is_animated", False):
        mime = "application/x-tgsticker"
    emoji = getattr(sticker, "emoji", "") or ""
    description = f"Custom emoji{': ' + emoji if emoji else ''}"
    data = await download_telegram_media(bot, file_id)
    if not data:
        return None, None, None
    return data, mime, description


async def _get_sticker_input(bot, message: Message) -> tuple[bytes, str, str] | tuple[None, None, None]:
    """Download a sticker from a replied-to message and return (bytes, mime, description)."""
    sticker = getattr(message, "sticker", None)
    if not sticker:
        return None, None, None
    file_id = sticker.file_id
    mime = "image/webp"
    if getattr(sticker, "is_video", False):
        mime = "video/mp4"
    elif getattr(sticker, "is_animated", False):
        mime = "application/x-tgsticker"
    emoji = getattr(sticker, "emoji", "") or ""
    description = f"Sticker{': ' + emoji if emoji else ''}"
    data = await download_telegram_media(bot, file_id)
    if not data:
        return None, None, None
    return data, mime, description


# ---------------------------------------------------------------------------
# Keyword audio delivery
# ---------------------------------------------------------------------------


# Path to the music/ directory relative to the sen/ package.
_AUDIO_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "music")


async def send_keyword_audio(message: Message, filename: str) -> bool:
    """Send a keyword-triggered audio file with metadata."""
    metadata = AUDIO_METADATA.get(filename, (None, None))
    title, performer = metadata
    try:
        reply_params = None if message.chat.type == "private" else ReplyParameters(message_id=message.message_id)
        path = os.path.join(_AUDIO_DIR, filename)
        if not os.path.isfile(path):
            print(f"Keyword audio file missing: {path}")
            return False
        kwargs: dict = {"reply_parameters": reply_params, "audio": FSInputFile(path)}
        if title:
            kwargs["title"] = title
        if performer:
            kwargs["performer"] = performer
        await message.answer_audio(**kwargs)
        return True
    except Exception as e:
        print(f"Keyword audio delivery error ({filename}): {type(e).__name__}")
        return False
