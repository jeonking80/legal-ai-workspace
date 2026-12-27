from __future__ import annotations

import asyncio
import uuid
from functools import partial
from typing import Annotated, Any, Self

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from starlette.datastructures import UploadFile

from app.agents.content import EditedDraft
from app.agents.drafts import PSEUDONYM_NOTICE, DraftType
from app.agents.states import DraftStatus
from app.api.deps import SESSION_COOKIE, ReviewerDep, Services, ServicesDep, UserDep, WorkerDep
from app.core import auth
from app.core.errors import AppError
from app.ingestion.documents import UploadType
from app.ingestion.parsers import MAX_FILE_BYTES, FileTooLargeError, normalize
from app.pii.engine import PiiKind, PiiSpan
from app.qa.service import MAX_QUESTION_CHARS, QaResult, prepare_text

router = APIRouter(prefix="/api")
# 멀티파트 경계·헤더 여유분
MAX_EDIT_CHARS = 50_000
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 64 * 1024


_NORMALIZE = BeforeValidator(lambda v: normalize(v) if isinstance(v, str) else v)
Normalized = Annotated[str, _NORMALIZE]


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


async def _detect(svc: Services, text: str) -> list[PiiSpan]:
    return await asyncio.to_thread((await svc.pii()).detect, text)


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
    pii = await svc.pii()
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
        _NORMALIZE,
        Field(min_length=2, max_length=MAX_QUESTION_CHARS),
    ]


class AskBody(QuestionBody):
    document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)
    session_id: uuid.UUID | None = None
    # 생략하면 자동 탐지 0건일 때만 진행한다. 확인 창을 거쳤으면 가릴 구간(빈 목록 포함)을 보낸다.
    pii_spans: list[SpanModel] | None = Field(default=None, max_length=200)


