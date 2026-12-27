"""사람이 적는 메모·사유의 개인정보 검사. 평가 화면과 관리 화면이 함께 쓴다."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import Services
from app.ingestion.documents import reject_unmasked
from app.ingestion.parsers import normalize
from app.qa.service import prepare_text


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=1_000)
    # 이름처럼 보이지만 개인정보가 아니라고 사람이 확인함. 번호 형식은 확인해도 막는다.
    pii_confirmed: bool = False


async def checked(svc: Services, text: str, confirmed: bool, label: str = "메모") -> str:
    if not text.strip():
        return ""
    reject_unmasked(normalize(text))  # 번호 형식은 확인을 묻지 않고 바로 돌려보낸다
    return await prepare_text(await svc.pii(), text, [] if confirmed else None, label)


async def checked_note(svc: Services, body: NoteBody) -> str:
    return await checked(svc, body.note, body.pii_confirmed)
