"""Служебный HTTP API: health-check, просмотр заданий/аудита, управление инженерами.
Слушает только 127.0.0.1 (проброс в compose); admin-эндпоинты требуют X-Admin-Token."""
import hmac
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select, text

from . import service
from .config import get_settings
from .db import Session
from .logging_setup import setup_logging
from .models import Engineer, HelpRequest, Job, Notification, UcsMessageRow, WorkflowEvent

setup_logging()
app = FastAPI(title="RI userbot API", docs_url=None, redoc_url=None, openapi_url=None)


def admin(x_admin_token: str = Header(default="")):
    expected = get_settings().admin_api_token
    if not expected or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(401, "unauthorized")


@app.get("/health")
async def health():
    out = {"db": "fail", "worker": "unknown"}
    code = 200
    try:
        async with Session() as s:
            await s.execute(text("SELECT 1"))
            out["db"] = "ok"
            age = await service.heartbeat_age(s, "worker")
            out["worker_heartbeat_age_s"] = age
            out["worker"] = "ok" if age is not None and age < 60 else "stale"
            out["queued_jobs"] = (await s.execute(text("SELECT count(*) FROM jobs WHERE status='queued'"))).scalar_one()
    except Exception:
        code = 503
    if out["worker"] != "ok":
        code = 503
    out["status"] = "ok" if code == 200 else "degraded"
    return JSONResponse(out, status_code=code)


def _row(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


@app.get("/admin/engineers", dependencies=[Depends(admin)])
async def engineers():
    async with Session() as s:
        return [_row(e) for e in (await s.execute(select(Engineer).order_by(Engineer.id))).scalars()]


class StatusIn(BaseModel):
    status: str


@app.post("/admin/engineers/{telegram_id}/status", dependencies=[Depends(admin)])
async def engineer_status(telegram_id: int, body: StatusIn):
    if body.status not in ("pending", "active", "blocked"):
        raise HTTPException(422, "status: pending|active|blocked")
    async with Session.begin() as s:
        eng = await service.set_engineer_status(s, telegram_id, body.status, actor="api")
        if not eng:
            raise HTTPException(404, "not found")
        return _row(eng)


@app.get("/admin/jobs/{job_id}", dependencies=[Depends(admin)])
async def job(job_id: int):
    async with Session() as s:
        j = await s.get(Job, job_id)
        if not j:
            raise HTTPException(404, "not found")
        return _row(j)


@app.get("/admin/help-requests", dependencies=[Depends(admin)])
async def help_requests(incident: str | None = None, limit: int = 50):
    async with Session() as s:
        q = select(HelpRequest).order_by(HelpRequest.created_at.desc()).limit(min(limit, 500))
        if incident:
            q = q.where(HelpRequest.incident_no == incident)
        return [_row(h) for h in (await s.execute(q)).scalars()]


@app.get("/admin/help-requests/{scenario_id}/events", dependencies=[Depends(admin)])
async def events(scenario_id: uuid.UUID):
    async with Session() as s:
        q = select(WorkflowEvent).where(WorkflowEvent.scenario_id == scenario_id).order_by(WorkflowEvent.id)
        return [_row(e) for e in (await s.execute(q)).scalars()]


@app.get("/admin/ucs-messages", dependencies=[Depends(admin)])
async def ucs_messages(status: str | None = None, limit: int = 50):
    return await _latest(UcsMessageRow, status, limit)


@app.get("/admin/notifications", dependencies=[Depends(admin)])
async def notifications(status: str | None = None, limit: int = 50):
    return await _latest(Notification, status, limit)


async def _latest(model, status: str | None, limit: int) -> list[dict]:
    q = select(model).order_by(model.id.desc()).limit(min(limit, 500))
    if status:
        q = q.where(model.status == status)
    async with Session() as s:
        return [_row(x) for x in (await s.execute(q)).scalars()]
