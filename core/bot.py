import sys as _sys, platform as _platform
try:
    if _sys.platform != "win32" and _platform.python_implementation() == "CPython":
        import uvloop  # type: ignore
        uvloop.install()
except Exception:
    pass

import hmac
import logging
import sys
from typing import Optional

import aiohttp
from aiogram.loggers import event
from aiohttp import web, ClientSession
from aiogram import Bot
from aiogram import Dispatcher as _Dispatcher
from aiogram.types import Update
from aiohttp.web_response import Response

from core.sub_ngrok import NgrokManager

class _BaseWebSettings:
    def __init__(
            self,
            bot: Bot,
            dispatcher: Optional[_Dispatcher] = None,
            drop_pending_updates: bool = True
    ):
        self._bot = bot
        self._dispatcher = dispatcher or _Dispatcher()
        self._drop_pending_updates = drop_pending_updates

    @property
    def dispatcher(self) -> _Dispatcher:
        return self._dispatcher

    @property
    def bot(self) -> Bot:
        return self._bot



class LongPollingBot(_BaseWebSettings):
    @property
    def dispatcher(self) -> _Dispatcher:
        return self._dispatcher

    async def run(self):
        try:
            await self.bot.delete_webhook(drop_pending_updates=self._drop_pending_updates)
            await self.dispatcher.start_polling(self._bot)
        finally:
            await self.bot.session.close()


class WebhookBot(_BaseWebSettings):
    def __init__(
        self,
        bot: Bot,
        base_url: str | None,
        webhook_secret: str,
        webhook_path: str = "/telegram/webhook",
        dispatcher: Optional[_Dispatcher] = None,
        *,
        allowed_updates: list[str] | None = None,
        drop_pending_updates: bool = True,
        turn_logging: bool = True,
    ):
        super().__init__(bot=bot, dispatcher=dispatcher, drop_pending_updates=drop_pending_updates)

        self.app = web.Application(client_max_size=1024*1024)

        self._webhook_secret = webhook_secret
        self._webhook_path = webhook_path if webhook_path.startswith("/") else f"/{webhook_path}"
        self._allowed_updates = allowed_updates
        self._base_url = base_url  # может быть None — тогда возьмём из ngrok
        self._webhook_url = None  # вычислим на старте


        if turn_logging:
            self._logging()

    async def _resolve_public_base_url(self) -> str:
        if not self._base_url:
            raise AttributeError("Base url can't be empty!")
        return self._base_url.rstrip("/")

    async def _handle(self, request: web.Request) -> Response:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if not header_secret or not hmac.compare_digest(header_secret, self._webhook_secret):
            return web.Response(status=403)
        try:
            data = await request.json()
        except Exception as e:
            event.exception("Invalid JSON on webhook: %s", e)
            return web.json_response({"ok": False, "error": "invalid json"}, status=200)

        try:
            update = Update.model_validate(data, context={"bot": self.bot})
            await self.dispatcher.feed_update(self.bot, update)
        except Exception:
            event.exception("Update handling failed")
            return web.json_response({"ok": True})
        return web.json_response({"ok": True})

    async def _on_startup(self, app: web.Application):
        self.app["http_session"] = ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        base = await self._resolve_public_base_url()
        self._webhook_url = f"{base}{self._webhook_path}"

        if self._allowed_updates is None or not isinstance(self._allowed_updates, list):
            self._allowed_updates = ["message", "callback_query"]

        await self.bot.set_webhook(
            url=self._webhook_url,
            secret_token=self._webhook_secret,
            allowed_updates=self._allowed_updates,
            drop_pending_updates=self._drop_pending_updates,
        )
        # хук жизненного цикла aiogram v3
        try:
            await self.dispatcher.emit_startup(self.bot)
        except AttributeError:
            pass

    async def _on_cleanup(self, app: web.Application):
        try:
            await self.dispatcher.emit_shutdown()
        except AttributeError:
            pass
        await self.bot.delete_webhook()
        await self.app["http_session"].close()

    @staticmethod
    def _logging():
        event.setLevel(logging.INFO)
        handler = logging.StreamHandler(sys.stdout)
        event.addHandler(handler)

    def start(self, host: str = "0.0.0.0", port: int = 8000):
        self.app.router.add_post(self._webhook_path, self._handle)

        async def _health(_):
            return web.json_response({
                "status": "ok",
                "webhook_url": self._webhook_url,
            })

        self.app.router.add_get("/healthz", _health)
        self.app.on_startup.append(self._on_startup) # type: ignore
        self.app.on_cleanup.append(self._on_cleanup) # type: ignore
        web.run_app(self.app, host=host, port=port)



