import asyncio
import html
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ChatMemberUpdated
from aiogram.types import Message as TgMessage
from maxapi.enums.upload_type import UploadType
from maxapi.types import InputMedia
from maxapi.types.attachments.upload import AttachmentPayload, AttachmentUpload
from pydantic import BaseModel

import config
import discovery
import linking
import message_map
from bridge_guard import (
    content_fingerprint,
    fp_outbound,
    max_edit_outbound,
    max_outbound,
    own_tg_edit_echo,
    tg_outbound,
)
from formatting import split_max_text, telegram_rich_text
from forward_queue import forward_queue
from loader import max_bot, tg_bot, tg_dp
from media_limits import TG_DOWNLOAD_LIMIT
from retry_util import retry_async

logger = logging.getLogger(__name__)

ALBUM_DEBOUNCE_SEC = 1.5


@dataclass
class AlbumBuffer:
    max_channel_id: int
    messages: list[TgMessage] = field(default_factory=list)
    version: int = 0


media_groups: dict[str, AlbumBuffer] = {}
_album_tasks: set[asyncio.Task] = set()
_album_wakeup = asyncio.Event()


def _album_key(tg_chat_id: int, media_group_id: str) -> str:
    return f"{tg_chat_id}:{media_group_id}"


def _message_text(message: TgMessage) -> str:
    return message.text or message.caption or ""


class MaxLocation(BaseModel):
    """MAX location attachment: coordinates sit next to type, with no payload."""

    type: str = "location"
    latitude: float
    longitude: float


def poll_as_text(poll) -> str:
    """Plain-text copy of a Telegram poll. An open quiz does not reveal the answer."""
    if poll is None:
        return ""
    raw_type = getattr(poll, "type", "")
    kind = str(getattr(raw_type, "value", raw_type) or "")
    title = "Викторина" if kind == "quiz" else "Опрос"
    question = getattr(poll, "question", "") or ""
    options = list(getattr(poll, "options", None) or [])
    closed = bool(getattr(poll, "is_closed", False))
    correct = getattr(poll, "correct_option_id", None) if closed else None
    lines = [title, question, ""]
    for index, option in enumerate(options, start=1):
        text = getattr(option, "text", "") or ""
        line = f"{index}. {text}"
        if closed:
            voters = getattr(option, "voter_count", None)
            if voters is not None:
                line += f" — {voters}"
        if correct is not None and index - 1 == correct:
            line += " ✓"
        lines.append(line)
    if closed:
        explanation = getattr(poll, "explanation", None)
        if explanation:
            lines.extend(["", explanation])
    return "\n".join(lines).strip()


def venue_as_text(venue) -> str:
    if venue is None:
        return ""
    parts = [getattr(venue, "title", None), getattr(venue, "address", None)]
    return "\n".join(part for part in parts if part)


def telegram_coordinates(message) -> tuple[float, float] | None:
    loc = getattr(message, "location", None)
    venue = getattr(message, "venue", None)
    if loc is None and venue is not None:
        loc = getattr(venue, "location", None)
    if loc is None:
        return None
    lat = getattr(loc, "latitude", None)
    lon = getattr(loc, "longitude", None)
    if lat is None or lon is None:
        return None
    return float(lat), float(lon)


def special_plain_text(message) -> str:
    parts: list[str] = []
    venue = venue_as_text(getattr(message, "venue", None))
    if venue:
        parts.append(venue)
    poll = poll_as_text(getattr(message, "poll", None))
    if poll:
        parts.append(poll)
    return "\n\n".join(parts)


def merge_special_text(text: str, messages, *, is_html: bool) -> str:
    blocks: list[str] = []
    for message in messages:
        extra = special_plain_text(message)
        if extra:
            blocks.append(html.escape(extra) if is_html else extra)
    if not blocks:
        return text
    block = "\n\n".join(blocks)
    if text:
        return f"{text}\n\n{block}"
    return block


