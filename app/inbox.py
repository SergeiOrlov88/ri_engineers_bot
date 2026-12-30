"""Поздние ответы UCS: приём из чата, сопоставление с запросом, очередь уведомлений.

  * Источник — история чата с курсором в БД, а не поток обновлений: пришедшее во время простоя дочитывается,
    а ожидание активного диалога и этот приём не отбирают сообщения друг у друга.
  * Сообщение, его уведомления и курсор фиксируются одной транзакцией; (чат, сообщение) уникальны.
  * Получатель определяется только по явному номеру и отправленным запросам. Есть сомнение — никому,
    событие остаётся unresolved, администратор получает команды /assign и /dismiss.
  * Уведомление с неизвестным результатом автоматически не повторяется: возможен дубль.
"""
import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .db import Session
from .models import Engineer, HelpRequest, Job, Notification, ServiceState, UcsMessageRow
from .scenario import CANCELLED, COMMENT_PROMPT, REQUEST_ACCEPTED
from .service import UserError, audit
from .ucs.base import UcsAdapter, UcsIncoming
from .ucs.late import strip_task_line, task_numbers

log = logging.getLogger("inbox")

PART_LEN = 1900  # с запасом до лимита Telegram 4096 UTF-16 даже для текста из одних эмодзи
MAX_ATTEMPTS = 8
DIALOG_TEXTS = (COMMENT_PROMPT, REQUEST_ACCEPTED, CANCELLED)


# ---------------------------------------------------------------- приём

def _cursor_key(chat: str) -> str:
    return f"ucs_cursor:{chat}"


async def _get_cursor(s: AsyncSession, ucs: UcsAdapter) -> int:
    row = await s.get(ServiceState, _cursor_key(ucs.chat_key), populate_existing=True)
    if row:
        return row.value["message_id"]
    # Первый запуск: начинаем с самого раннего отправленного комментария, чтобы не потерять ответы на него
    refs = (await s.execute(select(Job.result["sent_ref"].astext).where(
        Job.type == "send_comment", Job.result["sent_ref"].astext.like(f"{ucs.chat_key}:%")))).scalars().all()
    if refs:
        return min(int(r.rpartition(":")[2]) for r in refs)
    return await ucs.last_message_id()


async def _set_cursor(s: AsyncSession, chat: str, message_id: int) -> None:
    value = {"message_id": message_id}
    await s.execute(insert(ServiceState).values(key=_cursor_key(chat), value=value).on_conflict_do_update(
        index_elements=["key"], set_={"value": value, "updated_at": func.now()}))


async def _candidates(s: AsyncSession, number: str, chat: str, message_id: int) -> list[tuple[HelpRequest, Engineer]]:
    """Запросы, комментарий по которым ушёл (или мог уйти) в этот чат раньше данного сообщения."""
    rows = (await s.execute(
        select(HelpRequest, Engineer, Job).join(Engineer, Engineer.id == HelpRequest.engineer_id)
        .join(Job, (Job.scenario_id == HelpRequest.id) & (Job.type == "send_comment"))
        .where(func.lower(func.ltrim(HelpRequest.incident_no, "# ")) == number, Job.status.in_(("succeeded", "failed")))
        .order_by(HelpRequest.created_at))).all()
    out = []
    for hr, eng, job in rows:
        result = job.result or {}
        ref = result.get("sent_ref")
        if ref:
            ref_chat, _, ref_id = ref.rpartition(":")
            if ref_chat == chat and int(ref_id) < message_id:
                out.append((hr, eng))
        elif result.get("outcome") != "dependency_failed" and not result.get("retryable"):
            out.append((hr, eng))  # результат отправки неизвестен: запрос мог дойти
    return out


def _is_dialog(m: UcsIncoming) -> bool:
    return m.consumed or m.has_buttons or any(m.contains(t) for t in DIALOG_TEXTS)


def _parts(text: str) -> list[str]:
    return [text[i:i + PART_LEN] for i in range(0, len(text), PART_LEN)]


async def _enqueue(s: AsyncSession, key: str, kind: str, telegram_id: int, text: str, message_row_id: int | None) -> None:
    for n, part in enumerate(_parts(text)):
        await s.execute(insert(Notification).values(
            dedupe_key=f"{key}:{n}", kind=kind, telegram_id=telegram_id, text=part, ucs_message_id=message_row_id,
        ).on_conflict_do_nothing(index_elements=["dedupe_key"]))


