"""Persistent mapping between Telegram and MAX message ids.

The map stays in memory. Disk reads happen once per file, and writes are
coalesced onto a background thread so polling is not blocked on JSON I/O.
"""

from __future__ import annotations

import atexit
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
# Edits and deletes only need a recent link. Older rows are never read again.
RETAIN_SEC = 30 * 24 * 60 * 60
# Burst of forwards becomes one write.
FLUSH_DELAY = 0.5

_lock = threading.Lock()
_io = threading.Lock()
_wake = threading.Event()
_cache: dict[str, Any] | None = None
_cache_path: Path | None = None
_bad = False
_dirty = False
_stop = False
_thread: threading.Thread | None = None


def _empty() -> dict[str, Any]:
    return {"tg_to_max": {}, "max_to_tg": {}}


def _read_file(path: Path) -> dict[str, Any] | None:
    """Return the map, or None when the file exists but must not be overwritten."""
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Failed to read message map %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        logger.error("Message map %s is not an object; leaving it untouched", path)
        return None
    data.setdefault("tg_to_max", {})
    data.setdefault("max_to_tg", {})
    if not isinstance(data["tg_to_max"], dict) or not isinstance(data["max_to_tg"], dict):
        logger.error("Message map %s has an invalid shape; leaving it untouched", path)
        return None
    return data


def _write_payload(path: Path, payload: str) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(path)


def _live_max_lists_tg(data: dict[str, Any], entry: dict[str, Any], message_id: int) -> bool:
    """True when a still-kept MAX row points at this Telegram message."""
    chat = entry.get("max_chat_id")
    for mid in max_mids_of(entry):
        rev = data["max_to_tg"].get(_max_key(chat, mid))
        if isinstance(rev, dict) and message_id in (rev.get("tg_message_ids") or []):
            return True
    return False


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
    # Direct rows the MAX pass never visits: no partner, or a partner that does not list them.
    orphans: list[str] = []
    for key, entry in list(data["tg_to_max"].items()):
        if not isinstance(entry, dict):
            orphans.append(key)
            continue
        linked_at = entry.get("linked_at")
        if not isinstance(linked_at, (int, float)):
            entry["linked_at"] = now
            continue
        if linked_at >= now - RETAIN_SEC:
            continue
        _, _, raw_id = key.rpartition(":")
        try:
            message_id = int(raw_id)
        except ValueError:
            orphans.append(key)
            continue
        if _live_max_lists_tg(data, entry, message_id):
            continue
        orphans.append(key)
    for key in orphans:
        if data["tg_to_max"].pop(key, None) is not None:
            dropped += 1
    return dropped


def _ensure_locked() -> None:
    """Load the current path. Caller holds ``_lock``. A path change drops the old cache."""
    global _cache, _cache_path, _bad, _dirty
    if _cache_path == STORE_PATH and (_cache is not None or _bad):
        return
    _cache_path = STORE_PATH
    _dirty = False
    _bad = False
    loaded = _read_file(STORE_PATH)
    if loaded is None:
        _bad = True
        _cache = None
        return
    _cache = loaded


def _data_locked() -> dict[str, Any] | None:
    _ensure_locked()
    if _bad or _cache is None:
        return None
    return _cache


def _mark_locked() -> None:
    global _dirty, _thread
    _dirty = True
    _wake.set()
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(
            target=_writer_loop, name="message-map-flush", daemon=True
        )
        _thread.start()


def _take_locked() -> tuple[Path, str] | None:
    global _dirty
    if not _dirty or _cache is None or _cache_path is None or _bad:
        return None
    removed = _prune(_cache, time.time())
    if removed:
        logger.info("Dropped %d message link(s) older than 30 days", removed)
    payload = json.dumps(_cache, ensure_ascii=False, indent=2) + "\n"
    path = _cache_path
    _dirty = False
    return path, payload


def _commit() -> None:
    with _io:
        with _lock:
            job = _take_locked()
        if job is None:
            return
        path, payload = job
        try:
            _write_payload(path, payload)
        except OSError as exc:
            logger.error("Failed to write message map %s: %s", path, exc)
            with _lock:
                if _cache_path == path:
                    global _dirty
                    _dirty = True


def _writer_loop() -> None:
    while not _stop:
        _wake.wait()
        if _stop:
            return
        _wake.clear()
        time.sleep(FLUSH_DELAY)
        if _stop:
            return
        _commit()


def preload() -> None:
    """Read the map before polling starts."""
    with _lock:
        _ensure_locked()


def flush() -> None:
    """Write pending changes now. Called on shutdown and by tests."""
    for _ in range(5):
        _commit()
        with _lock:
            pending = _dirty
        if not pending:
            return


def _atexit_flush() -> None:
    global _stop
    _stop = True
    _wake.set()
    flush()


atexit.register(_atexit_flush)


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


