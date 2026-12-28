"""MAX → TG edits must not drop the Telegram post when delivery fails."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Message as TgMessage
from maxapi import Bot


def _bad_request(message: str) -> TelegramBadRequest:
    method = EditMessageText(chat_id=1, message_id=1, text="x")
    return TelegramBadRequest(method=method, message=message)


class MaxEditKeepsTelegramPostTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        store = Path(self._tmp.name) / "message_map.json"
        patcher = mock.patch.multiple(
            "message_map",
            STORE_PATH=store,
            DATA_DIR=Path(self._tmp.name),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        import message_map

        message_map.link_pair(
            tg_chat_id=-1001,
            tg_message_ids=[10],
            max_chat_id=-7001,
            max_mid="mid-edit",
        )

    def _mapping(self) -> list[int] | None:
        import message_map

        stored = message_map.get_tg_for_max(-7001, "mid-edit")
        if stored is None:
            return None
        return list(stored.get("tg_message_ids") or [])

    def test_send_failure_keeps_mapping_and_does_not_delete(self) -> None:
        from handlers import max_handlers

        deleted: list[int] = []
        seen_during_send: list[int] | None = []

        async def _edit_text(**_kwargs):
            raise _bad_request("there is no text in the message to edit")

        async def _send(*_args, **_kwargs):
            nonlocal seen_during_send
            seen_during_send = self._mapping()
            raise RuntimeError("flood")

        async def _delete(**kwargs):
            deleted.append(kwargs["message_id"])

        with (
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
            mock.patch.object(max_handlers, "send_to_telegram", _send),
            mock.patch.object(max_handlers.tg_bot, "delete_message", _delete),
        ):
            asyncio.run(
                max_handlers._apply_max_edit_to_tg(
                    -7001,
                    -1001,
                    "mid-edit",
                    "updated text",
                    [],
                    None,
                )
            )

        self.assertEqual(seen_during_send, [10])
        self.assertEqual(self._mapping(), [10])
        self.assertEqual(deleted, [])
        import message_map

        self.assertIsNotNone(message_map.get_max_for_tg(-1001, 10))

    def test_new_copy_is_deleted_only_after_it_is_linked(self) -> None:
        from handlers import max_handlers

        events: list[tuple] = []

        async def _edit_text(**_kwargs):
            raise _bad_request("there is no text in the message to edit")

        async def _send(*_args, **_kwargs):
            events.append(("send", self._mapping()))
            return [99]

        async def _delete(**kwargs):
            events.append(("delete", kwargs["message_id"], self._mapping()))

        with (
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
            mock.patch.object(max_handlers, "send_to_telegram", _send),
            mock.patch.object(max_handlers.tg_bot, "delete_message", _delete),
        ):
            asyncio.run(
                max_handlers._apply_max_edit_to_tg(
                    -7001,
                    -1001,
                    "mid-edit",
                    "updated text",
                    [],
                    None,
                )
            )

        self.assertEqual(
            events,
            [("send", [10]), ("delete", 10, [99])],
        )
        self.assertEqual(self._mapping(), [99])
        import message_map

        self.assertIsNone(message_map.get_max_for_tg(-1001, 10))
        linked = message_map.get_max_for_tg(-1001, 99)
        self.assertIsNotNone(linked)
        assert linked is not None
        self.assertEqual(linked["max_mid"], "mid-edit")

    def test_in_place_edit_does_not_repost(self) -> None:
        from bridge_guard import own_tg_edit_echo
        from handlers import max_handlers

        edited: list[int] = []

        async def _edit_text(**kwargs):
            edited.append(kwargs["message_id"])

        send = mock.AsyncMock(side_effect=AssertionError("send"))
        delete = mock.AsyncMock(side_effect=AssertionError("delete"))

        with (
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
            mock.patch.object(max_handlers, "send_to_telegram", send),
            mock.patch.object(max_handlers.tg_bot, "delete_message", delete),
        ):
            asyncio.run(
                max_handlers._apply_max_edit_to_tg(
                    -7001,
                    -1001,
                    "mid-edit",
                    "updated text",
                    [],
                    None,
                )
            )

        self.assertEqual(edited, [10])
        self.assertEqual(self._mapping(), [10])
        self.assertTrue(own_tg_edit_echo(-1001, 10))
        self.assertFalse(own_tg_edit_echo(-1001, 10))

    def test_partial_edit_is_not_replaced(self) -> None:
        import message_map
        from handlers import max_handlers

        message_map.link_pair(
            tg_chat_id=-1001,
            tg_message_ids=[10, 11],
            max_chat_id=-7001,
            max_mid="mid-edit",
        )
        calls = {"n": 0}

        async def _edit_text(**_kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise _bad_request("message can't be edited")

        send = mock.AsyncMock(side_effect=AssertionError("send"))
        delete = mock.AsyncMock(side_effect=AssertionError("delete"))
        text = "я" * 4097

        with (
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
            mock.patch.object(max_handlers, "send_to_telegram", send),
            mock.patch.object(max_handlers.tg_bot, "delete_message", delete),
        ):
            asyncio.run(
                max_handlers._apply_max_edit_to_tg(
                    -7001,
                    -1001,
                    "mid-edit",
                    text,
                    [],
                    None,
                )
            )

        self.assertEqual(calls["n"], 2)
        self.assertEqual(self._mapping(), [10, 11])


class PartialMaxSendKeepsMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        store = Path(self._tmp.name) / "message_map.json"
        patcher = mock.patch.multiple(
            "message_map",
            STORE_PATH=store,
            DATA_DIR=Path(self._tmp.name),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_later_part_still_maps_published_parts(self) -> None:
        from types import SimpleNamespace

        from handlers import tg_handlers

        calls = {"n": 0}

        def _result(mid: str):
            body = SimpleNamespace(mid=mid, text="t", attachments=["skip-refetch"])
            return SimpleNamespace(message=SimpleNamespace(body=body))

        async def _send(**_kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("max down")
            return _result("mid-1")

        async def _sleep(_delay: float) -> None:
            return None

        message = SimpleNamespace(
            message_id=10,
            chat=SimpleNamespace(id=-1001),
            text="x",
            caption=None,
            photo=None,
            video=None,
            video_note=None,
            animation=None,
            document=None,
            audio=None,
            voice=None,
            poll=None,
            location=None,
            venue=None,
        )

        with (
            mock.patch.object(tg_handlers.max_bot, "send_message", _send),
            mock.patch("retry_util.asyncio.sleep", _sleep),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(
                tg_handlers.send_to_max(
                    -7001,
                    "я" * 4500,
                    [cast(TgMessage, message)],
                    tg_chat_id=-1001,
                    tg_message_ids=[10],
                )
            )

        import message_map

        stored = message_map.get_max_for_tg(-1001, 10)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["max_mids"], ["mid-1"])
        self.assertGreater(calls["n"], 1)


class MultipartMaxEditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        store = Path(self._tmp.name) / "message_map.json"
        patcher = mock.patch.multiple(
            "message_map",
            STORE_PATH=store,
            DATA_DIR=Path(self._tmp.name),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        import message_map

        message_map.link_pair(
            tg_chat_id=-1001,
            tg_message_ids=[10],
            max_chat_id=-7001,
            max_mids=["mid-a", "mid-b"],
        )

    def _edited_part(self, text: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            body=SimpleNamespace(
                mid="mid-b",
                text=text,
                markup=["keep"],
                attachments=[],
            ),
            link=None,
        )

    def test_second_part_edit_updates_telegram(self) -> None:
        from types import SimpleNamespace

        from handlers import max_handlers

        seen: dict = {}

        async def _get(mid: str):
            self.assertEqual(mid, "mid-a")
            return SimpleNamespace(
                body=SimpleNamespace(
                    mid="mid-a", text="AAAA", markup=[], attachments=[]
                ),
                link=None,
            )

        async def _edit_text(**kwargs):
            seen["text"] = kwargs.get("text")

        with (
            mock.patch.object(max_handlers.max_bot, "get_message", _get),
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
        ):
            asyncio.run(
                max_handlers._forward_max_post(
                    -7001,
                    -1001,
                    self._edited_part("BBBB"),
                    replace_existing=True,
                )
            )

        # This link has no saved gap, so the parts are joined with a line break.
        self.assertEqual(seen["text"], "AAAA\nBBBB")
        import message_map

        stored = message_map.get_tg_for_max(-7001, "mid-b")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(message_map.max_mids_of(stored), ["mid-a", "mid-b"])

    def test_missing_sibling_does_not_replace_the_post(self) -> None:
        from handlers import max_handlers

        async def _get(_mid: str):
            raise RuntimeError("gone")

        async def _edit_text(**_kwargs):
            raise AssertionError("telegram was edited")

        with (
            mock.patch.object(max_handlers.max_bot, "get_message", _get),
            mock.patch.object(max_handlers.tg_bot, "edit_message_text", _edit_text),
        ):
            asyncio.run(
                max_handlers._forward_max_post(
                    -7001,
                    -1001,
                    self._edited_part("BBBB"),
                    replace_existing=True,
                )
            )


class CaptionClearTests(unittest.TestCase):
    def test_max_client_omits_null_text_and_sends_empty_string(self) -> None:
        from types import SimpleNamespace

        from maxapi.methods.edit_message import EditMessage

        class _Bot:
            def __init__(self) -> None:
                self.params: dict[str, str] = {}

            after_upload_attempts = 1
            after_upload_retry_delay = 0
            after_upload_give_up_timeout = None
            after_input_media_delay = 0

        captured: list[dict] = []

        async def _request(_self, **kwargs):
            captured.append(kwargs["json"])
            return SimpleNamespace()

        async def run() -> None:
            with mock.patch(
                "maxapi.connection.base.BaseConnection.request",
                _request,
            ):
                bot = cast(Bot, _Bot())
                await EditMessage(bot, "mid-1", text=None).fetch()
                await EditMessage(bot, "mid-1", text="").fetch()

        asyncio.run(run())
        self.assertNotIn("text", captured[0])
        self.assertEqual(captured[1]["text"], "")

    def test_clearing_a_caption_edits_with_empty_text(self) -> None:
        from types import SimpleNamespace

        from handlers import tg_handlers

        seen: dict = {}

        async def _edit(**kwargs):
            seen.update(kwargs)

        message = SimpleNamespace(
            message_id=7,
            photo=None,
            video=None,
            video_note=None,
            animation=None,
            document=None,
            audio=None,
            voice=None,
            location=None,
            venue=None,
            poll=None,
        )
        with mock.patch.object(tg_handlers.max_bot, "edit_message", _edit):
            kept, dropped = asyncio.run(
                tg_handlers.send_to_max(
                    -7001,
                    "",
                    [cast(TgMessage, message)],
                    edit_mids=["mid-1"],
                )
            )
        self.assertEqual(kept, ["mid-1"])
        self.assertEqual(dropped, [])
        self.assertEqual(seen["text"], "")
        self.assertEqual(seen["message_id"], "mid-1")