async def _alert(s: AsyncSession, key: str, text: str, message_row_id: int | None) -> None:
    admins = get_settings().admin_telegram_ids
    if not admins:
        log.warning("no admins configured, see /admin/ucs-messages")
    for admin in admins:
        await _enqueue(s, f"alert:{key}:{admin}", "admin_alert", admin, text, message_row_id)


async def _enqueue_reply(s: AsyncSession, row: UcsMessageRow, eng: Engineer, incident_no: str | None) -> None:
    about = f"по заявке #{incident_no.strip().lstrip('#')}" if incident_no else "(номер заявки в сообщении не указан)"
    text = f"Ответ UCS {about}:\n{strip_task_line(row.text)}"
    if row.content_type != "messageText":
        text += "\n(К ответу приложено вложение, бот его не пересылает.)"
    await _enqueue(s, f"reply:{row.chat_id}:{row.message_id}", "ucs_reply", eng.telegram_id, text, row.id)


async def _process(s: AsyncSession, chat: str, m: UcsIncoming) -> None:
    numbers = task_numbers(m.text)
    if not numbers and _is_dialog(m):
        return
    number = numbers[0] if len(numbers) == 1 else None
    row_id = (await s.execute(insert(UcsMessageRow).values(
        chat_id=chat, message_id=m.message_id, sent_at=datetime.fromtimestamp(m.date, UTC), text=m.text,
        content_type=m.content_type, incident_no=number[:64] if number else None, status="unresolved",
    ).on_conflict_do_nothing(index_elements=["chat_id", "message_id"]).returning(UcsMessageRow.id))).scalar_one_or_none()
    if row_id is None:
        return  # уже обработано
    row = await s.get(UcsMessageRow, row_id)

    found = await _candidates(s, number, chat, m.message_id) if number else []
    engineers = {eng.id: eng for _, eng in found}
    if len(engineers) == 1:
        # Несколько запросов одного инженера по одной заявке: получатель всё равно однозначен
        hr, eng = found[-1]
        row.status, row.scenario_id = "matched", hr.id
        await _enqueue_reply(s, row, eng, hr.incident_no)
        await audit(s, "ucs_in", "late_reply_matched", engineer_id=eng.id, scenario_id=hr.id,
                    ucs_message=row.id, requests=len(found))
        return
    if len(numbers) > 1:
        row.reason = "в сообщении несколько номеров"
    elif not number:
        row.reason = "номер заявки не распознан"
    elif not engineers:
        row.reason = f"нет отправленных запросов по заявке {number}"
    else:
        row.reason = f"по заявке {number} запрашивали помощь несколько инженеров"
    await audit(s, "ucs_in", "late_reply_unresolved", ucs_message=row.id, reason=row.reason)
    who = "".join(f"\n• {e.full_name or '-'}: /assign {row.id} {e.telegram_id}" for e in engineers.values()) \
        or f"\nОтправить инженеру: /assign {row.id} <telegram_id>"
    await _alert(s, f"unresolved:{row.id}",
                 f"⚠️ Сообщение UCS №{row.id} никому не отправлено: {row.reason}."
                 f"{who}\nЗакрыть: /dismiss {row.id}"
                 f"\n\nТекст UCS:\n{m.text}", row.id)


async def collect(ucs: UcsAdapter) -> None:
    """Дочитать чат от курсора. Повторный вызов безопасен."""
    chat = ucs.chat_key
    async with Session() as s:
        cursor = await _get_cursor(s, ucs)
    messages = sorted(await ucs.fetch_incoming(cursor), key=lambda m: m.message_id)
    async with Session.begin() as s:
        for m in messages:
            await _process(s, chat, m)
        await _set_cursor(s, chat, messages[-1].message_id if messages else cursor)


# ---------------------------------------------------------------- действия администратора

async def assign(s: AsyncSession, row_id: int, telegram_id: int, actor: str) -> None:
    row = await s.get(UcsMessageRow, row_id, with_for_update=True)
    if row is None or row.status != "unresolved":
        raise UserError("Сообщение не найдено или уже разобрано.")
    eng = (await s.execute(select(Engineer).where(Engineer.telegram_id == telegram_id))).scalar_one_or_none()
    if eng is None or eng.status != "active":
        raise UserError("Инженер не найден или доступ у него отключён.")
    row.status = "matched"
    await _enqueue_reply(s, row, eng, row.incident_no)
    await audit(s, "system", "late_reply_assigned", engineer_id=eng.id, ucs_message=row.id, actor=actor)