def _file_suffix(message: TgMessage) -> str | None:
    if message.photo:
        return ".jpg"
    if message.video or message.video_note:
        source = message.video or message.video_note
        name = getattr(source, "file_name", None) or "video.mp4"
        return Path(name).suffix or ".mp4"
    if message.animation:
        return Path(message.animation.file_name or "animation.mp4").suffix or ".mp4"
    if message.document:
        name = message.document.file_name or "file.bin"
        return Path(name).suffix or ".bin"
    if message.audio:
        return Path(message.audio.file_name or "audio.mp3").suffix or ".mp3"
    if message.voice:
        return ".ogg"
    return None


def _telegram_file_id(message: TgMessage) -> str | None:
    if message.photo:
        return message.photo[-1].file_id
    if message.video:
        return message.video.file_id
    if message.video_note:
        return message.video_note.file_id
    if message.animation:
        return message.animation.file_id
    if message.document:
        return message.document.file_id
    if message.audio:
        return message.audio.file_id
    if message.voice:
        return message.voice.file_id
    return None


def _unsupported_kind(message: TgMessage) -> str:
    if message.sticker:
        return "sticker"
    if message.contact:
        return "contact"
    return "unknown"


def _telegram_file_size(message: TgMessage) -> int | None:
    if message.photo:
        size = message.photo[-1].file_size
    else:
        media = (
            message.video
            or message.video_note
            or message.animation
            or message.document
            or message.audio
            or message.voice
        )
        size = getattr(media, "file_size", None) if media is not None else None
    return size if isinstance(size, int) else None


class FileTooLarge(Exception):
    """Telegram will not give this file to a bot. The rest of the post can go."""

    def __init__(self, size: int | None) -> None:
        self.size = size
        super().__init__(size)


async def _download_attachment(message: TgMessage) -> str | None:
    file_id = _telegram_file_id(message)
    suffix = _file_suffix(message)
    if not file_id or not suffix:
        return None

    size = _telegram_file_size(message)
    if size is not None and size > TG_DOWNLOAD_LIMIT:
        raise FileTooLarge(size)

    try:
        file_info = await tg_bot.get_file(file_id)
    except TelegramBadRequest as exc:
        if "too big" in str(exc).lower():
            raise FileTooLarge(size) from exc
        raise
    if not file_info.file_path:
        raise RuntimeError(f"Telegram file_path is empty for file_id={file_id}")

    fd, temp_path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    try:
        await tg_bot.download_file(file_info.file_path, destination=temp_path)
        return temp_path
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


async def _mark_max_result(max_channel_id: int, result) -> str | None:
    if result is None:
        logger.warning(
            "send_message to MAX %s returned empty result; echo guard may be weak",
            max_channel_id,
        )
        return None

    message = getattr(result, "message", None)
    body = getattr(message, "body", None)
    mid = getattr(body, "mid", None)
    if mid:
        max_outbound.mark(f"{max_channel_id}:{mid}")
    else:
        logger.warning("send_message to MAX %s returned no mid", max_channel_id)
        return None

    text = (getattr(body, "text", None) if body else None) or ""
    attachments = list((getattr(body, "attachments", None) if body else None) or [])

    # Strengthen fingerprint: refetch if attachments missing in send response.
    if mid and not attachments:
        try:
            fetched = await max_bot.get_message(mid)
            fbody = getattr(fetched, "body", None)
            if fbody is not None:
                text = fbody.text or text
                attachments = list(fbody.attachments or [])
        except Exception as exc:
            logger.debug("Fingerprint refetch failed for %s: %s", mid, exc)

    if text.strip() or attachments:
        fp_outbound.mark(
            f"{max_channel_id}:fp:{content_fingerprint(text, attachments)}"
        )
    return mid