class WebhookBotWithNgrok(WebhookBot):
    """
    Обёртка над твоим WebhookBot: если base_url не задан,
    менеджер ngrok сам установит/запустит туннель и передаст URL.
    """

    def __init__(
            self,
            bot: Bot,
            webhook_secret: str,
            dispatcher: Optional[_Dispatcher] = None,
            drop_pending_updates: bool = True,
            ngrok_api: str = "http://127.0.0.1:4040/api/tunnels",
            ngrok_manager: NgrokManager | None = None,
            ngrok_token: str | None = None,
            ngrok_port: int = 8000,
            **kwargs
    ):
        kwargs.pop("base_url", None)
        super().__init__(
            bot=bot,
            dispatcher=dispatcher,
            drop_pending_updates=drop_pending_updates,
            base_url=None,
            webhook_secret=webhook_secret,
            **kwargs
        )
        self._ngrok_api = ngrok_api
        self._ngrok_mgr = ngrok_manager
        self._ngrok_token = ngrok_token
        self._ngrok_port = ngrok_port

    async def _resolve_public_base_url(self) -> str:
        # Если base_url передали — используем его (как у тебя)
        if self._base_url:
            return self._base_url.rstrip("/")

        # Если base_url нет — поднимаем ngrok и ждём https-URL
        if self._ngrok_mgr is None:
            self._ngrok_mgr = NgrokManager(api_url=self._ngrok_api)

        # Установка при необходимости
        self._ngrok_mgr.install()
        if self._ngrok_token:
            self._ngrok_mgr.ensure_token(self._ngrok_token)

        # Стартуем ngrok только если он ещё не отдаёт туннель (например, поднят руками)
        # Попробуем сначала быстро дернуть API; если пусто — стартуем
        try:
            return await self._ngrok_mgr.wait_for_https_tunnel(timeout=1.0)
        except Exception:
            pass

        self._ngrok_mgr.start(port=self._ngrok_port)
        return await self._ngrok_mgr.wait_for_https_tunnel(timeout=30.0)

    async def _on_cleanup(self, app: web.Application):
        # Сначала — твоя логика
        await super()._on_cleanup(app)
        # Затем выключаем ngrok, если поднимали здесь
        if self._ngrok_mgr:
            self._ngrok_mgr.stop()

# ----------------------- Пример использования -----------------------

"""
Пример: если у тебя уже есть bot/dispatcher из aiogram v3:

from aiogram import Bot, Dispatcher

bot = Bot("TELEGRAM_BOT_TOKEN", parse_mode="HTML")
dp = Dispatcher()

app = WebhookBotWithNgrok(
    bot=bot,
    dispatcher=dp,
    base_url=None,                              # Нет внешнего URL? Возьмём из ngrok
    webhook_secret="SECRET123",                 # Совпадает с X-Telegram-Bot-Api-Secret-Token
    webhook_path="/telegram/webhook",           # Путь вебхука
    allowed_updates=["message", "callback_query"],
    drop_pending_updates=True,
    ngrok_api="http://127.0.0.1:4040/api/tunnels",
    turn_logging=True,
    ngrok_manager=NgrokManager(),
    ngrok_token="NGROK_AUTHTOKEN_ИЗ_КАБИНЕТА",  # можно None, если уже прописан
    ngrok_port=8000,                            # должен совпадать с портом run_app
)

# Это запустит aiohttp-сервер и на старте:
# - поднимет/найдёт ngrok,
# - получит https URL,
# - выставит webhook в Telegram на <https_url>/telegram/webhook.
app.start(host="0.0.0.0", port=8000)
"""