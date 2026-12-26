"""설정 버전의 저장과 운영 전환(평가 화면)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, get_args

from pydantic import Field
from sqlalchemy import ColumnElement, ScalarSelect, cast, func, insert, select, update
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.aiconfig.config import AiConfig, Rules, load_config, parse_config
from app.aiconfig.templates import (
    EXTRA,
    LABELS,
    SLOT_LABELS,
    VERIFY_SYSTEM,
    Stage,
    segments,
    slots,
)
from app.core.audit import write_audit
from app.core.auth import CurrentUser
from app.core.errors import AppError
from app.db.models import EvalDataset, EvalRun, EvalRunItem, PromptSearchConfig, User
from app.eval.base import EvalError, RunnerBase
from app.eval.compare import pending_count
from app.eval.dataset import load_dataset, load_draft_dataset
from app.eval.launcher import Runners
from app.llm.errors import ProviderError
from app.retrieval.config import SearchParams

MAX_STAGE_CHARS = 4_000
STAGES: tuple[Stage, ...] = get_args(Stage)
# 운영 전에 통과해야 하는 평가셋
GATES = {"A": "scenario_a_50", "B": "scenario_b_drafts"}


class SearchEdit(SearchParams):
    """화면에서 바꿀 수 있는 범위."""

    context_chunks: int = Field(ge=1, le=8)
    precedent_chunks: int = Field(ge=0, le=4)
    precedent_margin: float = Field(ge=0, le=0.2)
    min_cosine: float = Field(ge=0.5, le=0.95)
    min_keyword_coverage: float = Field(ge=0.1, le=0.9)


class ConfigConflictError(AppError):
    code = "CONFIG_CONFLICT"
    http_status = 409


class ConfigNotEvaluatedError(AppError):
    code = "CONFIG_NOT_EVALUATED"
    http_status = 409


class ConfigConsole:
    def __init__(self, engine: AsyncEngine, runners: Runners, evals_dir: Path, top_k: int) -> None:
        self._engine = engine
        self._runners = runners
        self._evals_dir = evals_dir
        self._top_k = top_k

    async def overview(self) -> dict[str, Any]:
        hashes = await self._hashes()
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(PromptSearchConfig, User.name.label("author"))
                    .outerjoin(User, User.id == PromptSearchConfig.created_by)
                    .order_by(PromptSearchConfig.created_at.desc())
                )
            ).all()
            active = parse_config(next(r for r in rows if r.is_active))
            versions = [
                {
                    "id": r.id,
                    "version_tag": r.version_tag,
                    "note": r.note,
                    "prompts": r.prompts_json,
                    "search": r.search_params_json,
                    "is_active": r.is_active,
                    "activated_at": r.activated_at,
                    "created_at": r.created_at,
                    "author": r.author,
                    # 운영한 적 있는 버전은 바로 되돌릴 수 있다.
                    "gates": []
                    if r.activated_at
                    else await self._gates(conn, active, parse_config(r), hashes),
                }
                for r in rows
            ]
        return {
            "max_stage_chars": MAX_STAGE_CHARS,
            "limits": {
                key: {"min": f["minimum"], "max": f["maximum"], "integer": f["type"] == "integer"}
                for key, f in SearchEdit.model_json_schema()["properties"].items()
            },
            "stages": [
                {
                    "stage": stage,
                    "label": LABELS[stage],
                    "segments": [
                        {"text": s.text}
                        if s.fixed
                        else {
                            "slot": s.text,
                            "label": SLOT_LABELS[s.text],
                            "optional": s.text == EXTRA,
                        }
                        for s in segments(stage)
                    ],
                }
                for stage in STAGES
            ],
            "verify": VERIFY_SYSTEM,
            "versions": versions,
        }

    async def save(
        self,
        user: CurrentUser,
        base_id: uuid.UUID,
        prompts: Rules,
        search: SearchEdit,
        note: str,
        check: Callable[[str], Awaitable[str]],
    ) -> uuid.UUID:
        """base 를 고쳐 새 버전을 만든다. check 는 바뀐 글에 개인정보가 없는지 확인한다."""
        async with self._engine.connect() as conn:
            base = await load_config(conn, base_id)
        rules, changed = await _edit(base.prompts, prompts, check)
        if search.context_chunks > self._top_k:
            raise EvalError(f"근거 개수는 검색 후보 수({self._top_k})를 넘을 수 없습니다")
        old = base.search.model_dump()
        numbers = {k: v for k, v in search.model_dump().items() if v != old[k]}
        if not changed and not numbers:
            raise EvalError("바뀐 내용이 없습니다")
        config_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await _lock(conn)
            count = await conn.scalar(select(func.count()).select_from(PromptSearchConfig))
            tag = f"v{(count or 0) + 1}"
            await conn.execute(
                insert(PromptSearchConfig).values(
                    id=config_id,
                    version_tag=tag,
                    note=note,
                    prompts_json=rules,
                    search_params_json=search.model_dump(),
                    created_by=user.id,
                )
            )
            await _audit(
                conn, user, "AI_CONFIG_SAVED", config_id, tag=tag, base=base.version_tag,
                rules=changed, search=numbers,
            )  # fmt: skip
        return config_id

    async def activate(self, user: CurrentUser, config_id: uuid.UUID) -> None:
        hashes = await self._hashes()
        async with self._engine.begin() as conn:
            active = await _lock(conn)
            query = select(PromptSearchConfig).where(PromptSearchConfig.id == config_id)
            chosen = await load_config(conn, config_id)
            row = (await conn.execute(query)).one()
            if row.is_active:
                raise EvalError("이미 운영 중인 버전입니다")
            if row.activated_at is None:
                for gate in await self._gates(conn, active, chosen, hashes):
                    if not gate["met"]:
                        name = "질의응답" if gate["dataset"] == GATES["A"] else "서면 초안"
                        raise ConfigNotEvaluatedError(
                            f"운영하려면 {name} 평가가 필요합니다. {gate['reason']}"
                        )
            await conn.execute(
                update(PromptSearchConfig)
                .where(PromptSearchConfig.id == active.id)
                .values(is_active=False)
            )
            await conn.execute(
                update(PromptSearchConfig)
                .where(PromptSearchConfig.id == config_id)
                .values(is_active=True, activated_at=func.coalesce(row.activated_at, func.now()))
            )
            await _audit(
                conn, user, "AI_CONFIG_ACTIVATED", config_id,
                tag=chosen.version_tag, previous=active.version_tag,
            )  # fmt: skip

    async def _gates(
        self, conn: AsyncConnection, active: AiConfig, chosen: AiConfig, hashes: Mapping[str, str]
    ) -> list[dict[str, Any]]:
        pairs = [(c.prompts, c.search.model_dump()) for c in (active, chosen)]
        return [
            await _gate(
                conn,
                self._runners["answers" if scenario == "A" else "drafts"],
                chosen,
                scenario,
                hashes[scenario],
            )
            for scenario in needed_gates(pairs[0], pairs[1])
        ]

    async def _hashes(self) -> dict[str, str]:
        """지금 평가셋 파일의 내용. 문항이 바뀐 뒤의 평가만 인정한다."""

        def load() -> dict[str, str]:
            return {
                "A": load_dataset(self._evals_dir, GATES["A"]).sha256,
                "B": load_draft_dataset(self._evals_dir, GATES["B"]).sha256,
            }

        return await asyncio.to_thread(load)


async def _edit(
    base: Mapping[Stage, Mapping[str, str]],
    prompts: Mapping[Stage, Mapping[str, str]],
    check: Callable[[str], Awaitable[str]],
) -> tuple[Rules, list[str]]:
    if prompts.keys() != set(STAGES):
        raise EvalError("모든 단계의 규칙이 필요합니다")
    rules: Rules = {}
    changed = []
    for stage in STAGES:
        if prompts[stage].keys() != set(slots(stage)):
            raise EvalError(f"{LABELS[stage]}의 규칙 칸이 맞지 않습니다")
        rules[stage] = {}
        for slot in slots(stage):
            text = prompts[stage][slot].replace("\r\n", "\n").strip()
            if not text and slot != EXTRA:
                raise EvalError(f"{LABELS[stage]}의 '{SLOT_LABELS[slot]}' 칸을 채워 주세요")
            if text != base[stage][slot]:
                changed.append(f"{stage}.{slot}")
                text = await check(text) if text else ""
            rules[stage][slot] = text
        if sum(map(len, rules[stage].values())) > MAX_STAGE_CHARS:
            raise EvalError(f"{LABELS[stage]}의 규칙은 모두 합쳐 {MAX_STAGE_CHARS:,}자까지입니다")
    return rules, changed


def needed_gates(
    active: tuple[Mapping[Stage, Any], Mapping[str, Any]],
    chosen: tuple[Mapping[Stage, Any], Mapping[str, Any]],
) -> list[str]:
    """운영 버전과 달라진 부분에 해당하는 평가. 검색 수치는 둘 다 쓴다."""
    if active[1] != chosen[1]:
        return ["A", "B"]
    drafting = any(active[0][s] != chosen[0][s] for s in STAGES if s != "qa")
    return ["A"] * (active[0]["qa"] != chosen[0]["qa"]) + ["B"] * drafting


async def _gate(
    conn: AsyncConnection,
    runner: RunnerBase[Any],
    config: AiConfig,
    scenario: str,
    sha256: str,
) -> dict[str, Any]:
    """이 버전으로 평가셋 전체를 끝낸 가장 최근 실행이 조건을 채웠는가."""
    # 근거를 확인하지 못한 주장이 확인된 주장으로 나갔는지 다시 센다(초안은 지표에 있다).
    exposed = _count_items(
        func.jsonb_path_exists(
            EvalRunItem.answer_json,
            cast("$.answer.claims[*] ? (@.citations.size() == 0)", JSONPATH),
        )
    )
    unanswered = _count_items(
        EvalRunItem.error_tags.contains([ProviderError.code]), EvalRunItem.human_verdict.is_(None)
    )
    rows = await conn.execute(
        select(
            EvalRun.metrics_json,
            EvalRun.config_json,
            EvalRun.item_ids,
            EvalDataset.items_json,
            exposed.label("exposed"),
            unanswered.label("unanswered"),
        )
        .join(EvalDataset, EvalDataset.id == EvalRun.dataset_id)
        .where(
            EvalRun.config_id == config.id,
            EvalRun.llm_mode == "live",
            EvalRun.cache_read_bypassed,
            EvalRun.status == "completed",
            EvalDataset.name == GATES[scenario],
            EvalDataset.items_sha256 == sha256,
        )
        .order_by(EvalRun.created_at.desc())
    )
    whole = [r for r in rows if set(r.item_ids) == {i["id"] for i in r.items_json["items"]}]
    current = await runner.conditions(conn, config) if whole else None
    # 지금과 다른 고정 문구·모델·자료로 잰 결과는 근거가 되지 않는다.
    latest = next((r for r in whole if r.config_json == current), None)
    if latest:
        reason = _shortfall(scenario, latest)
    elif whole:
        reason = "평가한 뒤 고정 문구·모델·자료가 바뀌어 다시 평가해야 합니다"
    else:
        reason = "평가 전체를 끝낸 실행이 없습니다"
    return {"dataset": GATES[scenario], "met": reason is None, "reason": reason}


def _count_items(*conditions: ColumnElement[bool]) -> ScalarSelect[int]:
    return (
        select(func.count())
        .where(EvalRunItem.eval_run_id == EvalRun.id, *conditions)
        .scalar_subquery()
    )


def _shortfall(scenario: str, run: Any) -> str | None:
    metrics = run.metrics_json
    if not metrics or not metrics["is_measurement"]:
        return "가장 최근 평가에 측정값이 없습니다"
    if run.exposed or metrics.get("unverified_exposed"):
        return "근거를 확인하지 못한 인용이 본문에 남았습니다"
    if scenario == "B" and (missing := metrics["drafted"]["total"] - metrics["drafted"]["passed"]):
        return f"완성하지 못한 초안이 {missing}건 있습니다"
    if run.unanswered:
        return f"공급자 장애로 답을 받지 못한 문항이 {run.unanswered}건 있습니다"
    if pending := pending_count(scenario, metrics):
        return f"사람 판정이 {pending}건 남았습니다"
    return None


async def _lock(conn: AsyncConnection) -> AiConfig:
    """저장과 전환을 한 줄로 세운다."""
    found = await conn.scalar(
        select(PromptSearchConfig.id).where(PromptSearchConfig.is_active).with_for_update()
    )
    if found is None:
        raise ConfigConflictError("그사이 운영 버전이 바뀌었습니다. 다시 시도해 주세요")
    return await load_config(conn, found)


async def _audit(
    conn: AsyncConnection, user: CurrentUser, event: str, config_id: uuid.UUID, **detail: Any
) -> None:
    await write_audit(
        conn,
        event,
        actor_role=user.role,
        actor_id=user.id,
        target_type="ai_config",
        target_id=str(config_id),
        detail=detail,
    )