def attachment_uploads(attachments) -> list[AttachmentUpload]:
    """Turn MAX attachments we already sent into tokens the edit API accepts.

    An album edit must send every existing token back. A fresh upload of only
    the edited frame replaces the whole album with that one file.
    """
    uploads: list[AttachmentUpload] = []
    kinds = {
        "image": UploadType.IMAGE,
        "video": UploadType.VIDEO,
        "audio": UploadType.AUDIO,
        "file": UploadType.FILE,
    }
    for attachment in attachments or []:
        raw = getattr(attachment, "type", "") or ""
        kind = str(getattr(raw, "value", raw)).lower()
        upload_type = kinds.get(kind)
        if upload_type is None:
            continue
        payload = getattr(attachment, "payload", None)
        token = getattr(payload, "token", None) or getattr(attachment, "token", None)
        if not token:
            continue
        uploads.append(
            AttachmentUpload(
                type=upload_type, payload=AttachmentPayload(token=str(token))
            )
        )
    return uploads


async def _existing_max_uploads(mid: str) -> list[AttachmentUpload]:
    fetched = await max_bot.get_message(mid)
    body = getattr(fetched, "body", None)
    return attachment_uploads(getattr(body, "attachments", None) if body else None)


def _link_published(
    *,
    tg_chat_id: int | None,
    tg_message_ids: list[int] | None,
    max_channel_id: int,
    kept: list[str],
) -> None:
    """Remember parts that already reached MAX, including when a later part fails."""
    if tg_chat_id is None or not tg_message_ids or not kept:
        return
    message_map.link_pair(
        tg_chat_id=tg_chat_id,
        tg_message_ids=list(tg_message_ids),
        max_chat_id=max_channel_id,
        max_mids=list(kept),
    )


