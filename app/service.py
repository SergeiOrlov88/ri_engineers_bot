"""Бизнес-операции над БД. Используются ботом (ввод инженера) и worker'ом (выполнение заданий).

Ключевые инварианты:
  * каждое задание создаётся с idempotency_key — повторная доставка апдейта не плодит дубль;
  * переходы состояний сценария делаются условным UPDATE ... WHERE state = <ожидаемое>;
  * диалог сервисного аккаунта с UCS между «Запросить помощь» и комментарием арендован одним
    сценарием (account_leases) — чужие задания в это время не выполняются.
"""
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import AccountLease, Engineer, HelpRequest, Job, ServiceState, WorkflowEvent

UCS_ACCOUNT = "ucs"
ACTIVE_STATES = ("lookup_pending", "comment_pending")
OPEN_STATES = ("lookup_pending", "ready", "awaiting_comment", "comment_pending", "comment_failed")
MAX_COMMENT_LEN = 3500  # запас до лимита Telegram 4096; реальное ограничение UCS неизвестно (открытый вопрос)


class UserError(Exception):
    """Понятная инженеру причина отказа."""


async def audit(s: AsyncSession, source: str, kind: str, *, engineer_id=None, scenario_id=None, job_id=None, **data):
    s.add(WorkflowEvent(source=source, kind=kind, engineer_id=engineer_id, scenario_id=scenario_id, job_id=job_id, data=data))


# ---------------------------------------------------------------- инженеры

async def register_engineer(s: AsyncSession, telegram_id: int, username: str | None, full_name: str | None,
                            *, auto_activate: bool = False) -> tuple[Engineer, bool]:
    """auto_activate (открытый доступ): новый инженер сразу active, ожидающий заявки pending тоже
    активируется; blocked остаётся blocked."""
    stmt = (
        insert(Engineer)
        .values(telegram_id=telegram_id, username=username, full_name=full_name,
                status="active" if auto_activate else "pending")
        .on_conflict_do_nothing(index_elements=["telegram_id"])
        .returning(Engineer.id)
    )
    created = (await s.execute(stmt)).scalar_one_or_none() is not None
    eng = (await s.execute(select(Engineer).where(Engineer.telegram_id == telegram_id))).scalar_one()
    if not created and (eng.username, eng.full_name) != (username, full_name):
        eng.username, eng.full_name = username, full_name
        eng.updated_at = func.now()
    if created:
        await audit(s, "engineer", "registered", engineer_id=eng.id, telegram_id=telegram_id, username=username,
                    status=eng.status)
    elif auto_activate and eng.status == "pending":
        eng.status, eng.updated_at = "active", func.now()
        await audit(s, "system", "engineer_status", engineer_id=eng.id, old="pending", new="active", actor="open_access")
    return eng, created


async def get_engineer(s: AsyncSession, telegram_id: int) -> Engineer | None:
    return (await s.execute(select(Engineer).where(Engineer.telegram_id == telegram_id))).scalar_one_or_none()


async def set_engineer_status(s: AsyncSession, telegram_id: int, status: str, actor: str) -> Engineer | None:
    eng = await get_engineer(s, telegram_id)
    if eng:
        old = eng.status
        eng.status, eng.updated_at = status, func.now()
        await audit(s, "system", "engineer_status", engineer_id=eng.id, old=old, new=status, actor=actor)
    return eng


# ---------------------------------------------------------------- задания

async def enqueue(s: AsyncSession, key: str, type_: str, *, scenario_id=None, engineer_id=None, depends_on_id=None, payload=None) -> tuple[Job, bool]:
    stmt = (
        insert(Job)
        .values(idempotency_key=key, type=type_, scenario_id=scenario_id, engineer_id=engineer_id,
                depends_on_id=depends_on_id, payload=payload or {})
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Job.id)
    )
    new_id = (await s.execute(stmt)).scalar_one_or_none()
    job = (await s.execute(select(Job).where(Job.idempotency_key == key))).scalar_one()
    if new_id is not None:
        await audit(s, "system", "job_queued", engineer_id=engineer_id, scenario_id=scenario_id, job_id=job.id, type=type_)
    return job, new_id is not None


async def _transition(s: AsyncSession, scenario_id, from_states: tuple[str, ...], to_state: str, **fields) -> bool:
    res = await s.execute(
        update(HelpRequest)
        .where(HelpRequest.id == scenario_id, HelpRequest.state.in_(from_states))
        .values(state=to_state, updated_at=func.now(), **fields)
        .returning(HelpRequest.id)
    )
    return res.scalar_one_or_none() is not None


