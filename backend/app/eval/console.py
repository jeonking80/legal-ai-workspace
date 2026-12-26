"""평가 화면: 실행 결과 조회·비교, 사람 판정, 정답지 검수."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Select, func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser
from app.core.errors import AppError
from app.db.models import (
    CitationUnitRow,
    Document,
    EvalDataset,
    EvalDatasetReview,
    EvalRun,
    EvalRunItem,
    PromptSearchConfig,
    User,
)
from app.eval.base import Actor, EvalError, EvalNotFoundError, latest_reviews
from app.eval.compare import (
    Outcome,
    config_changes,
    ensure_comparable,
    headline,
    item_changes,
    pending_count,
    tag_counts,
)
from app.eval.dataset import (
    DRAFT_SCENARIOS,
    SCENARIOS,
    Dataset,
    DraftDataset,
    DraftItem,
    ItemBase,
    NormalItem,
    load_dataset,
    load_draft_dataset,
)
from app.eval.drafts import score_draft
from app.eval.runner import review
from app.ingestion.legal_chunker import chunk_document

MAX_RUNS = 200
_RUN_COLUMNS = (
    EvalRun.id,
    EvalRun.item_ids,
    EvalRun.config_json,
    EvalRun.purpose,
    EvalRun.llm_mode,
    EvalRun.model,
    EvalRun.repeat_count,
    EvalRun.metrics_json,
    EvalRun.status,
    EvalRun.stop_report,
    EvalRun.created_at,
    EvalRun.finished_at,
    EvalRun.dataset_id,
    EvalRun.cache_read_bypassed,
    PromptSearchConfig.version_tag,
    select(func.count())
    .where(EvalRunItem.eval_run_id == EvalRun.id)
    .scalar_subquery()
    .label("done"),
    EvalDataset.name.label("dataset"),
    EvalDataset.scenario,
    EvalDataset.version,
    EvalDataset.items_sha256,
)


class DatasetItemChangedError(AppError):
    code = "DATASET_ITEM_CHANGED"
    http_status = 409


class EvalConsole:
    def __init__(self, engine: AsyncEngine, reader: AsyncEngine, evals_dir: Path) -> None:
        """engine 은 평가 표 계정, reader 는 공개 자료를 읽는 일반 계정."""
        self._engine = engine
        self._reader = reader
        self._evals_dir = evals_dir

    # ── 실행 결과 ───────────────────────────────────────────────────────────

    async def runs(self) -> list[dict[str, Any]]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(_runs().order_by(EvalRun.created_at.desc()).limit(MAX_RUNS))
            return [_summary(r) for r in rows]

    async def run(self, run_id: uuid.UUID) -> dict[str, Any]:
        async with self._engine.connect() as conn:
            run = await _load(conn, run_id)
            items = await _dataset(conn, run)
            rows = await conn.execute(
                select(
                    EvalRunItem.item_id,
                    EvalRunItem.repeat_idx,
                    EvalRunItem.auto_verdict,
                    EvalRunItem.human_verdict,
                    EvalRunItem.error_tags,
                    EvalRunItem.human_tags,
                    EvalRunItem.rubric_scores,
                )
                .where(EvalRunItem.eval_run_id == run_id)
                .order_by(EvalRunItem.item_id, EvalRunItem.repeat_idx)
            )
            return {
                **_summary(run),
                "stop_report": run.stop_report,
                "items": [{**_judged(r), "title": _title(items[r.item_id])} for r in rows],
            }

    async def item(self, run_id: uuid.UUID, item_id: str, repeat: int) -> dict[str, Any]:
        async with self._engine.connect() as conn:
            run = await _load(conn, run_id)
            items = await _dataset(conn, run)
            row = (
                await conn.execute(
                    select(EvalRunItem).where(
                        EvalRunItem.eval_run_id == run_id,
                        EvalRunItem.item_id == item_id,
                        EvalRunItem.repeat_idx == repeat - 1,
                    )
                )
            ).one_or_none()
        if row is None:
            raise EvalNotFoundError("해당 문항의 결과가 없습니다")
        body = row.answer_json
        return {
            **_judged(row),
            "title": _title(items[item_id]),
            "expected": items[item_id].model_dump(mode="json"),
            "answer": body.get("answer"),
            "draft": body.get("draft"),
            "checks": row.citation_report.get("checks"),
        }

    async def compare(self, base_id: uuid.UUID, target_id: uuid.UUID) -> dict[str, Any]:
        async with self._engine.connect() as conn:
            base, target = await _load(conn, base_id), await _load(conn, target_id)
            ensure_comparable(base, target)
            items = await _dataset(conn, base)
            outcomes = [await _outcomes(conn, i) for i in (base_id, target_id)]
        changes = item_changes(*outcomes)
        return {
            "base": _summary(base),
            "target": _summary(target),
            "config_changes": config_changes(_conditions(base), _conditions(target)),
            "tags": tag_counts(*outcomes),
            "items": [{**c, "title": _title(items[c["item_id"]])} for c in changes],
        }

    async def judge(
        self,
        user: CurrentUser,
        run_id: uuid.UUID,
        item_id: str,
        repeat: int,
        *,
        verdict: Literal["pass", "fail"] | None,
        scores: Mapping[str, int] | None,
        tags: Sequence[str] | None,
        reason: str,
    ) -> None:
        async with self._engine.connect() as conn:
            scenario = (await _load(conn, run_id)).scenario
        actor = Actor(user.role, user.id)
        at = (self._engine, run_id, item_id, repeat)
        if scenario == "B":
            if verdict is not None:
                raise EvalError("서면 초안은 다섯 축의 점수로 채점합니다")
            await score_draft(*at, scores, reason, tags=tags, actor=actor)
        else:
            if scores is not None:
                raise EvalError("질의응답은 통과·실패로 판정합니다")
            await review(*at, verdict, reason, tags=tags, actor=actor)

    # ── 정답지 검수 ─────────────────────────────────────────────────────────

    async def datasets(self) -> list[dict[str, Any]]:
        loaded = {n: await self._file(n) for n in (*SCENARIOS, *DRAFT_SCENARIOS)}
        async with self._engine.connect() as conn:
            reviews = await latest_reviews(
                conn, (i.sha256 for d in loaded.values() for i in d.items)
            )
        result = []
        for name, dataset in loaded.items():
            found = [reviews[i.sha256] for i in dataset.items if i.sha256 in reviews]
            result.append(
                {
                    "name": name,
                    "description": dataset.description,
                    "version": dataset.version,
                    "total": len(dataset.items),
                    "correct": sum(r.correct for r in found),
                    "wrong": sum(not r.correct for r in found),
                }
            )
        return result

    async def dataset(self, name: str) -> dict[str, Any]:
        dataset = await self._file(name)
        evidence = await self._evidence(dataset.items)
        async with self._engine.connect() as conn:
            reviews = await latest_reviews(conn, (i.sha256 for i in dataset.items))
            names: dict[uuid.UUID, str] = {
                r.id: r.name
                for r in await conn.execute(
                    select(User.id, User.name).where(
                        User.id.in_({r.reviewer_id for r in reviews.values()})
                    )
                )
            }
        return {
            "name": name,
            "description": dataset.description,
            "version": dataset.version,
            "items": [
                {
                    "sha256": i.sha256,
                    "title": _title(i),
                    "expected": i.model_dump(mode="json"),
                    "evidence": [
                        {"id": c, "text": evidence.get(c) or _local_text(i, c)}
                        for c in _citations(i)
                    ],
                    "review": _review(reviews.get(i.sha256), names),
                }
                for i in dataset.items
            ],
        }

    async def review_item(
        self, user: CurrentUser, name: str, item_id: str, sha256: str, correct: bool, note: str
    ) -> None:
        dataset = await self._file(name)
        item: ItemBase | None = next((i for i in dataset.items if i.id == item_id), None)
        if item is None:
            raise EvalNotFoundError("평가셋에 없는 문항입니다")
        if item.sha256 != sha256:
            raise DatasetItemChangedError("그사이 문항이 바뀌었습니다. 새로 고친 뒤 다시 봐 주세요")
        if not correct and not note.strip():
            raise EvalError("무엇이 틀렸는지 메모를 적어 주세요")
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(EvalDatasetReview).values(
                    dataset_name=name,
                    item_id=item_id,
                    item_sha256=sha256,
                    correct=correct,
                    note=note.strip(),
                    reviewer_id=user.id,
                )
            )
            await write_audit(
                conn,
                "EVAL_DATASET_REVIEWED",
                actor_role=user.role,
                actor_id=user.id,
                target_type="eval_dataset_item",
                target_id=f"{name}/{item_id}",
                detail={"sha256": sha256, "correct": correct, "note": note.strip()},
            )

    async def _file(self, name: str) -> Dataset | DraftDataset:
        if name in SCENARIOS:
            return await asyncio.to_thread(load_dataset, self._evals_dir, name)
        if name in DRAFT_SCENARIOS:
            return await asyncio.to_thread(load_draft_dataset, self._evals_dir, name)
        raise EvalNotFoundError("없는 평가셋입니다")

    async def _evidence(self, items: Iterable[ItemBase]) -> dict[str, str]:
        """정답 근거로 적힌 공개 자료의 원문."""
        wanted = {c for i in items for c in _citations(i)}
        async with self._reader.connect() as conn:
            rows = await conn.execute(
                select(CitationUnitRow.canonical_citation_id, CitationUnitRow.content)
                .join(Document, Document.id == CitationUnitRow.document_id)
                .where(
                    CitationUnitRow.canonical_citation_id.in_(wanted),
                    Document.is_public_corpus,
                    Document.superseded_at.is_(None),
                )
            )
            return {r.canonical_citation_id: r.content for r in rows}


def _runs() -> Select[Any]:
    return (
        select(*_RUN_COLUMNS)
        .join(EvalDataset, EvalDataset.id == EvalRun.dataset_id)
        .outerjoin(PromptSearchConfig, PromptSearchConfig.id == EvalRun.config_id)
    )


async def _load(conn: AsyncConnection, run_id: uuid.UUID) -> Any:
    run = (await conn.execute(_runs().where(EvalRun.id == run_id))).one_or_none()
    if run is None:
        raise EvalNotFoundError("평가 실행 기록을 찾을 수 없습니다")
    return run


async def _dataset(conn: AsyncConnection, run: Any) -> dict[str, ItemBase]:
    """실행할 때 남긴 내용. 그 뒤에 파일이 바뀌었어도 그때의 문항을 보여 준다."""
    raw = await conn.scalar(select(EvalDataset.items_json).where(EvalDataset.id == run.dataset_id))
    model = DraftDataset if run.scenario == "B" else Dataset
    return {i.id: i for i in model.model_validate(raw).items}


async def _outcomes(conn: AsyncConnection, run_id: uuid.UUID) -> list[Outcome]:
    rows = await conn.execute(
        select(
            EvalRunItem.item_id,
            EvalRunItem.auto_verdict,
            EvalRunItem.human_verdict,
            EvalRunItem.rubric_scores,
            EvalRunItem.human_tags,
        )
        .where(EvalRunItem.eval_run_id == run_id)
        .order_by(EvalRunItem.item_id)
    )
    return [
        Outcome(r.item_id, r.human_verdict or r.auto_verdict, r.rubric_scores, r.human_tags)
        for r in rows
    ]


def _conditions(run: Any) -> dict[str, Any]:
    return {
        "llm_mode": run.llm_mode,
        "purpose": run.purpose,
        "model": run.model,
        "cache_read_bypassed": run.cache_read_bypassed,
        "settings": run.version_tag,
        **run.config_json,
    }


def _summary(run: Any) -> dict[str, Any]:
    metrics = run.metrics_json
    return {
        "id": run.id,
        "dataset": run.dataset,
        "scenario": run.scenario,
        "version": run.version,
        "items_sha256": run.items_sha256,
        "item_ids": run.item_ids,
        "repeat_count": run.repeat_count,
        "status": run.status,
        "settings": run.version_tag,
        "done": run.done,
        "llm_mode": run.llm_mode,
        "model": run.model,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
        "is_measurement": bool(metrics and metrics["is_measurement"]),
        "headline": headline(run.scenario, metrics),
        "pending": pending_count(run.scenario, metrics),
        "spent": metrics["spent"] if metrics else None,
    }


def _judged(row: Any) -> dict[str, Any]:
    return {
        "item_id": row.item_id,
        "repeat": row.repeat_idx + 1,
        "auto_verdict": row.auto_verdict,
        "human_verdict": row.human_verdict,
        "auto_tags": row.error_tags,
        "human_tags": row.human_tags,
        "scores": row.rubric_scores,
    }


def _title(item: ItemBase) -> str:
    return item.situation if isinstance(item, DraftItem) else str(getattr(item, "question", ""))


def _citations(item: ItemBase) -> list[str]:
    if isinstance(item, NormalItem):
        return [c for group in item.citation_groups for c in group]
    if isinstance(item, DraftItem):
        return list(dict.fromkeys(c for i in item.issues for c in i.citations))
    return []


def _local_text(item: ItemBase, citation: str) -> str | None:
    """`doc1:제5조` 처럼 문항에 딸린 첨부 문서의 구절."""
    if not isinstance(item, DraftItem):
        return None
    for n, d in enumerate(item.documents, 1):
        for unit in chunk_document(d.text, d.doc_type, f"doc{n}").units:
            if unit.canonical_id == citation:
                return unit.content
    return None


def _review(row: Any, names: Mapping[uuid.UUID, str]) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "correct": row.correct,
        "note": row.note,
        "reviewer": names.get(row.reviewer_id, ""),
        "created_at": row.created_at,
    }
