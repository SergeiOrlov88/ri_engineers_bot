"""Минимальный асинхронный клиент поверх JSON-интерфейса TDLib (пакет tdjson).

Только транспорт: запрос/ответ по @extra, раздача обновлений, состояние авторизации и соединения.
Ни параметры запросов, ни содержимое обновлений не логируются: там api_hash, коды входа и переписка.
td_receive общий на процесс, поэтому клиент в процессе должен быть один.
"""
import asyncio
import base64
import itertools
import json
import logging
import threading
from collections.abc import Callable

from ..config import Settings
from .base import UcsError, UcsUnknownResult

log = logging.getLogger("tdlib")

CLOSED_STATES = ("authorizationStateLoggingOut", "authorizationStateClosing", "authorizationStateClosed")


class TdError(UcsError):
    """TDLib вернул error: запрос отклонён."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"TDLib {code}: {message}")
        self.code, self.message = code, message


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def check_settings(s: Settings) -> None:
    missing = [name for name, value in (
        ("TDLIB_API_ID", s.tdlib_api_id), ("TDLIB_API_HASH", s.tdlib_api_hash),
        ("TDLIB_DB_KEY", s.tdlib_db_key), ("TDLIB_ACCOUNT_ID", s.tdlib_account_id),
        ("UCS_BOT_USERNAME", s.ucs_bot_username)) if not value]
    if missing:
        raise UcsError("Для TDLib не заполнено в .env: " + ", ".join(missing))


class TdClient:
    def __init__(self, settings: Settings, *, native_log: bool = True) -> None:
        self._s = settings
        self._native_log = native_log
        self._extra = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self._handlers: list[Callable[[dict], None]] = []
        self._changed = asyncio.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tasks: set[asyncio.Task] = set()
        self.auth: dict = {}
        self.connected = False
        self.params_error: UcsError | None = None

    def on_update(self, handler: Callable[[dict], None]) -> None:
        self._handlers.append(handler)

    async def start(self) -> None:
        import tdjson  # нативная библиотека нужна только в режиме tdlib

        self._td = tdjson
        self._loop = asyncio.get_running_loop()
        tdjson.td_execute(json.dumps({"@type": "setLogVerbosityLevel", "new_verbosity_level": 1}).encode())
        if not self._native_log:
            tdjson.td_execute(json.dumps({"@type": "setLogStream", "log_stream": {"@type": "logStreamEmpty"}}).encode())
        self._id = tdjson.td_create_client_id()
        self._thread = threading.Thread(target=self._receive, name="tdlib-receive", daemon=True)
        self._thread.start()
        self._send({"@type": "getOption", "name": "version"})  # клиент оживает с первым запросом

    def _receive(self) -> None:
        while not self._stop.is_set():
            raw = self._td.td_receive(1.0)
            if raw:
                try:
                    self._loop.call_soon_threadsafe(self._dispatch, json.loads(raw))
                except RuntimeError:  # цикл событий уже закрыт
                    return

    def _send(self, query: dict) -> None:
        self._td.td_send(self._id, json.dumps(query).encode())

    def _dispatch(self, obj: dict) -> None:
        extra = obj.pop("@extra", None)
        if extra is not None:
            fut = self._pending.pop(extra, None)
            if fut and not fut.done():
                if obj["@type"] == "error":
                    fut.set_exception(TdError(obj["code"], obj["message"]))
                else:
                    fut.set_result(obj)
            return
        kind = obj["@type"]
        if kind == "updateAuthorizationState":
            self.auth = obj["authorization_state"]
            log.info("auth state: %s", self.auth["@type"])
            if self.auth["@type"] == "authorizationStateWaitTdlibParameters":
                task = asyncio.ensure_future(self._set_parameters())
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            self._changed.set()
        elif kind == "updateConnectionState":
            self.connected = obj["state"]["@type"] == "connectionStateReady"
            self._changed.set()
        for handler in self._handlers:
            try:
                handler(obj)
            except Exception:
                log.exception("update handler failed: %s", kind)

    async def _set_parameters(self) -> None:
        s = self._s
        try:
            await self.request({
                "@type": "setTdlibParameters",
                "database_directory": f"{s.tdlib_data_dir}/db",
                "files_directory": f"{s.tdlib_data_dir}/files",
                "database_encryption_key": b64(s.tdlib_db_key.encode()),
                "use_file_database": False,
                "use_chat_info_database": True,
                # Без базы сообщений TDLib не досылает неотправленное после рестарта: автоповторов быть не должно
                "use_message_database": False,
                "use_secret_chats": False,
                "api_id": s.tdlib_api_id,
                "api_hash": s.tdlib_api_hash,
                "system_language_code": "ru",
                "device_model": "ri-userbot",
                "application_version": "1.0",
            })
        except UcsError as e:
            self.params_error = e
            self._changed.set()

    async def request(self, query: dict, timeout: float = 30) -> dict:
        """Ошибка TDLib → TdError (запрос отклонён); нет ответа вовремя → UcsUnknownResult."""
        extra = str(next(self._extra))
        fut = asyncio.get_running_loop().create_future()
        self._pending[extra] = fut
        self._send({**query, "@extra": extra})
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError as e:
            raise UcsUnknownResult(f"TDLib не ответил на {query['@type']} за {timeout:g} c") from e
        finally:
            self._pending.pop(extra, None)

    async def _wait(self, ready: Callable[[], bool], timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while not ready():
            if self.params_error:
                raise self.params_error
            self._changed.clear()
            left = deadline - asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(self._changed.wait(), max(left, 0))
            except TimeoutError:
                return ready()
        return True

    async def wait_auth(self, *, leaving: str | None = None, timeout: float = 30) -> dict:
        """Дождаться состояния, требующего решения (не инициализации и не `leaving`)."""
        skip = {None, "authorizationStateWaitTdlibParameters", leaving}
        if not await self._wait(lambda: self.auth.get("@type") not in skip, timeout):
            raise UcsError("TDLib: нет перехода состояния авторизации")
        return self.auth

    async def wait_connected(self, timeout: float = 15) -> None:
        if not await self._wait(lambda: self.connected, timeout):
            raise UcsError("нет соединения с Telegram")

    @property
    def closed(self) -> bool:
        return self.auth.get("@type") in CLOSED_STATES

    async def close(self) -> None:
        if self._thread is None:
            return
        try:
            if self.auth.get("@type") != "authorizationStateClosed":
                if not self.closed:
                    self._send({"@type": "close"})
                self.params_error = None
                await self._wait(lambda: self.auth.get("@type") == "authorizationStateClosed", 10)
        finally:
            self._stop.set()
            await asyncio.to_thread(self._thread.join, 3)
            self._thread = None


async def verify_account(client: TdClient, settings: Settings) -> dict:
    """Сессия должна принадлежать именно выделенному сервисному аккаунту, а не чьему-то личному."""
    me = await client.request({"@type": "getMe"})
    if me["id"] != settings.tdlib_account_id:
        raise UcsError("Сессия TDLib принадлежит не сервисному аккаунту из TDLIB_ACCOUNT_ID")
    return me


async def resolve_ucs_chat(client: TdClient, settings: Settings) -> int:
    chat = await client.request({"@type": "searchPublicChat", "username": settings.ucs_bot_username.lstrip("@")})
    if chat["type"]["@type"] != "chatTypePrivate":
        raise UcsError("UCS_BOT_USERNAME указывает не на бота")
    user = await client.request({"@type": "getUser", "user_id": chat["type"]["user_id"]})
    if user["type"]["@type"] != "userTypeBot":
        raise UcsError("UCS_BOT_USERNAME указывает не на бота")
    return chat["id"]
