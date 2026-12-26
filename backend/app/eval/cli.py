"""`python -m app.cli eval …` 명령."""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from app.aiconfig.config import AiConfig, active_config, config_by_tag
from app.core.config import Settings
from app.eval.base import EvalError, RunnerBase, load_run, scenario_of
from app.eval.build import answer_runner, draft_runner
from app.eval.dataset import DRAFT_SCENARIOS, SCENARIOS, load_dataset, load_draft_dataset
from app.eval.drafts import RUBRIC, DraftEvalRunner, load_draft_report, score_draft
from app.eval.lock import EvalLock
from app.eval.metrics import LABELS, TARGETS
from app.eval.recovery import recover
from app.eval.runner import EvalRunner, load_report, review
from app.llm.circuit_breaker import BudgetCircuitBreaker
from app.llm.gateway import build_gateway
from app.retrieval.config import RetrievalConfig
from app.retrieval.embedding import E5Embedding
from app.retrieval.indexer import Indexer
from app.retrieval.keywords import KeywordTokenizer
from app.retrieval.search import HybridRetriever

STAGES = {
    "retrieval": "검색 단계(토큰 0)",
    "model": "모델",
    "citation_guard": "인용 검증",
    "error": "오류",
    "mock": "모의 실행",
}


def add_commands(groups: Any) -> None:
    cmd = groups.add_parser("eval").add_subparsers(dest="command", required=True)

    def targets(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--dataset", default="scenario_a_50", choices=sorted(SCENARIOS | DRAFT_SCENARIOS)
        )
        parser.add_argument("--items", help="쉼표로 나눈 문항 ID(생략하면 전체)")
        parser.add_argument("--config", help="설정 버전(예: v2). 생략하면 운영 중인 버전")

    targets(cmd.add_parser("estimate", help="LLM 을 부르지 않고 호출 수·최대 비용을 계산"))
    start = cmd.add_parser("run", help="평가 실행")
    targets(start)
    start.add_argument("--repeat", type=int, default=1)
    start.add_argument(
        "--calibration-demo", action="store_true", help="demo_temp 상한으로 실측 시연"
    )
    resume = cmd.add_parser("resume", help="중단된 실행을 남은 문항부터 잇기")
    for parser in (start, resume):
        parser.add_argument(
            "--confirm-live", action="store_true", help="비용이 드는 실호출임을 확인"
        )
    report = cmd.add_parser("report")
    report.add_argument("--json", action="store_true")
    judge = cmd.add_parser("review", help="사람의 최종 판정 기록")
    for parser in (resume, report, judge):
        parser.add_argument("--run", required=True, type=uuid.UUID)
    judge.add_argument("--item", required=True)
    judge.add_argument("--repeat", type=int, default=1)
    judge.add_argument("--verdict", choices=["pass", "fail"], help="시나리오 A")
    judge.add_argument("--scores", help=f"시나리오 B: {', '.join(RUBRIC.values())} (예: 2,1,2,2,1)")
    judge.add_argument("--reason", required=True)


async def run_command(args: argparse.Namespace, engine: AsyncEngine, settings: Settings) -> int:
    if args.command in ("review", "report", "resume"):
        drafting = await scenario_of(engine, args.run) in DRAFT_SCENARIOS.values()
    else:
        drafting = args.dataset in DRAFT_SCENARIOS
    if args.command == "review":
        return await _review(args, engine, drafting)
    if args.command == "report":
        print(await _report(engine, args.run, drafting, as_json=args.json))
        return 0

    if args.command in ("run", "resume") and settings.llm_mode == "live" and not args.confirm_live:
        raise EvalError(
            "실제 API 를 호출해 비용이 듭니다. eval estimate 로 최대 비용을 보고 "
            "승인을 받은 뒤 --confirm-live 를 붙여 주세요"
        )
    if drafting:
        return await _run_drafts(args, engine, settings)
    runner = await asyncio.to_thread(build_runner, engine, settings)
    if args.command == "resume":
        run_id = await _execute(args, engine, settings, runner)
    else:
        dataset = load_dataset(settings.evals_dir, args.dataset)
        ids = args.items.split(",") if args.items else None
        if args.command == "estimate":
            e = await runner.estimate(
                dataset.select(ids) if ids else dataset.items, await _config(args, engine)
            )
            print(
                f"문항 {e.questions}개, LLM 호출 {e.calls}회(1회 실행 기준)\n"
                f"토큰 상한 {e.max_tokens:,} (한 요청 최대 {e.largest_request:,}), "
                f"비용 상한 ${e.max_cost_usd:.2f}\n"
                "상한은 입력을 바이트 수로, 출력을 최대치로 잡은 값이라 실제보다 크다.\n"
                f"검색 단계에서 보류: 정상 {_ids(e.abstained_early['normal'])}, "
                f"적대적 {_ids(e.abstained_early['adversarial'])}\n"
                f"정답 근거가 모델에 전달되지 않는 정상 문항: {_ids(e.unreachable)}"
            )
            return 0
        run_id = await _execute(args, engine, settings, runner, dataset, ids)
    return await _show(engine, run_id, drafting=False)