async def open_scenario(s: AsyncSession, engineer_id: int) -> HelpRequest | None:
    return (
        await s.execute(
            select(HelpRequest)
            .where(HelpRequest.engineer_id == engineer_id, HelpRequest.state.in_(OPEN_STATES))
            .order_by(HelpRequest.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def start_lookup(s: AsyncSession, eng: Engineer, incident_no: str, update_key: str) -> tuple[HelpRequest, bool]:
    """Инженер ввёл номер инцидента. update_key — уникальный ID апдейта Telegram (защита от повторной доставки)."""
    incident_no = incident_no.strip()
    if not incident_no or len(incident_no) > 64:
        raise UserError("Номер инцидента должен быть от 1 до 64 символов.")
    key = f"lookup:{update_key}"
    existing = (await s.execute(select(Job).where(Job.idempotency_key == key))).scalar_one_or_none()
    if existing:
        return await s.get(HelpRequest, existing.scenario_id), False

    cur = await open_scenario(s, eng.id)
    if cur and cur.state in ACTIVE_STATES:
        raise UserError("Дождитесь завершения текущей операции.")
    if cur and cur.state in ("awaiting_comment", "comment_failed"):
        raise UserError(f"Сейчас ожидается комментарий по инциденту {cur.incident_no}. "
                        "Отправьте его или /cancel, чтобы отменить.")
    if cur:  # ready — карточка показана, но инженер ввёл другой номер
        await _transition(s, cur.id, ("ready",), "abandoned")

    hr = HelpRequest(engineer_id=eng.id, incident_no=incident_no, state="lookup_pending")
    s.add(hr)
    await s.flush()
    await audit(s, "engineer", "incident_entered", engineer_id=eng.id, scenario_id=hr.id, incident_no=incident_no)
    await enqueue(s, key, "lookup_incident", scenario_id=hr.id, engineer_id=eng.id, payload={"incident_no": incident_no})
    return hr, True


async def start_help(s: AsyncSession, eng: Engineer, scenario_id: uuid.UUID) -> HelpRequest:
    hr = await s.get(HelpRequest, scenario_id)
    if hr is None or hr.engineer_id != eng.id:
        raise UserError("Заявка не найдена.")
    if hr.state in ("awaiting_comment", "comment_pending", "comment_failed", "done"):
        return hr  # повторное нажатие — идемпотентно
    if not await _transition(s, hr.id, ("ready",), "awaiting_comment"):
        raise UserError("Эта карточка устарела. Введите номер инцидента заново.")
    await audit(s, "engineer", "help_requested", engineer_id=eng.id, scenario_id=hr.id, incident_no=hr.incident_no)
    await enqueue(s, f"help:{hr.id}", "request_help", scenario_id=hr.id, engineer_id=eng.id, payload={"card_ref": hr.card_ref})
    await s.refresh(hr)
    return hr


def engineer_label(eng: Engineer) -> str:
    """Для UCS все запросы идут от одного аккаунта, поэтому автора указываем в тексте комментария."""
    name = " ".join((eng.full_name or "").split())
    return name or (f"@{eng.username}" if eng.username else f"Telegram ID {eng.telegram_id}")


async def submit_comment(s: AsyncSession, eng: Engineer, text_: str) -> tuple[HelpRequest, Job] | None:
    """Свободный текст инженера как комментарий. None — сейчас комментарий не ожидается."""
    hr = await open_scenario(s, eng.id)
    if hr is None or hr.state not in ("awaiting_comment", "comment_pending", "comment_failed"):
        return None
    if hr.state != "awaiting_comment":
        raise UserError("Комментарий по этому инциденту уже передаётся.")
    text_ = text_.strip()
    if not text_:
        raise UserError("Комментарий пустой.")
    if len(text_) > MAX_COMMENT_LEN:
        raise UserError(f"Комментарий слишком длинный: {len(text_)} символов, максимум {MAX_COMMENT_LEN}.")
    help_job = (await s.execute(select(Job).where(Job.idempotency_key == f"help:{hr.id}"))).scalar_one()
    if not await _transition(s, hr.id, ("awaiting_comment",), "comment_pending", comment=text_):
        raise UserError("Комментарий по этому инциденту уже передаётся.")
    await audit(s, "engineer", "comment_entered", engineer_id=eng.id, scenario_id=hr.id, comment=text_)
    job, _ = await enqueue(s, f"comment:{hr.id}", "send_comment", scenario_id=hr.id, engineer_id=eng.id,
                           depends_on_id=help_job.id, payload={"comment": f"{text_}\n\nИнженер: {engineer_label(eng)}"})
    await s.refresh(hr)
    return hr, job


async def retry_comment(s: AsyncSession, eng: Engineer, job_id: int) -> Job:
    job = await s.get(Job, job_id)
    if job is None or job.engineer_id != eng.id or job.type != "send_comment":
        raise UserError("Задание не найдено.")
    if job.status in ("queued", "running"):
        return job
    if job.status == "succeeded":
        raise UserError("Комментарий уже передан.")
    if not (job.result or {}).get("retryable"):
        raise UserError("Повтор невозможен: состояние в UCS неизвестно. Начните заново с номера инцидента.")
    lease_ok = (await s.execute(
        select(func.count()).select_from(AccountLease)
        .where(AccountLease.account == UCS_ACCOUNT, AccountLease.scenario_id == job.scenario_id,
               AccountLease.expires_at > func.now())
    )).scalar_one()
    if not lease_ok:
        raise UserError("Время ожидания истекло, диалог с UCS освобождён. Начните заново с номера инцидента.")
    if not await _transition(s, job.scenario_id, ("comment_failed",), "comment_pending"):
        raise UserError("Повтор уже выполняется.")
    job.status, job.error = "queued", None
    await audit(s, "engineer", "comment_retry", engineer_id=eng.id, scenario_id=job.scenario_id, job_id=job.id)
    return job


async def cancel_open(s: AsyncSession, eng: Engineer) -> HelpRequest | None:
    hr = await open_scenario(s, eng.id)
    if hr is None or hr.state in ACTIVE_STATES:
        return None
    if await _transition(s, hr.id, ("ready", "awaiting_comment", "comment_failed"), "cancelled"):
        await release_lease(s, hr.id)
        await audit(s, "engineer", "cancelled", engineer_id=eng.id, scenario_id=hr.id)
        return hr
    return None


# ---------------------------------------------------------------- аренда диалога UCS

async def acquire_lease(s: AsyncSession, scenario_id) -> None:
    ttl = timedelta(seconds=get_settings().ucs_lease_ttl_seconds)
    stmt = insert(AccountLease).values(account=UCS_ACCOUNT, scenario_id=scenario_id, expires_at=func.now() + ttl)
    stmt = stmt.on_conflict_do_update(
        index_elements=["account"],
        set_={"scenario_id": scenario_id, "acquired_at": func.now(), "expires_at": func.now() + ttl},
    )
    await s.execute(stmt)


async def release_lease(s: AsyncSession, scenario_id) -> None:
    await s.execute(
        AccountLease.__table__.delete().where(AccountLease.account == UCS_ACCOUNT, AccountLease.scenario_id == scenario_id)
    )


# Диалог UCS открыт: нажата «Запросить Помощь», подтверждения приёма комментария ещё не было.
# Хранится в БД, чтобы после рестарта не отправить номер инцидента вместо комментария.
DIALOG_OPEN = "ucs_dialog_open"


async def dialog_open(s: AsyncSession) -> bool:
    return await s.get(ServiceState, DIALOG_OPEN) is not None


async def set_dialog_open(s: AsyncSession, scenario_id) -> None:
    await s.execute(insert(ServiceState).values(key=DIALOG_OPEN, value={"scenario_id": str(scenario_id)})
                    .on_conflict_do_nothing(index_elements=["key"]))


async def clear_dialog_open(s: AsyncSession) -> None:
    await s.execute(ServiceState.__table__.delete().where(ServiceState.key == DIALOG_OPEN))


async def heartbeat(s: AsyncSession, name: str, **info) -> None:
    stmt = insert(ServiceState).values(key=f"heartbeat:{name}", value=info)
    stmt = stmt.on_conflict_do_update(index_elements=["key"], set_={"value": info, "updated_at": func.now()})
    await s.execute(stmt)


async def heartbeat_age(s: AsyncSession, name: str) -> float | None:
    row = (await s.execute(
        text("SELECT EXTRACT(EPOCH FROM now() - updated_at) FROM service_state WHERE key = :k"), {"k": f"heartbeat:{name}"}
    )).scalar_one_or_none()
    return float(row) if row is not None else None


@dataclass
class Notice:
    telegram_id: int
    text: str
    buttons: list[tuple[str, str]] = field(default_factory=list)  # (текст, callback_data)
