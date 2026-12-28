"""Test package.

``import config`` exits if the bot tokens are missing. Discover does not
document that, so the suite supplies placeholders before any test imports it.
A token already present in the environment is left as is.
"""

import asyncio
import contextlib
import os

# aiogram rejects a token that is not "<digits>:<secret>".
_PLACEHOLDERS = {
    "MAX_BOT_TOKEN": "test-max-token",
    "TELEGRAM_BOT_TOKEN": "1:test-telegram-token",
}
for _name, _value in _PLACEHOLDERS.items():
    if not os.environ.get(_name, "").strip():
        os.environ[_name] = _value


async def _close_clients() -> None:
    """Close bot HTTP sessions before the test loop shuts down.

    aiohttp warns "Unclosed client session" if a ClientSession is left for GC.
    """
    try:
        from loader import max_bot, tg_bot
    except Exception:
        return
    session = getattr(tg_bot, "session", None)
    close = getattr(session, "close", None)
    if close is not None:
        with contextlib.suppress(Exception):
            await close()
    if getattr(max_bot, "session", None) is not None:
        close_max = getattr(max_bot, "close_session", None)
        if close_max is not None:
            with contextlib.suppress(Exception):
                await close_max()


_asyncio_run = asyncio.run


def _run(main, **kwargs):
    async def _wrapped():
        try:
            return await main
        finally:
            await _close_clients()

    return _asyncio_run(_wrapped(), **kwargs)


asyncio.run = _run

# A real .env must not make tests message a person.
os.environ["ALERT_TG_USER_ID"] = ""