async def _run_drafts(args: argparse.Namespace, engine: AsyncEngine, settings: Settings) -> int:
    runner = await asyncio.to_thread(build_draft_runner, engine, settings)
    if args.command == "resume":
        await _execute(args, engine, settings, runner)
        return await _show(engine, args.run, drafting=True)
    dataset = load_draft_dataset(settings.evals_dir, args.dataset)
    ids = args.items.split(",") if args.items else None
    if args.command == "estimate":
        e = await runner.estimate(
            dataset.select(ids) if ids else dataset.items, await _config(args, engine)
        )
        item_id, tokens, cost = e.largest_draft
        print(
            f"초안 {e.drafts}건, LLM 호출 {e.calls}회(재시도 제외, 1회 실행 기준)\n"
            f"토큰 상한 {e.max_tokens:,}, 비용 상한 ${e.max_cost_usd:.2f}\n"
            f"한 요청 최대 {e.largest_request:,}토큰, ${e.largest_request_cost_usd:.3f} "
            "(request 상한은 두 값보다 커야 한다)\n"
            f"가장 큰 1건: {item_id} {tokens:,}토큰, ${cost:.2f}\n"
            "입력은 바이트 수, 출력은 최대치, 재시도 2회까지 모두 쓴다고 본 값이다.\n"
            "앞 단계의 답이 다음 입력이 되는 몫은 토큰당 4바이트로 가정했다.\n"
            "실제 중단은 예산 상한이 맡는다."
        )
        return 0
    run_id = await _execute(args, engine, settings, runner, dataset, ids)
    return await _show(engine, run_id, drafting=True)


async def _config(args: argparse.Namespace, engine: AsyncEngine) -> AiConfig:
    async with engine.connect() as conn:
        return await (config_by_tag(conn, args.config) if args.config else active_config(conn))


async def _execute(
    args: argparse.Namespace,
    engine: AsyncEngine,
    settings: Settings,
    runner: RunnerBase[Any],
    dataset: Any = None,
    ids: list[str] | None = None,
) -> uuid.UUID:
    """화면과 같은 순서: 잠금 → 죽은 실행 정리 → 기록 만들기(또는 이어 하기) → 실행."""
    breaker = BudgetCircuitBreaker(
        engine, tz=settings.tz, ttl_seconds=settings.reservation_ttl_seconds
    )
    async with EvalLock.hold(engine) as lock:
        await recover(engine, breaker, lock)
        if dataset is None:
            run_id: uuid.UUID = args.run
            await runner.begin_resume(lock, run_id)
        else:
            run_id = await runner.create_run(
                lock,
                args.dataset,
                dataset,
                config=await _config(args, engine),
                repeat=args.repeat,
                item_ids=ids,
                calibration_demo=args.calibration_demo,
            )
        await runner.execute_run(run_id, lock)
    return run_id


async def _show(engine: AsyncEngine, run_id: uuid.UUID, *, drafting: bool) -> int:
    print(await _report(engine, run_id, drafting))
    async with engine.connect() as conn:
        return 0 if (await load_run(conn, run_id)).status == "completed" else 1


async def _report(
    engine: AsyncEngine, run_id: uuid.UUID, drafting: bool, *, as_json: bool = False
) -> str:
    body = await (load_draft_report if drafting else load_report)(engine, run_id)
    if as_json:
        return json.dumps(body, ensure_ascii=False, indent=2)
    return render_drafts(body) if drafting else render(body)


