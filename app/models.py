"""Схема БД. Изменения — только через миграции alembic (migrations/versions)."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _now():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Engineer(Base):
    __tablename__ = "engineers"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(32), default="engineer", nullable=False)
    # pending — ждёт одобрения, active — работает, blocked — отключён
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class HelpRequest(Base):
    """Сценарий «Запросить помощь» по одному инциденту от одного инженера.

    Состояния: lookup_pending → ready | invalid_number | failed
               ready → help_pending(=ожидаем комментарий) → comment_pending → done | failed
               любое незавершённое → abandoned | expired | cancelled
    """

    __tablename__ = "help_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    engineer_id: Mapped[int] = mapped_column(ForeignKey("engineers.id"), nullable=False, index=True)
    incident_no: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    card_text: Mapped[str | None] = mapped_column(Text)
    card_ref: Mapped[str | None] = mapped_column(String(64))
    comment: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    # lookup_incident | request_help | send_comment
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    # queued | running | succeeded | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False, index=True)
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("help_requests.id"), index=True)
    engineer_id: Mapped[int | None] = mapped_column(ForeignKey("engineers.id"))
    depends_on_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = _now()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkflowEvent(Base):
    """Аудит: всё, что пришло от инженера, ушло в UCS и пришло из UCS."""

    __tablename__ = "workflow_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = _now()
    engineer_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    job_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    # engineer | ucs_out | ucs_in | system
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class AccountLease(Base):
    """Диалог сервисного аккаунта с UCS занят одним сценарием (между кнопкой и комментарием)."""

    __tablename__ = "account_leases"
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    scenario_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    acquired_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ServiceState(Base):
    __tablename__ = "service_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    updated_at: Mapped[datetime] = _now()


class UcsMessageRow(Base):
    """Сообщение UCS вне активного диалога: поздний ответ специалиста или нераспознанное."""

    __tablename__ = "ucs_messages"
    __table_args__ = (UniqueConstraint("chat_id", "message_id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(String(32), nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    incident_no: Mapped[str | None] = mapped_column(String(64))
    # matched | unresolved (ждёт администратора) | dismissed
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("help_requests.id"))
    created_at: Mapped[datetime] = _now()


class Notification(Base):
    """Очередь уведомлений через нашего бота; переживает рестарт."""

    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # ucs_reply | admin_alert
    ucs_message_id: Mapped[int | None] = mapped_column(ForeignKey("ucs_messages.id"))
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # queued | sending | sent | failed | unknown (мог дойти, автоповтора нет)
    status: Mapped[str] = mapped_column(String(16), server_default="queued", nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    next_attempt_at: Mapped[datetime] = _now()
    bot_message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
