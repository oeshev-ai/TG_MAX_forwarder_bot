import asyncio
import logging
import signal
import sys

import config
import discovery
import heartbeat
import linking
import max_compat
import message_map
import pairs
from forward_queue import forward_queue
from loader import max_bot, max_dp, max_media_bot, tg_bot, tg_dp

max_compat.apply()
import handlers.max_handlers
import handlers.max_link
import handlers.tg_handlers
import handlers.tg_link

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def _log_done_errors(tasks) -> None:
    """Retrieve exceptions from tasks that already finished.

    ``asyncio.wait`` does not consume them. If the stopper finishes in the
    same wait, the old branch skipped this and the exception could surface
    later as a garbage-collection warning.
    """
    for task in tasks:
        if not task.done() or task.cancelled():
            continue
        exc = task.exception()
        if exc is None:
            continue
        logger.error("Polling crashed: %s", exc, exc_info=exc)


async def _close_bots() -> None:
    if hasattr(tg_bot, "session") and tg_bot.session is not None:
        try:
            await tg_bot.session.close()
        except Exception as exc:
            logger.warning("Error closing Telegram session: %s", exc)

    for bot in (max_bot, max_media_bot):
        close_session = getattr(bot, "close_session", None)
        if close_session is None:
            continue
        try:
            result = close_session()
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            logger.warning("Error closing MAX session: %s", exc)


async def main() -> None:
    pairs.load()
    await linking.remember_bots()
    summary = ", ".join(
        f"TG {tg_id} ↔ MAX {max_id}" for tg_id, max_id in config.TG_TO_MAX.items()
    )
    logger.info(
        "Starting Telegram ↔ MAX bridge with %d pair(s)%s",
        len(config.TG_TO_MAX),
        f": {summary}" if summary else "",
    )
    discovery.log_discovery_summary()
    await asyncio.to_thread(message_map.preload)
    heartbeat.install(max_dp, tg_bot)

    stop_event = asyncio.Event()

    def _request_stop(*_args) -> None:
        if not stop_event.is_set():
            logger.info("Shutdown signal received")
            stop_event.set()

    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _request_stop)
    else:
        signal.signal(signal.SIGINT, _request_stop)
        # SIGTERM is available on Windows but rarely used interactively.
        try:
            signal.signal(signal.SIGTERM, _request_stop)
        except (ValueError, OSError):
            pass

    max_task = asyncio.create_task(max_dp.start_polling(max_bot), name="max-polling")
    # main() handles signals and closes the session after the queue is drained.
    # aiogram would close it first and break transfers that are still running.
    tg_task = asyncio.create_task(
        tg_dp.start_polling(tg_bot, handle_signals=False, close_bot_session=False),
        name="tg-polling",
    )
    stopper = asyncio.create_task(stop_event.wait(), name="stop-waiter")

    done, _pending = await asyncio.wait(
        {max_task, tg_task, stopper},
        return_when=asyncio.FIRST_COMPLETED,
    )

    _log_done_errors(task for task in (max_task, tg_task) if task in done)
    if stopper not in done:
        stopper.cancel()

    logger.info("Stopping polling...")
    if not tg_task.done():
        # Cancelling start_polling would leave its inner polling task running.
        try:
            await tg_dp.stop_polling()
        except RuntimeError:
            pass  # not started yet
    for task in (max_task, tg_task):
        if not task.done():
            task.cancel()
    await asyncio.gather(max_task, tg_task, stopper, return_exceptions=True)
    await handlers.tg_handlers.flush_pending_albums()
    await forward_queue.drain()
    await asyncio.to_thread(message_map.flush)
    await _close_bots()
    logger.info("Stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