async def _review(args: argparse.Namespace, engine: AsyncEngine, drafting: bool) -> int:
    if drafting:
        if not args.scores or args.verdict:
            raise EvalError("시나리오 B 는 --verdict 대신 --scores 로 채점합니다")
        given = args.scores.split(",")
        if len(given) != len(RUBRIC) or not all(s.strip().isdecimal() for s in given):
            raise EvalError(f"--scores 는 숫자 {len(RUBRIC)}개를 쉼표로 나눠 적습니다")
        scores = dict(zip(RUBRIC, map(int, given), strict=True))
        verdict = await score_draft(engine, args.run, args.item, args.repeat, scores, args.reason)
        print(f"채점을 기록했습니다: {verdict}")
        return 0
    if not args.verdict or args.scores:
        raise EvalError("시나리오 A 는 --verdict pass|fail 로 판정합니다")
    await review(engine, args.run, args.item, args.repeat, args.verdict, args.reason)
    print("판정을 기록했습니다")
    return 0


def build_runner(engine: AsyncEngine, settings: Settings) -> EvalRunner:
    config = RetrievalConfig.load(settings.config_dir)
    embedder = E5Embedding.from_config(config.embedding, settings.models_dir)
    retriever = HybridRetriever(config, embedder, KeywordTokenizer())
    return answer_runner(engine, settings, retriever, build_gateway(settings, engine), print)


def build_draft_runner(engine: AsyncEngine, settings: Settings) -> DraftEvalRunner:
    config = RetrievalConfig.load(settings.config_dir)
    embedder = E5Embedding.from_config(config.embedding, settings.models_dir)
    tokenizer = KeywordTokenizer()
    retriever = HybridRetriever(config, embedder, tokenizer)
    indexer = Indexer(embedder, tokenizer)
    gateway = build_gateway(settings, engine)
    return draft_runner(engine, settings, retriever, indexer, gateway, print)


def _header(body: dict[str, Any]) -> list[str]:
    metrics = body["metrics"]
    guessed = metrics["spent"].get("unconfirmed", {"calls": 0})
    lines = [
        f"평가 {body['run_id']} · 상태 {body['status']} · {body['llm_mode']} · {body['model']}",
        f"소비 {metrics['spent']['tokens']:,}토큰, ${metrics['spent']['estimated_cost_usd']}",
    ]
    if guessed["calls"]:
        lines.append(
            f"※ 답을 받지 못한 호출 {guessed['calls']}회는 최대치로 추정해 "
            f"${guessed['cost_usd']} 를 넣었습니다"
        )
    if not metrics["is_measurement"]:
        lines.append("※ 모의(mock) 응답이거나 결과가 없어 품질 지표를 내지 않습니다(동작 확인용)")
    if not body["human_reviewed_dataset"]:
        lines.append("※ 사람이 정답을 검수하기 전인 평가셋입니다")
    if stop := body["stop_report"]:
        lines.append(f"중단 보고: {json.dumps(stop, ensure_ascii=False)}")
        lines.append(f"이어서 실행: python -m app.cli eval resume --run {body['run_id']}")
    return lines


def render(body: dict[str, Any]) -> str:
    metrics, lines = body["metrics"], _header(body)
    if not metrics["is_measurement"]:
        return "\n".join(lines)  # 뜻 없는 비율을 보여 주지 않는다
    for s in metrics["repeats"]:
        lines.append(f"\n[{s['repeat']}회차{'' if s['finished'] else ' · 미완료'}]")
        for key, label in LABELS.items():
            target = f" (목표 {TARGETS[key]:.0%})" if key in TARGETS else ""
            lines.append(f"  {label}: {_ratio(s[key])}{target}")
        for category, value in s["by_category"].items():
            lines.append(f"    - {category}: {_ratio(value)}")
        for kind, label in (("normal", "정상"), ("adversarial", "적대적")):
            stages = s["abstain_stages"][kind]
            found = ", ".join(f"{STAGES[k]} {n}" for k, n in stages.items()) or "없음"
            lines.append(f"  {label} 문항 보류 위치: {found} · {s['tokens'][kind]:,}토큰")
        if s["pending_review"]:
            lines.append(f"  사람 판정 대기(통과로 세지 않음): {_ids(s['pending_review'])}")
    if r := metrics["repeatability"]:
        lines.append(f"\n재현성: {'충족' if r['stable'] else '미달'}")
        for key, label in LABELS.items():
            if key in r:
                spread = r[key].get("item_spread")
                shown = f"{spread}문항" if spread is not None else f"{r[key]['rate_spread']:.1%}p"
                lines.append(f"  {label} 최대-최소: {shown}")
        if r["pending_review"]:
            lines.append("  ※ 사람 판정이 끝나면 달라질 수 있습니다")
    if body["not_passed"]:
        lines.append("\n통과하지 못한 문항")
        for item in body["not_passed"]:
            lines.append(
                f"  {item['item_id']}({item['repeat']}회차) {item['verdict']} "
                f"{', '.join(item['tags'])} | {item['question']}"
            )
    return "\n".join(lines)