async def send_to_max(
    max_channel_id: int,
    text: str,
    messages: list[TgMessage],
    *,
    text_format=None,
    edit_mids: list[str] | None = None,
    kept_attachments: list[AttachmentUpload] | None = None,
    tg_chat_id: int | None = None,
    tg_message_ids: list[int] | None = None,
) -> tuple[list[str], list[str]]:
    """Download media and send or edit a MAX post.

    Returns ``(kept mids in order, previous mids that were not reused)``.
    Callers delete the unused mids after the map no longer points at them.
    Parts that were already published stay linked if a later part raises.
    """
    temp_files: list[str] = []
    attachments: list[InputMedia | AttachmentUpload | MaxLocation] = []
    kept: list[str] = []
    oversized = 0
    text = merge_special_text(text, messages, is_html=text_format is not None)

    try:
        if kept_attachments is not None:
            attachments = list(kept_attachments)
        else:
            for message in messages:
                point = telegram_coordinates(message)
                if point is not None:
                    attachments.append(
                        MaxLocation(latitude=point[0], longitude=point[1])
                    )
                    logger.info(
                        "Telegram location %s will be sent to MAX",
                        message.message_id,
                    )
                poll = message.poll
                if poll is not None:
                    logger.info(
                        "Telegram poll %s will be sent as text (%d options)",
                        message.message_id,
                        len(poll.options or []),
                    )
                try:
                    path = await _download_attachment(message)
                except FileTooLarge as exc:
                    oversized += 1
                    logger.warning(
                        "Telegram file %s is %s bytes; bot API downloads up to %d. "
                        "The post is forwarded without this file",
                        message.message_id,
                        exc.size if exc.size is not None else "unknown",
                        TG_DOWNLOAD_LIMIT,
                    )
                    continue
                if path:
                    temp_files.append(path)
                    attachments.append(InputMedia(path))
                    if message.video_note:
                        logger.info(
                            "Telegram video note %s will be sent as MAX video",
                            message.message_id,
                        )

        pieces = split_max_text(text, is_html=text_format is not None) if text else []
        existing = [mid for mid in (edit_mids or []) if mid]
        if not pieces and not attachments and not existing:
            if oversized:
                logger.warning(
                    "Telegram file is above the %d byte download limit; nothing else to forward",
                    TG_DOWNLOAD_LIMIT,
                )
            else:
                kinds = [_unsupported_kind(m) for m in messages]
                logger.warning(
                    "Unsupported Telegram content, skip: %s", ", ".join(kinds)
                )
            return [], []

        async def _deliver(
            part: str,
            keep_html: bool,
            files: list[InputMedia | AttachmentUpload | MaxLocation] | None,
            editing: str | None,
            part_index: int,
            part_total: int,
        ) -> str | None:
            # An edit with no text must send "" so MAX clears the caption.
            # None is omitted from the body, and a missing field leaves the old text.
            send_kwargs = {
                "text": part if editing else (part or None),
                "attachments": files or None,
            }
            if part and keep_html and text_format is not None:
                send_kwargs["format"] = text_format

            async def _do_send():
                if editing:
                    return await max_bot.edit_message(message_id=editing, **send_kwargs)
                return await max_bot.send_message(chat_id=max_channel_id, **send_kwargs)

            edit_key = f"{max_channel_id}:{editing}" if editing else None
            if edit_key:
                # Mark before the request: the edit update can arrive while it is in flight.
                max_edit_outbound.mark(edit_key)
            try:
                result = await retry_async(
                    _do_send,
                    attempts=3,
                    base_delay=1.0,
                    label=f"MAX {'edit' if editing else 'send'} {max_channel_id}",
                )
            except Exception:
                if edit_key:
                    max_edit_outbound.discard(edit_key)
                raise

            if editing:
                logger.info("Edited MAX message %s", editing)
                return editing

            mid = await _mark_max_result(max_channel_id, result)
            logger.info(
                "Forwarded TG → MAX %s part %s/%s tg=%s (chars=%d, html=%s, attachments=%d, mid=%s)",
                max_channel_id,
                part_index,
                part_total,
                [m.message_id for m in messages],
                len(part),
                keep_html,
                len(files or []),
                mid,
            )
            return mid

        if not pieces:
            editing = existing[0] if existing else None
            mid = await _deliver("", False, attachments, editing, 1, 1)
            if mid:
                kept.append(mid)
            return list(kept), existing[1:]

        total = len(pieces)
        for index, (part_text, part_html) in enumerate(pieces, start=1):
            editing = existing[index - 1] if index - 1 < len(existing) else None
            files = attachments if index == 1 else None
            mid = await _deliver(part_text, part_html, files, editing, index, total)
            if mid:
                kept.append(mid)
        return list(kept), existing[len(pieces) :]
    finally:
        try:
            _link_published(
                tg_chat_id=tg_chat_id,
                tg_message_ids=tg_message_ids,
                max_channel_id=max_channel_id,
                kept=kept,
            )
        except Exception:
            logger.exception("Failed to map MAX parts %s that were already sent", kept)
        for path in temp_files:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError as exc:
                    logger.error("Error removing temp file %s: %s", path, exc)


async def _flush_album(album_key: str, version: int) -> None:
    buffer = media_groups.get(album_key)
    if buffer is None or buffer.version != version:
        return

    media_groups.pop(album_key, None)
    messages = sorted(buffer.messages, key=lambda m: m.message_id)
    text = ""
    text_format = None
    for message in messages:
        rich, fmt = telegram_rich_text(message)
        if rich:
            text = rich
            text_format = fmt
            break

    max_channel_id = buffer.max_channel_id
    tg_chat_id = messages[0].chat.id

    async def _send_album() -> None:
        mids, _dropped = await send_to_max(
            max_channel_id,
            text,
            messages,
            text_format=text_format,
            tg_chat_id=tg_chat_id,
            tg_message_ids=[m.message_id for m in messages],
        )
        if mids:
            message_map.link_pair(
                tg_chat_id=tg_chat_id,
                tg_message_ids=[m.message_id for m in messages],
                max_chat_id=max_channel_id,
                max_mids=mids,
            )
        logger.info(
            "Forwarded media group %s (%d items) to MAX %s",
            album_key,
            len(messages),
            max_channel_id,
        )

    forward_queue.submit(
        _send_album(),
        name=f"tg-album-{album_key}",
        order_key=f"tg2max:{max_channel_id}",
    )


