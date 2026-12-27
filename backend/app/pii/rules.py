"""개인정보 예외 규칙의 버전: 운영 규칙을 입힌 엔진, 저장과 전환(관리 화면)."""

from __future__ import annotations

import asyncio
import threading
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Row, Select, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser, ForbiddenError
from app.core.errors import AppError
from app.db.models import PiiRuleVersion, User
from app.pii import benchmark
from app.pii.engine import (
    InvalidPiiRuleError,
    NerModel,
    PiiEngine,
    PiiEngineUnavailableError,
    PiiRules,
)

MAX_PATTERNS, MAX_PATTERN_CHARS = 50, 200
MAX_WORDS, MAX_WORD_CHARS = 500, 30
MIN_RECALL, MIN_PRECISION = 0.98, 0.90
BENCHMARK, HOLDOUT = "pii_benchmark.json", "pii_holdout.json"


class PiiRulesRejectedError(AppError):
    code = "PII_RULES_REJECTED"
    http_status = 409


class PiiRulesConflictError(AppError):
    code = "PII_RULES_CONFLICT"
    http_status = 409


class PiiRuleVersionNotFoundError(AppError):
    code = "PII_RULE_VERSION_NOT_FOUND"
    http_status = 404


def _active() -> Select[Any]:
    return select(PiiRuleVersion).where(PiiRuleVersion.is_active)


def _rules(row: Row[Any]) -> PiiRules:
    return PiiRules.build(row.allow_patterns, row.not_person)


class PiiEngines:
    """부를 때마다 운영 규칙을 읽어 입힌다. 모델은 처음 쓸 때 한 번만 불러온다."""

    def __init__(self, engine: AsyncEngine, load: Callable[[], NerModel]) -> None:
        self._engine = engine
        self._load = load
        self._loaded: list[NerModel] = []
        self._lock = threading.Lock()

    def model(self) -> NerModel:
        """실패는 기억하지 않아 모델을 설치하면 바로 쓸 수 있다."""
        with self._lock:
            if not self._loaded:
                self._loaded.append(self._load())
            return self._loaded[0]

    async def __call__(self) -> PiiEngine:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_active())).first()
        if row is None:
            raise PiiEngineUnavailableError("운영 중인 개인정보 규칙이 없습니다")
        return PiiEngine(await asyncio.to_thread(self.model), _rules(row))


