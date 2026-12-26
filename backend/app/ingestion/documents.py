"""비공개 업로드 문서: 접수 → 개인정보 검수 → 마스킹본 색인 → 원본 폐기, 열람 권한."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser, ForbiddenError
from app.core.errors import AppError
from app.db.models import CitationUnitRow, Document, DraftRun
from app.ingestion.parsers import normalize, parse_file
from app.pii.engine import PiiEngine, PiiSpan, mask
from app.pii.patterns import scan_kinds
from app.pii.review_store import EphemeralReviewStore, ReviewSession
from app.retrieval.indexer import Indexer, PreparedIndex, insert_index, load_corpus_laws

UploadType = Literal["contract", "case_doc"]


class DocumentNotFoundError(AppError):
    code = "DOCUMENT_NOT_FOUND"
    http_status = 404


class UnmaskedPiiError(AppError):
    code = "UNMASKED_PII"
    http_status = 422


def reject_unmasked(*texts: str) -> None:
    """가린 뒤에도 번호·이메일이 남아 있으면 저장·검색·LLM 호출 전에 막는다."""
    left = sorted(set().union(*map(scan_kinds, texts)))
    if left:
        raise UnmaskedPiiError(f"가려지지 않은 개인정보가 있습니다: {', '.join(left)}")


@dataclass(frozen=True)
class PendingReview:
    session: ReviewSession
    warnings: list[str]


def id_prefix_of(doc_type: UploadType, document_id: uuid.UUID) -> str:
    return f"{doc_type}:{document_id}:v1"


async def store_document(
    conn: AsyncConnection,
    document_id: uuid.UUID,
    doc_type: UploadType,
    title_masked: str,
    text_masked: str,
    uploaded_by: uuid.UUID,
    index: PreparedIndex,
) -> None:
    await conn.execute(
        insert(Document).values(
            id=document_id,
            doc_type=doc_type,
            title=title_masked,
            source="사용자 업로드",
            version="1",
            masked_text=text_masked,
            file_sha256=hashlib.sha256(text_masked.encode()).hexdigest(),
            uploaded_by=uploaded_by,
        )
    )
    await insert_index(conn, document_id, id_prefix_of(doc_type, document_id), index)


class DocumentService:
    def __init__(self, engine: AsyncEngine, store: EphemeralReviewStore, indexer: Indexer) -> None:
        self._engine = engine
        self._store = store
        self._indexer = indexer

    async def upload(
        self, user: CurrentUser, pii: PiiEngine, filename: str, data: bytes
    ) -> PendingReview:
        # 파일명은 제목 초안으로만 쓰고, 본문과 똑같이 검수 대상으로 둔다.
        stem = re.sub(r"\.[^.]*$", "", re.split(r"[\\/]", filename)[-1])
        title = normalize(stem.replace("_", " "))
        parsed = await asyncio.to_thread(parse_file, filename, data)
        text_spans, title_spans = await asyncio.to_thread(
            lambda: (pii.detect(parsed.text), pii.detect(title))
        )
        session = self._store.create(
            user.id,
            text=parsed.text,
            title=title or "제목 없음",
            text_spans=text_spans,
            title_spans=title_spans,
        )
        return PendingReview(session, parsed.warnings)

    async def confirm(
        self,
        user: CurrentUser,
        review_session_id: uuid.UUID,
        doc_type: UploadType,
        text_spans: Sequence[PiiSpan],
        title_spans: Sequence[PiiSpan],
    ) -> uuid.UUID:
        async def commit(session: ReviewSession) -> uuid.UUID:
            body = mask(session.original_text, text_spans)
            title = mask(session.original_title, title_spans)
            # 남겨 두면 이 문서를 쓰는 모든 질문이 LLM 게이트웨이에서 막히므로 저장 전에 돌려보낸다.
            reject_unmasked(body.text, title.text)
            document_id = uuid.uuid4()
            async with self._engine.connect() as conn:
                laws = await load_corpus_laws(conn)
            index = await asyncio.to_thread(
                self._indexer.prepare,
                body.text,
                doc_type,
                id_prefix_of(doc_type, document_id),
                laws,
            )
            async with self._engine.begin() as conn:
                await store_document(
                    conn, document_id, doc_type, title.text, body.text, user.id, index
                )
                for event, detail in (
                    ("DOCUMENT_UPLOADED", {"doc_type": doc_type}),
                    (
                        "PII_REVIEW_COMPLETED_ORIGINAL_PURGED",
                        {"masked": body.counts, "title_masked": title.counts},
                    ),
                ):
                    await write_audit(
                        conn,
                        event,
                        actor_role=user.role,
                        actor_id=user.id,
                        target_type="document",
                        target_id=str(document_id),
                        detail=detail,
                    )
            return document_id

        return await self._store.finalize(review_session_id, user.id, commit)

    async def purge_expired(self) -> int:
        expired = self._store.purge()
        if expired:
            async with self._engine.begin() as conn:
                for session_id in expired:
                    await write_audit(
                        conn,
                        "PII_TEMP_EXPIRED_PURGED",
                        actor_role="system",
                        target_type="review_session",
                        target_id=str(session_id),
                    )
        return len(expired)

    async def list_visible(self, user: CurrentUser) -> list[dict[str, Any]]:
        query = select(
            Document.id,
            Document.doc_key,
            Document.doc_type,
            Document.title,
            Document.source,
            Document.effective_date,
            Document.version,
            Document.is_public_corpus,
            Document.created_at,
        ).where(Document.superseded_at.is_(None))
        if user.role != "admin":
            query = query.where(or_(Document.is_public_corpus, Document.uploaded_by == user.id))
        async with self._engine.connect() as conn:
            rows = await conn.execute(query.order_by(Document.is_public_corpus, Document.title))
            return [dict(r) for r in rows.mappings()]

    async def get(self, user: CurrentUser, document_id: uuid.UUID) -> dict[str, Any]:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(select(Document.__table__).where(Document.id == document_id))
            ).first()
            if row is None:
                raise DocumentNotFoundError("문서를 찾을 수 없습니다")
            if not row.is_public_corpus and row.uploaded_by != user.id:
                if user.role == "admin":
                    await write_audit(
                        conn,
                        "ADMIN_UPLOADED_DOC_VIEWED",
                        actor_role=user.role,
                        actor_id=user.id,
                        target_type="document",
                        target_id=str(document_id),
                    )
                elif not await _reviews(conn, user, document_id):
                    raise ForbiddenError("이 문서를 볼 권한이 없습니다")
            units = await conn.execute(
                select(
                    CitationUnitRow.id,
                    CitationUnitRow.canonical_citation_id,
                    CitationUnitRow.article_no,
                    CitationUnitRow.paragraph_no,
                    CitationUnitRow.item_no,
                    CitationUnitRow.char_start,
                    CitationUnitRow.char_end,
                )
                .where(CitationUnitRow.document_id == document_id)
                .order_by(CitationUnitRow.char_start, CitationUnitRow.char_end.desc())
            )
            return {
                "id": row.id,
                "doc_type": row.doc_type,
                "title": row.title,
                "source": row.source,
                "effective_date": row.effective_date,
                "version": row.version,
                "is_public_corpus": row.is_public_corpus,
                "text": row.masked_text,
                "citation_units": [dict(u) for u in units.mappings()],
                "pseudonym_hints": [] if row.is_public_corpus else token_hints(row.masked_text),
            }


async def _reviews(conn: AsyncConnection, user: CurrentUser, document_id: uuid.UUID) -> bool:
    """이 문서가 첨부된 초안의 배정 검토자인가. 열람만 되고 질의·첨부에는 쓸 수 없다."""
    if user.role != "reviewer":
        return False
    found = await conn.scalar(
        select(DraftRun.id)
        .where(
            DraftRun.reviewer_id == user.id,
            DraftRun.attached_doc_ids.contains([str(document_id)]),
        )
        .limit(1)
    )
    return found is not None


async def check_selectable(
    conn: AsyncConnection, user: CurrentUser, document_ids: Sequence[uuid.UUID]
) -> list[uuid.UUID]:
    """질의에 쓸 비공개 문서. 본인이 올린 것만 허용한다."""
    if not document_ids:
        return []
    rows = {
        r.id: r
        for r in await conn.execute(
            select(Document.id, Document.is_public_corpus, Document.uploaded_by).where(
                Document.id.in_(document_ids)
            )
        )
    }
    private = []
    for document_id in dict.fromkeys(document_ids):
        row = rows.get(document_id)
        if row is None:
            raise DocumentNotFoundError("선택한 문서를 찾을 수 없습니다")
        if row.is_public_corpus:
            continue  # 공개 자료는 언제나 검색 대상이다
        if row.uploaded_by != user.id:
            raise ForbiddenError("이 문서를 볼 권한이 없습니다")
        private.append(document_id)
    return private


_TOKEN = re.compile(r"\[(?:인물|연락처|주소|계좌|식별번호)(?:[A-Z]+|\d+)\]")


def token_hints(masked_text: str) -> list[dict[str, str]]:
    """가명마다 처음 나온 줄. 저장하지 않고 마스킹본에서 그때그때 뽑는다."""
    hints: dict[str, str] = {}
    for line in masked_text.splitlines():
        for m in _TOKEN.finditer(line):
            hints.setdefault(m[0], line.strip()[:120])
    return [{"token": token, "hint": hint} for token, hint in hints.items()]
