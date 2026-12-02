"""
Smoke tests for config parsing and text formatting helpers.
Run: python -m unittest tests.smoke_test -v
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
        self.assertIn('href="tg://user?id=42"', out)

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
            queue.submit(job(1, 0.05), name="first", order_key="tg2max:1")
            queue.submit(job(2, 0.0), name="second", order_key="tg2max:1")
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
            queue.submit(job(1), name="a", order_key="tg2max:1")
            queue.submit(job(2), name="b", order_key="tg2max:2")
            await queue.drain()

        asyncio.run(run())
        self.assertEqual(order[0], ("start", 1))
        self.assertEqual(order[1], ("start", 2))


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
                saved = json.loads(store.read_text(encoding="utf-8"))
                saved["max_to_tg"]["-7001:old"]["linked_at"] = 1
                store.write_text(json.dumps(saved), encoding="utf-8")
                message_map.link_pair(
                    tg_chat_id=-1001,
                    tg_message_ids=[2],
                    max_chat_id=-7001,
                    max_mid="fresh",
                )
                self.assertIsNone(message_map.get_tg_for_max(-7001, "old"))
                self.assertIsNone(message_map.get_max_for_tg(-1001, 1))
                fresh = message_map.get_tg_for_max(-7001, "fresh")
                self.assertIsNotNone(fresh)
                assert fresh is not None
                self.assertEqual(fresh["tg_message_ids"], [2])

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


if __name__ == "__main__":
    unittest.main()
