"""Telegram Bot API size limits.

Downloading via getFile stops at 20 MB. Uploading stops at 50 MB, and a photo
at 10 MB. Callers check before the request so a large file is not retried.
"""

from __future__ import annotations

TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024
TG_UPLOAD_LIMIT = 50 * 1024 * 1024
TG_PHOTO_LIMIT = 10 * 1024 * 1024


def telegram_upload_kind(kind: str, size: int) -> str | None:
    """How to upload this file. None means Telegram will reject it.

    A photo between 10 MB and 50 MB is sent as a document.
    """
    if size > TG_UPLOAD_LIMIT:
        return None
    if kind == "photo" and size > TG_PHOTO_LIMIT:
        return "document"
    return kind
