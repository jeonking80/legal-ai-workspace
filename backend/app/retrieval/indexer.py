"""문서 1건 → 검색 청크·임베딩 세그먼트·인용 단위 색인."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.models import (
    ChunkCitationUnit,
    CitationUnitRow,
    Document,
    DocumentChunk,
    EmbeddingSegment,
)
from app.ingestion.legal_chunker import ChunkedDocument, DocType, chunk_document
from app.retrieval.embedding import EmbeddingProvider, Segment
from app.retrieval.keywords import KeywordTokenizer

_NAMESPACE = uuid.UUID("5f0e4c1e-7a0b-4d0e-9a55-3c1f6f1b2a10")


@dataclass(frozen=True)
class CorpusLaws:
    """코퍼스에 실린 법령. 준용·참조가 코퍼스 안인지 판단하는 기준."""

    names: Mapping[str, str] = field(default_factory=dict)  # 법령명 → doc_key
    articles: Mapping[str, set[str]] = field(default_factory=dict)  # doc_key → 조 번호


@dataclass(frozen=True)
class PreparedIndex:
    chunked: ChunkedDocument
    tokens: list[list[str]]
    segments: list[list[Segment]]
    model_name: str


async def load_corpus_laws(conn: AsyncConnection) -> CorpusLaws:
    current = (Document.doc_type == "statute") & Document.superseded_at.is_(None)
    rows = await conn.execute(
        select(Document.title, Document.doc_key, CitationUnitRow.article_no)
        .join(CitationUnitRow, CitationUnitRow.document_id == Document.id)
        .where(current, Document.is_public_corpus)
        .distinct()
    )
    names: dict[str, str] = {}
    articles: dict[str, set[str]] = {}
    for title, doc_key, article_no in rows:
        names[title] = doc_key
        articles.setdefault(doc_key, set()).add(article_no)
    return CorpusLaws(names, articles)


class Indexer:
    def __init__(self, embedder: EmbeddingProvider, tokenizer: KeywordTokenizer) -> None:
        self._embedder = embedder
        self._tokenizer = tokenizer

    @property
    def model_name(self) -> str:
        return self._embedder.name

    def prepare(
        self, text: str, doc_type: DocType, id_prefix: str, laws: CorpusLaws
    ) -> PreparedIndex:
        """CPU 작업만 한다. DB 트랜잭션 밖(작업 스레드)에서 부른다."""
        chunked = chunk_document(text, doc_type, id_prefix, laws.names, laws.articles)
        return PreparedIndex(
            chunked,
            [self._tokenizer.tokens(c.content) for c in chunked.chunks],
            [self._embedder.embed_passage(c.content) for c in chunked.chunks],
            self._embedder.name,
        )


async def insert_index(
    conn: AsyncConnection, document_id: uuid.UUID, id_prefix: str, index: PreparedIndex
) -> None:
    unit_ids = {u.canonical_id: uuid.uuid4() for u in index.chunked.units}
    await conn.execute(
        insert(CitationUnitRow),
        [
            {
                "id": unit_ids[u.canonical_id],
                "document_id": document_id,
                "canonical_citation_id": u.canonical_id,
                "article_no": u.article_no,
                "paragraph_no": u.paragraph_no,
                "item_no": u.item_no,
                "content": u.content,
                "char_start": u.char_start,
                "char_end": u.char_end,
                "span_sha256": u.span_sha256,
            }
            for u in index.chunked.units
        ],
    )
    segments, links = [], []
    for i, (chunk, tokens) in enumerate(zip(index.chunked.chunks, index.tokens, strict=True)):
        # 다시 색인해도 같은 내용이면 같은 id: 프롬프트(=녹화 응답 키)가 바뀌지 않는다.
        digest = hashlib.sha256(chunk.content.encode()).hexdigest()
        chunk_id = uuid.uuid5(_NAMESPACE, f"{id_prefix}#{i}#{digest}")
        await conn.execute(
            insert(DocumentChunk).values(
                id=chunk_id,
                document_id=document_id,
                chunk_index=i,
                article_no=chunk.article_no,
                is_special_clause=chunk.is_special_clause,
                cross_references=list(chunk.cross_references),
                content=chunk.content,
                kiwi_tokens_tsv=func.to_tsvector("simple", " ".join(tokens)),
                char_start=chunk.char_start,
                char_end=chunk.char_end,
            )
        )
        segments += [
            {
                "id": uuid.uuid4(),
                "chunk_id": chunk_id,
                "segment_idx": n,
                "content_with_prefix": s.content_with_prefix,
                "token_count": s.token_count,
                "model_name": index.model_name,
                "embedding": s.vector,
            }
            for n, s in enumerate(index.segments[i])
        ]
        links += [{"chunk_id": chunk_id, "citation_unit_id": unit_ids[u]} for u in chunk.unit_ids]
    await conn.execute(insert(EmbeddingSegment), segments)
    await conn.execute(insert(ChunkCitationUnit), links)
