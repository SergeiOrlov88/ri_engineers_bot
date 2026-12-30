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

    def contains(self, text: str) -> bool:
        return " ".join(text.split()).casefold() in " ".join(self.text.split()).casefold()


@dataclass
class UcsIncoming(UcsMessage):
    """Входящее сообщение из истории чата с UCS."""
    message_id: int = 0
    date: int = 0
    content_type: str = "messageText"
    consumed: bool = False  # уже использовано активным диалогом как ответ на его шаг

    @property
    def has_buttons(self) -> bool:
        return bool(self.buttons)


class UcsError(Exception):
    """Техническая ошибка транспорта (сеть, Telegram, таймаут). Действие гарантированно не выполнено."""


class UcsUnknownResult(UcsError):
    """Действие могло выполниться, подтверждения нет. Повторять нельзя: возможен дубль."""


class UcsAdapter(ABC):
    name = "base"
    fatal_error: str | None = None  # адаптер больше не сможет работать, worker должен завершиться

    incoming_hint = True  # могли появиться новые сообщения: историю стоит прочитать, не дожидаясь срока

    @property
    @abstractmethod
    def chat_key(self) -> str:
        """Идентификатор чата с UCS: левая часть ref."""

    @abstractmethod
    async def last_message_id(self) -> int:
        """id последнего сообщения чата (0 — чат пуст)."""

    @abstractmethod
    async def fetch_incoming(self, after_id: int) -> list[UcsIncoming]:
        """Все входящие сообщения с id больше after_id. Неполный результат не возвращать: только исключение."""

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
    async def click(self, message: UcsMessage, button: Button, *, expect: str | None = None) -> UcsMessage | None:
        """Нажать inline-кнопку; вернуть ответ бота UCS (новое сообщение или правку) либо None.
        expect: текст, которого ждём; если его так и нет, вернуть последний иной ответ."""

    @abstractmethod
    async def send_text(self, text: str, *, expect: str) -> tuple[str, UcsMessage | None]:
        """Отправить текст; вернуть ref отправленного и ответ бота (см. expect в click).
        Исключение означает, что текст не отправлен (или UcsUnknownResult); отсутствие ответа — не исключение."""
