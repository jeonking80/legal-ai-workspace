"""정적 공개 코퍼스(manifest.json) 적재. app_owner 계정으로만 실행한다."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import Document, DocumentChunk, EmbeddingSegment
from app.ingestion.legal_chunker import chunk_document
from app.ingestion.parsers import parse_file
from app.retrieval.indexer import CorpusLaws, Indexer, insert_index


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    doc_key: str
    doc_type: Literal["statute", "contract", "precedent"]
    title: str
    source: str
    effective_date: date
    version: str
    phase: Literal[1, 2]
    path: str
    sha256: str

    @property
    def id_prefix(self) -> str:
        if self.doc_type == "precedent":  # doc_key 가 `대법원:2022다279795` 이다
            return f"precedent:{self.doc_key}"
        return f"{self.doc_type}:{self.doc_key}:{self.effective_date}"


def load_manifest(corpus_dir: Path) -> list[tuple[ManifestEntry, str]]:
    """해시가 다르면 적재하지 않는다(원문이 조용히 바뀌는 것을 막는다)."""
    raw = json.loads((corpus_dir / "manifest.json").read_text(encoding="utf-8"))
    loaded = []
    for item in raw["documents"]:
        entry = ManifestEntry.model_validate(item)
        path = corpus_dir / entry.path
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry.sha256:
            raise ValueError(f"manifest 의 해시와 다릅니다: {entry.path}")
        loaded.append((entry, parse_file(path.name, data).text))
    return loaded


def corpus_laws(documents: list[tuple[ManifestEntry, str]]) -> CorpusLaws:
    names, articles = {}, {}
    for entry, text in documents:
        if entry.doc_type == "statute":
            units = chunk_document(text, "statute", "x").units
            names[entry.title] = entry.doc_key
            articles[entry.doc_key] = {u.article_no for u in units if u.article_no}
    return CorpusLaws(names, articles)


async def ingest_corpus(
    engine: AsyncEngine, corpus_dir: Path, indexer: Indexer, *, force: bool = False
) -> list[str]:
    """새로 색인한 doc_key 를 돌려준다. 내용·판·모델이 같으면 건너뛴다."""
    documents = load_manifest(corpus_dir)
    laws = corpus_laws(documents)
    prepared = []
    for entry, text in documents:
        if force or not await _is_current(engine, entry, indexer.model_name):
            prepared.append(
                (entry, text, indexer.prepare(text, entry.doc_type, entry.id_prefix, laws))
            )
    async with engine.begin() as conn:
        for entry, text, index in prepared:
            # 같은 시행본을 다시 넣어도 과거 답변의 document_id 가 끊기지 않는다.
            document_id = uuid.uuid5(uuid.NAMESPACE_URL, entry.id_prefix)
            # 같은 시행본의 교정은 바꿔 넣고, 새 시행본이면 옛것을 검색에서만 뺀다.
            # 판례 id 에는 날짜가 없어, 선고일을 고치면 id 로 찾아야 한다.
            await conn.execute(
                delete(Document).where(
                    or_(
                        Document.id == document_id,
                        and_(
                            Document.doc_key == entry.doc_key,
                            Document.effective_date == entry.effective_date,
                        ),
                    )
                )
            )
            await conn.execute(
                update(Document)
                .where(Document.doc_key == entry.doc_key, Document.superseded_at.is_(None))
                .values(superseded_at=func.now())
            )
            await conn.execute(
                insert(Document).values(
                    id=document_id,
                    masked_text=text,
                    is_public_corpus=True,
                    file_sha256=entry.sha256,
                    **entry.model_dump(exclude={"path", "sha256"}),
                )
            )
            await insert_index(conn, document_id, entry.id_prefix, index)
    return [entry.doc_key for entry, _, _ in prepared]


async def _is_current(engine: AsyncEngine, entry: ManifestEntry, model_name: str) -> bool:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                select(Document.id)
                .join(DocumentChunk, DocumentChunk.document_id == Document.id)
                .join(EmbeddingSegment, EmbeddingSegment.chunk_id == DocumentChunk.id)
                .where(
                    Document.doc_key == entry.doc_key,
                    Document.superseded_at.is_(None),
                    Document.file_sha256 == entry.sha256,
                    Document.effective_date == entry.effective_date,
                    Document.version == entry.version,
                    Document.title == entry.title,
                    Document.source == entry.source,
                    EmbeddingSegment.model_name == model_name,
                )
                .limit(1)
            )
        ).first()
    return row is not None
