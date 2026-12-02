"""Touch a file when a polling cycle finishes.

Docker's healthcheck reads the file. A live PID is not enough: long polling
can be stuck inside one request while the process stays up.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
PATH = DATA_DIR / "heartbeat.json"
# Above one MAX client timeout (150s) so a slow but finished poll is healthy.
STALE_SEC = 180

_stamps: dict[str, float] = {}
_warned = False


def beat(name: str) -> None:
    """Record that the named poller completed a fetch."""
    global _warned
    _stamps[name] = time.time()
    payload = json.dumps(_stamps)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(PATH)
    except OSError as exc:
        if not _warned:
            logger.error("Cannot write polling heartbeat %s: %s", PATH, exc)
            _warned = True


def install(max_dp, tg_bot) -> None:
    """Record a beat after each MAX and Telegram getUpdates returns."""
    original = max_dp._fetch_updates_once

    async def _fetch(bot):
        try:
            return await original(bot)
        finally:
            beat("max")

    max_dp._fetch_updates_once = _fetch

    session = tg_bot.session

    class _SessionProxy:
        def __getattr__(self, item):
            return getattr(session, item)

        async def __call__(self, bot, method, timeout=None):
            result = await session(bot, method, timeout=timeout)
            if type(method).__name__ == "GetUpdates":
                beat("tg")
            return result

    tg_bot.session = _SessionProxy()