def _schedule_album(album_key: str, version: int) -> None:
    task = asyncio.create_task(
        _album_debounce(album_key, version),
        name=f"album-{album_key}-{version}",
    )
    _album_tasks.add(task)
    task.add_done_callback(_album_tasks.discard)


async def _album_debounce(album_key: str, version: int) -> None:
    try:
        await asyncio.wait_for(_album_wakeup.wait(), timeout=ALBUM_DEBOUNCE_SEC)
    except TimeoutError:
        pass
    await _flush_album(album_key, version)


async def flush_pending_albums() -> None:
    """Send albums collected during the debounce window before the process stops."""
    pending = [task for task in _album_tasks if not task.done()]
    if not pending:
        return
    logger.info("Flushing %d pending album task(s) before shutdown", len(pending))
    _album_wakeup.set()
    await asyncio.gather(*pending, return_exceptions=True)
    _album_wakeup.clear()


async def _forward_tg_post(message: TgMessage, max_channel_id: int) -> None:
    text = _message_text(message)
    rich, text_format = telegram_rich_text(message)
    mids, _dropped = await send_to_max(
        max_channel_id,
        rich or text,
        [message],
        text_format=text_format,
        tg_chat_id=message.chat.id,
        tg_message_ids=[message.message_id],
    )
    if mids:
        message_map.link_pair(
            tg_chat_id=message.chat.id,
            tg_message_ids=[message.message_id],
            max_chat_id=max_channel_id,
            max_mids=mids,
        )


async def _delete_max_messages(max_channel_id: int, mids: list[str]) -> None:
    for mid in mids:
        try:

            async def _delete(message_id: str = mid) -> None:
                await max_bot.delete_message(message_id)

            await retry_async(
                _delete,
                attempts=3,
                base_delay=0.5,
                label=f"MAX delete {mid}",
            )
        except Exception as exc:
            logger.warning("Failed to delete MAX message %s: %s", mid, exc)


async def _edit_max_from_tg(
    message: TgMessage,
    max_channel_id: int,
    max_mids: list[str],
    tg_message_ids: list[int],
) -> None:
    text = _message_text(message)
    rich, text_format = telegram_rich_text(message)
    kept_attachments = None
    outgoing = [message]
    if len(tg_message_ids) > 1 and max_mids:
        kept_attachments = await _existing_max_uploads(max_mids[0])
        if not kept_attachments:
            logger.warning(
                "Album edit skipped for TG %s; MAX %s has no reusable attachments",
                message.message_id,
                max_mids[0],
            )
            return
        outgoing = []
        logger.info(
            "Album edit keeps %d existing MAX attachments on %s",
            len(kept_attachments),
            max_mids[0],
        )
    kept, dropped = await send_to_max(
        max_channel_id,
        rich or text,
        outgoing,
        text_format=text_format,
        edit_mids=max_mids,
        kept_attachments=kept_attachments,
        tg_chat_id=message.chat.id,
        tg_message_ids=tg_message_ids,
    )
    if kept:
        message_map.link_pair(
            tg_chat_id=message.chat.id,
            tg_message_ids=tg_message_ids,
            max_chat_id=max_channel_id,
            max_mids=kept,
        )
    else:
        for tg_message_id in tg_message_ids:
            message_map.unlink_by_tg(message.chat.id, tg_message_id)
    if dropped:
        await _delete_max_messages(max_channel_id, dropped)


