"""Транспорт до бота UCS. Сценарная логика живёт в app/scenario.py и от транспорта не зависит:
mock и TDLib реализуют один и тот же интерфейс."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Button:
    text: str
    data: bytes | None = None


@dataclass
class UcsMessage:
    ref: str  # "<chat_id>:<message_id>" — достаточно, чтобы потом нажать кнопку этого сообщения
    text: str
    buttons: list[Button] = field(default_factory=list)


class UcsError(Exception):
    """Техническая ошибка транспорта (сеть, Telegram, таймаут). Действие гарантированно не выполнено."""


class UcsUnknownResult(UcsError):
    """Действие могло выполниться, подтверждения нет. Повторять нельзя: возможен дубль."""


class UcsAdapter(ABC):
    name = "base"
    fatal_error: str | None = None  # адаптер больше не сможет работать, worker должен завершиться

    async def start(self) -> None:  # noqa: B027
        pass

    async def stop(self) -> None:  # noqa: B027
        pass

    @abstractmethod
    async def send_incident(self, incident_no: str) -> UcsMessage | None:
        """Отправить номер инцидента и дождаться ответа бота UCS (None — ответа нет)."""

    @abstractmethod
    async def get_message(self, ref: str) -> UcsMessage | None:
        """Перечитать сообщение (актуальные кнопки)."""

    @abstractmethod
    async def click(self, message: UcsMessage, button: Button, *, wait_reply: bool = True) -> UcsMessage | None:
        """Нажать inline-кнопку; вернуть следующее сообщение бота UCS или None.
        wait_reply=False: ответ не обязателен, адаптер может лишь коротко его подождать."""

    @abstractmethod
    async def send_text(self, text: str) -> str:
        """Отправить текст в диалог с UCS; вернуть ref отправленного сообщения."""
