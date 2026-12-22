from functools import lru_cache
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://ri_userbot:ri_userbot@localhost:5432/ri_userbot"

    telegram_bot_token: str = ""
    admin_telegram_ids: Annotated[list[int], NoDecode] = []
    admin_api_token: str = ""
    # true: любой, кто написал боту, сразу получает доступ (без /approve); /block продолжает работать
    open_access: bool = False

    ucs_adapter: str = "mock"
    ucs_lease_ttl_seconds: int = 600
    ucs_bot_username: str = ""
    tdlib_api_id: int | None = None
    tdlib_api_hash: str = ""

    worker_poll_seconds: float = 1.0
    log_level: str = "INFO"

    @field_validator("admin_telegram_ids", mode="before")
    @classmethod
    def _split_ids(cls, v):
        if isinstance(v, str):
            return [int(x) for x in v.replace(" ", "").split(",") if x]
        if isinstance(v, int):
            return [v]
        return v

    @field_validator("tdlib_api_id", mode="before")
    @classmethod
    def _empty_none(cls, v):
        return None if v in ("", None) else v


@lru_cache
def get_settings() -> Settings:
    return Settings()
