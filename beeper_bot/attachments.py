"""Fetch bounded attachments and hand the original files to Hermes."""
import asyncio
import logging
import mimetypes
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from gateway.platforms.base import cache_document_from_bytes, cache_media_bytes
from gateway.platforms.event import MessageType

from .markup import plain_text

LOG = logging.getLogger(__name__)

DEFAULT_ATTACHMENT_MAX_BYTES = 95 * 1024 ** 2
CHUNK = 256 * 1024
MEDIA_ROOT_ENV = "BEEPER_MEDIA_ROOT"
KINDS = {"image": MessageType.PHOTO, "audio": MessageType.VOICE,
         "video": MessageType.VIDEO, "document": MessageType.DOCUMENT}
# Beeper attachment type -> Hermes kind, for files without a usable name or MIME type.
DEFAULT_KINDS = {"img": "image", "image": "image", "audio": "audio", "voice": "audio", "video": "video"}

FAILED = "Could not fetch or process the attachment."
QUOTE_FAILED = "Could not read the message this one replies to; ask what it said instead of guessing."


def attachment_limit():
    raw = os.getenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", "").strip()
    if not raw:
        return DEFAULT_ATTACHMENT_MAX_BYTES
    try:
        limit = int(raw)
        if limit > 0 and raw.isdecimal():
            return limit
    except ValueError:
        pass
    LOG.warning("attachments: code=invalid_attachment_max_bytes using=%d", DEFAULT_ATTACHMENT_MAX_BYTES)
    return DEFAULT_ATTACHMENT_MAX_BYTES


class AttachmentTooLarge(OverflowError):
    def __init__(self, limit):
        size = f"{limit // 1048576} MiB" if limit % 1048576 == 0 else f"{limit} bytes"
        super().__init__(f"Attachment exceeds the {size} limit and was not processed.")


def asset_url(item):
    """Return the media URI for *item*, or raise ValueError when not allowed.

    ``file://`` items must be a normalized DIRECT child of an ABSOLUTE
    ``BEEPER_MEDIA_ROOT``: a raw ``..`` segment is rejected before resolution,
    the resolved path must sit directly under the resolved root, and the
    RESOLVED uri is what gets returned — never the unnormalized input. A
    symlinked path resolving outside the root (or to a non-direct child) fails
    the same check; a relative root is CWD-ambiguous and validates nothing
    (``_copy_mounted`` needs an absolute root to re-anchor the guarantee).
    With ``BEEPER_MEDIA_MOUNT`` set, :func:`_copy_mounted` re-checks the same
    resolved-root direct-child rule locally; without it the Desktop server
    validates the returned uri itself."""
    root_raw = os.environ.get(MEDIA_ROOT_ENV, "").strip()
    root = Path(root_raw).resolve() if root_raw and Path(root_raw).is_absolute() else None
    for field in ("id", "srcURL"):
        value = str(item.get(field) or "")
        parts = urlsplit(value)
        if parts.scheme in ("mxc", "localmxc") and parts.netloc:
            return value
        if parts.scheme == "file" and not parts.netloc and root is not None:
            path = Path(unquote(parts.path))
            if path.name.startswith(".") or not re.fullmatch(r"[\w.-]+", path.name):
                continue
            if ".." in path.parts:
                continue  # a raw traversal segment never reaches the server side
            resolved = path.resolve()
            if resolved.parent == root:
                return resolved.as_uri()
    raise ValueError("unavailable asset")