def _copy_entry(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    copied = dict(entry)
    if "tg_message_ids" in copied:
        copied["tg_message_ids"] = list(copied.get("tg_message_ids") or [])
    if "max_mids" in copied:
        copied["max_mids"] = list(copied.get("max_mids") or [])
    return copied


def _drop_posts_touching(
    data: dict[str, Any], tg_chat_id: int, tg_message_ids: list[int]
) -> int:
    """Remove posts that already use any of these Telegram ids. Returns lookups."""
    looked = 0
    seen: set[str] = set()
    for message_id in tg_message_ids:
        looked += 1
        old = data["tg_to_max"].get(_tg_key(tg_chat_id, message_id))
        if not isinstance(old, dict):
            continue
        old_chat = old.get("max_chat_id")
        for old_mid in max_mids_of(old):
            max_key = _max_key(old_chat, old_mid)
            if max_key in seen:
                continue
            seen.add(max_key)
            rev = data["max_to_tg"].get(max_key)
            if not isinstance(rev, dict):
                data["tg_to_max"].pop(_tg_key(tg_chat_id, message_id), None)
                continue
            chat = rev.get("tg_chat_id", tg_chat_id)
            for tg_id in list(rev.get("tg_message_ids") or []):
                data["tg_to_max"].pop(_tg_key(chat, tg_id), None)
            for group_mid in max_mids_of(rev):
                key = _max_key(old_chat, group_mid)
                seen.add(key)
                data["max_to_tg"].pop(key, None)
    return looked


def link_pair(
    *,
    tg_chat_id: int,
    tg_message_ids: list[int],
    max_chat_id: int,
    max_mid: str | None = None,
    max_mids: list[str] | None = None,
    caption_tg_id: int | None = None,
    media_id: str | None = None,
    part_gaps: list[str] | None = None,
) -> None:
    """Record bidirectional mapping for a forwarded post.

    A long post is several MAX messages. Every part points at the same
    Telegram ids, so an edit or delete of any part covers the whole post.
    ``caption_tg_id`` is the album frame whose caption became the MAX text.
    ``media_id`` is the Telegram file that a single post carries in MAX.
    ``part_gaps`` is the whitespace that was cut between the MAX parts.
    """
    mids = _unique([*(max_mids or []), *([max_mid] if max_mid else [])])
    if not tg_message_ids or not mids:
        return
    with _lock:
        data = _data_locked()
        if data is None:
            logger.error("Skip link; message map is unreadable")
            return
        _drop_posts_touching(data, tg_chat_id, tg_message_ids)
        linked_at = time.time()
        for mid in mids:
            back: dict[str, Any] = {
                "tg_chat_id": tg_chat_id,
                "tg_message_ids": list(tg_message_ids),
                "max_chat_id": max_chat_id,
                "max_mid": mid,
                "max_mids": list(mids),
                "linked_at": linked_at,
            }
            if part_gaps and len(mids) > 1:
                back["part_gaps"] = list(part_gaps)
            data["max_to_tg"][_max_key(max_chat_id, mid)] = back
        for message_id in tg_message_ids:
            row = {
                "max_chat_id": max_chat_id,
                "max_mid": mids[0],
                "max_mids": list(mids),
                "linked_at": linked_at,
            }
            if caption_tg_id is not None:
                row["caption_tg_id"] = caption_tg_id
            if media_id is not None:
                row["media_id"] = media_id
            data["tg_to_max"][_tg_key(tg_chat_id, message_id)] = row
        _mark_locked()
    logger.info(
        "Mapped TG %s %s ↔ %d MAX part(s)",
        tg_chat_id,
        tg_message_ids,
        len(mids),
    )


def get_max_for_tg(tg_chat_id: int, message_id: int) -> dict[str, Any] | None:
    with _lock:
        data = _data_locked()
        if data is None:
            return None
        stored = data["tg_to_max"].get(_tg_key(tg_chat_id, message_id))
        if not isinstance(stored, dict):
            return None
        entry = _copy_entry(stored)
        assert entry is not None
        mids = max_mids_of(entry)
        entry["max_mids"] = mids
        if mids:
            rev = data["max_to_tg"].get(_max_key(entry["max_chat_id"], mids[0]))
            if isinstance(rev, dict):
                entry["tg_message_ids"] = list(rev.get("tg_message_ids") or [])
        return entry


def get_tg_for_max(max_chat_id: int, mid: str) -> dict[str, Any] | None:
    with _lock:
        data = _data_locked()
        if data is None:
            return None
        return _copy_entry(data["max_to_tg"].get(_max_key(max_chat_id, mid)))


def unlink_by_tg(tg_chat_id: int, message_id: int) -> dict[str, Any] | None:
    with _lock:
        data = _data_locked()
        if data is None:
            return None
        tg_key = _tg_key(tg_chat_id, message_id)
        entry = data["tg_to_max"].pop(tg_key, None)
        if not isinstance(entry, dict):
            return None
        for mid in max_mids_of(entry):
            max_key = _max_key(entry["max_chat_id"], mid)
            rev = data["max_to_tg"].get(max_key)
            if not isinstance(rev, dict):
                continue
            ids = [i for i in rev.get("tg_message_ids", []) if i != message_id]
            if ids:
                rev["tg_message_ids"] = ids
            else:
                for group_mid in max_mids_of(rev):
                    data["max_to_tg"].pop(
                        _max_key(entry["max_chat_id"], group_mid), None
                    )
        _mark_locked()
        return entry


def unlink_by_max(max_chat_id: int, mid: str) -> dict[str, Any] | None:
    with _lock:
        data = _data_locked()
        if data is None:
            return None
        max_key = _max_key(max_chat_id, mid)
        rev = data["max_to_tg"].get(max_key)
        if not isinstance(rev, dict):
            return None
        rev = _copy_entry(rev)
        assert rev is not None
        group = max_mids_of(rev)
        rev["max_mids"] = group
        tg_chat_id = rev["tg_chat_id"]
        for group_mid in group:
            data["max_to_tg"].pop(_max_key(max_chat_id, group_mid), None)
        for message_id in rev.get("tg_message_ids") or []:
            data["tg_to_max"].pop(_tg_key(tg_chat_id, message_id), None)
        _mark_locked()
        return rev
