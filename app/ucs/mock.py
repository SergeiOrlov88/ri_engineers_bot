"""Имитация бота UCS для разработки и автотестов.

Поведение управляется номером инцидента:
  содержит 404 или BAD   → бот отвечает без карточки/меню (неверный номер)
  содержит NOHELP        → карточка без кнопки «Запросить Помощь»
  содержит NOUNI         → после «Запросить Помощь» нет кнопки Unirest
  содержит FAILSEND      → отправка комментария падает (техническая ошибка)
  содержит SLOW          → каждое действие с задержкой 2 с
  иначе                  → штатный сценарий
"""
import asyncio
import itertools

from .base import Button, UcsAdapter, UcsError, UcsMessage

CARD_BUTTONS = [
    "Сформировать Акт ВР",
    "Сформировать акт неисправности",
    "(NEW) Сформировать Акт ВР",
    "(NEW) Сформировать акт неисправности",
    "Запросить Помощь",
]


class MockUcsAdapter(UcsAdapter):
    name = "mock"

    def __init__(self) -> None:
        self._ids = itertools.count(1000)
        self.messages: dict[str, UcsMessage] = {}
        self.sent_texts: list[str] = []
        self.clicks: list[tuple[str, str]] = []
        self._current_incident = ""

    def _msg(self, text: str, buttons: list[str]) -> UcsMessage:
        m = UcsMessage(ref=f"mock:{next(self._ids)}", text=text, buttons=[Button(b, b.encode()) for b in buttons])
        self.messages[m.ref] = m
        return m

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

    async def click(self, message: UcsMessage, button: Button, *, wait_reply: bool = True) -> UcsMessage | None:
        self.clicks.append((message.ref, button.text))
        await self._delay()
        if button.text == "Запросить Помощь":
            buttons = ["IRB"] if "NOUNI" in self._current_incident else ["Unirest", "IRB"]
            return self._msg("Выберите команду", buttons)
        if button.text == "Unirest":
            return self._msg("С чем помочь? Опишите проблему.", []) if wait_reply else None
        return self._msg(f"Нажата кнопка {button.text}", [])

    async def send_text(self, text: str) -> str:
        await self._delay()
        if "FAILSEND" in self._current_incident:
            raise UcsError("mock: отправка в UCS не удалась")
        self.sent_texts.append(text)
        return f"mock:{next(self._ids)}"
