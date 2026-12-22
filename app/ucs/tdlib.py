"""Заготовка TDLib-адаптера. Реальный вход в Telegram НЕ выполняется до получения
корпоративного аккаунта, api_id/api_hash и согласования с заказчиком (см. 04_Риски_и_безопасность.md).

План реализации:
  * клиент — TDLib (официальная библиотека) через Python-обвязку; база сессии в томе tdlib-data
    с ключом шифрования из секрета (database_encryption_key), не в образе и не в репозитории;
  * первичный вход (номер, код, пароль 2FA) — отдельной интерактивной командой администратора
    `python -m app.tdlib_login`, ничего из этого не логируется;
  * send_incident: sendMessage в чат UCS_BOT_USERNAME, ждать updateNewMessage от бота (таймаут);
  * click: getCallbackQueryAnswer(chat_id, message_id, callbackQueryPayloadData(button.data)),
    затем ждать новое/отредактированное сообщение бота (updateMessageContent тоже!);
  * send_text: sendMessage, успех — updateMessageSendSucceeded.
"""
from .base import Button, UcsAdapter, UcsMessage


class TdlibUcsAdapter(UcsAdapter):
    name = "tdlib"

    async def start(self) -> None:
        raise NotImplementedError(
            "TDLib-адаптер ещё не реализован: нет корпоративного аккаунта. Используйте UCS_ADAPTER=mock."
        )

    async def send_incident(self, incident_no: str) -> UcsMessage | None:
        raise NotImplementedError

    async def get_message(self, ref: str) -> UcsMessage | None:
        raise NotImplementedError

    async def click(self, message: UcsMessage, button: Button, *, wait_reply: bool = True) -> UcsMessage | None:
        raise NotImplementedError

    async def send_text(self, text: str) -> str:
        raise NotImplementedError
