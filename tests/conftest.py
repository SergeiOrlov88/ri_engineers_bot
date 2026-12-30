import os
import subprocess

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import get_settings

URL = make_url(get_settings().database_url)
assert URL.database.endswith("_test"), "Тесты запускаются только на БД *_test — рабочую БД не трогаем"


@pytest.fixture(scope="session", autouse=True)
def test_database():
    import asyncio

    async def ensure():
        conn = await asyncpg.connect(user=URL.username, password=URL.password, host=URL.host,
                                     port=URL.port or 5432, database="postgres")
        try:
            if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname=$1", URL.database):
                await conn.execute(f'CREATE DATABASE "{URL.database}"')
        finally:
            await conn.close()

    asyncio.run(ensure())
    subprocess.run(["alembic", "upgrade", "head"], check=True, env=os.environ.copy())


@pytest.fixture(autouse=True)
async def clean_db():
    from app.db import Session, engine

    async with Session.begin() as s:
        await s.execute(text("TRUNCATE notifications, ucs_messages, workflow_events, jobs, help_requests, engineers, account_leases, service_state "
                             "RESTART IDENTITY CASCADE"))
    yield
    await engine.dispose()
