"""Ручной вход сервисного аккаунта в TDLib. Запускается на сервере через scripts/tdlib-login.sh
(он останавливает worker и отключает журнал контейнера); --logout отзывает сессию.

Боту UCS ничего не отправляется. Номер, код и пароль не выводятся и не логируются.
"""
import argparse
import asyncio
import sys
from getpass import getpass

from .config import get_settings
from .ucs.base import UcsError
from .ucs.tdclient import TdClient, TdError, check_settings, resolve_ucs_chat, verify_account

RETRYABLE = ("PHONE_NUMBER_INVALID", "PHONE_CODE_INVALID", "PHONE_CODE_EMPTY", "PASSWORD_HASH_INVALID")


async def _ask(prompt: str) -> str:
    return (await asyncio.to_thread(getpass, prompt + " (ввод не отображается): ")).strip()


async def _authorize(client: TdClient) -> None:
    state = (await client.wait_auth())["@type"]
    while state != "authorizationStateReady":
        if state == "authorizationStateWaitPhoneNumber":
            query = {"@type": "setAuthenticationPhoneNumber", "phone_number": await _ask("Номер телефона, +7…")}
        elif state == "authorizationStateWaitCode":
            query = {"@type": "checkAuthenticationCode", "code": await _ask("Код из Telegram")}
        elif state == "authorizationStateWaitPassword":
            query = {"@type": "checkAuthenticationPassword", "password": await _ask("Пароль 2FA")}
        else:
            raise UcsError(f"Вход остановлен, состояние {state} не поддерживается: завершите настройку "
                           "аккаунта в обычном приложении Telegram")
        try:
            await client.request(query, timeout=60)
        except TdError as e:
            # Повторяем только опечатки ввода; лимиты, неверный api_id и прочее останавливают вход
            if e.message not in RETRYABLE:
                raise
            print(f"Не принято: {e.message}")
            continue
        state = (await client.wait_auth(leaving=state))["@type"]


async def main(logout: bool) -> None:
    if not logout and not sys.stdin.isatty():
        raise UcsError("нужен интерактивный терминал: без него ввод был бы виден на экране")
    settings = get_settings()
    check_settings(settings)
    client = TdClient(settings, native_log=False)
    await client.start()
    try:
        if logout:
            if (await client.wait_auth())["@type"] != "authorizationStateReady":
                print("Активной сессии нет.")
                return
            await client.request({"@type": "logOut"})
            print("Сессия отозвана.")
            return
        await _authorize(client)
        try:
            await verify_account(client, settings)
        except UcsError:
            await client.request({"@type": "logOut"})
            print("Вошли не тем аккаунтом, сессия сразу отозвана.")
            raise
        if not (await client.request({"@type": "getPasswordState"}))["has_password"]:
            print("Внимание: у аккаунта не включён пароль 2FA. Включите его в приложении Telegram.")
        await resolve_ucs_chat(client, settings)
        print(f"Готово: сервисный аккаунт авторизован, бот @{settings.ucs_bot_username.lstrip('@')} найден.")
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--logout", action="store_true", help="отозвать сессию")
    try:
        asyncio.run(main(parser.parse_args().logout))
    except UcsError as e:
        raise SystemExit(f"Ошибка: {e}") from None
