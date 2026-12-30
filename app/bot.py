"""Наш Telegram-бот для инженеров (Bot API, long polling). Запуск: python -m app.bot

Бот только принимает ввод и ставит задания; с UCS он не общается.
Состояние диалога хранится в БД (help_requests), поэтому переживает рестарт.
"""
import asyncio
import logging
import uuid

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, CallbackQuery, Message

from . import inbox, service
from .config import get_settings
from .db import Session
from .logging_setup import setup_logging
from .service import UserError

log = logging.getLogger("bot")
router = Router()

TEXT_ASK_NUMBER = "Введите номер инцидента."
TEXT_ASK_COMMENT = "С чем помочь? Опишите проблему."


def _full_name(u) -> str:
    return " ".join(x for x in (u.first_name, u.last_name) if x)


async def _notify_admins(bot: Bot, text: str) -> None:
    for admin in get_settings().admin_telegram_ids:
        try:
            await bot.send_message(admin, text)
        except Exception:
            log.exception("admin notify failed")


def _who(u) -> str:
    return f"{_full_name(u)} @{u.username or '-'} (id {u.id})"


async def _register(s, u) -> tuple[service.Engineer, bool]:
    return await service.register_engineer(s, u.id, u.username, _full_name(u),
                                           auto_activate=get_settings().open_access)


async def _active_engineer(s, msg_from, reply, bot: Bot | None = None) -> service.Engineer | None:
    if get_settings().open_access:
        # открытый доступ: регистрируем при первом же действии, /start не обязателен
        eng, created = await _register(s, msg_from)
        if created and bot is not None:
            await _notify_admins(bot, f"Новый пользователь: {_who(msg_from)}\nЗаблокировать: /block {msg_from.id}")
    else:
        eng = await service.get_engineer(s, msg_from.id)
    if eng is None or eng.status == "pending":
        await reply("Доступ ещё не подтверждён. Отправьте /start и дождитесь одобрения администратора.")
        return None
    if eng.status != "active":
        await reply("Доступ отключён.")
        return None
    return eng


@router.message(CommandStart())
async def cmd_start(m: Message, bot: Bot):
    async with Session.begin() as s:
        eng, created = await _register(s, m.from_user)
        status = eng.status
    if created:
        if status == "active":
            await _notify_admins(bot, f"Новый пользователь: {_who(m.from_user)}\nЗаблокировать: /block {m.from_user.id}")
        else:
            await _notify_admins(bot, f"Новая заявка на доступ: {_who(m.from_user)}\nОдобрить: /approve {m.from_user.id}")
    if status == "active":
        await m.answer(get_settings().mark_mode(f"Здравствуйте! {TEXT_ASK_NUMBER}"))
    elif status == "blocked":
        await m.answer("Доступ отключён.")
    else:
        await m.answer("Заявка на доступ отправлена администратору. Вы получите сообщение после одобрения.")


@router.message(Command("approve", "block"))
async def cmd_approve(m: Message, command: CommandObject, bot: Bot):
    if m.from_user.id not in get_settings().admin_telegram_ids:
        return
    if not command.args or not command.args.strip().isdigit():
        await m.answer(f"Использование: /{command.command} <telegram_id>")
        return
    tg = int(command.args.strip())
    new = "active" if command.command == "approve" else "blocked"
    async with Session.begin() as s:
        eng = await service.set_engineer_status(s, tg, new, actor=f"tg:{m.from_user.id}")
    if not eng:
        await m.answer("Инженер не найден (он должен сначала нажать /start).")
        return
    await m.answer(f"Готово: {tg} → {new}")
    if new == "active":
        try:
            await bot.send_message(tg, get_settings().mark_mode(f"Доступ подтверждён. {TEXT_ASK_NUMBER}"))
        except Exception:
            log.exception("engineer notify failed")


