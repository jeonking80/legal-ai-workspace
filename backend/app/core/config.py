from __future__ import annotations

from functools import cached_property
from pathlib import Path
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+asyncpg://app_runtime@127.0.0.1:5432/legal_ai"
    # 평가 화면 전용. 일반 업무 코드의 계정(app_runtime)에는 평가 표 권한이 없다.
    console_database_url: str = "postgresql+asyncpg://app_console@127.0.0.1:5432/legal_ai"
    owner_database_url: str = "postgresql+asyncpg://app_owner@127.0.0.1:5432/legal_ai"

    llm_mode: Literal["mock", "replay", "live"] = "mock"
    allow_live_llm: bool = False
    anthropic_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None

    # 공급자 호출 1회의 벽시계 제한. 고아 예약 TTL 보다 충분히 짧아야
    # 살아 있는 호출의 예약이 먼저 만료되지 않는다.
    llm_request_timeout_seconds: float = 180.0
    reservation_ttl_seconds: int = 600
    budget_timezone: str = "Asia/Seoul"

    config_dir: Path = REPO_ROOT / "config"
    models_dir: Path = REPO_ROOT / "models"
    corpus_dir: Path = REPO_ROOT / "corpus" / "housing_lease"
    evals_dir: Path = REPO_ROOT / "evals"
    replay_dir: Path = REPO_ROOT / "evals" / "replay_fixtures"

    @field_validator("allow_live_llm", mode="before")
    @classmethod
    def _strict_live_flag(cls, value: Any) -> bool:
        """`true` 만 허용한다. `1`, `yes`, 오타 등으로 실호출이 열리지 않게 한다."""
        if isinstance(value, bool):
            return value
        return isinstance(value, str) and value.strip().lower() == "true"

    @field_validator("anthropic_api_key", "gemini_api_key", mode="before")
    @classmethod
    def _empty_key_is_none(cls, value: Any) -> Any:
        return None if value == "" else value

    @model_validator(mode="after")
    def _timeout_below_ttl(self) -> Self:
        if self.llm_request_timeout_seconds * 2 > self.reservation_ttl_seconds:
            raise ValueError("llm_request_timeout_seconds 는 예약 TTL 의 절반 이하여야 합니다")
        return self

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.budget_timezone)