@router.post("/qa/check-pii")
async def check_pii(body: QuestionBody, _: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    spans = await _detect(svc, body.question)
    # 구간 위치는 함께 돌려주는 question(정규화된 글) 기준이다.
    return {"question": body.question, "spans": _spans(spans)}


@router.post("/qa/ask")
async def ask(body: AskBody, user: WorkerDep, svc: ServicesDep) -> QaResult:
    pii = await svc.pii()
    confirmed = None if body.pii_spans is None else [s.to_span() for s in body.pii_spans]
    question = await prepare_text(pii, body.question, confirmed)
    return await svc.qa.ask(user, question, body.document_ids, body.session_id)


# ── 개인정보 확인 ────────────────────────────────────────────────────────────


class PiiCheckBody(_Body):
    text: Annotated[
        str,
        _NORMALIZE,
        Field(min_length=1, max_length=10_000),
    ]


@router.post("/pii/check")
async def check_text_pii(body: PiiCheckBody, _: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    """반려 의견·초안 수정처럼 질문보다 긴 글의 확인 창에 쓴다. 저장하지 않는다."""
    spans = await _detect(svc, body.text)
    # 구간 위치는 함께 돌려주는 text(정규화된 글) 기준이다.
    return {"text": body.text, "spans": _spans(spans)}


# ── 서면 초안 ────────────────────────────────────────────────────────────────

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Facts = Annotated[
    str,
    _NORMALIZE,
    Field(min_length=10, max_length=10_000),
]


class DraftBody(_Body):
    doc_type: DraftType
    facts: Facts
    document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=5)
    previous_id: uuid.UUID | None = None


@router.post("/drafts")
async def create_draft(body: DraftBody, user: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    session = await svc.drafts.create(
        user,
        body.doc_type,
        body.facts,
        body.document_ids,
        partial(_detect, svc),
        body.previous_id,
    )
    return {
        "draft_id": session.id,
        "started_at": session.context.started_at,
        "facts": session.original_text,
        "spans": _spans(session.text_spans),
    }


class DraftSpansBody(_Body):
    spans: list[SpanModel] = Field(max_length=1_000)


@router.post("/drafts/{draft_id}/preview")
async def preview_draft(
    draft_id: uuid.UUID, body: DraftSpansBody, user: WorkerDep, svc: ServicesDep
) -> dict[str, Any]:
    return await svc.drafts.preview(user, draft_id, [s.to_span() for s in body.spans])


class ConfirmDraftBody(DraftSpansBody):
    # preview 가 돌려준 값. 매칭할 때 본 글과 확정하는 글이 같은지 확인한다.
    facts_sha256: Sha256
    # {출처: {문서 가명: 케이스 별칭}}. 인물은 모두, 그 밖은 합칠 것만 보낸다.
    aliases: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=6)


@router.post("/drafts/{draft_id}/confirm-pii-and-binding", status_code=201)
async def confirm_draft(
    draft_id: uuid.UUID, body: ConfirmDraftBody, user: WorkerDep, svc: ServicesDep
) -> dict[str, uuid.UUID]:
    spans = [s.to_span() for s in body.spans]
    await svc.drafts.confirm(user, draft_id, spans, body.facts_sha256, body.aliases)
    return {"draft_id": draft_id}


@router.get("/drafts")
async def list_drafts(user: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.drafts.list_visible(user)


@router.get("/drafts/{draft_id}")
async def get_draft(draft_id: uuid.UUID, user: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.drafts.get(user, draft_id)


@router.get("/reviewers")
async def reviewers(user: WorkerDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.drafts.reviewers(user)


class AssignBody(_Body):
    reviewer_id: uuid.UUID


@router.post("/drafts/{draft_id}/assign-reviewer", status_code=204)
async def assign_reviewer(
    draft_id: uuid.UUID, body: AssignBody, user: WorkerDep, svc: ServicesDep
) -> None:
    await svc.drafts.assign_reviewer(user, draft_id, body.reviewer_id)


class ApproveBody(_Body):
    expected_content_sha256: Sha256


@router.post("/drafts/{draft_id}/approve")
async def approve_draft(
    draft_id: uuid.UUID, body: ApproveBody, user: UserDep, svc: ServicesDep
) -> dict[str, str]:
    await svc.drafts.approve(user, draft_id, body.expected_content_sha256)
    return {"status": "APPROVED", "pseudonym_notice": PSEUDONYM_NOTICE}


@router.post("/drafts/{draft_id}/run")
async def run_draft(draft_id: uuid.UUID, user: WorkerDep, svc: ServicesDep) -> dict[str, Any]:
    """한 단계만 실행한다. status 가 실행 단계인 동안 되풀이해 부른다."""
    return await svc.workflow.run(user, draft_id)


class EditedParagraphBody(_Body):
    text: Annotated[Normalized, Field(min_length=1, max_length=3_000)]
    citation_ids: list[str] = Field(default_factory=list, max_length=20)


class EditedSectionBody(_Body):
    heading: Annotated[Normalized, Field(max_length=200)]
    paragraphs: list[EditedParagraphBody] = Field(min_length=1, max_length=50)


class EditBody(_Body):
    expected_content_sha256: Sha256
    title: Annotated[Normalized, Field(min_length=1, max_length=200)]
    sections: list[EditedSectionBody] = Field(min_length=1, max_length=30)
    # 탐지된 부분이 개인정보가 아니라고 사용자가 확인했음. 번호·이메일 형식은 그래도 막는다.
    pii_confirmed: bool = False

    @model_validator(mode="after")
    def _limit_total(self) -> Self:
        texts = [self.title, *(s.heading for s in self.sections)]
        texts += [p.text for s in self.sections for p in s.paragraphs]
        if sum(map(len, texts)) > MAX_EDIT_CHARS:
            raise ValueError(f"초안은 {MAX_EDIT_CHARS:,}자까지 저장할 수 있습니다")
        return self


@router.post("/drafts/{draft_id}/edit", status_code=204)
async def edit_draft(
    draft_id: uuid.UUID, body: EditBody, user: WorkerDep, svc: ServicesDep
) -> None:
    await svc.workflow.check_editable(user, draft_id, DraftStatus.USER_EDITING)
    edited = EditedDraft.model_validate(
        body.model_dump(exclude={"expected_content_sha256", "pii_confirmed"})
    )
    pii = await svc.pii()
    await prepare_text(pii, "\n".join(edited.texts()), [] if body.pii_confirmed else None, "초안")
    await svc.workflow.edit(user, draft_id, edited, body.expected_content_sha256)


class ReviseBody(_Body):
    instruction: Annotated[Normalized, Field(max_length=2_000)] | None = None
    pii_spans: list[SpanModel] | None = Field(default=None, max_length=200)


@router.post("/drafts/{draft_id}/revise", status_code=204)
async def revise_draft(
    draft_id: uuid.UUID, body: ReviseBody, user: WorkerDep, svc: ServicesDep
) -> None:
    await svc.workflow.check_editable(user, draft_id, DraftStatus.DRAFT_GENERATION)
    instruction = None
    if body.instruction:
        pii = await svc.pii()
        confirmed = None if body.pii_spans is None else [s.to_span() for s in body.pii_spans]
        instruction = await prepare_text(pii, body.instruction, confirmed, "지시")
    await svc.workflow.revise(user, draft_id, instruction)


class RejectBody(_Body):
    feedback: Annotated[
        str,
        _NORMALIZE,
        Field(min_length=2, max_length=2_000),
    ]
    pii_spans: list[SpanModel] | None = Field(default=None, max_length=200)


@router.post("/drafts/{draft_id}/reject", status_code=204)
async def reject_draft(
    draft_id: uuid.UUID, body: RejectBody, user: ReviewerDep, svc: ServicesDep
) -> None:
    await svc.drafts.check_rejectable(user, draft_id)
    pii = await svc.pii()
    confirmed = None if body.pii_spans is None else [s.to_span() for s in body.pii_spans]
    feedback = await prepare_text(pii, body.feedback, confirmed, "의견")
    await svc.drafts.reject(user, draft_id, feedback)


# ── 예산 ─────────────────────────────────────────────────────────────────────


@router.get("/budget/status")
async def budget_status(_: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.breaker.status()
