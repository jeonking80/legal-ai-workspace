from __future__ import annotations

import asyncio
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from starlette.datastructures import UploadFile

from app.api.deps import SESSION_COOKIE, ServicesDep, UserDep, WorkerDep
from app.core import auth
from app.core.errors import AppError
from app.ingestion.documents import UploadType
from app.ingestion.parsers import MAX_FILE_BYTES, FileTooLargeError, normalize
from app.pii.engine import PiiKind, PiiSpan
from app.qa.service import MAX_QUESTION_CHARS, QaResult

router = APIRouter(prefix="/api")
# 멀티파트 경계·헤더 여유분
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 64 * 1024


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SpanModel(_Body):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    kind: PiiKind

    def to_span(self) -> PiiSpan:
        return PiiSpan(self.start, self.end, self.kind)


def _spans(spans: list[PiiSpan]) -> list[dict[str, Any]]:
    return [{"start": s.start, "end": s.end, "kind": s.kind} for s in spans]


# ── 인증 ─────────────────────────────────────────────────────────────────────


class LoginBody(_Body):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)


def _me(user: auth.CurrentUser) -> dict[str, Any]:
    return {"id": user.id, "email": user.email, "name": user.name, "role": user.role}


@router.post("/auth/login")
async def login(body: LoginBody, response: Response, svc: ServicesDep) -> dict[str, Any]:
    token, user = await auth.login(svc.engine, body.email, body.password)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(auth.SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=svc.settings.app_env == "production",
    )
    return _me(user)


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, response: Response, svc: ServicesDep) -> None:
    if token := request.cookies.get(SESSION_COOKIE):
        await auth.logout(svc.engine, token)
    response.delete_cookie(SESSION_COOKIE)


@router.get("/auth/me")
async def me(user: UserDep) -> dict[str, Any]:
    return _me(user)


# ── 문서 ─────────────────────────────────────────────────────────────────────


class InvalidUploadError(AppError):
    code = "INVALID_UPLOAD"
    http_status = 400


async def _read_upload(request: Request) -> tuple[str, bytes]:
    """본문을 읽기 전에 크기를 확인한다. 원본이 디스크 임시 파일로 새지 않게 하기 위해서다."""
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise InvalidUploadError("Content-Length 가 필요합니다")
    if int(length) > MAX_REQUEST_BYTES:
        raise FileTooLargeError(f"파일은 {MAX_FILE_BYTES // 1024 // 1024}MB 까지 올릴 수 있습니다")
    async with request.form(max_files=1, max_fields=1) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile) or not file.filename:
            raise InvalidUploadError("file 항목에 파일을 담아 보내 주세요")
        return file.filename, await file.read()


@router.post("/documents/upload")
async def upload(request: Request, user: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    pii = await asyncio.to_thread(svc.pii)
    filename, data = await _read_upload(request)
    pending = await svc.documents.upload(user, pii, filename, data)
    session = pending.session
    return {
        "review_session_id": session.id,
        "text": session.original_text,
        "title": session.original_title,
        "text_spans": _spans(session.text_spans),
        "title_spans": _spans(session.title_spans),
        "warnings": pending.warnings,
    }


class ConfirmBody(_Body):
    doc_type: UploadType
    # 사용자가 검수를 마친 최종 구간. 자동 탐지 결과를 그대로 보내지 않아도 된다.
    text_spans: list[SpanModel] = Field(max_length=5_000)
    title_spans: list[SpanModel] = Field(max_length=50)


@router.post("/documents/{review_session_id}/confirm", status_code=201)
async def confirm(
    review_session_id: uuid.UUID, body: ConfirmBody, user: WorkerDep, svc: ServicesDep
) -> dict[str, uuid.UUID]:
    document_id = await svc.documents.confirm(
        user,
        review_session_id,
        body.doc_type,
        [s.to_span() for s in body.text_spans],
        [s.to_span() for s in body.title_spans],
    )
    return {"document_id": document_id}


@router.get("/documents")
async def list_documents(user: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.documents.list_visible(user)


@router.get("/documents/{document_id}")
async def get_document(document_id: uuid.UUID, user: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.documents.get(user, document_id)


# ── 질의응답 ─────────────────────────────────────────────────────────────────


class QuestionBody(_Body):
    question: Annotated[
        str,
        BeforeValidator(lambda v: normalize(v) if isinstance(v, str) else v),
        Field(min_length=2, max_length=MAX_QUESTION_CHARS),
    ]


class AskBody(QuestionBody):
    document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)
    session_id: uuid.UUID | None = None
    # 생략하면 자동 탐지 0건일 때만 진행한다. 확인 창을 거쳤으면 가릴 구간(빈 목록 포함)을 보낸다.
    pii_spans: list[SpanModel] | None = Field(default=None, max_length=200)


@router.post("/qa/check-pii")
async def check_pii(body: QuestionBody, _: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    def detect() -> list[PiiSpan]:
        return svc.pii().detect(body.question)

    # 구간 위치는 함께 돌려주는 question(정규화된 글) 기준이다.
    return {"question": body.question, "spans": _spans(await asyncio.to_thread(detect))}


@router.post("/qa/ask")
async def ask(body: AskBody, user: WorkerDep, svc: ServicesDep) -> QaResult:
    pii = await asyncio.to_thread(svc.pii)
    confirmed = None if body.pii_spans is None else [s.to_span() for s in body.pii_spans]
    question = await svc.qa.prepare_question(pii, body.question, confirmed)
    return await svc.qa.ask(user, question, body.document_ids, body.session_id)


# ── 예산 ─────────────────────────────────────────────────────────────────────


@router.get("/budget/status")
async def budget_status(_: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.breaker.status()
