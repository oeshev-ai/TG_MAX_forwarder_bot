"""Keep maxapi able to parse bot_added after the API dropped user.

Since November 2026 GET /updates no longer returns user on
update_type=bot_added. maxapi 1.2.2 still requires that field, so the
update is discarded before our handler runs. Dispatcher.handle also
calls get_ids(), which would crash on a missing user.
"""

from __future__ import annotations

from typing import Any, cast

_applied = False


def _bot_added_get_ids(self):
    user = self.user
    return self.chat_id, None if user is None else user.user_id


def apply() -> None:
    """Make BotAdded.user optional and refresh the update parser."""
    global _applied
    if _applied:
        return

    from maxapi.methods.types import getted_updates
    from maxapi.types import updates as updates_mod
    from maxapi.types.updates.bot_added import BotAdded
    from maxapi.types.users import User
    from pydantic import TypeAdapter

    user_field = BotAdded.model_fields["user"]
    user_field.annotation = cast(Any, User | None)
    user_field.default = None
    BotAdded.__annotations__["user"] = User | None
    BotAdded.model_rebuild(force=True)
    setattr(BotAdded, "get_ids", _bot_added_get_ids)  # noqa: B010

    adapter: TypeAdapter[Any] = TypeAdapter(updates_mod.UpdateUnion)
    updates_mod.UpdateUnionAdapter = adapter
    getted_updates.UpdateUnionAdapter = adapter
    _applied = True
