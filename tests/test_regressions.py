"""Edits and deletes that race the queue, big albums, file names, store recovery."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TG = -1001
MAX = -7001

_FIELDS = (
    "text caption entities caption_entities photo video video_note animation document "
    "audio voice poll location venue sticker contact media_group_id"
).split()


def _tg_message(message_id: int, **fields) -> SimpleNamespace:
    values = {**dict.fromkeys(_FIELDS), **fields}
    return SimpleNamespace(
        message_id=message_id, chat=SimpleNamespace(id=TG), **values
    )


def _max_result(mid: str) -> SimpleNamespace:
    body = SimpleNamespace(mid=mid, text="t", attachments=["skip-refetch"])
    return SimpleNamespace(message=SimpleNamespace(body=body))


class _MapCase(unittest.TestCase):
    def setUp(self) -> None:
        import config

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.multiple(
                "message_map",
                STORE_PATH=Path(tmp.name) / "message_map.json",
                DATA_DIR=Path(tmp.name),
            ),
            mock.patch.dict(config.TG_TO_MAX, {TG: MAX}),
            mock.patch.dict(config.MAX_TO_TG, {MAX: TG}),
            mock.patch.object(config, "MAX_CHANNEL_IDS", {MAX}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class QueueRaceTests(_MapCase):
    def test_tg_edit_during_send_reaches_max(self) -> None:
        from forward_queue import ForwardQueue
        from handlers import tg_handlers

        edits: list[str] = []

        async def run() -> None:
            queue = ForwardQueue()
            gate = asyncio.Event()

            async def _send(**_kwargs):
                await gate.wait()
                return _max_result("mid-1")

            async def _edit(**kwargs):
                edits.append(kwargs["text"])

            with (
                mock.patch.object(tg_handlers, "forward_queue", queue),
                mock.patch.object(tg_handlers.max_bot, "send_message", _send),
                mock.patch.object(tg_handlers.max_bot, "edit_message", _edit),
            ):
                await tg_handlers.on_channel_post(_tg_message(1, text="old"))
                await tg_handlers.on_edited_channel_post(_tg_message(1, text="new"))
                gate.set()
                await queue.drain()

        asyncio.run(run())
        self.assertEqual(edits, ["new"])

    def test_max_delete_during_send_removes_the_mirror(self) -> None:
        from forward_queue import ForwardQueue
        from handlers import max_handlers

        deleted: list[int] = []

        async def run() -> None:
            queue = ForwardQueue()
            gate = asyncio.Event()

            async def _send(**_kwargs):
                await gate.wait()
                return SimpleNamespace(message_id=5)

            async def _delete(**kwargs):
                deleted.append(kwargs["message_id"])

            message = SimpleNamespace(
                body=SimpleNamespace(
                    mid="race-1", text="race", markup=["keep"], attachments=[]
                ),
                link=None,
                recipient=SimpleNamespace(chat_id=MAX),
            )
            with (
                mock.patch.object(max_handlers, "forward_queue", queue),
                mock.patch.object(max_handlers.tg_bot, "send_message", _send),
                mock.patch.object(max_handlers.tg_bot, "delete_message", _delete),
            ):
                await max_handlers.on_max_channel_post(SimpleNamespace(message=message))
                await max_handlers.on_max_message_removed(
                    SimpleNamespace(chat_id=MAX, message_id="race-1")
                )
                gate.set()
                await queue.drain()

        asyncio.run(run())
        self.assertEqual(deleted, [5])


class AlbumCaptionTests(_MapCase):
    def test_only_the_caption_frame_clears_the_caption(self) -> None:
        import message_map
        from handlers import tg_handlers

        message_map.link_pair(
            tg_chat_id=TG,
            tg_message_ids=[1, 2],
            max_chat_id=MAX,
            max_mids=["mid-1"],
            caption_tg_id=1,
        )
        edits: list[str] = []

        async def _get(_mid):
            image = SimpleNamespace(type="image", payload=SimpleNamespace(token="a"))
            return SimpleNamespace(body=SimpleNamespace(attachments=[image]))

        async def _edit(**kwargs):
            edits.append(kwargs["text"])

        with (
            mock.patch.object(tg_handlers.max_bot, "get_message", _get),
            mock.patch.object(tg_handlers.max_bot, "edit_message", _edit),
        ):
            asyncio.run(tg_handlers._edit_max_from_tg(_tg_message(2), MAX))
            self.assertEqual(edits, [])
            asyncio.run(tg_handlers._edit_max_from_tg(_tg_message(1), MAX))
        self.assertEqual(edits, [""])


class LiveRunTests(_MapCase):
    """Failures seen on real channels on 2026-12-28."""

    def test_slow_download_is_retried_with_a_long_timeout(self) -> None:
        from handlers import tg_handlers

        timeouts: list[int] = []

        async def _get_file(_file_id):
            return SimpleNamespace(file_path="videos/v.mp4")

        async def _download(_path, destination, timeout=30):
            timeouts.append(timeout)
            if len(timeouts) == 1:
                raise TimeoutError
            Path(destination).write_bytes(b"ok")

        video = SimpleNamespace(file_id="v", file_name="v.mp4", file_size=9)
        with (
            mock.patch.object(tg_handlers.tg_bot, "get_file", _get_file),
            mock.patch.object(tg_handlers.tg_bot, "download_file", _download),
            mock.patch("retry_util.asyncio.sleep", mock.AsyncMock()),
        ):
            path = asyncio.run(
                tg_handlers._download_attachment(_tg_message(1, video=video))
            )
        assert path is not None
        self.addCleanup(shutil.rmtree, Path(path).parent)
        self.assertEqual(Path(path).read_bytes(), b"ok")
        self.assertEqual(timeouts, [900, 900])

    def test_only_the_media_client_waits_long(self) -> None:
        from loader import max_bot, max_media_bot

        self.assertEqual(max_media_bot.default_connection.timeout.total, 900)
        self.assertEqual(max_bot.default_connection.timeout.total, 150)

    def test_document_album_becomes_one_message_per_file(self) -> None:
        import message_map
        from forward_queue import ForwardQueue
        from handlers import tg_handlers

        sent: list[int] = []

        async def _download(message):
            folder = Path(tempfile.mkdtemp())
            path = folder / f"{message.message_id}.pdf"
            path.write_bytes(b"%PDF-1.4")
            return str(path)

        async def _send(**kwargs):
            sent.append(len(kwargs["attachments"]))
            return _max_result(f"mid-{len(sent)}")

        async def run() -> None:
            queue = ForwardQueue()
            with (
                mock.patch.object(tg_handlers, "forward_queue", queue),
                mock.patch.object(tg_handlers, "_download_attachment", _download),
                # Uploads must use the client with the long timeout.
                mock.patch.object(tg_handlers.max_media_bot, "send_message", _send),
            ):
                for message_id in (1, 2):
                    await tg_handlers.on_channel_post(
                        _tg_message(
                            message_id,
                            media_group_id="docs",
                            document=SimpleNamespace(file_id="d"),
                        )
                    )
                await tg_handlers.flush_pending_albums()
                await queue.drain()

        asyncio.run(run())
        self.assertEqual(sent, [1, 1])
        for message_id in (1, 2):
            linked = message_map.get_max_for_tg(TG, message_id)
            assert linked is not None
            self.assertEqual(linked["max_mids"], [f"mid-{message_id}"])
            self.assertEqual(linked["tg_message_ids"], [message_id])

    def _edit_video_caption(
        self, *, edited_file: str, refuse_tokens: bool = False, answers=()
    ):
        """Edit a linked video post; return what each MAX edit carried."""
        from maxapi.enums.upload_type import UploadType
        from maxapi.types.attachments.upload import (
            AttachmentPayload,
            AttachmentUpload,
        )

        import message_map
        from handlers import tg_handlers

        message_map.link_pair(
            tg_chat_id=TG,
            tg_message_ids=[1],
            max_chat_id=MAX,
            max_mid="mid-1",
            media_id="same",
        )
        edits: list[tuple[str, str, str]] = []
        replies = list(answers)
        self.uploads = 0

        async def _get(_mid):
            video = SimpleNamespace(type="video", payload=SimpleNamespace(token="tok"))
            return SimpleNamespace(body=SimpleNamespace(attachments=[video]))

        async def _download(_message):
            path = Path(tempfile.mkdtemp()) / "v.mp4"
            path.write_bytes(b"video")
            return str(path)

        async def _edit_token(**kwargs):
            if refuse_tokens:
                raise RuntimeError("token refused")
            edits.append(("token", kwargs["message_id"], kwargs["text"]))

        async def _upload(_media):
            self.uploads += 1
            return AttachmentUpload(
                type=UploadType.VIDEO, payload=AttachmentPayload(token="new")
            )

        async def _edit_upload(**kwargs):
            self.assertEqual(kwargs["attachments"][0].payload.token, "new")
            edits.append(("upload", kwargs["message_id"], kwargs["text"]))
            reason = replies.pop(0) if replies else None
            return SimpleNamespace(success=reason is None, message=reason)

        video = SimpleNamespace(file_id="v", file_unique_id=edited_file)
        with (
            mock.patch.object(tg_handlers, "_download_attachment", _download),
            mock.patch.object(tg_handlers.max_bot, "get_message", _get),
            mock.patch.object(tg_handlers.max_bot, "edit_message", _edit_token),
            mock.patch.object(tg_handlers.max_media_bot, "edit_message", _edit_upload),
            mock.patch.object(tg_handlers.max_media_bot, "upload_media", _upload),
            mock.patch("retry_util.asyncio.sleep", mock.AsyncMock()),
        ):
            message = _tg_message(1, caption="new", video=video)
            asyncio.run(tg_handlers._edit_max_from_tg(message, MAX))
        linked = message_map.get_max_for_tg(TG, 1)
        assert linked is not None
        self.assertEqual(linked["media_id"], edited_file)
        return edits

    def test_caption_edit_does_not_upload_the_video_again(self) -> None:
        edits = self._edit_video_caption(edited_file="same")
        self.assertEqual(edits, [("token", "mid-1", "new")])

    def test_replaced_video_is_uploaded(self) -> None:
        edits = self._edit_video_caption(edited_file="other")
        self.assertEqual(edits, [("upload", "mid-1", "new")])

    def test_replaced_video_waits_until_max_has_processed_it(self) -> None:
        # MAX answered this with HTTP 200, and the old video stayed in the post.
        busy = "Key: errors.process.attachment.video.not.processed"
        edits = self._edit_video_caption(edited_file="other", answers=[busy] * 4)
        self.assertEqual(len(edits), 5)
        self.assertEqual(self.uploads, 1)

    def test_refused_edit_is_not_reported_as_done(self) -> None:
        import message_map

        with self.assertRaisesRegex(RuntimeError, "some.error"):
            self._edit_video_caption(edited_file="other", answers=["some.error"] * 3)
        linked = message_map.get_max_for_tg(TG, 1)
        assert linked is not None
        self.assertEqual(linked["media_id"], "same")
        self.assertEqual(self.uploads, 1)

    def test_video_is_uploaded_when_max_refuses_the_token(self) -> None:
        edits = self._edit_video_caption(edited_file="same", refuse_tokens=True)
        self.assertEqual(edits, [("upload", "mid-1", "new")])


class LongPostEditTests(_MapCase):
    def _telegram_text_after_max_edit(self, text: str, *, bold: bool = False) -> str:
        """Send a long post to MAX in parts, then edit part two there."""
        import message_map
        from handlers import max_handlers, tg_handlers

        sent: list[str] = []
        shown: list[str] = []

        async def _send(**kwargs):
            sent.append(kwargs["text"])
            return _max_result(f"mid-{len(sent)}")

        def _part(mid: str, body: str):
            markup = ["keep"]
            fields = {"html_text": body} if bold else {}
            content = SimpleNamespace(
                mid=mid, text=body, markup=markup, attachments=[], **fields
            )
            return SimpleNamespace(body=content, link=None)

        async def _get(mid: str):
            return _part(mid, sent[int(mid.removeprefix("mid-")) - 1])

        async def _edit(**kwargs):
            shown.append(kwargs["text"])

        with (
            mock.patch.object(tg_handlers.max_bot, "send_message", _send),
            mock.patch.object(max_handlers.max_bot, "get_message", _get),
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit),
            mock.patch.object(max_handlers, "own_max_echo", return_value=False),
            mock.patch.object(
                max_handlers, "split_telegram_text", lambda t, m, **_: [(t, m)]
            ),
        ):
            asyncio.run(
                tg_handlers.send_to_max(
                    MAX,
                    text,
                    # Not 1: the edit below is remembered as our own for a while.
                    [_tg_message(77, text=text)],
                    text_format="html" if bold else None,
                    tg_chat_id=TG,
                    tg_message_ids=[77],
                )
            )
            self.assertEqual(len(sent), 2)
            asyncio.run(
                max_handlers._forward_max_post(
                    MAX, TG, _part("mid-2", sent[1]), replace_existing=True
                )
            )
        self.assertIsNotNone(message_map.get_tg_for_max(MAX, "mid-2"))
        return shown[0]

    def test_paragraph_break_between_parts_survives(self) -> None:
        text = "а" * 3000 + "\n\n" + "б" * 3000
        self.assertEqual(self._telegram_text_after_max_edit(text), text)

    def test_space_between_parts_survives(self) -> None:
        text = "а" * 3000 + " " + "б" * 3000
        self.assertEqual(self._telegram_text_after_max_edit(text), text)

    def test_break_inside_bold_text_survives(self) -> None:
        from formatting import html_to_plain

        text = "<b>" + "а" * 3000 + "\n\n" + "б" * 3000 + "</b>"
        shown = self._telegram_text_after_max_edit(text, bold=True)
        self.assertEqual(html_to_plain(shown), html_to_plain(text))


class HeartbeatTests(unittest.TestCase):
    def test_failed_max_poll_is_not_a_beat(self) -> None:
        import heartbeat

        beats: list[str] = []
        replies = [None, {"updates": [], "marker": 1}]

        async def _fetch(_bot):
            return replies.pop(0)

        dispatcher = SimpleNamespace(_fetch_updates_once=_fetch)
        with mock.patch.object(heartbeat, "beat", beats.append):
            heartbeat.install(dispatcher, SimpleNamespace(session=None))
            asyncio.run(dispatcher._fetch_updates_once(None))
            self.assertEqual(beats, [])
            asyncio.run(dispatcher._fetch_updates_once(None))
        self.assertEqual(beats, ["max"])


class CaptionLimitTests(unittest.TestCase):
    def _send_photo(self, text: str, parse_mode) -> tuple[list, list]:
        from handlers import max_handlers

        captions: list = []
        texts: list = []

        async def _download(_attachments):
            return [max_handlers.TgPiece(kind="photo", path=Path("p.jpg"))], None

        async def _photo(**kwargs):
            captions.append(kwargs["caption"])
            return SimpleNamespace(message_id=1)

        async def _message(**kwargs):
            texts.append(kwargs["text"])
            return SimpleNamespace(message_id=2)

        with (
            mock.patch.object(max_handlers, "_download_max_attachments", _download),
            mock.patch.object(max_handlers, "_uploadable", lambda piece: piece),
            mock.patch.object(max_handlers.tg_bot, "send_photo", _photo),
            mock.patch.object(max_handlers.tg_bot, "send_message", _message),
        ):
            asyncio.run(
                # Not TG: sent ids are remembered as our own posts there.
                max_handlers.send_to_telegram(-1999, text, [], parse_mode=parse_mode)
            )
        return captions, texts

    def test_tags_do_not_count_towards_the_caption_limit(self) -> None:
        from aiogram.enums import ParseMode

        fits = "<b>" + "a" * 1020 + "</b>&amp;"
        self.assertEqual(self._send_photo(fits, ParseMode.HTML), ([fits], []))
        long = "<b>" + "a" * 1025 + "</b>"
        self.assertEqual(self._send_photo(long, ParseMode.HTML), ([None], [long]))
        # Without a parse mode the tags are ordinary visible text.
        self.assertEqual(self._send_photo(fits, None), ([None], [fits]))


class AlertTests(_MapCase):
    def _report(self, *, alert_id, pair, reachable) -> list[tuple[str, int, str]]:
        import alerts
        import config

        told: list[tuple[str, int, str]] = []

        async def _notify(platform, user_id, text):
            told.append((platform, user_id, text))
            return platform in reachable

        with (
            mock.patch.object(config, "ALERT_TG_USER_ID", alert_id),
            mock.patch.object(alerts.pairs, "pair_by_tg", return_value=pair),
            mock.patch.object(alerts.discovery, "get_channel", return_value=None),
            mock.patch.object(alerts.linking, "notify", _notify),
        ):
            asyncio.run(
                alerts.report(TG, "Беда", post="p", error=RuntimeError("bot123:secret"))
            )
        return told

    def test_owner_and_alert_user_are_told_once_each(self) -> None:
        pair = {"linked_by_tg": 5, "linked_by_max": 6}
        told = self._report(alert_id=7, pair=pair, reachable={"tg"})
        self.assertEqual({item[:2] for item in told}, {("tg", 5), ("tg", 7)})
        same = self._report(alert_id=5, pair=pair, reachable={"tg"})
        self.assertEqual([item[:2] for item in same], [("tg", 5)])

    def test_max_is_used_when_telegram_is_unreachable(self) -> None:
        pair = {"linked_by_tg": 5, "linked_by_max": 6}
        told = self._report(alert_id=None, pair=pair, reachable={"max"})
        self.assertEqual([item[:2] for item in told], [("tg", 5), ("max", 6)])

    def test_error_text_is_not_sent(self) -> None:
        told = self._report(
            alert_id=5, pair={"linked_by_tg": None}, reachable={"tg"}
        )
        self.assertIn("RuntimeError", told[0][2])
        self.assertNotIn("secret", told[0][2])

    def _post_with(self, **patches) -> list[str]:
        from forward_queue import ForwardQueue
        from handlers import tg_handlers

        problems: list[str] = []

        async def _report(_channel, problem, **_kwargs):
            problems.append(problem)

        async def run() -> None:
            queue = ForwardQueue()
            with (
                mock.patch.object(tg_handlers, "forward_queue", queue),
                mock.patch("alerts.report", _report),
                mock.patch("retry_util.asyncio.sleep", mock.AsyncMock()),
                mock.patch.object(
                    tg_handlers.max_bot, "send_message", patches["send"]
                ),
            ):
                await tg_handlers.on_channel_post(
                    _tg_message(88, caption="t", video=patches.get("video"))
                )
                await queue.drain()

        asyncio.run(run())
        return problems

    def test_failed_post_is_reported(self) -> None:
        send = mock.AsyncMock(side_effect=RuntimeError("down"))
        problems = self._post_with(send=send)
        self.assertEqual(len(problems), 1)
        self.assertIn("не дошёл до MAX", problems[0])

    def test_too_large_file_is_reported_and_text_is_sent(self) -> None:
        send = mock.AsyncMock(return_value=_max_result("mid-88"))
        video = SimpleNamespace(
            file_id="v", file_unique_id="u", file_name="v.mp4", file_size=30 * 1024**2
        )
        problems = self._post_with(send=send, video=video)
        self.assertEqual(len(problems), 1)
        self.assertIn("больше 20 МБ", problems[0])
        send.assert_awaited_once()


class ShutdownTests(unittest.TestCase):
    def test_transfer_finishes_before_the_session_is_closed(self) -> None:
        """Run the real aiogram polling loop and stop it during a transfer."""
        import main
        from aiogram import Dispatcher
        from forward_queue import ForwardQueue

        events: list[str] = []
        queue = ForwardQueue()

        async def run() -> None:
            release = asyncio.Event()

            async def _transfer() -> None:
                events.append("started")
                await release.wait()
                events.append("finished")

            async def _forever(*_args, **_kwargs) -> None:
                await asyncio.Event().wait()

            async def _tg_polling(*_args, **_kwargs) -> None:
                await queue.submit(_transfer())
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append("polling stopped")
                    release.set()

            async def _close() -> None:
                events.append("closed")

            async def _max_polling(_bot) -> None:
                # Ends once the transfer runs: main() then stops everything.
                while "started" not in events:
                    await asyncio.sleep(0)

            dispatcher = Dispatcher()
            dispatcher.channel_post.register(_forever)
            bot = SimpleNamespace(session=SimpleNamespace(close=_close))
            with (
                mock.patch.object(dispatcher, "_polling", _tg_polling),
                mock.patch.object(main, "tg_dp", dispatcher),
                mock.patch.object(main, "tg_bot", bot),
                mock.patch.object(
                    main, "max_dp", SimpleNamespace(start_polling=_max_polling)
                ),
                mock.patch.object(main, "max_bot", SimpleNamespace()),
                mock.patch.object(main, "max_media_bot", SimpleNamespace()),
                mock.patch.object(main, "forward_queue", queue),
                mock.patch.object(main.pairs, "load"),
                mock.patch.object(main.linking, "remember_bots", mock.AsyncMock()),
                mock.patch.object(main.discovery, "log_discovery_summary"),
                mock.patch.object(main.heartbeat, "install"),
                mock.patch.object(main.message_map, "preload"),
                mock.patch.object(main.message_map, "flush"),
                mock.patch.object(main.signal, "signal"),
            ):
                await asyncio.wait_for(main.main(), timeout=10)

        asyncio.run(run())
        self.assertEqual(
            events, ["started", "polling stopped", "finished", "closed"]
        )


class SharedLinkTests(unittest.TestCase):
    def test_link_from_the_text_is_not_added_again(self) -> None:
        from handlers import max_handlers

        def caption(text: str, url: str = "http://github.com/me") -> str | None:
            share = SimpleNamespace(payload=SimpleNamespace(url=url))
            with mock.patch.object(max_handlers, "Share", SimpleNamespace):
                return max_handlers._telegram_caption(text, [share])

        # MAX attaches a preview of a link that is already in the text.
        for text in (
            'See <a href="github.com/me">github.com/me</a>.',
            "See https://github.com/me/",
        ):
            self.assertEqual(caption(text), text)
        escaped = '<a href="https://a.ru/?x=1&amp;y=2">here</a>'
        self.assertEqual(caption(escaped, "https://a.ru/?x=1&y=2"), escaped)
        # A longer address is a different page, so the shared one is kept.
        other = "See github.com/me/repo"
        self.assertEqual(caption(other), f"{other}\nhttp://github.com/me")
        self.assertEqual(caption(""), "http://github.com/me")


class TelegramTextLimitTests(unittest.TestCase):
    def test_tags_do_not_split_a_text_that_fits(self) -> None:
        from aiogram.enums import ParseMode
        from formatting import split_telegram_text

        fits = "<b>" + "a" * 4090 + "</b>&amp;"
        self.assertEqual(
            split_telegram_text(fits, ParseMode.HTML), [(fits, ParseMode.HTML)]
        )
        long = "<b>" + "a " * 2100 + "</b>"
        self.assertEqual(len(split_telegram_text(long, ParseMode.HTML)), 2)


class AlbumChunkTests(unittest.TestCase):
    def test_no_chunk_is_above_ten_or_single(self) -> None:
        from media_limits import album_chunks

        sizes = {n: [len(c) for c in album_chunks(list(range(n)))] for n in (2, 10, 11, 12)}
        self.assertEqual(sizes, {2: [2], 10: [10], 11: [9, 2], 12: [10, 2]})
        self.assertEqual(sum(album_chunks(list(range(11))), []), list(range(11)))


class UploadNameTests(unittest.TestCase):
    def test_original_name_is_kept_and_made_safe(self) -> None:
        from handlers.tg_handlers import _upload_name

        def name(raw: str | None, suffix: str = ".pdf") -> str:
            document = SimpleNamespace(file_name=raw)
            return _upload_name(_tg_message(1, document=document), suffix)

        self.assertEqual(name("Отчёт за год.pdf"), "Отчёт за год.pdf")
        self.assertEqual(name(None), "file.pdf")
        self.assertNotRegex(name("../a\r\n.pdf"), r"[/\\\r\n]")
        self.assertLess(len(name("я" * 250 + ".pdf").encode()), 255)


class StoreRecoveryTests(unittest.TestCase):
    def test_channels_added_after_recovery_are_kept(self) -> None:
        import discovery

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.multiple(
                discovery,
                DATA_DIR=Path(tmp),
                STORE_PATH=Path(tmp) / "discovered_channels.json",
                _memory_store=None,
                _persist_failed=False,
            ):
                with mock.patch.object(Path, "replace", side_effect=PermissionError):
                    discovery.register_telegram_channel(-1, title="a")
                discovery.register_telegram_channel(-2, title="b")
                discovery.register_telegram_channel(-3, title="c")
                store = discovery.load_store()
        assert store is not None
        self.assertEqual(set(store["telegram"]), {"-1", "-2", "-3"})


if __name__ == "__main__":
    unittest.main()
