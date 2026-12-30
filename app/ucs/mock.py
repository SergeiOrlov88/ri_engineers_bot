"""Имитация бота UCS для разработки и автотестов.

Поведение управляется номером инцидента:
  содержит 404 или BAD   → бот отвечает без карточки/меню (неверный номер)
  содержит NOHELP        → карточка без кнопки «Запросить Помощь»
  содержит NOUNI         → после «Запросить Помощь» нет кнопки Unirest
  содержит NOPROMPT      → после Unirest нет вопроса «С чем помочь?»
  содержит NOCONFIRM     → комментарий отправлен, но UCS не подтвердил
  содержит FAILSEND      → отправка комментария падает (техническая ошибка)
  содержит SLOW          → каждое действие с задержкой 2 с
  иначе                  → штатный сценарий
"""
import asyncio
import itertools

from .base import Button, UcsAdapter, UcsError, UcsIncoming, UcsMessage

CARD_BUTTONS = [
    "Сформировать Акт ВР",
    "Сформировать акт неисправности",
    "(NEW) Сформировать Акт ВР",
    "(NEW) Сформировать акт неисправности",
    "Запросить Помощь",
]


class MockUcsAdapter(UcsAdapter):
    name = "mock"
    chat_key = "mock"

    def __init__(self) -> None:
        self._ids = itertools.count(1000)
        self.messages: dict[str, UcsMessage] = {}
        self.sent_texts: list[str] = []
        self.clicks: list[tuple[str, str]] = []
        self._current_incident = ""
        self.incoming: list[UcsIncoming] = []

    def _msg(self, text: str, buttons: list[str]) -> UcsMessage:
        m = UcsMessage(ref=f"mock:{next(self._ids)}", text=text, buttons=[Button(b, b.encode()) for b in buttons])
        self.messages[m.ref] = m
        return m

    def push(self, text: str, **kw) -> UcsIncoming:
        """Сообщение UCS вне диалога (для тестов поздних ответов)."""
        n = next(self._ids)
        self.incoming.append(UcsIncoming(f"mock:{n}", text, message_id=n, date=1_800_000_000, **kw))
        self.incoming_hint = True
        return self.incoming[-1]

    async def last_message_id(self) -> int:
        return max((m.message_id for m in self.incoming), default=0)

    async def fetch_incoming(self, after_id: int) -> list[UcsIncoming]:
        return [m for m in self.incoming if m.message_id > after_id]

    async def _delay(self) -> None:
        if "SLOW" in self._current_incident:
            await asyncio.sleep(2)

    async def send_incident(self, incident_no: str) -> UcsMessage | None:
        self._current_incident = incident_no.upper()
        self.sent_texts.append(incident_no)
        await self._delay()
        if "404" in self._current_incident or "BAD" in self._current_incident:
            return self._msg("Инцидент не найден", [])
        buttons = [b for b in CARD_BUTTONS if not ("NOHELP" in self._current_incident and b == "Запросить Помощь")]
        return self._msg(
            f"Инцидент {incident_no}\nСтатус: В работе\nSD: SD-{abs(hash(incident_no)) % 10**6}\n"
            f"Описание: тестовый инцидент mock UCS",
            buttons,
        )

    async def get_message(self, ref: str) -> UcsMessage | None:
        return self.messages.get(ref)

    async def click(self, message: UcsMessage, button: Button, *, expect: str | None = None) -> UcsMessage | None:
        self.clicks.append((message.ref, button.text))
        await self._delay()
        if button.text == "Запросить Помощь":
            buttons = ["IRB"] if "NOUNI" in self._current_incident else ["Unirest", "IRB"]
            return self._msg("Выберите команду", buttons)
        if button.text == "Unirest":
            return None if "NOPROMPT" in self._current_incident else self._msg("С чем помочь?", [])
        return self._msg(f"Нажата кнопка {button.text}", [])

    async def send_text(self, text: str, *, expect: str) -> tuple[str, UcsMessage | None]:
        await self._delay()
        if text == "/cancel":
            self.sent_texts.append(text)
            return f"mock:{next(self._ids)}", self._msg("Действие отменено", [])
        if "FAILSEND" in self._current_incident:
            raise UcsError("mock: отправка в UCS не удалась")
        self.sent_texts.append(text)
        ref = f"mock:{next(self._ids)}"
        if "NOCONFIRM" in self._current_incident:
            return ref, None
        return ref, self._msg("Отправил запрос выбранной команде\nОжидайте ответа от инженера", [])