class PiiRuleConsole:
    def __init__(self, engine: AsyncEngine, model: Callable[[], NerModel], evals_dir: Path) -> None:
        self._engine = engine
        self._model = model
        self._evals_dir = evals_dir

    async def overview(self) -> dict[str, Any]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(PiiRuleVersion, User.name.label("author"))
                .outerjoin(User, User.id == PiiRuleVersion.created_by)
                .order_by(PiiRuleVersion.created_at.desc())
            )
            return {
                "limits": {"patterns": MAX_PATTERNS, "pattern_chars": MAX_PATTERN_CHARS},
                "versions": [
                    {
                        "id": r.id,
                        "version_tag": r.version_tag,
                        "note": r.note,
                        "allow_patterns": r.allow_patterns,
                        "not_person": r.not_person,
                        "is_active": r.is_active,
                        "created_at": r.created_at,
                        "author": r.author,
                    }
                    for r in rows
                ],
            }

    async def save(
        self,
        user: CurrentUser,
        base_id: uuid.UUID,
        allow_patterns: Sequence[str],
        not_person: Sequence[str],
        note: str,
    ) -> dict[str, Any]:
        """기준을 통과하면 새 버전으로 저장하고 바로 운영한다. base 는 화면이 고치기 시작한 버전."""
        patterns = _tidy(allow_patterns, "식", MAX_PATTERNS, MAX_PATTERN_CHARS)
        words = _tidy(not_person, "낱말", MAX_WORDS, MAX_WORD_CHARS)
        rules = PiiRules.build(patterns, words)
        async with self._engine.connect() as conn:
            current = (await conn.execute(_active())).one()
        if current.id != base_id:
            raise PiiRulesConflictError("그사이 규칙이 바뀌었습니다. 다시 열어 고쳐 주세요")
        added, removed = _changes(current.allow_patterns, patterns)
        added_words, removed_words = _changes(current.not_person, words)
        if not (added or removed or added_words or removed_words):
            raise InvalidPiiRuleError("바뀐 내용이 없습니다")
        scores = await asyncio.to_thread(self._check, _rules(current), rules)
        version_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await self._retire(conn, user, current.id)
            count = await conn.scalar(select(func.count()).select_from(PiiRuleVersion))
            tag = f"v{(count or 0) + 1}"
            await conn.execute(
                insert(PiiRuleVersion).values(
                    id=version_id,
                    version_tag=tag,
                    note=note,
                    allow_patterns=patterns,
                    not_person=words,
                    is_active=True,
                    created_by=user.id,
                )
            )
            # 낱말 자체는 남기지 않는다. 내용은 버전 표에 있다.
            await _audit(
                conn, user, version_id, tag=tag, previous=current.version_tag, **scores,
                patterns={"added": added, "removed": removed},
                words={"added": added_words, "removed": removed_words},
            )  # fmt: skip
        return {"id": version_id, **scores}

    async def activate(self, user: CurrentUser, version_id: uuid.UUID) -> dict[str, Any]:
        """이전 버전으로 되돌린다. 저장할 때와 같은 기준을 다시 통과해야 한다."""
        async with self._engine.connect() as conn:
            current = (await conn.execute(_active())).one()
            query = select(PiiRuleVersion).where(PiiRuleVersion.id == version_id)
            chosen = (await conn.execute(query)).first()
        if chosen is None:
            raise PiiRuleVersionNotFoundError("없는 규칙 버전입니다")
        if chosen.is_active:
            raise InvalidPiiRuleError("이미 운영 중인 버전입니다")
        scores = await asyncio.to_thread(self._check, _rules(current), _rules(chosen))
        async with self._engine.begin() as conn:
            await self._retire(conn, user, current.id)
            await conn.execute(
                update(PiiRuleVersion).where(PiiRuleVersion.id == version_id).values(is_active=True)
            )
            await _audit(
                conn, user, version_id,
                tag=chosen.version_tag, previous=current.version_tag, **scores,
            )  # fmt: skip
        return {"id": version_id, **scores}

    @staticmethod
    async def _retire(conn: AsyncConnection, user: CurrentUser, current_id: uuid.UUID) -> None:
        """채점하는 동안 관리자가 아니게 되었거나 운영 버전이 바뀌었으면 저장하지 않는다."""
        admin = select(User.id).where(User.id == user.id, User.role == "admin", User.is_active)
        # 역할 변경이 관리자 행을 잠그므로, 진행 중인 변경이 있으면 끝난 뒤의 역할을 본다.
        if await conn.scalar(admin.with_for_update(read=True)) is None:
            raise ForbiddenError("관리자만 할 수 있습니다")
        done = await conn.execute(
            update(PiiRuleVersion)
            .where(PiiRuleVersion.id == current_id, PiiRuleVersion.is_active)
            .values(is_active=False)
        )
        if done.rowcount != 1:
            raise PiiRulesConflictError("그사이 규칙이 바뀌었습니다. 다시 시도해 주세요")

    def _check(self, current: PiiRules, rules: PiiRules) -> dict[str, float]:
        ner = self._model()

        def score(which: PiiRules, name: str) -> benchmark.Score:
            return benchmark.run(PiiEngine(ner, which), self._evals_dir / name)

        tuned = score(rules, BENCHMARK)
        if tuned.recall < MIN_RECALL or tuned.precision < MIN_PRECISION:
            examples = "; ".join([*tuned.missed[:3], *tuned.false_positives[:3]])
            raise PiiRulesRejectedError(
                f"기준에 못 미칩니다. 재현율 {tuned.recall:.1%}({MIN_RECALL:.0%} 이상), "
                f"정밀도 {tuned.precision:.1%}({MIN_PRECISION:.0%} 이상). 틀린 문항: {examples}"
            )
        if score(rules, HOLDOUT).recall < score(current, HOLDOUT).recall:
            # 확인용 문항에 맞춰 고치지 않도록 무엇이 틀렸는지는 알리지 않는다.
            raise PiiRulesRejectedError("확인용 문항의 재현율이 지금 버전보다 낮아집니다")
        return {"recall": round(tuned.recall, 4), "precision": round(tuned.precision, 4)}


def _tidy(values: Sequence[str], name: str, count: int, chars: int) -> list[str]:
    tidy = list(
        dict.fromkeys(v for v in (unicodedata.normalize("NFC", v.strip()) for v in values) if v)
    )
    if len(tidy) > count:
        raise InvalidPiiRuleError(f"{name}은 {count}개까지 넣을 수 있습니다")
    if long := next((v for v in tidy if len(v) > chars), None):
        raise InvalidPiiRuleError(f"{name} 하나는 {chars}자까지입니다: {long[:chars]}…")
    return tidy


def _changes(old: Sequence[str], new: Sequence[str]) -> tuple[int, int]:
    return len(set(new) - set(old)), len(set(old) - set(new))


async def _audit(
    conn: AsyncConnection, user: CurrentUser, version_id: uuid.UUID, **detail: Any
) -> None:
    await write_audit(
        conn,
        "PII_RULE_UPDATED",
        actor_role=user.role,
        actor_id=user.id,
        target_type="pii_rules",
        target_id=str(version_id),
        detail=detail,
    )
