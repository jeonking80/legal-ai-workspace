"""하이브리드 검색: 정확 코사인(max-pool) + 형태소 키워드 → RRF 순위 결합.

RRF 점수는 순위에만 쓴다. 보류 판단은 max_cosine 과 keyword_coverage 로 한다.
"""

from __future__ import annotations

import copy
import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Self

from sqlalchemy import ColumnElement, and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncConnection

from app.citations.verifier import UnitRef
from app.db.models import (
    ChunkCitationUnit,
    CitationUnitRow,
    Document,
    DocumentChunk,
    EmbeddingSegment,
)
from app.retrieval.config import RetrievalConfig, SearchParams
from app.retrieval.embedding import EmbeddingProvider
from app.retrieval.keywords import KeywordTokenizer

CURRENT_PHASE = 2
# 질문에 적은 사건번호(`2022다279795`)
_CASE_NO = re.compile(r"(?<!\d)\d{2,4}(?!조)[가-힣]{1,3}\d{1,7}(?!\d)")
_K1, _B = 1.2, 0.75  # BM25 표준값


def _case_pattern(case_no: str) -> str:
    """병합 사건은 `2007다38908,38915` 처럼 뒤 번호의 연도·부호를 줄여 적는다."""
    head, serial = re.fullmatch(r"(\d+\D+)(\d+)", case_no).groups()  # type: ignore[union-attr]
    return f":{head}([0-9]+,)*{serial}(,|$)"


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    title: str
    version: str
    is_public: bool
    content: str
    cross_references: list[dict[str, Any]]
    units: list[UnitRef]
    is_precedent: bool = False


@dataclass(frozen=True)
class RetrievalResult:
    chunks: list[RetrievedChunk]  # 법령·계약서·올린 문서 다음에 판례
    # 보류 판단용. 판례는 뺀 값이다.
    max_cosine: float
    keyword_coverage: float  # 질의 낱말 중 한 청크에 함께 나온 비율의 최댓값


@dataclass(frozen=True)
class EncodedQuery:
    vector: list[float]
    # 질의 낱말마다 {낱말, 대응하는 법령 용어…}
    token_groups: list[set[str]]
    case_numbers: list[str] = field(default_factory=list)

    @property
    def tokens(self) -> list[str]:
        return sorted(set().union(*self.token_groups))


