"""Tell the channel owner in a private chat that a post was not delivered."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import config
import discovery
import linking
import pairs

logger = logging.getLogger(__name__)


def post_link(tg_channel_id: int, message_id: int) -> str:
    return f"https://t.me/c/{str(tg_channel_id).removeprefix('-100')}/{message_id}"


def excerpt(text: str | None, limit: int = 80) -> str:
    text = " ".join((text or "").split())
    if not text:
        return "без текста"
    return f"«{text}»" if len(text) <= limit else f"«{text[: limit - 1]}…»"


async def report(
    tg_channel_id: int,
    problem: str,
    *,
    post: str,
    error: BaseException | None = None,
) -> None:
    """Message ALERT_TG_USER_ID and the person who linked the pair. Never raises.

    MAX is used when nobody could be reached in Telegram.
    """
    try:
        pair = pairs.pair_by_tg(tg_channel_id) or {}
        channel = linking.channel_label(
            discovery.get_channel("tg", tg_channel_id), tg_channel_id
        )
        lines = [problem, f"Канал: {channel}", f"Пост: {post}"]
        if error is not None:
            # The message of an error can hold a file URL with the bot token.
            lines.append(f"Ошибка: {type(error).__name__}, подробности в логе бота.")
        text = "\n".join(lines)

        reached = False
        for user_id in {config.ALERT_TG_USER_ID, pair.get("linked_by_tg")} - {None}:
            reached = await linking.notify("tg", user_id, text) or reached
        linked_by_max = pair.get("linked_by_max")
        if not reached and linked_by_max is not None:
            reached = await linking.notify("max", linked_by_max, text)
        if not reached:
            logger.warning("Nobody was told about the problem: %s", problem)
    except Exception:
        logger.exception("Could not report a delivery problem")


def on_error(
    tg_channel_id: int, problem: str, *, post: str
) -> Callable[[Exception], Awaitable[None]]:
    """Callback for ``ForwardQueue.submit``."""

    async def _report(error: Exception) -> None:
        await report(tg_channel_id, problem, post=post, error=error)

    return _report
