from aiogram import Bot as TgBot
from aiogram import Dispatcher as TgDispatcher
from maxapi import Bot as MaxBot
from maxapi import Dispatcher as MaxDispatcher

import config

max_bot = MaxBot(token=config.MAX_BOT_TOKEN)
max_dp = MaxDispatcher()

tg_bot = TgBot(token=config.TELEGRAM_BOT_TOKEN)
tg_dp = TgDispatcher()
