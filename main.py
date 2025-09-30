import asyncio

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties

from core import WebhookBotWithNgrok, LongPollingBot, WebhookBot

bot = Bot(token="TOKEN", default=DefaultBotProperties(parse_mode="HTML"))

# WEBHOOK WITH NGROK

# app = WebhookBotWithNgrok(
#     bot=bot,
#     base_url=None,
#     webhook_secret="long-random-secret",
#     allowed_updates=["message", "callback_query"]
# )

# WEBHOOK WITH HTTPS

# app = WebhookBot(
#     bot=bot,
#     base_url="https://your-domain.com",
#     webhook_secret="your-web-hook-secret",
#     webhook_path="telegram/webhook"
# )
#
#
l = LongPollingBot(
    bot=bot
)


if __name__ == '__main__':
    asyncio.run(l.run())
    # app.start(port=8000)