def _copy_mounted(uri, mount, target, limit):
    """Map only a direct child of the configured server root to a flat read-only mount."""
    path = Path(unquote(urlsplit(uri).path))
    root_raw = os.environ[MEDIA_ROOT_ENV].strip()
    # Resolve the root the same way asset_url() did: with a symlinked
    # BEEPER_MEDIA_ROOT the returned uri carries the RESOLVED path, so comparing
    # against the unnormalized root would reject every mount copy.
    root = Path(root_raw).resolve() if root_raw else None
    if root is None or not Path(root_raw).is_absolute() or path.parent != root \
            or not Path(mount).is_absolute():
        raise ValueError("invalid media path")
    directory = os.open(mount, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid media file")
        if info.st_size > limit:
            raise AttachmentTooLarge(limit)
        size = 0
        while chunk := source.read(CHUNK):
            size += len(chunk)
            if size > limit:
                raise AttachmentTooLarge(limit)
            target.write(chunk)
        if not size or size != info.st_size:
            raise ValueError("incomplete media file")
        target.seek(0)


async def download(client, item, target):
    """Use one limit for metadata and actual bytes, even if the size header is absent."""
    limit = attachment_limit()
    if int(item.get("fileSize") or 0) > limit:
        raise AttachmentTooLarge(limit)
    uri = asset_url(item)
    mount = os.environ.get("BEEPER_MEDIA_MOUNT", "").strip()
    if mount and urlsplit(uri).scheme == "file":
        return await asyncio.to_thread(_copy_mounted, uri, mount, target, limit)
    size = 0
    async with client.stream("GET", "/v1/assets/serve",
                             params={"url": uri}, timeout=90) as response:
        response.raise_for_status()
        if int(response.headers.get("content-length", 0)) > limit:
            raise AttachmentTooLarge(limit)
        async for chunk in response.aiter_bytes(CHUNK):
            size += len(chunk)
            if size > limit:
                raise AttachmentTooLarge(limit)
            await asyncio.to_thread(target.write, chunk)
    if not size:
        raise ValueError
    target.seek(0)


def cache(item, data):
    """Save the original file in the Hermes media cache; return (path, MIME type, kind)."""
    name = Path(str(item.get("fileName") or "")).name
    mime = (item.get("mimeType") or "").lower().split(";")[0].strip()
    if mime in ("", "application/octet-stream"):
        # Hermes does not know every audio extension (.aac), and would file those as documents.
        guess = mimetypes.guess_type(name)[0] or ""
        mime = guess if guess.startswith("audio/") else ""
    default = None if mime or Path(name).suffix else DEFAULT_KINDS.get(str(item.get("type")).lower())
    media = cache_media_bytes(data, filename=name, mime_type=mime, default_kind=default)
    if media is None:  # an image format Hermes cannot show is still a file
        return cache_document_from_bytes(data, name), "application/octet-stream", "document"
    return media.path, media.media_type, media.kind


async def _handle(client, item, event):
    with tempfile.TemporaryFile() as data:
        await download(client, item, data)
        path, mime, kind = await asyncio.to_thread(lambda: cache(item, data.read()))
    if not event.media_urls:
        event.message_type = KINDS[kind]
    event.media_urls.append(path)
    event.media_types.append(mime)


async def enrich(client, room, linked, event, account_id: str = "", own=None):
    """Add the message that *linked* replies to in chat *room*: its text as the quote, and its
    attachments unless the reply carries attachments itself (*own*), which take precedence.
    The fetched original must belong to the SAME account as the event (the direct
    path gets that guarantee from intake; the linked lookup fetches by id alone,
    so a wrong-account response must not enrich this event)."""
    lookup_failed = False
    original = {}
    try:
        path = ("/v1/chats/" + quote(str(room), safe="")
                + "/messages/" + quote(str(linked), safe=""))
        resp = await client.get(path, timeout=6)
        resp.raise_for_status()
        original = resp.json()
        if (original.get("id") != linked or original.get("chatID") != room
                or original.get("isDeleted")
                or (account_id and str(original.get("accountID") or "") != account_id)):
            original = {}
    except Exception as exc:
        LOG.warning("attachments: code=quote_failed error=%s", type(exc).__name__)
        original, lookup_failed = {}, True
    text = original.get("text")
    if isinstance(text, str) and text.strip():
        event.reply_to_text = plain_text(text)
        event.reply_to_author_id = str(original.get("senderID") or "") or None
        event.reply_to_author_name = str(original.get("senderName") or "") or None
        event.reply_to_is_own_message = original.get("isSender") is True
    await enrich_direct(client, {"attachments": own or original.get("attachments")}, event)
    if lookup_failed:
        event.channel_context = "\n".join(filter(None, (event.channel_context, QUOTE_FAILED)))


async def enrich_direct(client, msg, event):
    """Attach every file of *msg*. Reading them is up to the agent."""
    problems = []
    for item in (msg or {}).get("attachments") or []:
        try:
            await _handle(client, item, event)
        except AttachmentTooLarge as exc:
            problems.append(str(exc))
        except Exception as exc:
            LOG.warning("attachments: code=attachment_failed error=%s", type(exc).__name__)
            problems.append(FAILED)
    if problems:
        event.channel_context = "\n".join(problems)
