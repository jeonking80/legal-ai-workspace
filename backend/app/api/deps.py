from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncEngine

from app.admin.console import AdminConsole
from app.agents.drafts import DraftService
from app.agents.workflow import DraftWorkflowEngine
from app.core.auth import CurrentUser, ForbiddenError, resolve
from app.core.config import Settings
from app.eval.configs import ConfigConsole
from app.eval.console import EvalConsole
from app.eval.launcher import EvalLauncher
from app.ingestion.documents import DocumentService
from app.llm.circuit_breaker import BudgetCircuitBreaker
from app.pii.engine import PiiEngine
from app.pii.rules import PiiRuleConsole
from app.qa.service import QaService
from app.roi.console import RoiConsole
from app.roi.work import WorkTimes

SESSION_COOKIE = "legalai_session"


@dataclass(frozen=True)
class Services:
    settings: Settings
    engine: AsyncEngine
    breaker: BudgetCircuitBreaker
    documents: DocumentService
    qa: QaService
    drafts: DraftService
    workflow: DraftWorkflowEngine
    evals: EvalConsole
    configs: ConfigConsole
    launcher: EvalLauncher
    # 모델을 못 불러오면 PiiEngineUnavailableError(503). 로그인·열람은 계속 된다.
    pii: Callable[[], Awaitable[PiiEngine]]
    admin: AdminConsole
    admin_breaker: BudgetCircuitBreaker
    pii_rules: PiiRuleConsole
    work: WorkTimes
    roi: RoiConsole


def services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


ServicesDep = Annotated[Services, Depends(services)]


async def current_user(request: Request, svc: ServicesDep) -> CurrentUser:
    return await resolve(svc.engine, request.cookies.get(SESSION_COOKIE))


UserDep = Annotated[CurrentUser, Depends(current_user)]


def require_role(*roles: str) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    async def check(user: UserDep) -> CurrentUser:
        if user.role not in roles:
            raise ForbiddenError("이 기능을 쓸 권한이 없습니다")
        return user

    return check


# 문서 등록·질의는 실무자와 검토자만 한다(관리자는 감사·설정 담당).
WorkerDep = Annotated[CurrentUser, Depends(require_role("practitioner", "reviewer"))]
ReviewerDep = Annotated[CurrentUser, Depends(require_role("reviewer"))]
AdminDep = Annotated[CurrentUser, Depends(require_role("admin"))]
