"""Отправка сообщений инженерам через Bot API нашего бота (не UCS!)."""
import logging

from aiogram import Bot
from aiogram.exceptions import (AiogramError, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientConnectorError

from .config import get_settings
from .inbox import DeliveryError
from .service import Notice

log = logging.getLogger("notify")


def keyboard(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d)] for t, d in buttons])


def classify(e: Exception) -> DeliveryError:
    """Повторять автоматически можно, только если Telegram точно не принял сообщение."""
    name = type(e).__name__
    if isinstance(e, TelegramRetryAfter):
        return DeliveryError("retry", name, retry_after=e.retry_after + 1)
    if isinstance(e, TelegramNetworkError):
        connected = not isinstance(getattr(e, "original", None), ClientConnectorError)
        return DeliveryError("unknown" if connected else "retry", name)
    if isinstance(e, TelegramServerError) or not isinstance(e, AiogramError):
        return DeliveryError("unknown", name)
    return DeliveryError("failed", f"{name}: {getattr(e, 'message', e)}")


class Notifier:
    async def deliver(self, telegram_id: int, text: str) -> int:
        """Для очереди уведомлений: вернуть id сообщения или бросить DeliveryError."""
        raise NotImplementedError

    async def send_all(self, notices: list[Notice]) -> None:
        for n in notices:
            await self.send(n)

    async def send(self, n: Notice) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        pass


class BotNotifier(Notifier):
    def __init__(self, token: str) -> None:
        self.bot = Bot(token)

    async def deliver(self, telegram_id: int, text: str) -> int:
        try:
            # parse_mode не задан: текст UCS уходит как есть, разметка в нём не действует
            m = await self.bot.send_message(telegram_id, get_settings().mark_mode(text), request_timeout=15)
        except Exception as e:
            raise classify(e) from None
        return m.message_id

    async def send(self, n: Notice) -> None:
        try:
            await self.bot.send_message(n.telegram_id, get_settings().mark_mode(n.text)[:4000], reply_markup=keyboard(n.buttons))
        except Exception:
            # Результат уже сохранён в БД; недоставленное уведомление не должно ронять worker
            log.exception("notify failed for %s", n.telegram_id)

    async def close(self) -> None:
        await self.bot.session.close()


class MemoryNotifier(Notifier):
    def __init__(self) -> None:
        self.sent: list[Notice] = []

    async def deliver(self, telegram_id: int, text: str) -> int:
        self.sent.append(Notice(telegram_id, text))
        return len(self.sent)

    async def send(self, n: Notice) -> None:
        self.sent.append(n)


def make_notifier() -> Notifier:
    token = get_settings().telegram_bot_token
    if not token:
        log.warning("TELEGRAM_BOT_TOKEN не задан — уведомления только в лог")
        return MemoryNotifier()
    return BotNotifier(token)