@router.message(Command("assign", "dismiss", "resend"))
async def cmd_inbox(m: Message, command: CommandObject):
    """Разбор ответов UCS, которые нельзя было доставить автоматически."""
    if m.from_user.id not in get_settings().admin_telegram_ids:
        return
    args = (command.args or "").split()
    usage = {"assign": "<№ сообщения> <telegram_id>", "dismiss": "<№ сообщения>", "resend": "<№ уведомления>"}
    # isascii: isdigit пропускает «²» и другие цифры; 18 знаков заведомо помещаются в bigint
    if len(args) != (2 if command.command == "assign" else 1) or not all(
            a.isascii() and a.isdigit() and len(a) <= 18 for a in args):
        await m.answer(f"Использование: /{command.command} {usage[command.command]}")
        return
    action = {"assign": inbox.assign, "dismiss": inbox.dismiss, "resend": inbox.resend}[command.command]
    try:
        async with Session.begin() as s:
            await action(s, *map(int, args), actor=f"tg:{m.from_user.id}")
    except UserError as e:
        await m.answer(str(e))
        return
    await m.answer("Закрыто." if command.command == "dismiss" else "Поставлено в очередь на отправку.")


@router.message(Command("cancel"))
async def cmd_cancel(m: Message):
    async with Session.begin() as s:
        eng = await _active_engineer(s, m.from_user, m.answer)
        if not eng:
            return
        hr = await service.cancel_open(s, eng)
    await m.answer(f"Отменено (инцидент {hr.incident_no}). {TEXT_ASK_NUMBER}" if hr else "Нечего отменять.")


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(get_settings().mark_mode(
        "Отправьте номер инцидента — бот найдёт карточку в UCS и предложит «Запросить помощь».\n"
        "/cancel — отменить текущий запрос."))


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message, bot: Bot):
    try:
        async with Session.begin() as s:
            eng = await _active_engineer(s, m.from_user, m.answer, bot)
            if not eng:
                return
            res = await service.submit_comment(s, eng, m.text)
            if res is not None:
                answer = "Передаю комментарий в UCS…"
            else:
                _, new = await service.start_lookup(s, eng, m.text, update_key=f"{m.chat.id}:{m.message_id}")
                answer = f"Ищу инцидент {m.text.strip()} в UCS…" if new else None
    except UserError as e:
        await m.answer(str(e))
        return
    if answer:
        await m.answer(get_settings().mark_mode(answer))


@router.callback_query(F.data.startswith("help:"))
async def on_help(c: CallbackQuery):
    try:
        scenario_id = uuid.UUID(c.data.split(":", 1)[1])
        async with Session.begin() as s:
            eng = await _active_engineer(s, c.from_user, c.message.answer)
            if not eng:
                await c.answer()
                return
            await service.start_help(s, eng, scenario_id)
    except (UserError, ValueError) as e:
        await c.answer(str(e) if isinstance(e, UserError) else "Некорректная кнопка", show_alert=True)
        return
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    # По ТЗ показываем подсказку сразу, не дожидаясь ответа UCS
    await c.message.answer(get_settings().mark_mode(TEXT_ASK_COMMENT))


@router.callback_query(F.data.startswith("retry:"))
async def on_retry(c: CallbackQuery):
    try:
        job_id = int(c.data.split(":", 1)[1])
        async with Session.begin() as s:
            eng = await _active_engineer(s, c.from_user, c.message.answer)
            if not eng:
                await c.answer()
                return
            await service.retry_comment(s, eng, job_id)
    except (UserError, ValueError) as e:
        await c.answer(str(e) if isinstance(e, UserError) else "Некорректная кнопка", show_alert=True)
        return
    await c.answer("Повторяю отправку")
    await c.message.edit_reply_markup(reply_markup=None)


async def main() -> None:
    setup_logging()
    token = get_settings().telegram_bot_token
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN не задан")
    bot = Bot(token)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Начать"),
        BotCommand(command="cancel", description="Отменить текущий запрос"),
        BotCommand(command="help", description="Справка"),
    ])
    await bot.delete_webhook(drop_pending_updates=False)
    log.info("bot polling started")
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
