"""Worker: последовательно выполняет задания от имени одного сервисного аккаунта.

Запуск: python -m app.worker
Гарантия «один worker на аккаунт» — pg_advisory_lock, удерживаемый всё время жизни процесса.
Автоповторов нет (ТЗ: первый запуск — без автоматических ретраев); повтор — только по кнопке инженера.
"""
import asyncio
import logging
import signal

from sqlalchemy import func, select, text

from . import inbox, scenario, service
from .config import get_settings
from .db import Session, engine
from .logging_setup import setup_logging
from .models import AccountLease, Engineer, HelpRequest, Job
from .notify import Notifier, make_notifier
from .service import Notice
from .ucs import make_adapter
from .ucs.base import UcsAdapter, UcsError, UcsUnknownResult

log = logging.getLogger("worker")

ADVISORY_LOCK_ID = 0x52495542  # "RIUB"
UCS_CALL_TIMEOUT = 90
INBOX_SWEEP_SECONDS = 60  # страховочное чтение истории, даже если обновлений не было

TEXT_INVALID = "Неверно введён номер заявки. Проверьте номер и попробуйте ещё раз."
TEXT_NO_HELP = ("⚠️ Техническая ошибка: в карточке инцидента {inc} нет кнопки «Запросить Помощь». "
                "Комментарий не запрашивается. Сообщите администратору.")
TEXT_HELP_FAILED = ("⚠️ Не удалось запросить помощь по инциденту {inc}: {why}. "
                    "Комментарий в UCS НЕ передан. Сообщите администратору.")
TEXT_SENT = "✅ UCS принял запрос помощи по инциденту {inc} и отправил его команде."
TEXT_SENT_MOCK = "Имитация выполнена: комментарий по инциденту {inc} в UCS НЕ передан."
TEXT_SEND_FAILED = "⚠️ Не удалось отправить комментарий по инциденту {inc}."
TEXT_SEND_UNKNOWN = ("⚠️ Отправка комментария по инциденту {inc} прервана, результат неизвестен. "
                     "Повтор отключён, чтобы не продублировать комментарий. Сообщите администратору.")
TEXT_UNCONFIRMED = ("⚠️ Комментарий по инциденту {inc} отправлен, но UCS не подтвердил приём запроса. "
                    "Повтор отключён, чтобы не создать дубль. Сообщите администратору.")
TEXT_EXPIRED = "⌛ Время ожидания комментария по инциденту {inc} истекло. Введите номер инцидента заново."
TEXT_LOOKUP_FAILED = "⚠️ Не удалось получить карточку инцидента {inc}: техническая ошибка. Попробуйте позже."

CLAIM_SQL = text("""
    SELECT j.id FROM jobs j
    WHERE j.status = 'queued'
      AND NOT EXISTS (
          SELECT 1 FROM account_leases l
          WHERE l.account = :acc AND l.expires_at > now()
            AND l.scenario_id IS DISTINCT FROM j.scenario_id)
    ORDER BY j.id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
""")


async def _tg_id(s, engineer_id) -> int | None:
    return (await s.execute(select(Engineer.telegram_id).where(Engineer.id == engineer_id))).scalar_one_or_none()


async def recover_interrupted() -> list[Notice]:
    """Задания в running после рестарта: результат неизвестен — помечаем failed без автоповтора."""
    notices: list[Notice] = []
    async with Session.begin() as s:
        jobs = (await s.execute(select(Job).where(Job.status == "running").with_for_update())).scalars().all()
        for job in jobs:
            job.status, job.finished_at = "failed", func.now()
            job.error = "interrupted: worker перезапущен во время выполнения"
            job.result = {"outcome": "interrupted", "retryable": False}
            hr = await s.get(HelpRequest, job.scenario_id) if job.scenario_id else None
            await service.audit(s, "system", "job_interrupted", job_id=job.id, scenario_id=job.scenario_id, type=job.type)
            if hr:
                hr.state, hr.error, hr.updated_at = "failed", job.error, func.now()
                await service.release_lease(s, hr.id)
                tg = await _tg_id(s, hr.engineer_id)
                tpl = TEXT_SEND_UNKNOWN if job.type == "send_comment" else TEXT_LOOKUP_FAILED
                if tg:
                    notices.append(Notice(tg, tpl.format(inc=hr.incident_no)))
            log.warning("interrupted job marked failed", extra={"job_id": job.id})
    return notices


async def expire_leases() -> list[Notice]:
    notices: list[Notice] = []
    async with Session.begin() as s:
        leases = (await s.execute(
            select(AccountLease).where(AccountLease.expires_at <= func.now()).with_for_update(skip_locked=True)
        )).scalars().all()
        for lease in leases:
            hr = await s.get(HelpRequest, lease.scenario_id)
            if hr and hr.state == "comment_pending":
                continue  # комментарий уже в очереди — дадим ему выполниться
            await s.delete(lease)
            await service.audit(s, "system", "lease_expired", scenario_id=lease.scenario_id)
            if hr and hr.state in ("awaiting_comment", "comment_failed"):
                hr.state, hr.updated_at = "expired", func.now()
                tg = await _tg_id(s, hr.engineer_id)
                if tg:
                    notices.append(Notice(tg, TEXT_EXPIRED.format(inc=hr.incident_no)))
    return notices


