"""Telegram Bot API size limits.

Downloading via getFile stops at 20 MB. Uploading stops at 50 MB, and a photo
at 10 MB. Callers check before the request so a large file is not retried.
"""

from __future__ import annotations

TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024
TG_UPLOAD_LIMIT = 50 * 1024 * 1024
TG_PHOTO_LIMIT = 10 * 1024 * 1024
# Total time for one request that carries files, both ways. A 20 MB video at
# 60 KB/s takes over five minutes; library defaults are 30, 60 and 150 s.
TRANSFER_TIMEOUT_SEC = 900
# sendMediaGroup takes 2-10 items. MAX allows 12 in one post.
TG_ALBUM_LIMIT = 10


def album_chunks(items: list) -> list[list]:
    """Split two or more items into Telegram albums, never leaving a single one."""
    chunks = [
        items[start : start + TG_ALBUM_LIMIT]
        for start in range(0, len(items), TG_ALBUM_LIMIT)
    ]
    if len(chunks) > 1 and len(chunks[-1]) == 1:
        chunks[-1].insert(0, chunks[-2].pop())
    return chunks


def telegram_upload_kind(kind: str, size: int) -> str | None:
    """How to upload this file. None means Telegram will reject it.

    A photo between 10 MB and 50 MB is sent as a document.
    """
    if size > TG_UPLOAD_LIMIT:
        return None
    if kind == "photo" and size > TG_PHOTO_LIMIT:
        return "document"
    return kind