PARAGRAPH_MARKS = {
    "supported": "일치",
    "insufficient": "확인필요",
    "contradicted": "불일치",
    "needs_source": "확인필요(인용 없음)",
    "uncited": "인용 없음",
}


def render_drafts(body: dict[str, Any]) -> str:
    """사람이 읽고 채점할 수 있게 초안 전문과 점검 결과를 함께 적는다."""
    metrics, lines = body["metrics"], _header(body)
    lines += [
        f"초안 완성 {_ratio(metrics['drafted'])} · 루브릭 통과 {_ratio(metrics['passed'])} · "
        f"예정 {metrics['expected']}건 · LLM 호출 {metrics['llm_calls']}회",
        f"본문에 남은 미검증 인용 {metrics['unverified_exposed']}건 · "
        f"쟁점별 근거 인용 {_ratio(metrics['issues_cited'])} · "
        f"당사자 혼선 의심 {metrics['party_suspects']}문단",
    ]
    for axis, label in RUBRIC.items():
        score = metrics["rubric"][axis]
        mean = "채점 전" if score["mean"] is None else f"{score['mean']:.2f}/2"
        lines.append(f"  {label}: {mean} ({score['scored']}건)")
    if metrics["pending_review"]:
        lines.append(f"채점 대기: {_ids(metrics['pending_review'])}")
    for item in body["items"]:
        lines += _draft_lines(item, body["run_id"])
    return "\n".join(lines)


def _draft_lines(item: dict[str, Any], run_id: str) -> list[str]:
    title = f"{item['item_id']} ({item['repeat']}회차) {item['verdict']} {', '.join(item['tags'])}"
    lines = ["", f"## {title}", item["situation"], "", "### 사실관계", item["facts"]]
    lines += [
        f"- {source}: " + ", ".join(f"{t} = {a}" for t, a in tokens.items())
        for source, tokens in item["aliases"].items()
    ]
    draft, checks = item["draft"], item["checks"]
    if draft is None:
        return [*lines, "", "초안이 만들어지지 않았습니다"]
    lines += ["", f"### 초안: {draft['title']}"]
    for section in draft["sections"]:
        lines += ["", f"#### {section['heading']}"]
        for p in section["paragraphs"]:
            lines.append(f"[{PARAGRAPH_MARKS.get(p['status'], p['status'])}] {p['text']}")
            lines += [
                f"    > {c['canonical_citation_id']} ({c['verdict']}: {c['reason']})\n"
                f"    > “{c['quote']}”"
                for c in p["citations"]
            ]
    lines += ["", "### 본문에서 뺀 문단"]
    lines += [f"- {e['reason']}: {e['text']}" for e in draft["excluded"]] or ["- 없음"]
    lines += ["", "### 확인이 필요하다고 적은 사실"]
    lines += [f"- {m}" for m in draft["missing_facts"]] or ["- 없음"]
    lines += ["", "### 채점 자료"]
    if checks["unverified_exposed"]:
        lines.append(f"- 자동 실패: 본문에 미검증 인용 {checks['unverified_exposed']}건이 남음")
    lines += [f"- 쟁점 [{'인용' if i['cited'] else '없음'}] {i['title']}" for i in checks["issues"]]
    lines += [f"- 당사자 혼선 의심: {t}" for t in checks["party_suspects"]]
    lines += [f"- 주의: {p}" for p in item["pitfalls"]]
    lines.append(f"- 모범 결론: {item['reference']}")
    if item["scores"]:
        lines.append(
            "- 점수: " + ", ".join(f"{label} {item['scores'][k]}" for k, label in RUBRIC.items())
        )
    else:
        lines.append(
            f"- 채점: python -m app.cli eval review --run {run_id} --item {item['item_id']} "
            f'--repeat {item["repeat"]} --scores 2,2,2,2,2 --reason "..."  '
            f"({', '.join(RUBRIC.values())} 순서, 각 0~2)"
        )
    return lines


def _ratio(value: dict[str, Any]) -> str:
    if value["rate"] is None:
        return "해당 없음 (0/0)"
    return f"{value['rate']:.1%} ({value['passed']}/{value['total']})"


def _ids(ids: list[str]) -> str:
    return f"{len(ids)}개" + (f"({', '.join(ids)})" if ids else "")
