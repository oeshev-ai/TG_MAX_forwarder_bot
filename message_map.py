"""Persistent mapping between Telegram and MAX message ids."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
STORE_PATH = DATA_DIR / "message_map.json"
_lock = threading.Lock()
# Edits and deletes only need a recent link. Older rows are never read again.
RETAIN_SEC = 30 * 24 * 60 * 60


def _empty() -> dict[str, Any]:
    return {"tg_to_max": {}, "max_to_tg": {}}


def _load() -> dict[str, Any] | None:
    """Return the map, or None when the file exists but must not be overwritten."""
    if not STORE_PATH.exists():
        return _empty()
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Failed to read message map %s: %s", STORE_PATH, exc)
        return None
    if not isinstance(data, dict):
        logger.error(
            "Message map %s is not an object; leaving it untouched", STORE_PATH
        )
        return None
    data.setdefault("tg_to_max", {})
    data.setdefault("max_to_tg", {})
    if not isinstance(data["tg_to_max"], dict) or not isinstance(
        data["max_to_tg"], dict
    ):
        logger.error(
            "Message map %s has an invalid shape; leaving it untouched", STORE_PATH
        )
        return None
    return data


def _prune(data: dict[str, Any], now: float) -> int:
    """Drop links older than RETAIN_SEC. Rows with no timestamp are kept and stamped."""
    dropped = 0
    stale: list[str] = []
    for key, entry in list(data["max_to_tg"].items()):
        if not isinstance(entry, dict):
            stale.append(key)
            continue
        linked_at = entry.get("linked_at")
        if not isinstance(linked_at, (int, float)):
            entry["linked_at"] = now
            continue
        if linked_at < now - RETAIN_SEC:
            stale.append(key)
    seen: set[str] = set()
    for key in stale:
        if key in seen:
            continue
        entry = data["max_to_tg"].get(key)
        if not isinstance(entry, dict):
            data["max_to_tg"].pop(key, None)
            seen.add(key)
            dropped += 1
            continue
        chat = entry.get("max_chat_id")
        tg_chat = entry.get("tg_chat_id")
        for mid in max_mids_of(entry) or [str(entry.get("max_mid") or "")]:
            max_key = _max_key(chat, mid)
            seen.add(max_key)
            if data["max_to_tg"].pop(max_key, None) is not None:
                dropped += 1
        for tg_id in entry.get("tg_message_ids") or []:
            data["tg_to_max"].pop(_tg_key(tg_chat, tg_id), None)
    return dropped


def _save(data: dict[str, Any]) -> None:
    removed = _prune(data, time.time())
    if removed:
        logger.info("Dropped %d message link(s) older than 30 days", removed)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(STORE_PATH)


def _tg_key(tg_chat_id: int | None, message_id: int) -> str:
    return f"{tg_chat_id}:{message_id}"


def _max_key(max_chat_id: int | None, mid: str) -> str:
    return f"{max_chat_id}:{mid}"


def max_mids_of(entry: dict[str, Any] | None) -> list[str]:
    """All MAX ids of one post. Older records stored only ``max_mid``."""
    if not entry:
        return []
    raw = entry.get("max_mids")
    mids = [str(mid) for mid in raw if mid] if isinstance(raw, list) else []
    if mids:
        return _unique(mids)
    mid = entry.get("max_mid")
    return [str(mid)] if mid else []


def _unique(mids: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for mid in mids:
        if mid and mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return ordered


def link_pair(
    *,
    tg_chat_id: int,
    tg_message_ids: list[int],
    max_chat_id: int,
    max_mid: str | None = None,
    max_mids: list[str] | None = None,
) -> None:
    """Record bidirectional mapping for a forwarded post.

    A long post is several MAX messages. Every part points at the same
    Telegram ids, so an edit or delete of any part covers the whole post.
    """
    mids = _unique([*(max_mids or []), *([max_mid] if max_mid else [])])
    if not tg_message_ids or not mids:
        return
    with _lock:
        data = _load()
        if data is None:
            logger.error("Skip link; message map is unreadable")
            return
        # Drop previous reverse links for these tg ids
        for _mid_old, entry in list(data["max_to_tg"].items()):
            ids = set(entry.get("tg_message_ids") or [])
            if ids & set(tg_message_ids) and entry.get("tg_chat_id") == tg_chat_id:
                for tg_id in list(ids):
                    data["tg_to_max"].pop(_tg_key(tg_chat_id, tg_id), None)
                old_chat = entry.get("max_chat_id", max_chat_id)
                for old_mid in max_mids_of(entry):
                    data["max_to_tg"].pop(_max_key(old_chat, old_mid), None)

        linked_at = time.time()
        for mid in mids:
            data["max_to_tg"][_max_key(max_chat_id, mid)] = {
                "tg_chat_id": tg_chat_id,
                "tg_message_ids": list(tg_message_ids),
                "max_chat_id": max_chat_id,
                "max_mid": mid,
                "max_mids": list(mids),
                "linked_at": linked_at,
            }
        for message_id in tg_message_ids:
            data["tg_to_max"][_tg_key(tg_chat_id, message_id)] = {
                "max_chat_id": max_chat_id,
                "max_mid": mids[0],
                "max_mids": list(mids),
                "linked_at": linked_at,
            }
        _save(data)
        logger.info(
            "Mapped TG %s %s ↔ %d MAX part(s)",
            tg_chat_id,
            tg_message_ids,
            len(mids),
        )


def get_max_for_tg(tg_chat_id: int, message_id: int) -> dict[str, Any] | None:
    with _lock:
        data = _load()
        if data is None:
            return None
        stored = data["tg_to_max"].get(_tg_key(tg_chat_id, message_id))
        if not stored:
            return None
        entry = dict(stored)
        mids = max_mids_of(entry)
        entry["max_mids"] = mids
        if mids:
            rev = data["max_to_tg"].get(_max_key(entry["max_chat_id"], mids[0]))
            if rev:
                entry["tg_message_ids"] = list(rev.get("tg_message_ids") or [])
        return entry


def get_tg_for_max(max_chat_id: int, mid: str) -> dict[str, Any] | None:
    with _lock:
        data = _load()
        if data is None:
            return None
        return data["max_to_tg"].get(_max_key(max_chat_id, mid))


def unlink_by_tg(tg_chat_id: int, message_id: int) -> dict[str, Any] | None:
    with _lock:
        data = _load()
        if data is None:
            return None
        tg_key = _tg_key(tg_chat_id, message_id)
        entry = data["tg_to_max"].pop(tg_key, None)
        if not entry:
            return None
        for mid in max_mids_of(entry):
            max_key = _max_key(entry["max_chat_id"], mid)
            rev = data["max_to_tg"].get(max_key)
            if not rev:
                continue
            ids = [i for i in rev.get("tg_message_ids", []) if i != message_id]
            if ids:
                rev["tg_message_ids"] = ids
            else:
                for group_mid in max_mids_of(rev):
                    data["max_to_tg"].pop(
                        _max_key(entry["max_chat_id"], group_mid), None
                    )
        _save(data)
        return entry


def unlink_by_max(max_chat_id: int, mid: str) -> dict[str, Any] | None:
    with _lock:
        data = _load()
        if data is None:
            return None
        max_key = _max_key(max_chat_id, mid)
        rev = data["max_to_tg"].get(max_key)
        if not rev:
            return None
        rev = dict(rev)
        group = max_mids_of(rev)
        rev["max_mids"] = group
        tg_chat_id = rev["tg_chat_id"]
        for group_mid in group:
            data["max_to_tg"].pop(_max_key(max_chat_id, group_mid), None)
        for message_id in rev.get("tg_message_ids") or []:
            data["tg_to_max"].pop(_tg_key(tg_chat_id, message_id), None)
        _save(data)
        return rev