class HybridRetriever:
    def __init__(
        self, config: RetrievalConfig, embedder: EmbeddingProvider, tokenizer: KeywordTokenizer
    ) -> None:
        self.config = config
        self._embedder = embedder
        self._tokenizer = tokenizer
        # 낱말만 떼어 형태소 분석하면 `차임`→`차`처럼 깨지므로, 사전에는 색인에 있는 형태로 적는다.
        self._terms = {k: v.split() for k, v in config.legal_terms.items()}
        # 부사나 여러 형태소로 된 낱말은 토큰으로 나오지 않으므로 질문 글에서 직접 찾는다.
        self._phrases = [k for k in self._terms if len(k) > 1 and tokenizer.tokens(k) != [k]]

    def using(self, params: SearchParams) -> Self:
        """같은 모델과 사전을 쓰고 검색 수치만 바꾼 검색기."""
        other = copy.copy(self)
        other.config = self.config.model_copy(update=params.model_dump())
        return other

    def encode(self, query: str) -> EncodedQuery:
        """CPU 작업. 작업 스레드에서 부른다."""
        tokens = dict.fromkeys(self._tokenizer.tokens(query))
        groups = [{t, *self._terms.get(t, [])} for t in tokens]
        phrases = [k for k in self._phrases if k in query and k not in tokens]
        groups += [set(self._terms[k]) for k in phrases]
        terms = dict.fromkeys(w for t in [*tokens, *phrases] for w in self._terms.get(t, []))
        return EncodedQuery(
            self._embedder.embed_query(" ".join([query, *terms])), groups, _CASE_NO.findall(query)
        )

    def is_confident(self, result: RetrievalResult) -> bool:
        """False 면 LLM 을 부르지 않고 보류한다. 두 신호가 모두 낮을 때만 막는다."""
        cfg = self.config
        return bool(result.chunks) and (
            result.max_cosine >= cfg.min_cosine
            or result.keyword_coverage >= cfg.min_keyword_coverage
        )

    async def search(
        self, conn: AsyncConnection, query: EncodedQuery, private_ids: Sequence[uuid.UUID] = ()
    ) -> RetrievalResult:
        """private_ids: 호출자가 열람 권한을 확인한 비공개 문서만 넘긴다."""
        if not query.token_groups:  # `???`처럼 뜻 있는 낱말이 없으면 유사도도 의미가 없다
            return RetrievalResult([], 0.0, 0.0)
        cfg = self.config
        current = and_(
            Document.superseded_at.is_(None),
            Document.phase <= CURRENT_PHASE,
            or_(Document.is_public_corpus, Document.id.in_(private_ids)),
        )
        scope = and_(current, Document.doc_type != "precedent")
        by_vector = await self._vector_ranking(conn, query, scope)
        by_keyword = await self._keyword_ranking(conn, query, scope)
        scores: dict[uuid.UUID, float] = {}
        for ranking in ([c for c, _ in by_vector], by_keyword):
            for rank, chunk_id in enumerate(ranking, 1):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1 / (cfg.rrf_k + rank)
        top = sorted(scores, key=lambda c: (-scores[c], str(c)))[: cfg.context_chunks]
        chunks, coverage = await self._load(conn, top, query.token_groups)
        best = by_vector[0][1] if by_vector else 0.0
        precedents = await self._precedents(
            conn, query, and_(current, Document.doc_type == "precedent"), best
        )
        found, _ = await self._load(conn, precedents, [])
        return RetrievalResult(chunks + found, best, coverage)

    async def _precedents(
        self, conn: AsyncConnection, query: EncodedQuery, scope: ColumnElement[bool], best: float
    ) -> list[uuid.UUID]:
        """질문에 사건번호가 있으면 그 판례부터, 다음은 법령만큼 질문과 가까운 것."""
        ranked = await self._vector_ranking(conn, query, scope)
        named: list[uuid.UUID] = []
        if query.case_numbers:
            wanted = [Document.doc_key.op("~")(_case_pattern(n)) for n in query.case_numbers]
            rows = await self._vector_ranking(conn, query, and_(scope, or_(*wanted)))
            named = [chunk_id for chunk_id, _ in rows]
        floor = max(best - self.config.precedent_margin, self.config.min_cosine)
        close = [c for c, cosine in ranked if cosine >= floor]
        return list(dict.fromkeys([*named, *close]))[: self.config.precedent_chunks]

    async def _vector_ranking(
        self, conn: AsyncConnection, query: EncodedQuery, scope: ColumnElement[bool]
    ) -> list[tuple[uuid.UUID, float]]:
        distance = func.min(EmbeddingSegment.embedding.cosine_distance(query.vector))
        rows = await conn.execute(
            select(DocumentChunk.id, distance)
            .join(EmbeddingSegment, EmbeddingSegment.chunk_id == DocumentChunk.id)
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(scope, EmbeddingSegment.model_name == self._embedder.name)
            .group_by(DocumentChunk.id)
            .order_by(distance, DocumentChunk.id)
            .limit(self.config.top_k)
        )
        return [(chunk_id, 1.0 - float(d)) for chunk_id, d in rows]

    async def _keyword_ranking(
        self, conn: AsyncConnection, query: EncodedQuery, scope: ColumnElement[bool]
    ) -> list[uuid.UUID]:
        # 토큰은 \w+ 만 남긴 것이라 따옴표·연산자가 섞이지 않는다.
        tsquery = func.to_tsquery("simple", " | ".join(f"'{t}'" for t in query.tokens))
        tsv = DocumentChunk.kiwi_tokens_tsv
        count, average = (
            await conn.execute(
                select(func.count(), func.avg(func.length(tsv)))
                .select_from(DocumentChunk)
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(scope)
            )
        ).one()
        entry = func.unnest(tsv).table_valued("lexeme", "positions", "weights").lateral()
        rows = await conn.execute(
            select(
                DocumentChunk.id,
                func.length(tsv),
                entry.c.lexeme,
                func.cardinality(entry.c.positions),
            )
            .select_from(DocumentChunk)
            .join(Document, Document.id == DocumentChunk.document_id)
            .join(entry, true())
            .where(scope, tsv.op("@@")(tsquery), entry.c.lexeme.in_(query.tokens))
        )
        # ts_rank 는 드문 낱말에 가중치를 주지 않아 BM25 로 매긴다.
        hits: dict[str, list[tuple[uuid.UUID, int, int]]] = {}
        for chunk_id, length, lexeme, frequency in rows:
            hits.setdefault(lexeme, []).append((chunk_id, length, frequency))
        scores: dict[uuid.UUID, float] = {}
        for found in hits.values():
            idf = math.log(1 + (count - len(found) + 0.5) / (len(found) + 0.5))
            for chunk_id, length, tf in found:
                norm = _K1 * (1 - _B + _B * length / float(average))
                scores[chunk_id] = scores.get(chunk_id, 0.0) + idf * tf * (_K1 + 1) / (tf + norm)
        return sorted(scores, key=lambda c: (-scores[c], str(c)))[: self.config.top_k]

    async def load(self, conn: AsyncConnection, ids: Sequence[uuid.UUID]) -> list[RetrievedChunk]:
        """앞서 찾은 청크를 순서대로 다시 읽는다. 없어진 것은 빼고 돌려준다."""
        rows = await conn.scalars(select(DocumentChunk.id).where(DocumentChunk.id.in_(ids)))
        present = set(rows)
        return (await self._load(conn, [i for i in ids if i in present], []))[0]

    @staticmethod
    async def _load(
        conn: AsyncConnection, ids: list[uuid.UUID], groups: list[set[str]]
    ) -> tuple[list[RetrievedChunk], float]:
        rows = await conn.execute(
            select(
                DocumentChunk.id,
                DocumentChunk.content,
                DocumentChunk.cross_references,
                func.tsvector_to_array(DocumentChunk.kiwi_tokens_tsv).label("lexemes"),
                Document.id.label("document_id"),
                Document.title,
                Document.version,
                Document.is_public_corpus,
                Document.doc_type,
            )
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(DocumentChunk.id.in_(ids))
        )
        found = {row.id: row for row in rows}
        units: dict[uuid.UUID, list[UnitRef]] = {i: [] for i in ids}
        for row in await conn.execute(
            select(ChunkCitationUnit.chunk_id, CitationUnitRow)
            .join(CitationUnitRow, CitationUnitRow.id == ChunkCitationUnit.citation_unit_id)
            .where(ChunkCitationUnit.chunk_id.in_(ids))
            .order_by(CitationUnitRow.char_start, CitationUnitRow.char_end.desc())
        ):
            units[row.chunk_id].append(
                UnitRef(
                    unit_id=row.id,
                    document_id=row.document_id,
                    canonical_id=row.canonical_citation_id,
                    content=row.content,
                    char_start=row.char_start,
                )
            )
        coverage = (
            max(
                (
                    sum(bool(g & set(r.lexemes)) for g in groups) / len(groups)
                    for r in found.values()
                ),
                default=0.0,
            )
            if groups
            else 0.0
        )
        return [
            RetrievedChunk(
                chunk_id=i,
                document_id=found[i].document_id,
                title=found[i].title,
                version=found[i].version,
                is_public=found[i].is_public_corpus,
                content=found[i].content,
                cross_references=found[i].cross_references,
                units=units[i],
                is_precedent=found[i].doc_type == "precedent",
            )
            for i in ids
        ], coverage
