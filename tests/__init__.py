"""Test package.

``import config`` exits if the bot tokens are missing. Discover does not
document that, so the suite supplies placeholders before any test imports it.
A token already present in the environment is left as is.
"""

import os

# aiogram rejects a token that is not "<digits>:<secret>".
_PLACEHOLDERS = {
    "MAX_BOT_TOKEN": "test-max-token",
    "TELEGRAM_BOT_TOKEN": "1:test-telegram-token",
}
for _name, _value in _PLACEHOLDERS.items():
    if not os.environ.get(_name, "").strip():
        os.environ[_name] = _value
