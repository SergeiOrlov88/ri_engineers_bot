"""Реальный UCS: действия выполняет сервисный аккаунт Telegram через TDLib.

Вход в аккаунт делается отдельно и вручную: python -m app.tdlib_login. Worker сам не логинится.
"""
import asyncio
import base64
import logging

from ..config import get_settings
from .base import Button, UcsAdapter, UcsError, UcsMessage, UcsUnknownResult
from .tdclient import TdClient, TdError, b64, check_settings, resolve_ucs_chat, verify_account

log = logging.getLogger("tdlib")


def parse_message(m: dict) -> UcsMessage:
    content = m.get("content") or {}
    body = content.get("text") or content.get("caption") or {}
    text = body.get("text") if isinstance(body, dict) else None
    markup = m.get("reply_markup") or {}
    buttons = []
    if markup.get("@type") == "replyMarkupInlineKeyboard":
        for row in markup["rows"]:
            for b in row:
                is_callback = b["type"]["@type"] == "inlineKeyboardButtonTypeCallback"
                buttons.append(Button(b["text"], base64.b64decode(b["type"]["data"]) if is_callback else None))
    return UcsMessage(ref=f"{m['chat_id']}:{m['id']}", text=text or f"[{content.get('@type', 'пусто')}]", buttons=buttons)


class TdlibUcsAdapter(UcsAdapter):
    name = "tdlib"
    reply_timeout = 30.0  # ждём первый ответ бота
    settle_timeout = 8.0  # пришло сообщение без новых кнопок («ищу…») — столько ждём следующее
    soft_timeout = 5.0  # после Unirest: дать боту UCS перейти к приёму комментария

    def __init__(self, client: TdClient | None = None) -> None:
        self._s = get_settings()
        self._c = client or TdClient(self._s)
        self._chat_id = 0
        self._events: asyncio.Queue[tuple[int, bool]] = asyncio.Queue()  # (message_id, это правка)
        self._sends: dict[int, asyncio.Future] = {}
        self._c.on_update(self._on_update)

    # ------------------------------------------------------------ жизненный цикл
    async def start(self) -> None:
        check_settings(self._s)
        await self._c.start()
        try:
            state = (await self._c.wait_auth())["@type"]
            if state != "authorizationStateReady":
                raise UcsError(f"Сессия TDLib не авторизована ({state}). Выполните вход: python -m app.tdlib_login")
            await self._c.wait_connected(30)
            await verify_account(self._c, self._s)
            self._chat_id = await resolve_ucs_chat(self._c, self._s)
        except BaseException:
            await self._c.close()
            raise

    async def stop(self) -> None:
        await self._c.close()

    @property
    def fatal_error(self) -> str | None:
        return "сессия TDLib закрыта или отозвана" if self._c.closed else None

    # ------------------------------------------------------------ обновления
    def _on_update(self, u: dict) -> None:
        kind = u["@type"]
        if kind == "updateNewMessage":
            m = u["message"]
            if m["chat_id"] == self._chat_id and not m["is_outgoing"]:
                self._events.put_nowait((m["id"], False))
        elif kind in ("updateMessageEdited", "updateMessageContent"):
            if u["chat_id"] == self._chat_id:
                self._events.put_nowait((u["message_id"], True))
        elif kind in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
            if u["message"]["chat_id"] == self._chat_id:
                fut = self._send_future(u["old_message_id"])
                if not fut.done():
                    fut.set_result(u)

    def _send_future(self, message_id: int) -> asyncio.Future:
        # Обновление об отправке может обогнать ответ на sendMessage, поэтому future создаёт тот, кто раньше
        return self._sends.setdefault(message_id, asyncio.get_running_loop().create_future())

    def _drain(self) -> None:
        while not self._events.empty():
            self._events.get_nowait()

    # ------------------------------------------------------------ действия
    async def _fetch(self, message_id: int) -> dict | None:
        try:
            return await self._c.request({"@type": "getMessage", "chat_id": self._chat_id, "message_id": message_id})
        except TdError as e:
            if e.code == 404:
                return None
            raise

    async def _send_message(self, text: str) -> int:
        """Отправить и дождаться подтверждения сервера; вернуть окончательный id сообщения."""
        await self._c.wait_connected()
        self._sends.clear()
        m = await self._c.request({
            "@type": "sendMessage", "chat_id": self._chat_id,
            "input_message_content": {"@type": "inputMessageText", "text": {"@type": "formattedText", "text": text}},
        })
        try:
            u = await asyncio.wait_for(asyncio.shield(self._send_future(m["id"])), self.reply_timeout)
        except TimeoutError as e:
            raise UcsUnknownResult("Telegram не подтвердил отправку сообщения") from e
        if u["@type"] == "updateMessageSendFailed":
            raise TdError(u["error"]["code"], u["error"]["message"])
        return u["message"]["id"]

    async def _next_reply(self, *, after_id: int = 0, clicked: UcsMessage | None = None,
                          timeout: float) -> UcsMessage | None:
        """Ответ бота: новое сообщение либо правка. Предпочитаем сообщение с новыми кнопками; если пришло
        только сообщение без них, отдаём его после паузы settle_timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        plain: UcsMessage | None = None
        while (left := deadline - loop.time()) > 0:
            try:
                message_id, edited = await asyncio.wait_for(self._events.get(), left)
            except TimeoutError:
                break
            if message_id <= after_id:
                continue  # запоздалый ответ или правка, относящиеся к прошлым действиям
            is_clicked = clicked is not None and clicked.ref == f"{self._chat_id}:{message_id}"
            if edited and clicked is not None and not is_clicked:
                continue  # правка постороннего старого сообщения
            raw = await self._fetch(message_id)
            if raw is None or raw["is_outgoing"]:
                continue
            msg = parse_message(raw)
            if msg.buttons and not (is_clicked and msg.buttons == clicked.buttons):
                return msg
            if not is_clicked:
                plain = msg
                deadline = min(deadline, loop.time() + self.settle_timeout)
        return plain

    async def send_incident(self, incident_no: str) -> UcsMessage | None:
        self._drain()
        sent_id = await self._send_message(incident_no)
        return await self._next_reply(after_id=sent_id, timeout=self.reply_timeout)

    async def get_message(self, ref: str) -> UcsMessage | None:
        chat_id, _, message_id = ref.partition(":")
        if chat_id != str(self._chat_id):  # например, карточка осталась от mock
            return None
        await self._c.wait_connected()
        raw = await self._fetch(int(message_id))
        return parse_message(raw) if raw else None

    async def click(self, message: UcsMessage, button: Button, *, wait_reply: bool = True) -> UcsMessage | None:
        if button.data is None:
            raise UcsError(f"кнопка «{button.text}» не является callback-кнопкой")
        await self._c.wait_connected()
        self._drain()
        answered = True
        try:
            await self._c.request({
                "@type": "getCallbackQueryAnswer", "chat_id": self._chat_id,
                "message_id": int(message.ref.partition(":")[2]),
                "payload": {"@type": "callbackQueryPayloadData", "data": b64(button.data)},
            }, timeout=self.reply_timeout)
        except UcsUnknownResult:
            answered = False
        except TdError as e:
            if e.code != 502:  # 502: бот получил нажатие, но не ответил на callback; сообщение он мог прислать
                raise
            answered = False
        reply = await self._next_reply(clicked=message, timeout=self.reply_timeout if wait_reply else self.soft_timeout)
        if reply is None and not answered:
            raise UcsError(f"бот UCS не отреагировал на кнопку «{button.text}»")
        return reply

    async def send_text(self, text: str) -> str:
        return f"{self._chat_id}:{await self._send_message(text)}"
