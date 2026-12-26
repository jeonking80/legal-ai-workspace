"""설정 버전: 지시문의 업무 규칙과 검색 수치 한 벌. 운영 버전은 요청마다 DB 에서 읽는다."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.aiconfig.templates import Stage, render
from app.core.errors import AppError
from app.db.models import PromptSearchConfig
from app.retrieval.config import SearchParams

Rules = dict[Stage, dict[str, str]]


class ConfigNotFoundError(AppError):
    code = "CONFIG_NOT_FOUND"
    http_status = 404


class AiConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: uuid.UUID
    version_tag: str
    prompts: Rules
    search: SearchParams

    def system(self, stage: Stage) -> str:
        return render(stage, self.prompts[stage])


def parse_config(row: Any) -> AiConfig:
    if row is None:
        raise ConfigNotFoundError("설정 버전을 찾을 수 없습니다")
    return AiConfig(
        id=row.id,
        version_tag=row.version_tag,
        prompts=row.prompts_json,
        search=row.search_params_json,
    )


async def active_config(conn: AsyncConnection) -> AiConfig:
    query = select(PromptSearchConfig).where(PromptSearchConfig.is_active)
    return parse_config((await conn.execute(query)).one_or_none())


async def load_config(conn: AsyncConnection, config_id: uuid.UUID | None) -> AiConfig:
    """None 은 설정 버전이 생기기 전의 기록이다. 그때와 내용이 같은 첫 버전을 쓴다."""
    query = select(PromptSearchConfig)
    if config_id is None:
        query = query.order_by(PromptSearchConfig.created_at).limit(1)
    else:
        query = query.where(PromptSearchConfig.id == config_id)
    return parse_config((await conn.execute(query)).one_or_none())


async def config_by_tag(conn: AsyncConnection, version_tag: str) -> AiConfig:
    query = select(PromptSearchConfig).where(PromptSearchConfig.version_tag == version_tag)
    return parse_config((await conn.execute(query)).one_or_none())