async def _call(coro):
    try:
        return await asyncio.wait_for(coro, UCS_CALL_TIMEOUT)
    except TimeoutError as e:
        raise UcsUnknownResult(f"таймаут {UCS_CALL_TIMEOUT} c") from e


async def _reset_dialog(ucs: UcsAdapter) -> None:
    await _call(scenario.reset_dialog(ucs))
    async with Session.begin() as s:
        await service.clear_dialog_open(s)
        await service.audit(s, "ucs_out", "dialog_reset")


async def reset_abandoned_dialog(ucs: UcsAdapter) -> bool:
    """Запрос отменён, просрочен или упал — сообщаем об этом UCS. False: не удалось, повторим позже.
    Пока сброс не подтверждён, process_one не отправит в UCS ни одного номера."""
    async with Session() as s:
        if not await service.dialog_open(s) or await s.get(AccountLease, service.UCS_ACCOUNT):
            return True
    try:
        await _reset_dialog(ucs)
    except UcsError:
        log.exception("ucs dialog reset failed")
        return False
    return True


async def receive_late_replies(ucs: UcsAdapter) -> bool:
    ucs.incoming_hint = False  # до чтения: сообщение, пришедшее во время него, поднимет флаг снова
    try:
        await inbox.collect(ucs)
    except UcsError as e:
        log.warning("late replies not read: %s", e)
        return False
    return True


async def process_one(ucs: UcsAdapter) -> tuple[bool, list[Notice]]:
    """Взять и выполнить одно задание. Возвращает (было ли задание, уведомления инженерам)."""
    # --- 1. захват задания (короткая транзакция)
    async with Session.begin() as s:
        job_id = (await s.execute(CLAIM_SQL, {"acc": service.UCS_ACCOUNT})).scalar_one_or_none()
        if job_id is None:
            return False, []
        job = await s.get(Job, job_id)
        job.status, job.started_at, job.attempts = "running", func.now(), job.attempts + 1
        dep_status = None
        if job.depends_on_id:
            dep_status = (await s.execute(select(Job.status).where(Job.id == job.depends_on_id))).scalar_one()
        cancelled = False
        must_reset = job.type != "send_comment" and await service.dialog_open(s)
        if job.type == "request_help":
            state = (await s.execute(select(HelpRequest.state).where(HelpRequest.id == job.scenario_id)
                                     .with_for_update())).scalar_one()
            cancelled = state not in ("awaiting_comment", "comment_pending")
            if not cancelled:
                await service.acquire_lease(s, job.scenario_id)
        await service.audit(s, "system", "job_started", job_id=job.id, scenario_id=job.scenario_id, type=job.type)
        job_type, payload, scenario_id = job.type, dict(job.payload), job.scenario_id
    extra = {"job_id": job_id, "scenario_id": str(scenario_id)}
    log.info("job started: %s", job_type, extra=extra)

    # --- 2. действие в UCS (вне транзакции)
    result: dict
    error: str | None = None
    try:
        if must_reset and not cancelled:
            await _reset_dialog(ucs)
        if job_type == "request_help" and not cancelled:
            async with Session.begin() as s:  # до нажатия: после сбоя отметка должна остаться
                await service.set_dialog_open(s, scenario_id)
        if cancelled:
            result = {"outcome": "cancelled"}
        elif job_type == "lookup_incident":
            result = await _call(scenario.lookup_incident(ucs, payload["incident_no"]))
        elif job_type == "request_help":
            result = await _call(scenario.request_help(ucs, payload["card_ref"]))
        elif job_type == "send_comment":
            if dep_status != "succeeded":
                result = {"outcome": "dependency_failed", "retryable": False}
            else:
                result = await _call(scenario.send_comment(ucs, payload["comment"]))
        else:
            result = {"outcome": "unknown_type"}
    except UcsError as e:
        retryable = job_type == "send_comment" and not isinstance(e, UcsUnknownResult)
        result, error = {"outcome": "ucs_error", "retryable": retryable}, str(e)
    except Exception as e:  # неожиданная ошибка — не повторяем автоматически
        log.exception("job crashed", extra=extra)
        result, error = {"outcome": "crash", "retryable": False}, f"{type(e).__name__}: {e}"

    ok = result.get("outcome") == "ok"
    if not ok and error is None:
        error = result.get("outcome")

    # --- 3. фиксация результата и переход сценария
    notices: list[Notice] = []
    async with Session.begin() as s:
        job = await s.get(Job, job_id, with_for_update=True)
        job.status = "succeeded" if ok else "failed"
        job.result, job.error, job.finished_at = result, error, func.now()
        await service.audit(s, "ucs_in" if ok else "system", f"job_{job.status}", job_id=job_id,
                            scenario_id=scenario_id, type=job_type, result=result, error=error)
        hr = await s.get(HelpRequest, scenario_id, with_for_update=True) if scenario_id else None
        tg = await _tg_id(s, hr.engineer_id) if hr else None
        inc = hr.incident_no if hr else "?"
        out = result.get("outcome")

        if job_type == "lookup_incident" and hr:
            if hr.state != "lookup_pending":
                pass  # сценарий уже отменён/брошен
            elif out == "ok":
                hr.state, hr.card_ref, hr.card_text = "ready", result["card_ref"], result["card_text"]
                notices.append(Notice(tg, f"📋 {result['card_text']}", [("Запросить помощь", f"help:{hr.id}")]))
            elif out == "invalid_number":
                hr.state = "invalid_number"
                notices.append(Notice(tg, TEXT_INVALID))
            elif out == "no_help_button":
                hr.state, hr.error = "no_help_button", error
                notices.append(Notice(tg, TEXT_NO_HELP.format(inc=inc)))
            else:
                hr.state, hr.error = "failed", error
                notices.append(Notice(tg, TEXT_LOOKUP_FAILED.format(inc=inc)))

        elif job_type == "request_help" and hr and not ok:
            # Подсказку «С чем помочь?» инженер уже видел; комментарий не уйдёт — send_comment упадёт по зависимости
            why = {"no_help_button": "кнопка «Запросить Помощь» не найдена",
                   "no_unirest": "кнопка «Unirest» не найдена",
                   "no_comment_prompt": "UCS не запросил комментарий"}.get(out, "техническая ошибка")
            if hr.state in ("awaiting_comment", "comment_pending", "comment_failed"):
                hr.state, hr.error = "failed", error
                await service.release_lease(s, hr.id)
                notices.append(Notice(tg, TEXT_HELP_FAILED.format(inc=inc, why=why)))

        elif job_type == "send_comment" and hr:
            if ok:
                hr.state = "done"
                await service.clear_dialog_open(s)
                await service.release_lease(s, hr.id)
                notices.append(Notice(tg, (TEXT_SENT_MOCK if ucs.name == "mock" else TEXT_SENT).format(inc=inc)))
            elif out == "unconfirmed":
                hr.state, hr.error = "failed", error
                await service.release_lease(s, hr.id)
                notices.append(Notice(tg, TEXT_UNCONFIRMED.format(inc=inc)))
            elif out == "dependency_failed":
                hr.state = "failed"
                await service.release_lease(s, hr.id)  # инженеру уже сообщили при падении request_help
            elif result.get("retryable"):
                hr.state, hr.error = "comment_failed", error  # аренду держим, чтобы повтор ушёл в тот же контекст
                notices.append(Notice(tg, TEXT_SEND_FAILED.format(inc=inc), [("Повторить отправку", f"retry:{job_id}")]))
            else:
                hr.state, hr.error = "failed", error
                await service.release_lease(s, hr.id)
                notices.append(Notice(tg, TEXT_SEND_UNKNOWN.format(inc=inc)))
        if hr:
            hr.updated_at = func.now()

    log.info("job finished: %s %s", job_type, result.get("outcome"), extra=extra)
    return True, [n for n in notices if n.telegram_id]


