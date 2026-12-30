"""Реальный UCS: действия выполняет сервисный аккаунт Telegram через TDLib.

Вход в аккаунт делается отдельно и вручную: python -m app.tdlib_login. Worker сам не логинится.
"""
import asyncio
import base64
import logging

from ..config import get_settings
from .base import Button, UcsAdapter, UcsError, UcsIncoming, UcsMessage, UcsUnknownResult
from .late import task_numbers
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

    max_history_pages = 100

    def __init__(self, client: TdClient | None = None) -> None:
        self._s = get_settings()
        self._c = client or TdClient(self._s)
        self._chat_id = 0
        self._events: asyncio.Queue[tuple[int, bool]] = asyncio.Queue()  # (message_id, это правка)
        self._sends: dict[int, asyncio.Future] = {}
        self._consumed: set[int] = set()  # ответы, использованные диалогом: поздними не считаются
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
                self.incoming_hint = True
        elif kind == "updateConnectionState":
            self.incoming_hint = True  # после обрыва могли накопиться сообщения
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

    # ------------------------------------------------------------ история чата
    @property
    def chat_key(self) -> str:
        return str(self._chat_id)

    async def _history(self, from_id: int, limit: int) -> list[dict]:
        if not self._c.connected:
            raise UcsError("нет соединения с Telegram")
        r = await self._c.request({"@type": "getChatHistory", "chat_id": self._chat_id, "from_message_id": from_id,
                                   "offset": 0, "limit": limit, "only_local": False}, timeout=15)
        return r["messages"]

    async def last_message_id(self) -> int:
        return max((m["id"] for m in await self._history(0, 1)), default=0)

    async def fetch_incoming(self, after_id: int) -> list[UcsIncoming]:
        out: list[UcsIncoming] = []
        from_id = 0
        for _ in range(self.max_history_pages):
            page = await self._history(from_id, 100)  # от новых к старым; страница может быть неполной
            for m in page:
                if m["id"] > after_id and not m["is_outgoing"]:
                    p = parse_message(m)
                    out.append(UcsIncoming(p.ref, p.text, p.buttons, message_id=m["id"], date=m["date"],
                                           content_type=m["content"]["@type"], consumed=m["id"] in self._consumed))
            if not page or page[-1]["id"] <= after_id or page[-1]["id"] == from_id:
                self._consumed = {i for i in self._consumed if i > after_id}
                return out
            from_id = page[-1]["id"]
        raise UcsError("история чата с UCS слишком длинная, курсор не сдвинут")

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
                          expect: str | None = None) -> UcsMessage | None:
        """Ответ бота: новое сообщение либо правка (UCS меняет саму карточку: меню, затем «С чем помочь?»).
        Сразу отдаём то, чего ждём: текст expect, а без него сообщение с новыми кнопками. Если пришло
        только другое, отдаём его после паузы settle_timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.reply_timeout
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
            if is_clicked and msg.buttons == clicked.buttons:
                continue  # меню ещё прежнее
            if not msg.buttons and task_numbers(msg.text):
                continue  # поздний ответ специалиста по другому запросу, его заберёт fetch_incoming
            if msg.contains(expect) if expect else msg.buttons:
                self._consumed.add(message_id)
                return msg
            plain = msg
            deadline = min(deadline, loop.time() + self.settle_timeout)
        return plain

    async def send_incident(self, incident_no: str) -> UcsMessage | None:
        self._drain()
        sent_id = await self._send_message(incident_no)
        reply = await self._next_reply(after_id=sent_id)
        if reply is not None:  # в том числе отказ «не найдено»: его текст остаётся в результате задания
            self._consumed.add(int(reply.ref.rpartition(":")[2]))
        return reply

    async def get_message(self, ref: str) -> UcsMessage | None:
        chat_id, _, message_id = ref.partition(":")
        if chat_id != str(self._chat_id):  # например, карточка осталась от mock
            return None
        await self._c.wait_connected()
        raw = await self._fetch(int(message_id))
        return parse_message(raw) if raw else None

    async def click(self, message: UcsMessage, button: Button, *, expect: str | None = None) -> UcsMessage | None:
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
        reply = await self._next_reply(clicked=message, expect=expect)
        if reply is None and not answered:
            raise UcsError(f"бот UCS не отреагировал на кнопку «{button.text}»")
        return reply

    async def send_text(self, text: str, *, expect: str) -> tuple[str, UcsMessage | None]:
        self._drain()
        sent_id = await self._send_message(text)
        try:
            reply = await self._next_reply(after_id=sent_id, expect=expect)
        except UcsError:  # текст уже ушёл: сбой чтения ответа нельзя выдать за неудачную отправку
            log.exception("reply to sent text was not read")
            reply = None
        return f"{self._chat_id}:{sent_id}", reply