async def dismiss(s: AsyncSession, row_id: int, actor: str) -> None:
    row = await s.get(UcsMessageRow, row_id, with_for_update=True)
    if row is None or row.status != "unresolved":
        raise UserError("Сообщение не найдено или уже разобрано.")
    row.status = "dismissed"
    await audit(s, "system", "late_reply_dismissed", ucs_message=row.id, actor=actor)


async def resend(s: AsyncSession, notification_id: int, actor: str) -> None:
    n = await s.get(Notification, notification_id, with_for_update=True)
    if n is None or n.status not in ("failed", "unknown"):
        raise UserError("Уведомление не найдено, уже доставлено или ещё в очереди.")
    n.status, n.attempts, n.next_attempt_at = "queued", 0, func.now()
    await audit(s, "system", "notification_resend", notification=n.id, actor=actor)


# ---------------------------------------------------------------- доставка

class DeliveryError(Exception):
    """kind: retry — точно не доставлено, можно повторить; failed — повтор бесполезен; unknown — мог дойти."""

    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind, self.retry_after = kind, retry_after


async def _finish(s: AsyncSession, n: Notification, status: str, error: str) -> None:
    n.status, n.error, n.updated_at = status, error[:1000], func.now()
    await audit(s, "system", f"notification_{status}", notification=n.id, ucs_message=n.ucs_message_id, error=n.error)
    if n.kind == "ucs_reply":  # о недоставленных алертах алерты не шлём
        what = "не доставлен" if status == "failed" else "мог не дойти, результат неизвестен"
        dup = "" if status == "failed" else " (возможен дубль)"
        await _alert(s, f"delivery:{n.id}:{time.time_ns()}", f"⚠️ Ответ UCS инженеру {n.telegram_id} {what}: {n.error}\n"
                     f"Повторить{dup}: /resend {n.id}", n.ucs_message_id)


async def recover_deliveries() -> None:
    """Рестарт посреди отправки: сообщение могло уйти."""
    async with Session.begin() as s:
        for n in (await s.execute(select(Notification).where(Notification.status == "sending")
                                  .with_for_update())).scalars().all():
            await _finish(s, n, "unknown", "worker перезапущен во время отправки")


async def deliver_due(send, limit: int = 5) -> int:
    """send(telegram_id, text) -> message_id; ошибки только DeliveryError. Возвращает число попыток."""
    for done in range(limit):
        async with Session.begin() as s:
            n = (await s.execute(select(Notification).where(
                Notification.status == "queued", Notification.next_attempt_at <= func.now())
                .order_by(Notification.id).limit(1).with_for_update(skip_locked=True))).scalar_one_or_none()
            if n is None:
                return done
            blocked = n.kind == "ucs_reply" and (await s.execute(select(Engineer.status).where(
                Engineer.telegram_id == n.telegram_id))).scalar_one_or_none() != "active"
            if blocked:
                await _finish(s, n, "failed", "доступ инженера отключён")
                continue
            n.status, n.attempts, n.updated_at = "sending", n.attempts + 1, func.now()
            nid, tg, text, attempts = n.id, n.telegram_id, n.text, n.attempts
        try:
            bot_message_id, error = await send(tg, text), None
        except DeliveryError as e:
            error = e
        async with Session.begin() as s:
            if error is None:
                await s.execute(update(Notification).where(Notification.id == nid).values(
                    status="sent", bot_message_id=bot_message_id, error=None, sent_at=func.now(), updated_at=func.now()))
                continue
            n = await s.get(Notification, nid, with_for_update=True)
            if error.kind == "retry" and attempts < MAX_ATTEMPTS:
                delay = error.retry_after or min(15 * 2 ** attempts, 1800)
                n.status, n.error, n.updated_at = "queued", str(error)[:1000], func.now()
                n.next_attempt_at = func.now() + timedelta(seconds=delay)
            else:
                await _finish(s, n, "unknown" if error.kind == "unknown" else "failed", str(error))
    return limit