async def _hold_single_worker_lock():
    conn = await engine.connect()
    got = (await conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": ADVISORY_LOCK_ID})).scalar_one()
    if not got:
        await conn.close()
        raise SystemExit("Другой worker уже работает с этим сервисным аккаунтом — выходим.")
    return conn


async def run(notifier: Notifier | None = None) -> None:
    settings = get_settings()
    lock_conn = await _hold_single_worker_lock()
    notifier = notifier or make_notifier()
    ucs = make_adapter(settings.ucs_adapter)
    await ucs.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    log.info("worker started, adapter=%s", ucs.name)
    await notifier.send_all(await recover_interrupted())
    await inbox.recover_deliveries()
    tick = 0
    next_reset = next_sweep = 0.0
    try:
        while not stop.is_set():
            if ucs.fatal_error:
                raise SystemExit(f"worker остановлен: {ucs.fatal_error}")
            try:
                worked, notices = await process_one(ucs)
                await notifier.send_all(notices)
                if tick % 10 == 0:
                    await notifier.send_all(await expire_leases())
                    async with Session.begin() as s:
                        await service.heartbeat(s, "worker", adapter=ucs.name)
                if not worked and loop.time() >= next_reset and not await reset_abandoned_dialog(ucs):
                    next_reset = loop.time() + 60
                if ucs.incoming_hint or loop.time() >= next_sweep:
                    ok = await receive_late_replies(ucs)
                    next_sweep = loop.time() + (INBOX_SWEEP_SECONDS if ok else 10)
                await inbox.deliver_due(notifier.deliver)
                tick += 1
                if not worked:
                    try:
                        await asyncio.wait_for(stop.wait(), settings.worker_poll_seconds)
                    except TimeoutError:
                        pass
            except Exception:
                log.exception("worker loop error")
                await asyncio.sleep(5)
    finally:
        await ucs.stop()
        await notifier.close()
        await lock_conn.close()
        log.info("worker stopped")


if __name__ == "__main__":
    setup_logging()
    asyncio.run(run())
