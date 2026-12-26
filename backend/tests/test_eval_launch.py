"""화면에서 평가 실행: 비용 확인, 잠금, 중지·이어 하기, 죽은 실행의 정리, 전용 계정의 권한."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.eval.lock import EvalLock
from app.llm.types import LLMRequest
from tests.helpers import breaker, current_config, rows, set_policies, set_search
from tests.test_api import AnswerProvider, Api, api, confirm, quote, upload  # noqa: F401
from tests.test_draft_workflow import Script, make_draft
from tests.test_eval import SMALL
from tests.test_eval_drafts import SMALL as SMALL_DRAFTS

ANSWERS, DRAFTS = "dev_tuning_10", "scenario_b_drafts"


@pytest.fixture
async def screen(api: Api, owner: AsyncEngine, tmp_path: Path) -> Api:  # noqa: F811
    """작은 평가셋으로 바꾼 화면. 실제 공급자 자리에는 가짜가 있다."""
    folder = tmp_path / "evals"
    folder.mkdir()
    (folder / f"{ANSWERS}.json").write_text(SMALL.model_dump_json(), "utf-8")
    (folder / f"{DRAFTS}.json").write_text(SMALL_DRAFTS.model_dump_json(), "utf-8")
    api.svc.launcher._evals_dir = folder
    await set_search(owner, min_cosine=0.0)

    def respond(prompt: str) -> Any:
        if "예치 의무" in prompt:
            return {
                "abstained": True,
                "abstain_reason": "자료에 없습니다",
                "conclusion_polarity": "not_applicable",
                "answer_segments": [],
            }
        return quote(prompt, "20분의 1의 금액을 초과", "20분의 1까지입니다")

    api.provider.respond = respond
    return api


class Gate(AnswerProvider):
    """부르면 풀어 줄 때까지 기다리는 공급자."""

    def __init__(self, inner: AnswerProvider) -> None:
        super().__init__()
        self.inner, self.entered, self.release = inner, asyncio.Event(), asyncio.Event()

    async def generate(self, req: LLMRequest, spec: Any, timeout_seconds: float) -> Any:
        self.entered.set()
        await self.release.wait()
        return await self.inner.generate(req, spec, timeout_seconds)


def hold(api: Api) -> Gate:  # noqa: F811
    gate = Gate(api.provider)
    gateway = api.svc.launcher._runners["answers"]._qa._gateway  # type: ignore[attr-defined]
    for name in gateway._providers:
        gateway._providers[name] = gate
    return gate


async def launch(api: Api, owner: AsyncEngine, dataset: str = ANSWERS) -> uuid.UUID:  # noqa: F811
    client = await api.client("rev")
    target = {"dataset": dataset, "config_id": str((await current_config(owner)).id)}
    estimate = (await client.post("/api/evals/estimate", json=target)).json()
    assert estimate["items"] == 2 and float(estimate["max_cost_usd"]) > 0
    body = {**target, "confirmed_cost_usd": estimate["max_cost_usd"]}
    res = await client.post("/api/evals/runs", json=body)
    assert res.status_code == 202, res.text
    return uuid.UUID(res.json()["run_id"])


async def done(api: Api) -> None:  # noqa: F811
    current = api.svc.launcher._current
    assert current
    await asyncio.wait_for(asyncio.wait({current.task}), 20)


async def run_of(api: Api, run_id: uuid.UUID) -> dict[str, Any]:  # noqa: F811
    res = await (await api.client("kim")).get(f"/api/evals/runs/{run_id}")
    found: dict[str, Any] = res.json()
    return found


async def test_answers_run_from_the_screen(screen: Api, owner: AsyncEngine) -> None:
    run_id = await launch(screen, owner)
    await done(screen)
    run = await run_of(screen, run_id)
    assert (run["status"], run["settings"], run["done"]) == ("completed", "v1", 2)
    (row,) = await rows(
        owner, "SELECT u.name FROM eval_runs r JOIN users u ON u.id = r.triggered_by"
    )
    assert row["name"] == "rev"
    logs = await rows(
        owner, "SELECT actor_role FROM audit_logs WHERE event_type = 'EVAL_RUN_STARTED'"
    )
    assert logs == [{"actor_role": "reviewer"}]
    assert (await rows(owner, "SELECT count(*) AS n FROM token_usage_ledger"))[0]["n"] == 2


async def test_drafts_run_from_the_screen_and_leave_nothing(
    screen: Api, owner: AsyncEngine
) -> None:
    Script(screen)
    run_id = await launch(screen, owner, DRAFTS)
    await done(screen)
    run = await run_of(screen, run_id)
    assert (run["status"], run["done"]) == ("completed", 2)
    assert await rows(owner, "SELECT id FROM draft_runs") == []
    assert await rows(owner, "SELECT id FROM documents WHERE NOT is_public_corpus") == []


async def test_changed_cost_and_mock_server_do_not_start(screen: Api, owner: AsyncEngine) -> None:
    client = await screen.client("rev")
    body = {
        "dataset": ANSWERS,
        "config_id": str((await current_config(owner)).id),
        "confirmed_cost_usd": "0.01",
    }
    res = await client.post("/api/evals/runs", json=body)
    assert (res.status_code, res.json()["code"]) == (409, "EVAL_COST_CHANGED")
    res = await client.post("/api/evals/runs", json={**body, "dataset": "../secret"})
    assert res.status_code == 404
    screen.svc.launcher.live = False
    res = await client.post("/api/evals/runs", json=body)
    assert (res.status_code, res.json()["code"]) == (409, "EVAL_LIVE_DISABLED")
    assert await rows(owner, "SELECT id FROM eval_runs") == []
    async with EvalLock.hold(owner):  # 거절한 뒤 잠금이 남지 않는다
        pass


async def test_one_evaluation_at_a_time(screen: Api, owner: AsyncEngine) -> None:
    gate = hold(screen)
    run_id = await launch(screen, owner)
    await gate.entered.wait()
    client = await screen.client("rev")
    config_id = str((await current_config(owner)).id)
    body = {"dataset": ANSWERS, "config_id": config_id, "confirmed_cost_usd": "1"}
    res = await client.post("/api/evals/runs", json=body)
    assert (res.status_code, res.json()["code"]) == (409, "EVAL_BUSY")
    res = await client.post(f"/api/evals/runs/{run_id}/items/n1/judgment", json={"verdict": "pass"})
    assert (res.status_code, res.json()["code"]) == (409, "EVAL_RUNNING")
    # 서버가 하나 더 떠도 돌고 있는 평가를 건드리지 않는다.
    await screen.svc.launcher.recover()
    assert (await run_of(screen, run_id))["status"] == "running"
    gate.release.set()
    await done(screen)
    assert (await run_of(screen, run_id))["status"] == "completed"


async def test_stop_then_resume_with_the_same_version(screen: Api, owner: AsyncEngine) -> None:
    gate = hold(screen)
    run_id = await launch(screen, owner)
    await gate.entered.wait()
    client = await screen.client("rev")
    stopping = asyncio.create_task(client.post(f"/api/evals/runs/{run_id}/stop"))
    await asyncio.sleep(0.1)
    gate.release.set()  # 나간 호출은 답을 받아 정산한 뒤 멈춘다
    assert (await stopping).status_code == 204
    assert (await run_of(screen, run_id))["status"] == "interrupted"
    assert await rows(owner, "SELECT id FROM token_reservations WHERE status = 'reserved'") == []
    assert (await client.post(f"/api/evals/runs/{run_id}/stop")).status_code == 409

    # 그사이 운영 버전이 바뀌어도 처음 버전으로 잇는다.
    first = await current_config(owner)
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE prompt_search_configs SET is_active = false"))
        await conn.execute(
            text(
                "INSERT INTO prompt_search_configs (id, version_tag, note, prompts_json, "
                "search_params_json, is_active, activated_at) SELECT gen_random_uuid(), 'v2', '', "
                "prompts_json, jsonb_set(search_params_json, '{min_cosine}', '0.9'), true, now() "
                "FROM prompt_search_configs"
            )
        )
    left = (await client.post(f"/api/evals/runs/{run_id}/estimate")).json()
    res = await client.post(
        f"/api/evals/runs/{run_id}/resume", json={"confirmed_cost_usd": left["max_cost_usd"]}
    )
    assert res.status_code == 202, res.text
    await done(screen)
    run = await run_of(screen, run_id)
    assert (run["status"], run["settings"], run["done"]) == ("completed", first.version_tag, 2)


async def test_stop_before_the_first_step(screen: Api, owner: AsyncEngine) -> None:
    run_id = await launch(screen, owner)
    current = screen.svc.launcher._current
    assert current
    current.task.cancel()
    await screen.svc.launcher.close()
    assert (await run_of(screen, run_id))["status"] in ("interrupted", "completed")
    async with EvalLock.hold(owner):
        pass


async def test_dead_run_is_settled_and_can_resume(
    screen: Api, owner: AsyncEngine, console: AsyncEngine
) -> None:
    run_id = await launch(screen, owner)
    await done(screen)
    # 두 번째 문항을 부르다 서버가 꺼진 상태
    async with owner.begin() as conn:
        await conn.execute(text("DELETE FROM eval_run_items WHERE item_id = 'x1'"))
        await conn.execute(text("UPDATE eval_runs SET status = 'running', finished_at = NULL"))
        await conn.execute(
            text(
                "UPDATE token_reservations SET status = 'reserved' WHERE id = "
                "(SELECT id FROM token_reservations ORDER BY created_at DESC LIMIT 1)"
            )
        )
        await conn.execute(
            text(
                "DELETE FROM token_usage_ledger WHERE id = "
                "(SELECT id FROM token_usage_ledger ORDER BY created_at DESC LIMIT 1)"
            )
        )
    await screen.svc.launcher.recover()
    run = await run_of(screen, run_id)
    assert (run["status"], run["done"]) == ("interrupted", 1)
    assert run["spent"]["unconfirmed"]["calls"] == 1
    states = await rows(owner, "SELECT DISTINCT record_status FROM token_usage_ledger")
    assert {r["record_status"] for r in states} == {"actual", "expired_estimated"}
    # 다시 정리해도 두 번 세지 않는다.
    assert await breaker(console).expire_tasks([str(run_id)]) == 0


async def test_lost_lock_stops_without_touching_the_run(
    screen: Api, owner: AsyncEngine, console: AsyncEngine
) -> None:
    gate = hold(screen)
    run_id = await launch(screen, owner)
    await gate.entered.wait()
    current = screen.svc.launcher._current
    assert current
    async with console.connect() as conn:
        pid = current.lock._pid
        # 연결이 끊기면 DB 가 잠금을 푼다
        await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    gate.release.set()
    await done(screen)
    assert pid and (await run_of(screen, run_id))["status"] == "running"
    await screen.svc.launcher.recover()
    run = await run_of(screen, run_id)
    # 잠금 없이 받은 답은 저장하지 않는다. 이어 할 때 그 문항부터 다시 묻는다.
    assert (run["status"], run["done"]) == ("interrupted", 0)


async def test_lost_lock_stops_a_draft_between_steps(
    screen: Api, owner: AsyncEngine, console: AsyncEngine
) -> None:
    script = Script(screen)
    gate = hold(screen)
    run_id = await launch(screen, owner, DRAFTS)
    await gate.entered.wait()
    current = screen.svc.launcher._current
    assert current
    async with console.connect() as conn:
        await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": current.lock._pid})
    gate.release.set()
    await done(screen)
    assert script.calls == 1  # 이미 나간 호출뿐이고 다음 단계는 부르지 않는다
    assert await rows(owner, "SELECT id FROM eval_run_items") == []
    assert len(await rows(owner, "SELECT id FROM draft_runs")) == 1  # 이어 할 초안은 남는다
    assert (await run_of(screen, run_id))["status"] == "running"


async def test_repeated_stops_still_clean_up(
    screen: Api, owner: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """중지가 겹치고 정리 도중에 또 취소돼도 상태를 남기고 잠금을 푼다."""
    gate = hold(screen)
    run_id = await launch(screen, owner)
    await gate.entered.wait()
    current = screen.svc.launcher._current
    assert current
    finishing = asyncio.Event()
    alive = current.lock.alive

    async def slow() -> bool:
        finishing.set()
        await asyncio.sleep(0.2)
        return await alive()

    monkeypatch.setattr(current.lock, "alive", slow)
    stops = [asyncio.create_task(screen.svc.launcher.stop(run_id)) for _ in range(2)]
    closing = asyncio.create_task(screen.svc.launcher.close())
    await asyncio.sleep(0)
    gate.release.set()
    await finishing.wait()
    current.task.cancel()
    await asyncio.sleep(0.05)
    current.task.cancel()
    await asyncio.gather(*stops, closing)
    assert (await run_of(screen, run_id))["status"] == "interrupted"
    async with EvalLock.hold(owner):
        pass


async def test_cancelled_release_closes_the_connection(owner: AsyncEngine) -> None:
    lock = await EvalLock.acquire(owner)
    releasing = asyncio.create_task(lock.release())
    await asyncio.sleep(0)
    releasing.cancel()
    await asyncio.sleep(0)
    releasing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await releasing
    assert lock._conn.closed
    async with EvalLock.hold(owner):
        pass


async def test_budget_stop_is_shown(screen: Api, owner: AsyncEngine) -> None:
    await set_policies(owner, eval_run={"max_tokens": 10})
    run_id = await launch(screen, owner)
    await done(screen)
    run = await run_of(screen, run_id)
    assert run["status"] == "paused_budget" and run["stop_report"]["item_id"] == "n1"


# ── 전용 계정이 볼 수 있는 자료 ───────────────────────────────────────────────


async def test_console_account_never_sees_user_documents(
    screen: Api, owner: AsyncEngine, console: AsyncEngine
) -> None:
    kim = await screen.client("kim")
    await confirm(kim, await upload(kim))
    await make_draft(kim)
    private = "SELECT id FROM documents WHERE NOT is_public_corpus"
    (document, *_) = await rows(owner, private)
    assert await rows(console, private) == []
    assert await rows(console, "SELECT id FROM documents") != []
    for table in ("draft_runs", "draft_steps"):
        assert await rows(console, f"SELECT id FROM {table}") == []
    for table in ("document_chunks", "citation_units"):
        sql = f"SELECT id FROM {table} WHERE document_id = '{document['id']}'"
        assert await rows(owner, sql) != [] and await rows(console, sql) == []
    async with console.begin() as conn:
        assert (await conn.execute(text("DELETE FROM documents"))).rowcount == 0


@pytest.mark.parametrize("author", ["(SELECT id FROM users WHERE name = 'kim')", "NULL"])
async def test_console_account_writes_only_for_the_runner(
    screen: Api, console: AsyncEngine, author: str
) -> None:
    async with console.connect() as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            await conn.execute(
                text(
                    "INSERT INTO documents (id, doc_type, title, source, version, masked_text, "
                    "file_sha256, uploaded_by) VALUES (gen_random_uuid(), 'contract', 't', 'u',"
                    f" '1', 'x', repeat('0', 64), {author})"
                )
            )


async def test_runner_rows_are_hidden_from_the_app(
    screen: Api, owner: AsyncEngine, runtime: AsyncEngine
) -> None:
    kim = await screen.client("kim")
    await make_draft(kim)
    before = len(await rows(runtime, "SELECT id FROM draft_runs"))
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE draft_runs SET author_id = eval_account_id()"))
        await conn.execute(
            text("UPDATE documents SET uploaded_by = eval_account_id() WHERE NOT is_public_corpus")
        )
    assert before == 1 and await rows(runtime, "SELECT id FROM draft_runs") == []
    assert await rows(runtime, "SELECT id FROM documents WHERE NOT is_public_corpus") == []
    assert await rows(runtime, "SELECT id FROM documents") != []
