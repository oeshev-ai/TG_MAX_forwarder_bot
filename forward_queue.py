"""Limited-concurrency background job runner for forward tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

logger = logging.getLogger(__name__)


class ForwardQueue:
    """Run forward jobs in the background with a concurrency cap.

    Jobs that share an ``order_key`` run one at a time, in submit order.
    A long post split into several MAX messages otherwise lets the next
    post slip between its parts.

    ``max_pending`` counts queued and running jobs. ``submit`` waits for a
    free slot before it creates a task, so a burst cannot pile up tasks.
    """

    def __init__(self, concurrency: int = 3, max_pending: int = 24) -> None:
        self._sem = asyncio.Semaphore(concurrency)
        self._slots = asyncio.Semaphore(max_pending)
        self._tasks: set[asyncio.Task] = set()
        self._order: dict[str, asyncio.Lock] = {}

    async def submit(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        name: str | None = None,
        order_key: str | None = None,
        on_error: Callable[[Exception], Awaitable[None]] | None = None,
    ) -> None:
        try:
            await self._slots.acquire()
        except BaseException:
            coro.close()
            raise

        async def _runner() -> None:
            started = False
            held = False
            lock: asyncio.Lock | None = None
            try:
                if order_key is not None:
                    lock = self._order.setdefault(order_key, asyncio.Lock())
                    await lock.acquire()
                    held = True
                async with self._sem:
                    started = True
                    try:
                        await coro
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.exception(
                            "Background forward job failed (%s)", name or "job"
                        )
                        if on_error is not None:
                            await on_error(exc)
            finally:
                if not started:
                    coro.close()
                if held and lock is not None:
                    lock.release()
                self._slots.release()

        try:
            task = asyncio.create_task(_runner(), name=name)
        except BaseException:
            self._slots.release()
            coro.close()
            raise
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        # A handler that is still finishing can add one more job meanwhile.
        while self._tasks:
            logger.info("Waiting for %d forward job(s) to finish", len(self._tasks))
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)


forward_queue = ForwardQueue(concurrency=3)
