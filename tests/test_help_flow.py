from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app import service, worker
from app.db import Session
from app.models import AccountLease, HelpRequest, Job, WorkflowEvent
from app.service import UserError
from app.ucs.base import UcsUnknownResult
from app.ucs.mock import MockUcsAdapter

_upd = iter(range(1, 10**9))


async def engineer(tg=111):
    async with Session.begin() as s:
        await service.register_engineer(s, tg, "eng", "Иван Инженеров")
        return await service.set_engineer_status(s, tg, "active", actor="test")


async def drain(ucs):
    notices = []
    while True:
        worked, n = await worker.process_one(ucs)
        notices += n
        if not worked:
            return notices


async def lookup(eng, number, key=None):
    async with Session.begin() as s:
        hr, _ = await service.start_lookup(s, eng, number, update_key=key or str(next(_upd)))
        return hr


async def help_(eng, hr):
    async with Session.begin() as s:
        return await service.start_help(s, eng, hr.id)


async def comment(eng, text):
    async with Session.begin() as s:
        return await service.submit_comment(s, eng, text)


async def state(hr) -> str:
    async with Session() as s:
        return (await s.get(HelpRequest, hr.id)).state


async def test_happy_path_and_audit():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC0012345")
    n = await drain(ucs)
    assert await state(hr) == "ready"
    assert n[0].buttons == [("Запросить помощь", f"help:{hr.id}")]
    assert "Статус" in n[0].text

    await help_(eng, hr)
    assert await state(hr) == "awaiting_comment"
    await comment(eng, "Не поднимается линк на порту 3")
    n = await drain(ucs)
    assert await state(hr) == "done"
    assert n[-1].text == worker.TEXT_SENT_MOCK.format(inc="INC0012345")  # mock не выдаёт себя за UCS
    assert ucs.sent_texts == ["INC0012345", "Не поднимается линк на порту 3\n\nИнженер: Иван Инженеров"]
    assert [c[1] for c in ucs.clicks] == ["Запросить Помощь", "Unirest"]  # IRB не нажимается

    async with Session() as s:
        kinds = (await s.execute(select(WorkflowEvent.kind).where(WorkflowEvent.scenario_id == hr.id)
                                 .order_by(WorkflowEvent.id))).scalars().all()
        assert {"incident_entered", "help_requested", "comment_entered"} <= set(kinds)
        assert kinds.count("job_succeeded") == 3
        assert await s.get(AccountLease, "ucs") is None  # аренда освобождена


async def test_invalid_number():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC404")
    n = await drain(ucs)
    assert await state(hr) == "invalid_number"
    assert n[0].text == worker.TEXT_INVALID
    # можно сразу ввести другой номер
    hr2 = await lookup(eng, "INC1")
    await drain(ucs)
    assert await state(hr2) == "ready"


async def test_card_without_help_button():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC-NOHELP")
    n = await drain(ucs)
    assert await state(hr) == "no_help_button"
    assert "нет кнопки" in n[0].text and not n[0].buttons


async def test_no_unirest_comment_not_sent():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC-NOUNI")
    await drain(ucs)
    await help_(eng, hr)
    await comment(eng, "текст")
    n = await drain(ucs)
    assert await state(hr) == "failed"
    assert "Unirest" in n[0].text and "НЕ передан" in n[0].text
    assert not any("текст" in t for t in ucs.sent_texts)
    async with Session() as s:
        assert await s.get(AccountLease, "ucs") is None


async def test_idempotency():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC7", key="chat:42")
    assert (await lookup(eng, "INC7", key="chat:42")).id == hr.id  # повторная доставка апдейта
    await drain(ucs)
    await help_(eng, hr)
    await help_(eng, hr)  # двойной клик
    await comment(eng, "раз")
    with pytest.raises(UserError):
        await comment(eng, "два")
    with pytest.raises(UserError):  # пока ждём комментарий/отправку — новый номер не принимаем
        await lookup(eng, "INC8")
    async with Session() as s:
        types = (await s.execute(select(Job.type).order_by(Job.id))).scalars().all()
    assert types == ["lookup_incident", "request_help", "send_comment"]
    await drain(ucs)
    assert sum(t.startswith("раз") for t in ucs.sent_texts) == 1
    assert not any(t.startswith("два") for t in ucs.sent_texts)


