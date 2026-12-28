"""Ручной вход сервисного аккаунта в TDLib. Запускает администратор на сервере, worker должен быть остановлен:

    sudo docker compose stop worker
    sudo docker compose run --rm worker python -m app.tdlib_login            # вход или проверка сессии
    sudo docker compose run --rm worker python -m app.tdlib_login --logout   # отозвать сессию

Боту UCS ничего не отправляется. Номер, код и пароль не выводятся и не логируются.
"""
import argparse
import asyncio
from getpass import getpass

from .config import get_settings
from .ucs.base import UcsError
from .ucs.tdclient import TdClient, TdError, check_settings, resolve_ucs_chat, verify_account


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
            if e.code != 400:  # 429 и прочее: повторять нельзя
                raise
            print(f"Не принято: {e.message}")
            continue
        state = (await client.wait_auth(leaving=state))["@type"]


async def main(logout: bool) -> None:
    settings = get_settings()
    check_settings(settings)
    client = TdClient(settings)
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