@tg_dp.channel_post(F.chat.id.in_(config.TG_CHANNEL_IDS))
async def on_channel_post(message: TgMessage) -> None:
    """Forward new Telegram channel posts to the paired MAX channel."""
    tg_chat_id = message.chat.id
    max_channel_id = config.TG_TO_MAX.get(tg_chat_id)
    if max_channel_id is None:
        return

    logger.info(
        "New post in Telegram channel %s → MAX %s: %s",
        tg_chat_id,
        max_channel_id,
        message.message_id,
    )

    if tg_outbound.seen(f"{tg_chat_id}:{message.message_id}"):
        logger.info("Skip echo from our own Telegram post %s", message.message_id)
        return

    if message.media_group_id:
        album_key = _album_key(tg_chat_id, message.media_group_id)
        buffer = media_groups.get(album_key)
        if buffer is None:
            buffer = AlbumBuffer(max_channel_id=max_channel_id)
            media_groups[album_key] = buffer

        buffer.messages.append(message)
        buffer.version += 1
        _schedule_album(album_key, buffer.version)
        return

    forward_queue.submit(
        _forward_tg_post(message, max_channel_id),
        name=f"tg2max-{tg_chat_id}-{message.message_id}",
        order_key=f"tg2max:{max_channel_id}",
    )


@tg_dp.edited_channel_post(F.chat.id.in_(config.TG_CHANNEL_IDS))
async def on_edited_channel_post(message: TgMessage) -> None:
    """Propagate Telegram channel edits to the mapped MAX message."""
    tg_chat_id = message.chat.id
    max_channel_id = config.TG_TO_MAX.get(tg_chat_id)
    if max_channel_id is None:
        return

    if own_tg_edit_echo(tg_chat_id, message.message_id):
        logger.info("Skip echo of our own TG edit %s", message.message_id)
        return

    # A mirrored post stays in tg_outbound after we create it. That guard is for
    # channel_post echoes only; an edit here is a person changing the message.
    mapping = message_map.get_max_for_tg(tg_chat_id, message.message_id)
    if not mapping:
        logger.info(
            "No MAX mapping for edited TG post %s:%s — skip",
            tg_chat_id,
            message.message_id,
        )
        return

    max_mids = message_map.max_mids_of(mapping)
    tg_message_ids = list(mapping.get("tg_message_ids") or [message.message_id])
    logger.info(
        "Edited TG post %s:%s → edit %d MAX part(s)",
        tg_chat_id,
        message.message_id,
        len(max_mids),
    )
    forward_queue.submit(
        _edit_max_from_tg(message, max_channel_id, max_mids, tg_message_ids),
        name=f"tg-edit-{message.message_id}",
        order_key=f"tg2max:{max_channel_id}",
    )


_ADMIN_STATUSES = {"administrator", "creator"}
_GONE_STATUSES = {"left", "kicked", "restricted"}


@tg_dp.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated) -> None:
    """Auto-capture Telegram channel id/title when the bot is added as admin."""
    chat = event.chat
    if chat.type != ChatType.CHANNEL:
        return

    new_status = event.new_chat_member.status
    old_status = event.old_chat_member.status

    if new_status in _ADMIN_STATUSES and old_status not in _ADMIN_STATUSES:
        actor = event.from_user
        added_by = None
        added_by_name = None
        if actor is not None and not actor.is_bot:
            added_by = actor.id
            added_by_name = actor.full_name
        entry = discovery.register_telegram_channel(
            chat_id=chat.id,
            title=chat.title,
            username=chat.username,
            status=str(getattr(new_status, "value", new_status)),
            added_by=added_by,
            added_by_name=added_by_name,
        )
        paired = entry["paired"]
        logger.info(
            "Discovered Telegram channel: title=%r username=%s id=%s paired=%s added_by=%s",
            entry.get("title"),
            f"@{entry['username']}" if entry.get("username") else None,
            entry["id"],
            paired,
            entry.get("added_by"),
        )
        if not paired and added_by is not None:
            await linking.notify_discovered("tg", added_by, entry.get("title"))
        return

    if new_status in _GONE_STATUSES and old_status in _ADMIN_STATUSES:
        discovery.mark_telegram_removed(chat.id)
        logger.info(
            "Bot removed from Telegram channel id=%s title=%r",
            chat.id,
            chat.title,
        )