async def test_lease_blocks_other_engineers_until_comment():
    ucs = MockUcsAdapter()
    a, b = await engineer(1), await engineer(2)
    hra = await lookup(a, "INC-A")
    await drain(ucs)
    await help_(a, hra)
    await drain(ucs)  # request_help выполнен, аренда у A
    hrb = await lookup(b, "INC-B")
    worked, _ = await worker.process_one(ucs)
    assert not worked and await state(hrb) == "lookup_pending"  # B ждёт, диалог занят
    await comment(a, "от A")
    await drain(ucs)
    assert await state(hra) == "done" and await state(hrb) == "ready"
    assert [t.split("\n")[0] for t in ucs.sent_texts] == ["INC-A", "от A", "INC-B"]


async def test_send_failure_retry_keeps_lease():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC-FAILSEND")
    await drain(ucs)
    await help_(eng, hr)
    await comment(eng, "x")
    n = await drain(ucs)
    assert await state(hr) == "comment_failed"
    (label, data), = n[-1].buttons
    job_id = int(data.split(":")[1])
    async with Session.begin() as s:
        await service.retry_comment(s, eng, job_id)
    assert await state(hr) == "comment_pending"
    await drain(ucs)
    async with Session() as s:
        job = await s.get(Job, job_id)
    assert job.attempts == 2 and job.status == "failed"


async def test_unknown_send_result_is_not_retryable():
    class Lost(MockUcsAdapter):
        async def send_text(self, text, *, expect):
            raise UcsUnknownResult("нет подтверждения")

    ucs, eng = Lost(), await engineer()
    hr = await lookup(eng, "INC12")
    await drain(ucs)
    await help_(eng, hr)
    await comment(eng, "x")
    n = await drain(ucs)
    assert await state(hr) == "failed"
    assert n[-1].text == worker.TEXT_SEND_UNKNOWN.format(inc="INC12") and not n[-1].buttons


async def test_lease_expiry():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC9")
    await drain(ucs)
    await help_(eng, hr)
    await drain(ucs)
    async with Session.begin() as s:
        await s.execute(update(AccountLease).values(expires_at=func.now() - timedelta(seconds=1)))
    n = await worker.expire_leases()
    assert await state(hr) == "expired" and "истекло" in n[0].text
    assert await comment(eng, "поздно") is None  # комментарий больше не ожидается


async def test_interrupted_job_not_retried():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC10")
    async with Session.begin() as s:
        await s.execute(update(Job).values(status="running"))
    n = await worker.recover_interrupted()
    assert await state(hr) == "failed" and n
    worked, _ = await worker.process_one(ucs)
    assert not worked


async def test_cancel():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC11")
    await drain(ucs)
    await help_(eng, hr)
    await drain(ucs)
    async with Session.begin() as s:
        assert (await service.cancel_open(s, eng)).id == hr.id
        assert await s.get(AccountLease, "ucs") is None


async def open_dialog(ucs, eng, number):
    hr = await lookup(eng, number)
    await drain(ucs)
    await help_(eng, hr)
    await drain(ucs)
    return hr


async def cancel(eng):
    async with Session.begin() as s:
        return await service.cancel_open(s, eng)


async def test_cancel_resets_ucs_dialog_before_next_number():
    ucs, eng = MockUcsAdapter(), await engineer()
    await open_dialog(ucs, eng, "INC20")
    assert await worker.reset_abandoned_dialog(ucs) and "/cancel" not in ucs.sent_texts  # ждём комментарий
    await cancel(eng)
    hr = await lookup(eng, "INC21")  # задание взято раньше фонового сброса
    await drain(ucs)
    assert await state(hr) == "ready"
    assert ucs.sent_texts == ["INC20", "/cancel", "INC21"]
    await worker.reset_abandoned_dialog(ucs)
    assert ucs.sent_texts.count("/cancel") == 1


