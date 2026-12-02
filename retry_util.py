"""Async retry with exponential backoff."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Permanent 4xx. Another try with the same payload fails the same way.
_NO_RETRY = (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramUnauthorizedError,
    TelegramEntityTooLarge,
    TelegramMigrateToChat,
)

# Extra wait on top of the computed delay so parallel callers do not line up.
_JITTER_RATIO = 0.2


def _with_jitter(delay: float) -> float:
    if delay <= 0:
        return 0.0
    return delay + random.uniform(0, delay * _JITTER_RATIO)


async def retry_async(
    factory: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    label: str = "operation",
) -> T:
    """
    Run async factory up to `attempts` times.

    Flood control waits at least ``retry_after`` seconds. Malformed requests,
    forbidden chats and missing messages are not retried. Other failures use
    exponential backoff with jitter.
    """
    last: BaseException | None = None
    for index in range(attempts):
        try:
            return await factory()
        except asyncio.CancelledError:
            raise
        except TelegramRetryAfter as exc:
            last = exc
            if index + 1 >= attempts:
                break
            delay = _with_jitter(float(exc.retry_after))
            logger.warning(
                "%s hit flood control, retry in %.1fs (telegram asked %ss, %d/%d)",
                label,
                delay,
                exc.retry_after,
                index + 1,
                attempts,
            )
            await asyncio.sleep(delay)
        except _NO_RETRY as exc:
            logger.warning(
                "%s failed with non-retryable %s: %s",
                label,
                type(exc).__name__,
                exc,
            )
            raise
        except Exception as exc:
            last = exc
            if index + 1 >= attempts:
                break
            delay = _with_jitter(base_delay * (2**index))
            logger.warning(
                "%s failed (%s: %s), retry in %.1fs (%d/%d)",
                label,
                type(exc).__name__,
                exc,
                delay,
                index + 1,
                attempts,
            )
            await asyncio.sleep(delay)
    assert last is not None
    raise last
