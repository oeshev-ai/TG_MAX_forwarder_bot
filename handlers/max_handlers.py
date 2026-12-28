import asyncio
import html
import logging
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)
from maxapi import F
from maxapi.filters.channel_post import ChannelPostFilter
from maxapi.types import BotAdded, MessageCreated, MessageEdited, MessageRemoved
from maxapi.types.attachments.audio import Audio
from maxapi.types.attachments.file import File
from maxapi.types.attachments.image import Image
from maxapi.types.attachments.location import Location
from maxapi.types.attachments.share import Share
from maxapi.types.attachments.video import Video

import alerts
import config
import discovery
import linking
import message_map
from bridge_guard import (
    content_fingerprint,
    fp_outbound,
    own_max_echo,
    tg_edit_outbound,
    tg_outbound,
)
from formatting import (
    combine_html_parts,
    html_to_plain,
    max_body_rich_text,
    split_telegram_text,
    wrap_blockquote,
)
from forward_queue import forward_queue
from loader import max_bot, max_dp, max_media_bot, tg_bot
from media_limits import (
    TG_PHOTO_LIMIT,
    TG_UPLOAD_LIMIT,
    TRANSFER_TIMEOUT_SEC,
    album_chunks,
    telegram_upload_kind,
)
from retry_util import retry_async

try:
    from maxapi.enums.message_link_type import MessageLinkType
except ImportError:  # pragma: no cover
    MessageLinkType = None  # type: ignore

logger = logging.getLogger(__name__)

TG_CAPTION_LIMIT = 1024
VIDEO_NOTE_MAX_SEC = 60
# A 60s circle encodes well inside this. A stuck ffmpeg must not hold the queue.
FFMPEG_TIMEOUT_SEC = 120
# avcC / ctts live in moov, at the start (faststart) or the end. The middle is media.
_EDGE_BYTES = 4 * 1024 * 1024


@dataclass
class TgPiece:
    kind: str
    path: Path | None = None
    latitude: float | None = None
    longitude: float | None = None


def video_seconds(duration, *, milliseconds: bool) -> float | None:
    """MAX messages report duration in seconds. GET /videos reports milliseconds."""
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return None
    seconds = float(duration) / 1000.0 if milliseconds else float(duration)
    if seconds <= 0:
        return None
    return seconds


def is_max_video_note(attachment, *, duration_ms: bool = False) -> bool:
    """A short square MAX video can be delivered as a Telegram video note."""
    width = getattr(attachment, "width", None)
    height = getattr(attachment, "height", None)
    seconds = video_seconds(
        getattr(attachment, "duration", None), milliseconds=duration_ms
    )
    if not isinstance(width, int) or not isinstance(height, int) or seconds is None:
        return False
    if width <= 0 or height <= 0 or seconds > VIDEO_NOTE_MAX_SEC:
        return False
    return width == height


