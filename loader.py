from aiogram import Bot as TgBot
from aiogram import Dispatcher as TgDispatcher
from maxapi import Bot as MaxBot
from maxapi import Dispatcher as MaxDispatcher
from maxapi.client.default import DefaultConnectionProperties

import config
from media_limits import TRANSFER_TIMEOUT_SEC

max_bot = MaxBot(token=config.MAX_BOT_TOKEN)
# maxapi has one timeout per client. Files need a long one, while a stuck
# getUpdates on max_bot must still fail soon.
max_media_bot = MaxBot(
    token=config.MAX_BOT_TOKEN,
    default_connection=DefaultConnectionProperties(timeout=TRANSFER_TIMEOUT_SEC),
    # MAX needs time to process a video. Giving up means uploading it again,
    # so wait about two minutes instead of the default ten seconds.
    after_upload_attempts=60,
    after_upload_retry_delay=2.0,
)
max_dp = MaxDispatcher()

tg_bot = TgBot(token=config.TELEGRAM_BOT_TOKEN)
tg_dp = TgDispatcher()
