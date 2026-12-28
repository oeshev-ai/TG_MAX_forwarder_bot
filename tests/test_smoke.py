"""
Smoke tests for config parsing and text formatting helpers.
Run: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest import mock


class ChannelPairsTests(unittest.TestCase):
    def test_parse_multiple_pairs(self) -> None:
        env = {
            "CHANNEL_PAIRS": "-1001:-7001, -1002:-7002",
            "TG_CHANNEL_ID": "",
            "MAX_CHANNEL_ID": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            from config import _parse_pairs

            pairs = _parse_pairs()
            self.assertEqual(
                [(p.tg_id, p.max_id) for p in pairs], [(-1001, -7001), (-1002, -7002)]
            )

    def test_empty_pairs_are_allowed(self) -> None:
        env = {
            "CHANNEL_PAIRS": "",
            "TG_CHANNEL_ID": "",
            "MAX_CHANNEL_ID": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            from config import _parse_pairs

            self.assertEqual(_parse_pairs(), [])

    def test_reject_duplicate_tg(self) -> None:
        env = {
            "CHANNEL_PAIRS": "-1001:-7001,-1001:-7002",
            "TG_CHANNEL_ID": "",
            "MAX_CHANNEL_ID": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            from config import _parse_pairs

            with self.assertRaises(SystemExit):
                _parse_pairs()


class FormattingTests(unittest.TestCase):
    def test_adapt_tg_to_max_underline_and_spoiler(self) -> None:
        from formatting import adapt_html_tg_to_max

        html = "<u>x</u><tg-spoiler>y</tg-spoiler><blockquote expandable>z</blockquote>"
        out = adapt_html_tg_to_max(html)
        self.assertIn("<ins>x</ins>", out)
        self.assertIn("y", out)
        self.assertNotIn("tg-spoiler", out)
        self.assertIn("<blockquote>z</blockquote>", out)

    def test_adapt_max_to_tg(self) -> None:
        from formatting import adapt_html_max_to_tg

        html = '<ins>u</ins><h1>h</h1><mark>m</mark><a href="max://user/42">n</a>'
        out = adapt_html_max_to_tg(html)
        self.assertIn("<u>u</u>", out)
        self.assertIn("<b>h</b>", out)
        self.assertIn("m", out)
        self.assertNotIn("<mark>", out)
        self.assertIn("n", out)
        self.assertNotIn("max://user", out)
        self.assertNotIn("tg://user", out)
        self.assertNotIn("<a", out)

    def test_split_long_html_keeps_closed_tags(self) -> None:
        from aiogram.enums import ParseMode

        from formatting import split_telegram_text

        text = "<b>" + ("слово " * 900) + "</b>"
        chunks = split_telegram_text(text, ParseMode.HTML, limit=200)
        self.assertGreater(len(chunks), 1)
        for chunk, mode in chunks:
            self.assertEqual(mode, ParseMode.HTML)
            self.assertLessEqual(len(chunk), 200)
            self.assertTrue(chunk.startswith("<b>"))
            self.assertTrue(chunk.endswith("</b>"))

    def test_split_keeps_html_entity_intact(self) -> None:
        import html
        import re

        from formatting import split_max_text

        limit = 3999
        amp = limit - 6
        text = "<b>" + ("y" * (amp - 3)) + "&amp;" + ("z" * 80) + "</b>"
        chunks = [chunk for chunk, _html in split_max_text(text, is_html=True, limit=limit)]
        self.assertGreater(len(chunks), 1)
        visible = []
        for chunk in chunks:
            self.assertLessEqual(len(chunk), limit)
            self.assertNotIn("&a</", chunk)
            self.assertFalse(chunk.startswith("<b>mp;"))
            if "&" in chunk:
                self.assertIn("&amp;", chunk)
            visible.append(html.unescape(re.sub(r"<[^>]+>", "", chunk)))
        self.assertEqual("".join(visible), "y" * (amp - 3) + "&" + "z" * 80)

    def test_bare_ampersand_does_not_pull_the_cut_back(self) -> None:
        from formatting import _safe_cut

        text = ("y" * 20) + "&" + ("y" * 200)
        self.assertGreater(_safe_cut(text, 100), 50)

    def test_plain_fallback_unescapes_entities(self) -> None:
        from formatting import html_to_plain

        self.assertEqual(html_to_plain("<b>Tom &amp; Jerry</b>"), "Tom & Jerry")

    def test_wrap_blockquote(self) -> None:
        from formatting import wrap_blockquote

        self.assertEqual(
            wrap_blockquote("hi", is_html=False),
            "<blockquote>hi</blockquote>",
        )
        self.assertEqual(
            wrap_blockquote("<blockquote>hi</blockquote>", is_html=True),
            "<blockquote>hi</blockquote>",
        )


class ForwardOrderTests(unittest.TestCase):
    def test_same_channel_does_not_interleave(self) -> None:
        from forward_queue import ForwardQueue

        order: list[tuple[str, int]] = []

        async def job(number: int, pause: float) -> None:
            order.append(("start", number))
            await asyncio.sleep(pause)
            order.append(("end", number))

        async def run() -> None:
            queue = ForwardQueue(concurrency=3)
            await queue.submit(job(1, 0.05), name="first", order_key="tg2max:1")
            await queue.submit(job(2, 0.0), name="second", order_key="tg2max:1")
            await queue.drain()

        asyncio.run(run())
        self.assertEqual(
            order,
            [("start", 1), ("end", 1), ("start", 2), ("end", 2)],
        )

    def test_different_channels_still_overlap(self) -> None:
        from forward_queue import ForwardQueue

        order: list[tuple[str, int]] = []

        async def job(number: int) -> None:
            order.append(("start", number))
            await asyncio.sleep(0.05)
            order.append(("end", number))

        async def run() -> None:
            queue = ForwardQueue(concurrency=3)
            await queue.submit(job(1), name="a", order_key="tg2max:1")
            await queue.submit(job(2), name="b", order_key="tg2max:2")
            await queue.drain()

        asyncio.run(run())
        self.assertEqual(order[0], ("start", 1))
        self.assertEqual(order[1], ("start", 2))

    def test_pending_cap_does_not_create_another_task(self) -> None:
        from forward_queue import ForwardQueue

        async def run() -> None:
            queue = ForwardQueue(concurrency=1, max_pending=1)
            release = asyncio.Event()

            async def job() -> None:
                await release.wait()

            await queue.submit(job(), name="hold")
            self.assertEqual(len(queue._tasks), 1)
            waiting = asyncio.create_task(queue.submit(job(), name="next"))
            await asyncio.sleep(0.02)
            self.assertFalse(waiting.done())
            self.assertEqual(len(queue._tasks), 1)
            release.set()
            await waiting
            await queue.drain()

        asyncio.run(run())


class MaxPartComposeTests(unittest.TestCase):
    def test_plain_part_is_escaped_beside_html(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from aiogram.enums import ParseMode

        from handlers import max_handlers

        current = SimpleNamespace(
            body=SimpleNamespace(
                mid="a",
                text="a",
                attachments=None,
                markup=[object()],
                html_text="<b>a</b>",
            ),
            link=None,
        )
        other = SimpleNamespace(
            body=SimpleNamespace(mid="b", text="x<y", attachments=None, markup=None),
            link=None,
        )

        async def _get(mid: str):
            self.assertEqual(mid, "b")
            return other

        async def run():
            with mock.patch.object(max_handlers.max_bot, "get_message", _get):
                return await max_handlers._compose_max_parts(["a", "b"], current)

        text, _attachments, mode = asyncio.run(run())
        self.assertEqual(mode, ParseMode.HTML)
        self.assertIn("<b>a</b>", text)
        self.assertIn("x&lt;y", text)
        self.assertNotIn("x<y", text)


class PartialEditMapTests(unittest.TestCase):
    def test_failed_later_part_is_logged(self) -> None:
        from unittest import mock

        from handlers import tg_handlers

        async def _edit(**kwargs):
            if kwargs.get("message_id") == "b":
                raise RuntimeError("edit failed")

        async def run() -> None:
            with (
                mock.patch.object(
                    tg_handlers,
                    "split_max_text",
                    return_value=[("one", False), ("two", False)],
                ),
                mock.patch.object(tg_handlers.max_bot, "edit_message", _edit),
                mock.patch.object(tg_handlers.message_map, "link_pair"),
                self.assertLogs("handlers.tg_handlers", level="ERROR") as logs,
                self.assertRaises(RuntimeError),
            ):
                await tg_handlers.send_to_max(
                    1,
                    "text",
                    [],
                    edit_mids=["a", "b"],
                    tg_chat_id=-100,
                    tg_message_ids=[7],
                )
            self.assertTrue(any("no mapping" in line and "b" in line for line in logs.output))

        asyncio.run(run())


class ExistingUploadRetryTests(unittest.TestCase):
    def test_get_message_is_retried(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from handlers import tg_handlers

        calls = {"n": 0}

        async def _get(_mid: str):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("temp")
            return SimpleNamespace(body=SimpleNamespace(attachments=[]))

        with mock.patch.object(tg_handlers.max_bot, "get_message", _get):
            uploads = asyncio.run(tg_handlers._existing_max_uploads("m"))
        self.assertEqual(calls["n"], 2)
        self.assertEqual(uploads, [])


class RetryTests(unittest.TestCase):
    def test_retry_eventually_succeeds(self) -> None:
        from retry_util import retry_async

        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("nope")
            return "ok"

        result = asyncio.run(
            retry_async(flaky, attempts=3, base_delay=0.01, label="test")
        )
        self.assertEqual(result, "ok")
        self.assertEqual(calls["n"], 3)

    def _method(self):
        from aiogram.methods import EditMessageText

        return EditMessageText(chat_id=1, message_id=1, text="x")

    def test_flood_waits_at_least_retry_after(self) -> None:
        from aiogram.exceptions import TelegramRetryAfter

        from retry_util import retry_async

        calls = {"n": 0}
        slept: list[float] = []
        flood = TelegramRetryAfter(
            method=self._method(),
            message="Too Many Requests",
            retry_after=30,
        )

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise flood
            return "ok"

        async def _sleep(delay: float) -> None:
            slept.append(delay)

        with mock.patch("retry_util.asyncio.sleep", _sleep):
            result = asyncio.run(
                retry_async(flaky, attempts=3, base_delay=1.0, label="flood")
            )

        self.assertEqual(result, "ok")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(slept), 1)
        self.assertGreaterEqual(slept[0], 30)
        self.assertLessEqual(slept[0], 36)

    def test_bad_request_and_forbidden_are_not_retried(self) -> None:
        from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

        from retry_util import retry_async

        method = self._method()
        for error in (
            TelegramBadRequest(method=method, message="message to edit not found"),
            TelegramForbiddenError(method=method, message="bot was kicked from the channel"),
        ):
            calls = {"n": 0}

            async def flaky(error=error, calls=calls):
                calls["n"] += 1
                raise error

            with self.assertRaises(type(error)):
                asyncio.run(retry_async(flaky, attempts=3, base_delay=1.0, label="perm"))
            self.assertEqual(calls["n"], 1)


class MessageMapTests(unittest.TestCase):
    def test_link_and_unlink(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[10, 11],
                    max_chat_id=-7001,
                    max_mid="mid-1",
                )
                linked = message_map.get_max_for_tg(-1001, 10)
                self.assertIsNotNone(linked)
                assert linked is not None
                self.assertEqual(linked["max_mid"], "mid-1")
                rev = message_map.unlink_by_max(-7001, "mid-1")
                self.assertIsNotNone(rev)
                assert rev is not None
                self.assertEqual(rev["tg_message_ids"], [10, 11])
                self.assertIsNone(message_map.get_max_for_tg(-1001, 10))

    def test_several_max_parts_unlink_together(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[64],
                    max_chat_id=-7001,
                    max_mids=["mid-a", "mid-b"],
                )
                linked = message_map.get_max_for_tg(-1001, 64)
                self.assertIsNotNone(linked)
                assert linked is not None
                self.assertEqual(linked["max_mids"], ["mid-a", "mid-b"])
                mirror = message_map.get_tg_for_max(-7001, "mid-b")
                self.assertIsNotNone(mirror)
                assert mirror is not None
                self.assertEqual(mirror["tg_message_ids"], [64])
                removed = message_map.unlink_by_max(-7001, "mid-b")
                self.assertIsNotNone(removed)
                assert removed is not None
                self.assertEqual(removed["max_mids"], ["mid-a", "mid-b"])
                self.assertEqual(removed["tg_message_ids"], [64])
                self.assertIsNone(message_map.get_max_for_tg(-1001, 64))
                self.assertIsNone(message_map.get_tg_for_max(-7001, "mid-a"))

    def test_links_older_than_30_days_are_dropped(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[1],
                    max_chat_id=-7001,
                    max_mid="old",
                )
                message_map.flush()
                saved = json.loads(store.read_text(encoding="utf-8"))
                saved["max_to_tg"]["-7001:old"]["linked_at"] = 1
                saved["tg_to_max"]["-1001:1"]["linked_at"] = 1
                store.write_text(json.dumps(saved), encoding="utf-8")
                with message_map._lock:
                    message_map._cache = None
                    message_map._cache_path = None
                    message_map._bad = False
                    message_map._dirty = False
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[2],
                    max_chat_id=-7001,
                    max_mid="fresh",
                )
                message_map.flush()
                self.assertIsNone(message_map.get_tg_for_max(-7001, "old"))
                self.assertIsNone(message_map.get_max_for_tg(-1001, 1))
                fresh = message_map.get_tg_for_max(-7001, "fresh")
                self.assertIsNotNone(fresh)
                assert fresh is not None
                self.assertEqual(fresh["tg_message_ids"], [2])

    def test_orphan_tg_rows_are_pruned(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[2],
                    max_chat_id=-7001,
                    max_mid="fresh",
                )
                with message_map._lock:
                    data = message_map._cache
                    assert data is not None
                    data["tg_to_max"]["-1001:2"]["linked_at"] = 1
                    data["tg_to_max"]["-1001:99"] = {
                        "max_chat_id": -7001,
                        "max_mid": "gone",
                        "max_mids": ["gone"],
                        "linked_at": 1,
                    }
                    data["tg_to_max"]["junk"] = "nope"
                    message_map._dirty = True
                message_map.flush()
                self.assertIsNotNone(message_map.get_max_for_tg(-1001, 2))
                self.assertIsNone(message_map.get_max_for_tg(-1001, 99))
                with message_map._lock:
                    assert message_map._cache is not None
                    self.assertNotIn("-1001:99", message_map._cache["tg_to_max"])
                    self.assertNotIn("junk", message_map._cache["tg_to_max"])
                    self.assertIn("-1001:2", message_map._cache["tg_to_max"])

    def test_unreadable_map_is_left_untouched(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            store.write_text("{", encoding="utf-8")
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[10],
                    max_chat_id=-7001,
                    max_mid="mid-1",
                )
                self.assertEqual(store.read_text(encoding="utf-8"), "{")
                self.assertIsNone(message_map.get_max_for_tg(-1001, 10))

    def test_links_stay_in_memory_and_flush_once(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        import message_map

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "message_map.json"
            with (
                mock.patch.object(message_map, "STORE_PATH", store),
                mock.patch.object(message_map, "DATA_DIR", Path(tmp)),
            ):
                with message_map._io:
                    for index in range(20):
                        message_map.link_pair(
                            tg_chat_id=-1001,
                            tg_message_ids=[index],
                            max_chat_id=-7001,
                            max_mid=f"m{index}",
                        )
                    self.assertFalse(store.exists())
                    found = message_map.get_max_for_tg(-1001, 7)
                    self.assertIsNotNone(found)
                    assert found is not None
                    self.assertEqual(found["max_mid"], "m7")
                message_map.flush()
                self.assertTrue(store.exists())
                saved = store.read_text(encoding="utf-8")
                self.assertIn("m19", saved)
                self.assertIn("m0", saved)


class BotAddedCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        from maxapi.methods.types.getted_updates import UpdateUnionAdapter

        from max_compat import apply

        apply()
        self.adapter = UpdateUnionAdapter

    def test_bot_added_without_user(self) -> None:
        event = self.adapter.validate_python(
            {
                "update_type": "bot_added",
                "timestamp": 1,
                "chat_id": -100,
                "is_channel": True,
            }
        )
        self.assertIsNone(event.user)
        self.assertEqual(event.get_ids(), (-100, None))

    def test_bot_added_with_user(self) -> None:
        event = self.adapter.validate_python(
            {
                "update_type": "bot_added",
                "timestamp": 1,
                "chat_id": -100,
                "is_channel": True,
                "user": {
                    "user_id": 42,
                    "first_name": "Ann",
                    "is_bot": False,
                    "last_activity_time": 1,
                },
            }
        )
        self.assertEqual(event.user.user_id, 42)
        self.assertEqual(event.get_ids(), (-100, 42))


class MaxTextLimitTests(unittest.TestCase):
    def test_long_plain_text_is_split_under_4000(self) -> None:
        from formatting import split_max_text

        text = "слово " * 1200
        chunks = split_max_text(text, is_html=False)
        self.assertGreater(len(chunks), 1)
        self.assertLess(
            len(text), sum(len(part) for part, _ in chunks) + len(chunks) * 2
        )
        for part, keep_html in chunks:
            self.assertLess(len(part), 4000)
            self.assertFalse(keep_html)
            self.assertTrue(part)

    def test_long_html_keeps_closed_tags(self) -> None:
        from formatting import split_max_text

        text = "<b>" + ("я" * 5000) + "</b>"
        chunks = split_max_text(text, is_html=True)
        self.assertGreater(len(chunks), 1)
        plain = []
        for part, keep_html in chunks:
            self.assertLess(len(part), 4000)
            self.assertTrue(keep_html)
            self.assertTrue(part.startswith("<b>"))
            self.assertTrue(part.endswith("</b>"))
            plain.append(part.removeprefix("<b>").removesuffix("</b>"))
        self.assertEqual("".join(plain), "я" * 5000)

    def test_split_reopens_links(self) -> None:
        from formatting import split_max_text

        text = '<a href="https://example.com">' + ("x" * 5000) + "</a>"
        chunks = split_max_text(text, is_html=True)
        self.assertGreater(len(chunks), 1)
        for part, keep_html in chunks:
            self.assertTrue(keep_html)
            self.assertLess(len(part), 4000)
            self.assertTrue(part.startswith('<a href="https://example.com">'))
            self.assertTrue(part.endswith("</a>"))


class EchoGuardTests(unittest.TestCase):
    def tearDown(self) -> None:
        from bridge_guard import max_edit_outbound, max_outbound

        max_outbound.discard("424242:m1")
        max_edit_outbound.discard("424242:m1")

    def test_create_mark_does_not_hide_a_later_edit(self) -> None:
        from bridge_guard import max_edit_outbound, max_outbound, own_max_echo

        max_outbound.mark("424242:m1")
        self.assertFalse(own_max_echo(424242, "m1", edited=True))
        self.assertTrue(own_max_echo(424242, "m1", edited=False))
        max_edit_outbound.mark("424242:m1")
        self.assertTrue(own_max_echo(424242, "m1", edited=True))
        self.assertFalse(own_max_echo(424242, "m1", edited=True))


class ReplyQuoteTests(unittest.TestCase):
    def test_reply_keeps_quote_text_without_quoted_media(self) -> None:
        from types import SimpleNamespace

        from handlers.max_handlers import _extract_max_content

        photo = SimpleNamespace(type="image")
        linked = SimpleNamespace(
            text="quoted", attachments=[photo], mid="q", markup=None
        )
        link = SimpleNamespace(type="reply", message=linked)
        body = SimpleNamespace(mid="m", text="answer", attachments=None, markup=None)
        mid, text, attachments, _mode = _extract_max_content(
            SimpleNamespace(body=body, link=link)
        )
        self.assertEqual(mid, "m")
        self.assertIn("quoted", text)
        self.assertIn("answer", text)
        self.assertEqual(attachments, [])


class PollingShutdownTests(unittest.TestCase):
    def test_exception_is_retrieved_when_stop_wins_the_same_wait(self) -> None:
        import gc
        import warnings

        import main

        async def _crash() -> None:
            raise RuntimeError("poll down")

        async def run() -> None:
            stop = asyncio.Event()
            stop.set()
            failed = asyncio.create_task(_crash(), name="max-polling")
            stopper = asyncio.create_task(stop.wait(), name="stop-waiter")
            alive = asyncio.create_task(asyncio.sleep(30), name="tg-polling")
            done, _pending = await asyncio.wait(
                {failed, stopper, alive},
                return_when=asyncio.FIRST_COMPLETED,
            )
            self.assertIn(failed, done)
            self.assertIn(stopper, done)
            self.assertNotIn(alive, done)
            self.assertTrue(failed._log_traceback)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                main._log_done_errors(
                    task for task in (failed, alive) if task in done
                )
                self.assertFalse(failed._log_traceback)
                alive.cancel()
                await asyncio.gather(failed, stopper, alive, return_exceptions=True)
                del failed, stopper, alive
                gc.collect()
            self.assertFalse(
                any("never retrieved" in str(item.message) for item in caught)
            )

        asyncio.run(run())


class AlbumShutdownTests(unittest.TestCase):
    def test_shutdown_flushes_album_without_waiting(self) -> None:
        import time
        from unittest import mock

        import handlers.tg_handlers as tg

        async def run() -> None:
            flushed: list[tuple[str, int]] = []

            async def fake(key: str, version: int) -> None:
                flushed.append((key, version))

            with mock.patch.object(tg, "_flush_album", fake):
                tg._schedule_album("chat:group", 3)
                started = time.monotonic()
                await tg.flush_pending_albums()
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertEqual(flushed, [("chat:group", 3)])

        asyncio.run(run())


class AlbumEditTests(unittest.TestCase):
    def test_album_edit_reuses_every_token(self) -> None:
        from types import SimpleNamespace

        from maxapi.enums.upload_type import UploadType

        from handlers.tg_handlers import attachment_uploads

        image = SimpleNamespace(
            type="image",
            payload=SimpleNamespace(token="photo-1", photo_id=1, url="https://cdn/1"),
        )
        video = SimpleNamespace(type="video", token="video-1", payload=None)
        keyboard = SimpleNamespace(
            type="inline_keyboard", payload=SimpleNamespace(token=None)
        )
        uploads = attachment_uploads([image, video, keyboard])
        self.assertEqual(
            [(item.type, item.payload.token) for item in uploads],
            [(UploadType.IMAGE, "photo-1"), (UploadType.VIDEO, "video-1")],
        )


class SpecialContentTests(unittest.TestCase):
    def test_open_quiz_hides_the_answer(self) -> None:
        from types import SimpleNamespace

        from handlers.tg_handlers import poll_as_text

        poll = SimpleNamespace(
            type="quiz",
            question="Сколько?",
            is_closed=False,
            correct_option_id=1,
            explanation="потому что",
            options=[
                SimpleNamespace(text="один", voter_count=3),
                SimpleNamespace(text="два", voter_count=9),
            ],
        )
        text = poll_as_text(poll)
        self.assertIn("Викторина", text)
        self.assertIn("1. один", text)
        self.assertIn("2. два", text)
        self.assertNotIn("✓", text)
        self.assertNotIn("потому что", text)
        self.assertNotIn("—", text)

    def test_closed_quiz_shows_answer_and_votes(self) -> None:
        from types import SimpleNamespace

        from handlers.tg_handlers import poll_as_text

        poll = SimpleNamespace(
            type="quiz",
            question="Сколько?",
            is_closed=True,
            correct_option_id=1,
            explanation="потому что",
            options=[
                SimpleNamespace(text="один", voter_count=3),
                SimpleNamespace(text="два", voter_count=9),
            ],
        )
        text = poll_as_text(poll)
        self.assertIn("2. два — 9 ✓", text)
        self.assertIn("потому что", text)

    def test_venue_keeps_title_and_coordinates(self) -> None:
        from types import SimpleNamespace

        from handlers.tg_handlers import (
            MaxLocation,
            merge_special_text,
            telegram_coordinates,
        )

        message = SimpleNamespace(
            location=None,
            venue=SimpleNamespace(
                title="Кафе",
                address="Ленина, 1",
                location=SimpleNamespace(latitude=55.75, longitude=37.62),
            ),
            poll=None,
        )
        self.assertEqual(telegram_coordinates(message), (55.75, 37.62))
        text = merge_special_text("подпись", [message], is_html=True)
        self.assertIn("подпись", text)
        self.assertIn("Кафе", text)
        self.assertIn("Ленина, 1", text)
        point = MaxLocation(latitude=55.75, longitude=37.62)
        self.assertEqual(
            point.model_dump(),
            {"type": "location", "latitude": 55.75, "longitude": 37.62},
        )

    def test_video_note_file_is_mp4(self) -> None:
        from types import SimpleNamespace
        from typing import cast

        from aiogram.types import Message as TgMessage

        from handlers.tg_handlers import _file_suffix, _telegram_file_id

        message = cast(
            TgMessage,
            SimpleNamespace(
                photo=None,
                video=None,
                video_note=SimpleNamespace(file_id="circle-1"),
                animation=None,
                document=None,
                audio=None,
                voice=None,
            ),
        )
        self.assertEqual(_telegram_file_id(message), "circle-1")
        self.assertEqual(_file_suffix(message), ".mp4")

    def test_short_square_video_is_a_note(self) -> None:
        from types import SimpleNamespace

        from handlers.max_handlers import is_max_video_note

        self.assertTrue(
            is_max_video_note(SimpleNamespace(width=400, height=400, duration=15))
        )
        self.assertTrue(
            is_max_video_note(
                SimpleNamespace(width=480, height=480, duration=7000),
                duration_ms=True,
            )
        )
        self.assertFalse(
            is_max_video_note(SimpleNamespace(width=480, height=480, duration=7000))
        )
        self.assertFalse(
            is_max_video_note(SimpleNamespace(width=1920, height=1080, duration=15))
        )
        self.assertFalse(
            is_max_video_note(SimpleNamespace(width=400, height=400, duration=61))
        )
        self.assertFalse(
            is_max_video_note(SimpleNamespace(width=400, height=400, duration=None))
        )

    def test_locations_do_not_share_a_fingerprint(self) -> None:
        from types import SimpleNamespace

        from bridge_guard import content_fingerprint

        a = SimpleNamespace(
            type="location",
            latitude=1.0,
            longitude=2.0,
            payload=None,
            token="",
            filename="",
        )
        b = SimpleNamespace(
            type="location",
            latitude=3.0,
            longitude=4.0,
            payload=None,
            token="",
            filename="",
        )
        self.assertNotEqual(content_fingerprint("", [a]), content_fingerprint("", [b]))


class VideoNoteFfmpegTests(unittest.TestCase):
    def test_profile_and_ctts_use_file_edges(self) -> None:
        import tempfile
        from pathlib import Path

        from handlers.max_handlers import _EDGE_BYTES, _h264_profile

        edge = _EDGE_BYTES
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "circle.mp4"
            with path.open("wb") as handle:
                handle.write(b"avcC\x01\x42")
                handle.seek(edge + 100)
                handle.write(b"middle-marker")
                handle.seek(edge * 3)
                handle.write(b"ctts")
            self.assertEqual(_h264_profile(path), 66)
            from handlers.max_handlers import _file_edges

            edges = _file_edges(path)
            self.assertIn(b"ctts", edges)
            self.assertNotIn(b"middle-marker", edges)
            self.assertLess(len(edges), path.stat().st_size)

    def test_hung_ffmpeg_is_killed(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        from handlers import max_handlers

        class _Hung:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.killed = False

            async def communicate(self):
                await asyncio.sleep(30)
                return b"", b""

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

            async def wait(self):
                self.returncode = -9
                return self.returncode

        hung = _Hung()

        async def _spawn(*_args, **_kwargs):
            return hung

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.mp4"
            source.write_bytes(b"src")
            with (
                mock.patch.object(max_handlers.asyncio, "create_subprocess_exec", _spawn),
                mock.patch.object(max_handlers, "FFMPEG_TIMEOUT_SEC", 0.05),
            ):
                result = asyncio.run(max_handlers._playable_video_note(source))
        self.assertEqual(result, source)
        self.assertTrue(hung.killed)


class FingerprintTests(unittest.TestCase):
    def test_fingerprint_uses_attachment_identity(self) -> None:
        from types import SimpleNamespace

        from bridge_guard import content_fingerprint

        a = SimpleNamespace(
            type="image",
            payload=SimpleNamespace(photo_id="p1", token="", url=""),
            token="",
            filename="",
        )
        b = SimpleNamespace(
            type="image",
            payload=SimpleNamespace(photo_id="p2", token="", url=""),
            token="",
            filename="",
        )
        self.assertNotEqual(
            content_fingerprint("", [a]),
            content_fingerprint("", [b]),
        )


class MediaLimitTests(unittest.TestCase):
    def _video_message(self, size):
        from types import SimpleNamespace

        return SimpleNamespace(
            message_id=5,
            photo=None,
            video=SimpleNamespace(file_id="vid", file_size=size, file_name="v.mp4"),
            video_note=None,
            animation=None,
            document=None,
            audio=None,
            voice=None,
            location=None,
            venue=None,
            poll=None,
        )

    def test_oversized_telegram_file_is_not_downloaded(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from handlers import tg_handlers
        from media_limits import TG_DOWNLOAD_LIMIT

        calls = {"get_file": 0}

        async def _get_file(_file_id):
            calls["get_file"] += 1
            raise AssertionError("get_file")

        message = self._video_message(TG_DOWNLOAD_LIMIT + 1)
        with (
            mock.patch.object(tg_handlers.tg_bot, "get_file", _get_file),
            self.assertRaises(tg_handlers.FileTooLarge),
        ):
            asyncio.run(tg_handlers._download_attachment(message))
        self.assertEqual(calls["get_file"], 0)

        async def _ok(_file_id):
            calls["get_file"] += 1
            return SimpleNamespace(file_path="files/v.mp4")

        async def _save(_path, destination, **_kwargs):
            Path(destination).write_bytes(b"ok")

        from pathlib import Path

        message = self._video_message(TG_DOWNLOAD_LIMIT)
        with (
            mock.patch.object(tg_handlers.tg_bot, "get_file", _ok),
            mock.patch.object(tg_handlers.tg_bot, "download_file", _save),
        ):
            path = asyncio.run(tg_handlers._download_attachment(message))
        self.assertEqual(calls["get_file"], 1)
        self.assertTrue(path)
        assert path is not None
        Path(path).unlink(missing_ok=True)

    def test_refused_download_keeps_the_text(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import GetFile

        from handlers import tg_handlers

        sent: dict = {}

        async def _get_file(_file_id):
            raise TelegramBadRequest(
                method=GetFile(file_id="vid"),
                message="Bad Request: file is too big",
            )

        async def _send(**kwargs):
            sent["text"] = kwargs.get("text")
            sent["attachments"] = kwargs.get("attachments")
            body = SimpleNamespace(mid="m1", text=kwargs.get("text"), attachments=[])
            return SimpleNamespace(message=SimpleNamespace(body=body))

        async def _get(_mid):
            body = SimpleNamespace(mid="m1", text="текст поста", attachments=[])
            return SimpleNamespace(body=body)

        message = self._video_message(None)
        message.video.file_size = None
        with (
            mock.patch.object(tg_handlers.tg_bot, "get_file", _get_file),
            mock.patch.object(tg_handlers.max_bot, "send_message", _send),
            mock.patch.object(tg_handlers.max_bot, "get_message", _get),
        ):
            kept, _dropped = asyncio.run(
                tg_handlers.send_to_max(1, "текст поста", [message])
            )
        self.assertEqual(kept, ["m1"])
        self.assertEqual(sent["text"], "текст поста")
        self.assertIsNone(sent["attachments"])

    def test_oversized_video_is_not_uploaded(self) -> None:
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from handlers import max_handlers
        from handlers.max_handlers import TgPiece, send_to_telegram

        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.mp4"
            with big.open("wb") as handle:
                handle.seek(60 * 1024 * 1024 - 1)
                handle.write(b"0")

            async def _download(_attachments):
                return [TgPiece(kind="video", path=big)], None

            calls = {"video": 0, "text": None}

            async def _video(**_kwargs):
                calls["video"] += 1
                raise AssertionError("send_video")

            async def _text(**kwargs):
                calls["text"] = kwargs.get("text")
                return SimpleNamespace(message_id=3)

            with (
                mock.patch.object(max_handlers, "_download_max_attachments", _download),
                mock.patch.object(max_handlers.tg_bot, "send_video", _video),
                mock.patch.object(max_handlers.tg_bot, "send_message", _text),
            ):
                ids = asyncio.run(send_to_telegram(-100, "подпись", []))
        self.assertEqual(calls["video"], 0)
        self.assertEqual(calls["text"], "подпись")
        self.assertEqual(ids, [3])

    def test_large_photo_is_sent_as_document(self) -> None:
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from handlers import max_handlers
        from handlers.max_handlers import TgPiece, send_to_telegram

        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "pic.jpg"
            with photo.open("wb") as handle:
                handle.seek(11 * 1024 * 1024 - 1)
                handle.write(b"0")

            async def _download(_attachments):
                return [TgPiece(kind="photo", path=photo)], None

            calls = {"photo": 0, "document": 0}

            async def _photo(**_kwargs):
                calls["photo"] += 1
                raise AssertionError("send_photo")

            async def _document(**_kwargs):
                calls["document"] += 1
                return SimpleNamespace(message_id=4)

            with (
                mock.patch.object(max_handlers, "_download_max_attachments", _download),
                mock.patch.object(max_handlers.tg_bot, "send_photo", _photo),
                mock.patch.object(max_handlers.tg_bot, "send_document", _document),
            ):
                ids = asyncio.run(send_to_telegram(-100, "кадр", []))
        self.assertEqual(calls["photo"], 0)
        self.assertEqual(calls["document"], 1)
        self.assertEqual(ids, [4])


if __name__ == "__main__":
    unittest.main()