def _file_edges(path: Path, limit: int = _EDGE_BYTES) -> bytes:
    """Head and tail only. moov is at one of the ends, not in the mdat middle."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size <= limit * 2:
            return handle.read()
        head = handle.read(limit)
        handle.seek(size - limit)
        return head + handle.read(limit)


def _h264_profile(path: Path) -> int | None:
    data = _file_edges(path)
    index = data.find(b"avcC")
    if index < 0 or index + 6 > len(data):
        return None
    return data[index + 5]


async def _stop_ffmpeg(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:
        logger.warning("ffmpeg kept running after kill")


async def _playable_video_note(source: Path) -> Path:
    """Re-encode to H.264 Baseline without B-frames.

    Telegram plays ordinary videos after its own transcode. A circle is played
    as uploaded, and Main-profile video with B-frames stays on screen but does
    not start.
    """
    dest = source.with_name(f"{source.stem}-note.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(source),
        "-vf",
        "scale=384:384:force_original_aspect_ratio=increase,crop=384:384,setsar=1",
        "-c:v",
        "libx264",
        "-profile:v",
        "baseline",
        "-level",
        "3.0",
        "-pix_fmt",
        "yuv420p",
        "-bf",
        "0",
        "-c:a",
        "aac",
        "-ac",
        "1",
        "-ar",
        "44100",
        "-movflags",
        "+faststart",
        "-t",
        "60",
        str(dest),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        logger.warning("ffmpeg is not installed; the circle may not play")
        return source
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_TIMEOUT_SEC)
    except TimeoutError:
        await _stop_ffmpeg(proc)
        logger.warning(
            "ffmpeg timed out after %ss; sending the original file",
            FFMPEG_TIMEOUT_SEC,
        )
        return source
    if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        tail = (err or b"").decode("utf-8", errors="replace")[-400:]
        logger.warning("Circle transcode failed, sending the original file: %s", tail)
        return source
    encoded = _file_edges(dest)
    logger.info(
        "Circle transcoded profile %s -> %s, bframes=%s, %d -> %d bytes",
        _h264_profile(source),
        _h264_profile(dest),
        b"ctts" in encoded,
        source.stat().st_size,
        dest.stat().st_size,
    )
    return dest


def _uploadable(piece: TgPiece) -> TgPiece | None:
    """Drop a file Telegram will reject. A large photo becomes a document."""
    if piece.kind == "video_note" or piece.path is None:
        return piece
    size = piece.path.stat().st_size
    planned = telegram_upload_kind(piece.kind, size)
    if planned is None:
        logger.warning(
            "Skip %s (%d bytes): Telegram accepts up to %d",
            piece.kind,
            size,
            TG_UPLOAD_LIMIT,
        )
        return None
    if planned != piece.kind:
        logger.warning(
            "Photo is %d bytes, above %d; sending as a document",
            size,
            TG_PHOTO_LIMIT,
        )
        return TgPiece(kind=planned, path=piece.path)
    return piece


def _media_path(piece: TgPiece) -> Path:
    if piece.path is None:
        raise RuntimeError("MAX attachment has no downloaded file")
    return piece.path


def _video_token(attachment) -> str | None:
    token = getattr(attachment, "token", None)
    if token:
        return str(token)
    payload = getattr(attachment, "payload", None)
    token = getattr(payload, "token", None)
    return str(token) if token else None


async def _video_kind(attachment) -> str:
    """Classify a MAX video, loading width and height when the message omitted them."""
    if is_max_video_note(attachment):
        kind = "video_note"
        width, height = attachment.width, attachment.height
        duration = attachment.duration
        unit = "s"
    else:
        kind = "video"
        width = getattr(attachment, "width", None)
        height = getattr(attachment, "height", None)
        duration = getattr(attachment, "duration", None)
        unit = "s"
        seconds = video_seconds(duration, milliseconds=False)
        if (not width or not height) and (
            seconds is None or seconds <= VIDEO_NOTE_MAX_SEC
        ):
            token = _video_token(attachment)
            if token:
                try:
                    details = await max_bot.get_video(token)
                except Exception as exc:
                    logger.warning("MAX video details unavailable: %s", exc)
                else:
                    width, height = details.width, details.height
                    duration = details.duration
                    unit = "ms"
                    kind = (
                        "video_note"
                        if is_max_video_note(details, duration_ms=True)
                        else "video"
                    )
    logger.info(
        "MAX video %sx%s duration=%s%s → %s",
        width,
        height,
        duration,
        unit,
        kind,
    )
    return kind


def _attachment_url(attachment) -> str | None:
    payload = getattr(attachment, "payload", None)
    url = getattr(payload, "url", None)
    if isinstance(url, str) and url:
        return url

    if isinstance(attachment, Video) and attachment.urls is not None:
        for attr in (
            "mp4_1080",
            "mp4_720",
            "mp4_480",
            "mp4_360",
            "mp4_240",
            "mp4_144",
        ):
            video_url = getattr(attachment.urls, attr, None)
            if video_url:
                return video_url
    return None


async def _resolve_attachment_url(attachment) -> str | None:
    url = _attachment_url(attachment)
    if url:
        return url

    if isinstance(attachment, Video) and attachment.token:
        try:
            video = await max_bot.get_video(attachment.token)
            return _attachment_url(video)
        except Exception as exc:
            logger.error("Failed to resolve MAX video token: %s", exc)
    return None


def _attachment_kind(attachment) -> str | None:
    if isinstance(attachment, Image):
        return "photo"
    if isinstance(attachment, Video):
        return "video"
    if isinstance(attachment, Audio):
        return "audio"
    if isinstance(attachment, File):
        return "document"
    if isinstance(attachment, Share):
        return "share"
    if isinstance(attachment, Location):
        return "location"
    return None


def _mark_tg_messages(tg_channel_id: int, messages) -> list[int]:
    ids: list[int] = []
    if messages is None:
        return ids
    if not isinstance(messages, list):
        messages = [messages]
    for message in messages:
        tg_outbound.mark(f"{tg_channel_id}:{message.message_id}")
        ids.append(message.message_id)
    return ids


async def _download_max_attachments(
    attachments,
) -> tuple[list[TgPiece], Path | None]:
    downloaded: list[TgPiece] = []
    tmpdir: Path | None = None

    try:
        for attachment in attachments or []:
            kind = _attachment_kind(attachment)
            if kind is None:
                logger.warning(
                    "Unsupported MAX attachment type: %s",
                    getattr(attachment, "type", type(attachment).__name__),
                )
                continue
            if kind == "share":
                continue
            if kind == "video":
                kind = await _video_kind(attachment)
            if kind == "location":
                lat = getattr(attachment, "latitude", None)
                lon = getattr(attachment, "longitude", None)
                if lat is None or lon is None:
                    logger.warning("MAX location has no coordinates")
                    continue
                downloaded.append(
                    TgPiece(kind="location", latitude=float(lat), longitude=float(lon))
                )
                continue

            url = await _resolve_attachment_url(attachment)
            if not url:
                logger.warning("No download URL for MAX attachment type=%s", kind)
                continue

            if tmpdir is None:
                tmpdir = Path(tempfile.mkdtemp(prefix="max2tg_"))

            path = await max_media_bot.download_file(url, tmpdir)
            downloaded.append(TgPiece(kind=kind, path=Path(path)))

        return downloaded, tmpdir
    except Exception:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        raise


async def _send_telegram_text(
    tg_channel_id: int,
    text: str,
    *,
    parse_mode=None,
) -> list[int]:
    ids: list[int] = []
    for index, (chunk, mode) in enumerate(
        split_telegram_text(text, parse_mode, limit=4096)
    ):
        kwargs = {}
        if mode is not None:
            kwargs["parse_mode"] = mode

        async def _send(chunk=chunk, kwargs=kwargs):
            return await tg_bot.send_message(
                chat_id=tg_channel_id,
                text=chunk,
                **kwargs,
            )

        try:
            sent = await retry_async(
                _send,
                attempts=3,
                base_delay=1.0,
                label=f"TG text {tg_channel_id}#{index}",
            )
        except Exception:
            if mode is None:
                raise
            plain = html_to_plain(chunk)
            sent = await tg_bot.send_message(chat_id=tg_channel_id, text=plain)
        ids.extend(_mark_tg_messages(tg_channel_id, sent))
    return ids


def _caption_too_long(caption: str, parse_mode) -> bool:
    """Telegram applies the limit after parsing, so tags do not count."""
    visible = caption if parse_mode is None else html_to_plain(caption)
    return len(visible) > TG_CAPTION_LIMIT


def _has_link(text: str, url: str) -> bool:
    """True when the text already shows or links this address."""
    address = re.sub(r"^https?://", "", url).rstrip("/")
    pattern = re.escape(address) + r"/?(?![\w/?&=#-])"
    return re.search(pattern, html.unescape(text)) is not None


def _telegram_caption(text: str, attachments) -> str | None:
    share_urls: list[str] = []
    for attachment in attachments or []:
        if isinstance(attachment, Share):
            payload = getattr(attachment, "payload", None)
            url = getattr(payload, "url", None)
            # MAX also attaches a preview of a link that is in the text.
            if url and not _has_link(text, url):
                share_urls.append(url)
    caption = text or None
    if share_urls:
        extra = "\n".join(share_urls)
        caption = f"{caption}\n{extra}".strip() if caption else extra
    return caption or None


async def send_to_telegram(
    tg_channel_id: int,
    text: str,
    attachments,
    *,
    parse_mode=None,
) -> list[int]:
    """Forward MAX content to Telegram. Returns created Telegram message ids."""
    media: list[TgPiece] = []
    tmpdir: Path | None = None
    sent_ids: list[int] = []
    try:
        media, tmpdir = await _download_max_attachments(attachments)
        files = [
            item for item in media if item.kind != "location" and item.path is not None
        ]
        points = [item for item in media if item.kind == "location"]
        skipped_upload = False
        fitted: list[TgPiece] = []
        for piece in files:
            upload = _uploadable(piece)
            if upload is None:
                skipped_upload = True
                continue
            fitted.append(upload)
        files = fitted
        if skipped_upload:
            await alerts.report(
                tg_channel_id,
                "Файл из MAX не попал в Telegram: он больше 50 МБ, "
                "такие бот не может отправить.",
                post=alerts.excerpt(text if parse_mode is None else html_to_plain(text)),
            )

        caption = _telegram_caption(text, attachments)

        if not caption and not files and not points:
            if skipped_upload:
                logger.warning(
                    "MAX media is above Telegram's %d byte limit; nothing else to forward",
                    TG_UPLOAD_LIMIT,
                )
            else:
                logger.warning("Empty MAX post, nothing to forward")
            return []

        separate_text: str | None = None
        media_caption = caption
        text_kwargs: dict = {}
        if caption and parse_mode is not None:
            text_kwargs["parse_mode"] = parse_mode

        if files and caption and _caption_too_long(caption, parse_mode):
            logger.info(
                "Caption is above Telegram's %d characters, sending text separately",
                TG_CAPTION_LIMIT,
            )
            separate_text = caption
            media_caption = None
            text_kwargs = {}

        if not files:
            if caption:
                sent_ids.extend(
                    await _send_telegram_text(
                        tg_channel_id,
                        caption,
                        parse_mode=parse_mode,
                    )
                )
                logger.info(
                    "Forwarded text to Telegram %s (html=%s)",
                    tg_channel_id,
                    parse_mode is not None,
                )
            for point in points:
                lat = point.latitude
                lon = point.longitude
                if lat is None or lon is None:
                    continue

                async def _send_pin(
                    latitude: float = lat,
                    longitude: float = lon,
                ):
                    return await tg_bot.send_location(
                        chat_id=tg_channel_id,
                        latitude=latitude,
                        longitude=longitude,
                    )

                sent = await retry_async(
                    _send_pin,
                    attempts=3,
                    base_delay=1.0,
                    label=f"TG location {tg_channel_id}",
                )
                sent_ids.extend(_mark_tg_messages(tg_channel_id, sent))
                logger.info("Forwarded location to Telegram %s", tg_channel_id)
            return sent_ids

        # A video note cannot carry a caption, so the text follows as its own message.
        if any(item.kind == "video_note" for item in files) and media_caption:
            separate_text = media_caption
            media_caption = None
            text_kwargs = text_kwargs if parse_mode is not None else {}

        media_text_kwargs = text_kwargs if media_caption else {}

        async def _send_one(kind: str, path: Path, caption_value, kwargs):
            kwargs = {**kwargs, "request_timeout": TRANSFER_TIMEOUT_SEC}
            file = FSInputFile(path)
            if kind == "photo":
                return await tg_bot.send_photo(
                    chat_id=tg_channel_id,
                    photo=file,
                    caption=caption_value,
                    **kwargs,
                )
            if kind == "video_note":
                note = await _playable_video_note(path)
                note_size = note.stat().st_size
                if telegram_upload_kind("video", note_size) is None:
                    logger.warning(
                        "Skip video note (%d bytes): Telegram accepts up to %d",
                        note_size,
                        TG_UPLOAD_LIMIT,
                    )
                    return None
                file = FSInputFile(note)
                try:
                    if note == path:
                        return await tg_bot.send_video_note(
                            chat_id=tg_channel_id,
                            video_note=file,
                            request_timeout=TRANSFER_TIMEOUT_SEC,
                        )
                    return await tg_bot.send_video_note(
                        chat_id=tg_channel_id,
                        video_note=file,
                        length=384,
                        request_timeout=TRANSFER_TIMEOUT_SEC,
                    )
                except TelegramBadRequest as exc:
                    logger.warning(
                        "Telegram rejected video note, sending as video: %s",
                        exc,
                    )
                    return await tg_bot.send_video(
                        chat_id=tg_channel_id,
                        video=file,
                        caption=caption_value,
                        **kwargs,
                    )
            if kind == "video":
                return await tg_bot.send_video(
                    chat_id=tg_channel_id,
                    video=file,
                    caption=caption_value,
                    **kwargs,
                )
            if kind == "audio":
                return await tg_bot.send_audio(
                    chat_id=tg_channel_id,
                    audio=file,
                    caption=caption_value,
                    **kwargs,
                )
            return await tg_bot.send_document(
                chat_id=tg_channel_id,
                document=file,
                caption=caption_value,
                **kwargs,
            )

        async def _send_points() -> None:
            for point in points:
                lat = point.latitude
                lon = point.longitude
                if lat is None or lon is None:
                    continue

                async def _send_pin(
                    latitude: float = lat,
                    longitude: float = lon,
                ):
                    return await tg_bot.send_location(
                        chat_id=tg_channel_id,
                        latitude=latitude,
                        longitude=longitude,
                    )

                sent = await retry_async(
                    _send_pin,
                    attempts=3,
                    base_delay=1.0,
                    label=f"TG location {tg_channel_id}",
                )
                sent_ids.extend(_mark_tg_messages(tg_channel_id, sent))
                logger.info("Forwarded location to Telegram %s", tg_channel_id)

        async def _send_groups(items: list, label: str) -> None:
            for group in album_chunks(items):

                async def _send_group(group=group):
                    return await tg_bot.send_media_group(
                        chat_id=tg_channel_id,
                        media=group,
                        request_timeout=TRANSFER_TIMEOUT_SEC,
                    )

                sent = await retry_async(
                    _send_group,
                    attempts=3,
                    base_delay=1.0,
                    label=f"TG {label} {tg_channel_id}",
                )
                sent_ids.extend(_mark_tg_messages(tg_channel_id, sent))

        if len(files) == 1:
            piece = files[0]
            single_path = _media_path(piece)

            async def _send_single():
                return await _send_one(
                    piece.kind, single_path, media_caption, media_text_kwargs
                )

            sent = await retry_async(
                _send_single,
                attempts=3,
                base_delay=1.0,
                label=f"TG {piece.kind} {tg_channel_id}",
            )
            if sent is None:
                logger.warning(
                    "Did not upload %s to Telegram %s", piece.kind, tg_channel_id
                )
            else:
                sent_ids.extend(_mark_tg_messages(tg_channel_id, sent))
                delivered = (
                    "video"
                    if getattr(sent, "video", None)
                    and not getattr(sent, "video_note", None)
                    else piece.kind
                )
                logger.info("Forwarded %s to Telegram %s", delivered, tg_channel_id)
        else:
            kinds = {item.kind for item in files}
            if kinds <= {"photo", "video"}:
                album: list[InputMediaPhoto | InputMediaVideo] = []
                for index, piece in enumerate(files):
                    file = FSInputFile(_media_path(piece))
                    item_caption = media_caption if index == 0 else None
                    item_kwargs = (
                        media_text_kwargs if index == 0 and item_caption else {}
                    )
                    if piece.kind == "photo":
                        album.append(
                            InputMediaPhoto(
                                media=file, caption=item_caption, **item_kwargs
                            )
                        )
                    else:
                        album.append(
                            InputMediaVideo(
                                media=file, caption=item_caption, **item_kwargs
                            )
                        )

                await _send_groups(album, "media_group")
            elif kinds == {"document"}:
                documents = [
                    InputMediaDocument(
                        media=FSInputFile(_media_path(piece)),
                        caption=media_caption if index == 0 else None,
                        **(media_text_kwargs if index == 0 and media_caption else {}),
                    )
                    for index, piece in enumerate(files)
                ]

                await _send_groups(documents, "docs")
            elif kinds == {"audio"}:
                audios = [
                    InputMediaAudio(
                        media=FSInputFile(_media_path(piece)),
                        caption=media_caption if index == 0 else None,
                        **(media_text_kwargs if index == 0 and media_caption else {}),
                    )
                    for index, piece in enumerate(files)
                ]

                await _send_groups(audios, "audio")
            else:
                for index, piece in enumerate(files):
                    item_caption = media_caption if index == 0 else None
                    item_kwargs = (
                        media_text_kwargs if index == 0 and item_caption else {}
                    )
                    kind = piece.kind
                    mixed_path = _media_path(piece)

                    async def _send_mixed(
                        kind: str = kind,
                        path: Path = mixed_path,
                        caption_value=item_caption,
                        kwargs=item_kwargs,
                    ):
                        return await _send_one(kind, path, caption_value, kwargs)

                    sent = await retry_async(
                        _send_mixed,
                        attempts=3,
                        base_delay=1.0,
                        label=f"TG mixed {piece.kind}",
                    )
                    if sent is not None:
                        sent_ids.extend(_mark_tg_messages(tg_channel_id, sent))

        await _send_points()

        if separate_text:
            sent_ids.extend(
                await _send_telegram_text(
                    tg_channel_id,
                    separate_text,
                    parse_mode=parse_mode,
                )
            )
            logger.info("Forwarded long text separately to Telegram %s", tg_channel_id)
        return sent_ids
    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


@max_dp.bot_added()
async def on_max_bot_added(event: BotAdded) -> None:
    chat_id = event.chat_id
    title = None
    chat = getattr(event, "chat", None)
    if chat is not None:
        title = getattr(chat, "title", None) or getattr(chat, "name", None)
    if title is None:
        try:
            fetched = await max_bot.get_chat_by_id(chat_id)
            title = getattr(fetched, "title", None) or getattr(fetched, "name", None)
        except Exception as exc:
            logger.warning("Could not fetch MAX chat %s title: %s", chat_id, exc)

    is_channel = bool(getattr(event, "is_channel", False))
    actor = event.user
    added_by = None
    added_by_name = None
    if actor is not None and not actor.is_bot:
        added_by = actor.user_id
        added_by_name = actor.full_name
    entry = discovery.register_max_channel(
        chat_id=chat_id,
        title=title,
        status="channel" if is_channel else "added",
        added_by=added_by,
        added_by_name=added_by_name,
    )
    logger.info(
        "Discovered MAX %s: title=%r id=%s paired=%s added_by=%s",
        "channel" if is_channel else "chat",
        entry.get("title"),
        entry["id"],
        entry["paired"],
        entry.get("added_by"),
    )
    if is_channel and not entry["paired"] and added_by is not None:
        await linking.notify_discovered("max", added_by, entry.get("title"))
    elif is_channel and not entry["paired"]:
        logger.info(
            "MAX channel %s has no adder id; linking uses a live admin check",
            entry["id"],
        )


@max_dp.bot_removed()
async def on_max_bot_removed(event) -> None:
    chat_id = getattr(event, "chat_id", None)
    if chat_id is None:
        return
    discovery.mark_max_removed(chat_id)
    logger.info("Bot removed from MAX chat/channel id=%s", chat_id)


def _link_type_value(link) -> str | None:
    if link is None:
        return None
    link_type = getattr(link, "type", None)
    if link_type is None:
        return None
    return str(getattr(link_type, "value", link_type)).lower()


def _is_reply_link(link) -> bool:
    value = _link_type_value(link)
    if value == "reply":
        return True
    return bool(
        MessageLinkType is not None
        and getattr(link, "type", None) == MessageLinkType.REPLY
    )


def _is_forward_link(link) -> bool:
    value = _link_type_value(link)
    if value == "forward":
        return True
    return bool(
        MessageLinkType is not None
        and getattr(link, "type", None) == MessageLinkType.FORWARD
    )


async def _refresh_max_message(message):
    body = message.body
    if body is None or not body.mid:
        return message
    markup = getattr(body, "markup", None) or []
    if not (body.text or "").strip():
        return message
    if markup:
        return message

    try:
        fetched = await max_bot.get_message(body.mid)
    except Exception as exc:
        logger.warning("get_message(%s) failed: %s", body.mid, exc)
        return message

    if fetched is None:
        return message

    fetched_body = getattr(fetched, "body", None)
    fetched_markup = getattr(fetched_body, "markup", None) or []
    if fetched_markup:
        logger.info(
            "Refetched MAX message %s with markup=%d",
            body.mid,
            len(fetched_markup),
        )
        return fetched
    return message


def _extract_max_content(message) -> tuple[str | None, str, list, object | None]:
    body = message.body
    mid = body.mid if body else None
    body_text = (body.text if body else None) or ""
    attachments = list((body.attachments if body else None) or [])

    link = message.link
    linked = getattr(link, "message", None) if link else None

    parts: list[str] = []
    parse_mode = None

    if linked is not None and _is_reply_link(link):
        quoted_plain = (linked.text or "").strip()
        if quoted_plain:
            quoted_rich, quoted_mode = max_body_rich_text(linked)
            parts.append(
                wrap_blockquote(
                    quoted_rich or quoted_plain,
                    is_html=quoted_mode is not None,
                )
            )
            parse_mode = ParseMode.HTML
            logger.info(
                "Including MAX reply-quote (%d chars) from linked mid=%s",
                len(quoted_plain),
                getattr(linked, "mid", None),
            )

    source_body = body
    if (
        linked is not None
        and _is_forward_link(link)
        and (not body_text.strip())
        and not attachments
    ):
        attachments = list(linked.attachments or [])
        source_body = linked
        logger.info(
            "Using linked forward content (linked_mid=%s)",
            getattr(linked, "mid", None),
        )

    main_rich, main_mode = max_body_rich_text(source_body)
    main_plain = (source_body.text if source_body else None) or ""

    if main_rich or main_plain:
        if parse_mode is not None and main_mode is None:
            parts.append(html.escape(main_plain))
        else:
            parts.append(main_rich or main_plain)
            if main_mode is not None:
                parse_mode = main_mode

    text = combine_html_parts(*parts) if parts else ""
    return mid, text, attachments, parse_mode


async def _compose_max_parts(
    mids: list[str], current, gaps: list[str] | None = None
) -> tuple[str, list, object | None] | None:
    """Join every part of one MAX post. None when a sibling cannot be loaded.

    ``gaps`` is the whitespace cut between the parts. Links saved without it get
    a line break: that is where a long text is normally cut.
    """

    def _join(texts: list[str]) -> str:
        joined = texts[0] if texts else ""
        for index, text in enumerate(texts[1:]):
            gap = gaps[index] if gaps and index < len(gaps) else "\n"
            joined += gap + text
        return joined

    current_mid = getattr(getattr(current, "body", None), "mid", None)
    pieces: list[tuple[str, object | None]] = []
    attachments: list = []
    for index, part_mid in enumerate(mids):
        if part_mid == current_mid:
            part = current
        else:
            try:
                part = await max_bot.get_message(part_mid)
            except Exception as exc:
                logger.warning("Could not load MAX part %s: %s", part_mid, exc)
                return None
            if part is None:
                logger.warning("MAX part %s is missing", part_mid)
                return None
        _part_mid, text, part_attachments, part_mode = _extract_max_content(part)
        if (index == 0 or not attachments) and part_attachments:
            attachments = part_attachments
        pieces.append((text, part_mode))
    modes = [mode for _, mode in pieces if mode is not None]
    if not modes:
        return _join([text for text, _ in pieces]), attachments, None
    if any(mode == ParseMode.HTML for mode in modes):
        # A plain sibling still contains raw "<". Sending the join as HTML
        # would treat that as markup, so escape every part that is not HTML.
        merged = [
            text if mode == ParseMode.HTML else html.escape(text)
            for text, mode in pieces
        ]
        return _join(merged), attachments, ParseMode.HTML
    return _join([text for text, _ in pieces]), attachments, modes[0]


def _tg_not_modified(exc: BaseException) -> bool:
    return "message is not modified" in str(exc).lower()


def _input_media(kind: str, path: Path, caption: str | None, kwargs: dict):
    file = FSInputFile(path)
    if kind == "photo":
        return InputMediaPhoto(media=file, caption=caption, **kwargs)
    if kind == "video":
        return InputMediaVideo(media=file, caption=caption, **kwargs)
    if kind == "audio":
        return InputMediaAudio(media=file, caption=caption, **kwargs)
    if kind == "document":
        return InputMediaDocument(media=file, caption=caption, **kwargs)
    return None


async def _guarded_tg_edit(tg_channel_id: int, message_id: int, call, *, label: str):
    """Edit one Telegram message. None means applied; BadRequest means refused."""
    key = f"{tg_channel_id}:{message_id}"
    tg_edit_outbound.mark(key)

    async def _attempt():
        try:
            await call()
        except TelegramBadRequest as exc:
            return exc
        return None

    try:
        result = await retry_async(_attempt, attempts=3, base_delay=1.0, label=label)
    except BaseException:
        tg_edit_outbound.discard(key)
        raise
    if isinstance(result, TelegramBadRequest):
        tg_edit_outbound.discard(key)
        if _tg_not_modified(result):
            return None
        return result
    return None


async def _edit_text_message(
    tg_channel_id: int,
    message_id: int,
    chunk: str,
    mode,
):
    async def call() -> None:
        kwargs = {}
        if mode is not None:
            kwargs["parse_mode"] = mode
        try:
            await tg_bot.edit_message_text(
                chat_id=tg_channel_id,
                message_id=message_id,
                text=chunk,
                **kwargs,
            )
        except TelegramBadRequest as exc:
            if mode is not None and "can't parse" in str(exc).lower():
                plain = html_to_plain(chunk)
                await tg_bot.edit_message_text(
                    chat_id=tg_channel_id,
                    message_id=message_id,
                    text=plain,
                )
                return
            raise

    return await _guarded_tg_edit(
        tg_channel_id,
        message_id,
        call,
        label=f"TG edit text {message_id}",
    )


async def _edit_media_message(
    tg_channel_id: int,
    message_id: int,
    kind: str,
    path: Path,
    caption: str | None,
    parse_mode,
):
    async def call() -> None:
        kwargs = {}
        if caption and parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        media = _input_media(kind, path, caption, kwargs)
        if media is None:
            raise RuntimeError(f"unsupported media kind {kind}")
        try:
            await tg_bot.edit_message_media(
                chat_id=tg_channel_id,
                message_id=message_id,
                media=media,
                request_timeout=TRANSFER_TIMEOUT_SEC,
            )
        except TelegramBadRequest as exc:
            if caption and parse_mode is not None and "can't parse" in str(exc).lower():
                plain = html_to_plain(caption)
                fallback = _input_media(kind, path, plain, {})
                await tg_bot.edit_message_media(
                    chat_id=tg_channel_id,
                    message_id=message_id,
                    media=fallback,
                    request_timeout=TRANSFER_TIMEOUT_SEC,
                )
                return
            raise

    return await _guarded_tg_edit(
        tg_channel_id,
        message_id,
        call,
        label=f"TG edit media {message_id}",
    )


async def _run_edits(jobs: list[Callable[[], Awaitable[object]]]) -> str:
    for completed, job in enumerate(jobs):
        try:
            refused = await job()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("TG in-place edit stopped: %s", exc)
            return "partial" if completed else "replace"
        if isinstance(refused, TelegramBadRequest):
            logger.info("TG in-place edit refused (%s)", refused)
            return "partial" if completed else "replace"
    return "edited"


async def _edit_tg_in_place(
    tg_channel_id: int,
    old_ids: list[int],
    text: str,
    attachments,
    parse_mode,
) -> str:
    """Update the existing Telegram messages. Never deletes them.

    Returns ``edited`` when every message was updated, ``partial`` when some
    were, and ``replace`` when nothing changed and a new copy is still safe.
    """
    if not old_ids:
        return "replace"

    tmpdir: Path | None = None
    try:
        media, tmpdir = await _download_max_attachments(attachments)
        files = [
            item for item in media if item.kind != "location" and item.path is not None
        ]
        points = [item for item in media if item.kind == "location"]
        caption = _telegram_caption(text, attachments)

        if points or any(item.kind == "video_note" for item in files):
            return "replace"
        if files and caption and _caption_too_long(caption, parse_mode):
            return "replace"
        for piece in files:
            size = _media_path(piece).stat().st_size
            planned = telegram_upload_kind(piece.kind, size)
            if planned != piece.kind:
                logger.warning(
                    "TG in-place edit skipped for %s of %d bytes (upload as %s)",
                    piece.kind,
                    size,
                    planned or "nothing",
                )
                return "replace"

        jobs: list[Callable[[], Awaitable[object]]] = []
        if not files:
            chunks = (
                split_telegram_text(caption, parse_mode, limit=4096) if caption else []
            )
            if len(chunks) != len(old_ids):
                return "replace"
            for message_id, (chunk, mode) in zip(old_ids, chunks):

                async def _edit_chunk(
                    message_id: int = message_id,
                    chunk: str = chunk,
                    mode: ParseMode | None = mode,
                ) -> object:
                    return await _edit_text_message(
                        tg_channel_id, message_id, chunk, mode
                    )

                jobs.append(_edit_chunk)
        elif len(files) != len(old_ids):
            return "replace"
        else:
            for index, (message_id, piece) in enumerate(zip(old_ids, files)):
                item_caption = caption if index == 0 else None
                kind = piece.kind
                path = _media_path(piece)

                async def _edit_piece(
                    message_id: int = message_id,
                    kind: str = kind,
                    path: Path = path,
                    item_caption: str | None = item_caption,
                ) -> object:
                    return await _edit_media_message(
                        tg_channel_id,
                        message_id,
                        kind,
                        path,
                        item_caption,
                        parse_mode,
                    )

                jobs.append(_edit_piece)
        if not jobs:
            return "replace"
        return await _run_edits(jobs)
    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


async def _delete_tg_messages(tg_channel_id: int, message_ids: list[int]) -> None:
    for tg_message_id in message_ids:
        try:

            async def _drop_old(message_id: int = tg_message_id) -> None:
                await tg_bot.delete_message(
                    chat_id=tg_channel_id,
                    message_id=message_id,
                )

            await retry_async(
                _drop_old,
                attempts=3,
                base_delay=0.5,
                label=f"TG delete {tg_message_id}",
            )
            tg_outbound.mark(f"{tg_channel_id}:{tg_message_id}")
        except Exception as exc:
            logger.warning(
                "Failed to delete old TG message %s: %s",
                tg_message_id,
                exc,
            )


async def _apply_max_edit_to_tg(
    max_channel_id: int,
    tg_channel_id: int,
    mid: str,
    text: str,
    attachments,
    parse_mode,
    max_mids: list[str] | None = None,
) -> None:
    """Publish a MAX edit without dropping the Telegram post if delivery fails.

    The previous mapping stays until a new copy is actually in the channel.
    Matching messages are edited in place so views and reactions survive.
    """
    prev = message_map.get_tg_for_max(max_channel_id, mid)
    old_ids = [int(item) for item in ((prev or {}).get("tg_message_ids") or [])]

    outcome = "replace"
    if old_ids:
        try:
            outcome = await _edit_tg_in_place(
                tg_channel_id,
                old_ids,
                text,
                attachments,
                parse_mode,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "In-place TG edit failed before any change, sending a new copy: %s",
                exc,
            )
            outcome = "replace"
    if outcome == "edited":
        logger.info(
            "Edited %d TG message(s) in place for MAX %s",
            len(old_ids),
            mid,
        )
        return
    if outcome == "partial":
        logger.error(
            "TG edit of MAX %s applied only in part; previous messages %s kept",
            mid,
            old_ids,
        )
        await alerts.report(
            tg_channel_id,
            "Правка из MAX применилась в Telegram не полностью.",
            post=alerts.post_link(tg_channel_id, old_ids[0]),
        )
        return

    try:
        tg_ids = await send_to_telegram(
            tg_channel_id,
            text,
            attachments,
            parse_mode=parse_mode,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(
            "MAX edit %s was not delivered to TG; previous post %s kept: %s",
            mid,
            old_ids,
            exc,
        )
        await alerts.report(
            tg_channel_id,
            "Правка из MAX не дошла до Telegram.",
            post=alerts.excerpt(text if parse_mode is None else html_to_plain(text)),
            error=exc,
        )
        return

    if not tg_ids:
        logger.warning(
            "MAX edit %s produced no TG messages; previous post %s kept",
            mid,
            old_ids,
        )
        return

    message_map.link_pair(
        tg_chat_id=tg_channel_id,
        tg_message_ids=tg_ids,
        max_chat_id=max_channel_id,
        max_mids=list(max_mids or [mid]),
        part_gaps=(prev or {}).get("part_gaps"),
    )
    stored = message_map.get_tg_for_max(max_channel_id, mid) or {}
    stored_ids = [int(item) for item in (stored.get("tg_message_ids") or [])]
    if stored_ids != [int(item) for item in tg_ids]:
        logger.error(
            "New TG messages %s are not in the map; leaving previous %s",
            tg_ids,
            old_ids,
        )
        return

    stale = [message_id for message_id in old_ids if message_id not in stored_ids]
    for message_id in stale:
        message_map.unlink_by_tg(tg_channel_id, message_id)
    logger.info(
        "MAX edit %s delivered as TG %s; removing previous %s",
        mid,
        tg_ids,
        stale,
    )
    await _delete_tg_messages(tg_channel_id, stale)


async def _forward_max_post(
    max_channel_id: int,
    tg_channel_id: int,
    message,
    *,
    replace_existing: bool = False,
) -> None:
    message = await _refresh_max_message(message)
    mid, text, attachments, parse_mode = _extract_max_content(message)

    logger.info(
        "MAX %s → TG %s mid=%s text=%s html=%s attachments=%d link=%s replace=%s",
        max_channel_id,
        tg_channel_id,
        mid,
        bool(text.strip()),
        parse_mode is not None,
        len(attachments),
        _link_type_value(message.link),
        replace_existing,
    )

    if own_max_echo(max_channel_id, mid, edited=replace_existing):
        logger.info(
            "Skip echo of our own MAX %s mid=%s",
            "edit" if replace_existing else "post",
            mid,
        )
        return

    if replace_existing and mid:
        grouped = message_map.get_tg_for_max(max_channel_id, mid)
        part_mids = message_map.max_mids_of(grouped)
        if len(part_mids) > 1:
            composed = await _compose_max_parts(
                part_mids, message, (grouped or {}).get("part_gaps")
            )
            if composed is None:
                logger.warning(
                    "Skip edit of MAX %s; a sibling part could not be loaded",
                    mid,
                )
                return
            text, attachments, parse_mode = composed
            logger.info(
                "Editing %d-part MAX post mid=%s as one Telegram post (%d chars)",
                len(part_mids),
                mid,
                len(text),
            )
            await _apply_max_edit_to_tg(
                max_channel_id,
                tg_channel_id,
                mid,
                text,
                attachments,
                parse_mode,
                max_mids=part_mids,
            )
            return

    plain_for_fp = ""
    body = message.body
    if body and body.text:
        plain_for_fp = body.text
    elif text:
        plain_for_fp = re.sub(r"<[^>]+>", "", text)
    fp = content_fingerprint(plain_for_fp, attachments)
    if (not replace_existing) and fp_outbound.consume(f"{max_channel_id}:fp:{fp}"):
        logger.info("Skip echo by fingerprint mid=%s", mid)
        return

    if replace_existing and mid:
        await _apply_max_edit_to_tg(
            max_channel_id,
            tg_channel_id,
            mid,
            text,
            attachments,
            parse_mode,
        )
        return

    tg_ids = await send_to_telegram(
        tg_channel_id,
        text,
        attachments,
        parse_mode=parse_mode,
    )
    if mid and tg_ids:
        message_map.link_pair(
            tg_chat_id=tg_channel_id,
            tg_message_ids=tg_ids,
            max_chat_id=max_channel_id,
            max_mids=[mid],
        )


@max_dp.message_created(
    ChannelPostFilter(),
    F.message.recipient.chat_id.in_(config.MAX_CHANNEL_IDS),
)
async def on_max_channel_post(event: MessageCreated) -> None:
    max_channel_id = event.message.recipient.chat_id
    if max_channel_id is None:
        return
    tg_channel_id = config.MAX_TO_TG.get(max_channel_id)
    if tg_channel_id is None:
        return

    await forward_queue.submit(
        _forward_max_post(max_channel_id, tg_channel_id, event.message),
        name=f"max2tg-{max_channel_id}",
        order_key=f"max2tg:{tg_channel_id}",
        on_error=alerts.on_error(
            tg_channel_id,
            "Пост из MAX не дошёл до Telegram или дошёл не полностью.",
            post=alerts.excerpt(getattr(event.message.body, "text", None)),
        ),
    )


@max_dp.message_edited(
    ChannelPostFilter(),
    F.message.recipient.chat_id.in_(config.MAX_CHANNEL_IDS),
)
async def on_max_channel_edited(event: MessageEdited) -> None:
    max_channel_id = event.message.recipient.chat_id
    if max_channel_id is None:
        return
    tg_channel_id = config.MAX_TO_TG.get(max_channel_id)
    if tg_channel_id is None:
        return

    mid = event.message.body.mid if event.message.body else None
    logger.info("Edited MAX post %s — resync to TG %s", mid, tg_channel_id)
    await forward_queue.submit(
        _forward_max_post(
            max_channel_id,
            tg_channel_id,
            event.message,
            replace_existing=True,
        ),
        name=f"max-edit-{mid}",
        order_key=f"max2tg:{tg_channel_id}",
        on_error=alerts.on_error(
            tg_channel_id,
            "Правка из MAX не дошла до Telegram.",
            post=alerts.excerpt(getattr(event.message.body, "text", None)),
        ),
    )


@max_dp.message_removed()
async def on_max_message_removed(event: MessageRemoved) -> None:
    max_channel_id = event.chat_id
    if max_channel_id is None or max_channel_id not in config.MAX_CHANNEL_IDS:
        return
    mid = event.message_id
    tg_channel_id = config.MAX_TO_TG.get(max_channel_id)
    if tg_channel_id is None:
        return

    async def _delete_all() -> None:
        # Looked up inside the job: the post itself may still be in the queue.
        mapping = message_map.unlink_by_max(max_channel_id, mid)
        if not mapping:
            logger.info("No TG mapping for deleted MAX mid=%s", mid)
            return
        for tg_message_id in mapping.get("tg_message_ids") or []:
            try:

                async def _drop_tg(message_id: int = tg_message_id) -> None:
                    await tg_bot.delete_message(
                        chat_id=tg_channel_id,
                        message_id=message_id,
                    )

                await retry_async(
                    _drop_tg,
                    attempts=3,
                    base_delay=0.5,
                    label=f"TG delete {tg_message_id}",
                )
                tg_outbound.mark(f"{tg_channel_id}:{tg_message_id}")
            except Exception as exc:
                logger.warning(
                    "Failed to delete TG message %s for MAX %s: %s",
                    tg_message_id,
                    mid,
                    exc,
                )
        siblings = [item for item in message_map.max_mids_of(mapping) if item != mid]
        for sibling in siblings:
            try:

                async def _drop_max(message_id: str = sibling) -> None:
                    await max_bot.delete_message(message_id)

                await retry_async(
                    _drop_max,
                    attempts=3,
                    base_delay=0.5,
                    label=f"MAX delete {sibling}",
                )
            except Exception as exc:
                logger.warning(
                    "Failed to delete sibling MAX message %s: %s",
                    sibling,
                    exc,
                )
        logger.info(
            "Deleted TG mirrors and %d sibling MAX part(s) for mid=%s",
            len(siblings),
            mid,
        )

    await forward_queue.submit(
        _delete_all(),
        name=f"max-del-{mid}",
        order_key=f"max2tg:{tg_channel_id}",
    )