async def test_background_reset_and_none_after_success():
    ucs, eng = MockUcsAdapter(), await engineer()
    await open_dialog(ucs, eng, "INC22")
    await cancel(eng)
    await worker.reset_abandoned_dialog(ucs)
    assert ucs.sent_texts == ["INC22", "/cancel"]
    await open_dialog(ucs, eng, "INC23")
    await comment(eng, "x")
    await drain(ucs)
    await worker.reset_abandoned_dialog(ucs)
    assert ucs.sent_texts.count("/cancel") == 1


async def test_number_not_sent_if_reset_unconfirmed():
    class Stuck(MockUcsAdapter):
        async def send_text(self, text, *, expect):
            return "mock:1", None

    ucs, eng = Stuck(), await engineer()
    await open_dialog(ucs, eng, "INC24")
    await cancel(eng)
    assert not await worker.reset_abandoned_dialog(ucs)
    hr = await lookup(eng, "INC25")
    await drain(ucs)
    assert await state(hr) == "failed" and "INC25" not in ucs.sent_texts


async def test_cancel_before_worker_clicks():
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, "INC26")
    await drain(ucs)
    await help_(eng, hr)
    await cancel(eng)
    assert await drain(ucs) == [] and ucs.clicks == []
    async with Session() as s:
        assert await s.get(AccountLease, "ucs") is None and not await service.dialog_open(s)


@pytest.mark.parametrize("number,text,sent", [
    ("INC-NOPROMPT", "UCS не запросил комментарий", False),
    ("INC-NOCONFIRM", "UCS не подтвердил", True),
])
async def test_ucs_did_not_confirm(number, text, sent):
    ucs, eng = MockUcsAdapter(), await engineer()
    hr = await lookup(eng, number)
    await drain(ucs)
    await help_(eng, hr)
    await comment(eng, "проблема")
    n = await drain(ucs)
    assert await state(hr) == "failed" and text in n[0].text and not n[0].buttons
    assert any("проблема" in t for t in ucs.sent_texts) is sent
    await worker.reset_abandoned_dialog(ucs)
    assert ucs.sent_texts[-1] == "/cancel"


async def test_health():
    from app.api import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/health")
        assert r.status_code == 503 and r.json()["db"] == "ok"  # worker ещё не отметился
        async with Session.begin() as s:
            await service.heartbeat(s, "worker", adapter="mock")
        r = await c.get("/health")
        assert r.status_code == 200 and r.json()["worker"] == "ok"
        assert (await c.get("/admin/engineers")).status_code == 401


async def test_open_access_auto_activates_but_keeps_block():
    async with Session.begin() as s:
        eng, created = await service.register_engineer(s, 501, "p", "Партнёр", auto_activate=True)
        assert created and eng.status == "active"
    # ожидавшая заявка активируется при открытом доступе
    async with Session.begin() as s:
        await service.register_engineer(s, 502, "q", "Ожидающий")
    async with Session.begin() as s:
        eng, created = await service.register_engineer(s, 502, "q", "Ожидающий", auto_activate=True)
        assert not created and eng.status == "active"
    # заблокированный остаётся заблокированным
    async with Session.begin() as s:
        await service.set_engineer_status(s, 501, "blocked", actor="test")
    async with Session.begin() as s:
        eng, _ = await service.register_engineer(s, 501, "p", "Партнёр", auto_activate=True)
        assert eng.status == "blocked"


async def test_closed_access_stays_pending():
    async with Session.begin() as s:
        eng, created = await service.register_engineer(s, 503, "r", "Новый")
        assert created and eng.status == "pending"
