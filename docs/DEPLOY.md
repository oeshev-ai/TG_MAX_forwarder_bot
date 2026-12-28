# Запуск и деплой

> Вынесено из README без изменений. Обзор и быстрый старт — в [README](../README.md).

## Как запустить

```bash
git clone https://github.com/oeshev-ai/TG_MAX_forwarder_bot.git
cd TG_MAX_forwarder_bot
cp example.env .env  # заполните TELEGRAM_BOT_TOKEN и MAX_BOT_TOKEN
docker compose up -d --build
```

Контейнер пишет в `./data` от uid 1000. Если каталога ещё нет, Docker создаёт его как `root:root` `0755`. При старте entrypoint (от root) отдаёт каталог пользователю `app` и только потом запускает бота. `chown` на хосте от обычного пользователя не нужен: без прав root он заканчивается `Operation not permitted`. Если запись всё же невозможна, процесс не падает в цикле рестартов: пары и список каналов остаются в памяти, а в логе будет ошибка.

Пары каналов связываются в личке бота (`/start` → код на 10 минут) и хранятся в `data/channel_pairs.json` без перезапуска. Оба бота должны быть админами/с правом писать в своих каналах.

