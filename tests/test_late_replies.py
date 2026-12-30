"""Поздние ответы UCS: сопоставление, очередь уведомлений, рестарт, ошибки доставки (mock UCS)."""
import asyncio
import os
import signal
from datetime import timedelta
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiohttp import ClientConnectorError, ServerDisconnectedError
from sqlalchemy import func, select, update

from app import bot, inbox, service, worker
from app.config import get_settings
from app.db import Session
from app.inbox import DeliveryError
from app.models import HelpRequest, Job, Notification, UcsMessageRow
from app.notify import MemoryNotifier, classify
from app.service import UserError
from app.ucs.base import UcsError
from app.ucs.late import strip_task_line, task_numbers
from app.ucs.mock import MockUcsAdapter

from .test_help_flow import comment, drain, engineer, help_, lookup, state

ADMIN = 900


@pytest.fixture(autouse=True)
def admin(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_telegram_ids", [ADMIN])


def late(number, who="Пётр <b>Петров</b> (@petr_p)"):
    return f"Задача: #{number}\n\nБудет помогать: {who}"


async def request(ucs, eng, number):
    hr = await lookup(eng, number)
    await drain(ucs)
    await help_(eng, hr)
    await comment(eng, "проблема")
    await drain(ucs)
    return hr


async def pump(ucs, notifier=None):
    """Один проход worker'а: приём и доставка."""
    n = notifier or MemoryNotifier()
    await inbox.collect(ucs)
    while await inbox.deliver_due(n.deliver):
        pass
    return [(x.telegram_id, x.text) for x in n.sent]


async def rows(model):
    async with Session() as s:
        return (await s.execute(select(model).order_by(model.id))).scalars().all()


async def test_reply_reaches_author_once():
    ucs, a = MockUcsAdapter(), await engineer(1)
    hr = await request(ucs, a, "212766")
    assert await pump(ucs) == []  # поздний ответ не пришёл — это не ошибка
    assert await state(hr) == "done"
    ucs.push(late("212766"))
    assert await pump(ucs) == [(1, "Ответ UCS по заявке #212766:\nБудет помогать: Пётр <b>Петров</b> (@petr_p)")]
    assert await pump(ucs) == []
    (msg,), (n,) = await rows(UcsMessageRow), await rows(Notification)
    assert (msg.status, msg.scenario_id, n.status, n.bot_message_id, n.attempts) == ("matched", hr.id, "sent", 1, 1)


async def test_two_engineers_reverse_order():
    ucs, a, b = MockUcsAdapter(), await engineer(1), await engineer(2)
    await request(ucs, a, "111")
    await request(ucs, b, "222")
    ucs.push(late("222", "Б"))
    ucs.push(late("111", "А"))
    assert await pump(ucs) == [(2, "Ответ UCS по заявке #222:\nБудет помогать: Б"),
                               (1, "Ответ UCS по заявке #111:\nБудет помогать: А")]


async def test_same_engineer_twice_is_unambiguous():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    second = await request(ucs, a, "#111")
    ucs.push(late("111"))
    assert [t for t, _ in await pump(ucs)] == [1]
    assert (await rows(UcsMessageRow))[0].scenario_id == second.id


@pytest.mark.parametrize("text,reason", [
    (late("111"), "несколько инженеров"),
    (late("999"), "нет отправленных запросов"),
    ("Специалист выехал", "номер заявки не распознан"),
    ("Задача: #111\nЗадача: #222", "несколько номеров"),
])
async def test_doubtful_goes_only_to_admin(text, reason):
    ucs, a, b = MockUcsAdapter(), await engineer(1), await engineer(2)
    await request(ucs, a, "111")
    await request(ucs, b, "111")
    ucs.push(text)
    (to, alert), = await pump(ucs)
    assert to == ADMIN and reason in alert and "/assign 1 " in alert and text in alert
    assert (await rows(UcsMessageRow))[0].status == "unresolved"


async def test_reply_older_than_comment_does_not_match():
    ucs, a, b = MockUcsAdapter(), await engineer(1), await engineer(2)
    await request(ucs, a, "111")
    ucs.push(late("111"))
    await request(ucs, b, "111")  # B спросил уже после ответа — ответ не ему
    assert [t for t, _ in await pump(ucs)] == [1]


async def test_lookup_without_comment_is_not_a_request():
    ucs, a, b = MockUcsAdapter(), await engineer(1), await engineer(2)
    await request(ucs, a, "111")
    await lookup(b, "111")
    await drain(ucs)
    ucs.push(late("111"))
    assert [t for t, _ in await pump(ucs)] == [1]


async def test_unconfirmed_request_still_gets_reply():
    ucs, a = MockUcsAdapter(), await engineer(1)
    hr = await request(ucs, a, "7-NOCONFIRM")
    assert await state(hr) == "failed"
    ucs.push(late("7-NOCONFIRM"))
    assert [t for t, _ in await pump(ucs)] == [1]


async def test_dialog_steps_are_not_forwarded():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    ucs.push("С чем помочь?")
    ucs.push("Отправил запрос выбранной команде\nОжидайте ответа от инженера")
    ucs.push("Действие отменено")
    ucs.push("Не найдено", consumed=True)
    ucs.push("111 карточка", buttons=[object()])
    assert await pump(ucs) == [] and await rows(UcsMessageRow) == []


async def test_restart_and_connection_loss():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    await pump(ucs)

    async def offline(after_id):
        raise UcsError("нет соединения")

    ucs.push(late("111", "во время обрыва"))
    online, ucs.fetch_incoming = ucs.fetch_incoming, offline
    assert not await worker.receive_late_replies(ucs)
    ucs.fetch_incoming = online
    await inbox.collect(ucs)  # принято, но worker упал до доставки
    await inbox.recover_deliveries()
    assert len(await pump(ucs)) == 1
    # потерян курсор: то же сообщение прочитано заново
    async with Session.begin() as s:
        await inbox._set_cursor(s, "mock", 0)
    assert await pump(ucs) == [] and len(await rows(Notification)) == 1


async def test_crash_during_send_is_unknown_and_not_repeated():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    ucs.push(late("111"))
    await inbox.collect(ucs)
    async with Session.begin() as s:
        await s.execute(update(Notification).values(status="sending"))
    await inbox.recover_deliveries()
    (to, alert), = await pump(ucs)
    assert to == ADMIN and "возможен дубль" in alert and "/resend 1" in alert
    async with Session.begin() as s:
        await inbox.resend(s, 1, actor="test")
    assert [t for t, _ in await pump(ucs)] == [1]


async def fail_with(kind, **kw):
    async def send(tg, text):
        if tg != ADMIN:
            raise DeliveryError(kind, "причина", **kw)
        return 1
    while await inbox.deliver_due(send):
        pass


@pytest.mark.parametrize("kind,status", [("failed", "failed"), ("unknown", "unknown"), ("retry", "queued")])
async def test_delivery_errors(kind, status):
    ucs, a, _ = MockUcsAdapter(), await engineer(1), await engineer(2)
    hr = await request(ucs, a, "111")
    ucs.push(late("111"))
    await inbox.collect(ucs)
    await fail_with(kind)
    n = (await rows(Notification))[0]
    assert (n.status, n.error, n.telegram_id) == (status, "причина", 1)
    assert await state(hr) == "done"  # исходный запрос от доставки ответа не зависит
    if kind == "retry":
        assert await pump(ucs) == []  # срок повтора ещё не наступил
        async with Session.begin() as s:
            await s.execute(update(Notification).values(next_attempt_at=func.now() - timedelta(seconds=1)))
        assert [t for t, _ in await pump(ucs)] == [1]
    else:
        assert [x.telegram_id for x in await rows(Notification)] == [1, ADMIN]


async def test_disabled_engineer_gets_nothing():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    async with Session.begin() as s:
        await service.set_engineer_status(s, 1, "blocked", actor="test")
    ucs.push(late("111"))
    (to, alert), = await pump(ucs)
    assert to == ADMIN and "доступ инженера отключён" in alert


async def test_first_run_starts_from_earliest_comment():
    ucs, a = MockUcsAdapter(), await engineer(1)
    ucs.push("давняя переписка")
    await request(ucs, a, "111")
    ucs.push(late("111"))
    assert [t for t, _ in await pump(ucs)] == [1]


async def test_first_run_without_requests_skips_old_history():
    ucs = MockUcsAdapter()
    ucs.push("давняя переписка")
    assert await pump(ucs) == []


async def test_long_reply_is_split_completely():
    ucs, a = MockUcsAdapter(), await engineer(1)
    await request(ucs, a, "111")
    ucs.push("Задача: #111\n" + "я" * 5000)
    parts = await pump(ucs)
    assert len(parts) == 3 and "".join(t for _, t in parts).count("я") == 5000 + 1  # +1 из «заявке»


async def test_admin_commands():
    ucs, _ = MockUcsAdapter(), await engineer(1)
    ucs.push("x")
    await pump(ucs)
    ucs.push("Специалист выехал")
    ucs.push("ещё одно")
    await pump(ucs)
    answers = []

    async def run(name, args, user=ADMIN):
        async def answer(text):
            answers.append(text)
        await bot.cmd_inbox(SimpleNamespace(from_user=SimpleNamespace(id=user), answer=answer),
                            SimpleNamespace(command=name, args=args))
        return answers[-1] if answers else None

    assert await run("assign", "1 1", user=1) is None  # не администратор
    assert "Использование" in await run("assign", "²")
    assert "Инженер не найден" in await run("assign", "1 12345")
    assert "очередь" in await run("assign", "1 1")
    assert "уже разобрано" in await run("assign", "1 1")
    assert await run("dismiss", "2") == "Закрыто."
    assert "Уведомление не найдено" in await run("resend", "777")
    assert await pump(ucs) == [(1, "Ответ UCS (номер заявки в сообщении не указан):\nСпециалист выехал")]


async def test_interrupted_comment_counts_as_possible_request():
    ucs, a, b = MockUcsAdapter(), await engineer(1), await engineer(2)
    await request(ucs, a, "111")
    hr = await request(ucs, b, "111")
    async with Session.begin() as s:
        await s.execute(update(Job).where(Job.scenario_id == hr.id, Job.type == "send_comment")
                        .values(status="failed", result={"outcome": "interrupted", "retryable": False}))
        await s.execute(update(HelpRequest).where(HelpRequest.id == hr.id).values(state="failed"))
    ucs.push(late("111"))
    assert [t for t, _ in await pump(ucs)] == [ADMIN]


def test_classify_bot_api_errors():
    def net(original):
        e = TelegramNetworkError(method=None, message="x")
        e.original = original
        return e

    refused = ClientConnectorError(SimpleNamespace(ssl=None, host="h", port=1), OSError(1, "x"))
    assert classify(net(refused)).kind == "retry"
    assert classify(net(ServerDisconnectedError())).kind == "unknown"
    assert classify(net(TimeoutError())).kind == "unknown"
    assert classify(TelegramServerError(method=None, message="Bad Gateway")).kind == "unknown"
    assert classify(TelegramForbiddenError(method=None, message="bot was blocked")).kind == "failed"
    flood = classify(TelegramRetryAfter(method=None, message="x", retry_after=7))
    assert (flood.kind, flood.retry_after) == ("retry", 8)


def test_task_number_parsing():
    assert task_numbers("Задача: #212766\n\nБудет помогать: X") == ["212766"]
    assert task_numbers("задача : 5 \r\nтекст".replace("\r", "")) == ["5"]
    assert task_numbers("В тексте Задача: #1 не в начале строки") == []
    assert task_numbers("Задача: #1 срочная") == []
    assert strip_task_line("Задача: #1\n\nТекст") == "Текст"
    assert strip_task_line("Задача: #1") == "Задача: #1"


async def test_assign_unknown_message():
    async with Session.begin() as s:
        with pytest.raises(UserError):
            await inbox.assign(s, 5, 1, actor="t")


async def test_whole_worker_loop(monkeypatch):
    """Настоящий цикл worker'а: запрос, поздний ответ, доставка, остановка по SIGTERM."""
    ucs, a, notifier = MockUcsAdapter(), await engineer(1), MemoryNotifier()
    monkeypatch.setattr(worker, "make_adapter", lambda name: ucs)
    monkeypatch.setattr(get_settings(), "worker_poll_seconds", 0.02)
    task = asyncio.create_task(worker.run(notifier))

    async def until(check):
        async with asyncio.timeout(10):
            while not await check():
                await asyncio.sleep(0.02)

    async def is_state(hr, value):
        return await state(hr) == value

    async def delivered():
        return any("Ответ UCS" in n.text for n in notifier.sent)

    hr = await lookup(a, "111")
    await until(lambda: is_state(hr, "ready"))
    await help_(a, hr)
    await comment(a, "проблема")
    await until(lambda: is_state(hr, "done"))
    ucs.push(late("111"))
    await until(delivered)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)
    assert [n.telegram_id for n in notifier.sent if "Ответ UCS" in n.text] == [1]
