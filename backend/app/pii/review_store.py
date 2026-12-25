"""PII 검수 중인 원본의 임시 보관소(메모리 전용).

단일 프로세스를 전제로 한다. 프로세스가 재시작되면 원본은 사라지고 사용자는 다시 올려야 한다.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.errors import AppError
from app.pii.engine import PiiSpan

logger = logging.getLogger(__name__)

TTL_SECONDS = 30 * 60


class ReviewSessionNotFoundError(AppError):
    """없음·만료·남의 세션을 구분하지 않는다(존재 여부를 알려 주지 않기 위해)."""

    code = "REVIEW_SESSION_NOT_FOUND"
    http_status = 404


class ReviewInProgressError(AppError):
    code = "REVIEW_ALREADY_FINALIZING"
    http_status = 409


class ReviewStoreFullError(AppError):
    code = "REVIEW_STORE_FULL"
    http_status = 503


@dataclass
class ReviewSession:
    owner_id: uuid.UUID
    expires_at: float
    # repr=False: 예외 추적이나 로그에 원문이 찍히지 않게 한다.
    original_text: str = field(repr=False)
    original_title: str = field(repr=False)
    text_spans: list[PiiSpan] = field(repr=False)
    title_spans: list[PiiSpan] = field(repr=False)
    # 문서 검수와 초안 사실관계 검수를 서로 바꿔 확정하지 못하게 한다.
    purpose: str = "document"
    context: Any = None
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    finalizing: bool = False
    purge_pending: bool = False


class EphemeralReviewStore:
    def __init__(
        self,
        ttl_seconds: float = TTL_SECONDS,
        max_sessions: int = 100,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max = max_sessions
        self._clock = clock
        self._sessions: dict[uuid.UUID, ReviewSession] = {}

    def create(
        self,
        owner_id: uuid.UUID,
        *,
        text: str,
        title: str,
        text_spans: list[PiiSpan],
        title_spans: list[PiiSpan],
        purpose: str = "document",
        context: Any = None,
    ) -> ReviewSession:
        # 만료분은 여기서 지우지 않는다. 폐기 감사 로그를 남기는 청소 작업만 지운다.
        if len(self._sessions) >= self._max:
            raise ReviewStoreFullError("검수 대기 문서가 많습니다. 잠시 뒤 다시 시도해 주세요")
        session = ReviewSession(
            owner_id=owner_id,
            expires_at=self._clock() + self._ttl,
            original_text=text,
            original_title=title,
            text_spans=text_spans,
            title_spans=title_spans,
            purpose=purpose,
            context=context,
        )
        self._sessions[session.id] = session
        return session

    def get(
        self, session_id: uuid.UUID, owner_id: uuid.UUID, purpose: str = "document"
    ) -> ReviewSession:
        session = self._sessions.get(session_id)
        if (
            session is None
            or session.owner_id != owner_id
            or session.purpose != purpose
            or session.purge_pending
            or session.expires_at <= self._clock()
        ):
            raise ReviewSessionNotFoundError("검수 시간이 지났거나 없는 문서입니다")
        return session

    def delete(self, session_id: uuid.UUID) -> None:
        self._sessions.pop(session_id, None)

    async def finalize[T](
        self,
        session_id: uuid.UUID,
        owner_id: uuid.UUID,
        commit: Callable[[ReviewSession], Awaitable[T]],
        purpose: str = "document",
    ) -> T:
        """마스킹본·감사 로그를 커밋한 뒤에만 원본을 지운다.

        commit 은 DB 커밋까지 마치고 반환해야 한다. 실패하면 원본을 남겨 다시 확정할 수 있다.
        """
        session = self.get(session_id, owner_id, purpose)
        if session.finalizing:
            raise ReviewInProgressError("이미 확정 처리 중입니다")
        session.finalizing = True
        try:
            result = await commit(session)
        finally:
            session.finalizing = False
        self._try_delete(session)
        return result

    def _try_delete(self, session: ReviewSession) -> bool:
        try:
            self.delete(session.id)
        except Exception:
            session.purge_pending = True
            logger.exception("원본 삭제 실패, 청소 작업에서 재시도 (session=%s)", session.id)
            return False
        return True

    def purge(self) -> list[uuid.UUID]:
        """만료·삭제 대기 원본을 지우고, 만료로 지운 세션 id 를 돌려준다(감사 로그용)."""
        now = self._clock()
        expired = []
        for session in list(self._sessions.values()):
            if session.finalizing:
                continue
            retry = session.purge_pending
            if not retry and session.expires_at > now:
                continue
            if self._try_delete(session) and not retry:
                expired.append(session.id)
        return expired
