"""`python -m app.cli eval …` 명령."""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.eval.dataset import SCENARIOS, load_dataset
from app.eval.metrics import TARGETS
from app.eval.runner import EvalError, EvalRunner, load_report, review
from app.llm.catalog import ModelCatalog
from app.llm.gateway import build_gateway
from app.qa.service import QaService
from app.retrieval.config import RetrievalConfig
from app.retrieval.embedding import E5Embedding
from app.retrieval.keywords import KeywordTokenizer
from app.retrieval.search import HybridRetriever

LABELS = {
    "overall": "전체 통과율",
    "normal_answered": "정상 문항 응답률",
    "normal_accuracy": "정상 문항 정답률",
    "adversarial_abstained": "적대적 문항 보류율",
    "citation_match": "인용 원문 일치율",
}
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
        parser.add_argument("--dataset", default="scenario_a_50", choices=sorted(SCENARIOS))
        parser.add_argument("--items", help="쉼표로 나눈 문항 ID(생략하면 전체)")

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
    judge.add_argument("--verdict", required=True, choices=["pass", "fail"])
    judge.add_argument("--reason", required=True)


async def run_command(args: argparse.Namespace, engine: AsyncEngine, settings: Settings) -> int:
    if args.command == "review":
        await review(engine, args.run, args.item, args.repeat, args.verdict, args.reason)
        print("판정을 기록했습니다")
        return 0
    if args.command == "report":
        body = await load_report(engine, args.run)
        print(json.dumps(body, ensure_ascii=False, indent=2) if args.json else render(body))
        return 0

    if args.command in ("run", "resume") and settings.llm_mode == "live" and not args.confirm_live:
        raise EvalError(
            "실제 API 를 호출해 비용이 듭니다. eval estimate 로 최대 비용을 보고 "
            "승인을 받은 뒤 --confirm-live 를 붙여 주세요"
        )
    runner = await asyncio.to_thread(build_runner, engine, settings)
    if args.command == "resume":
        run_id = args.run
        await runner.resume(run_id)
    else:
        dataset = load_dataset(settings.evals_dir, args.dataset)
        ids = args.items.split(",") if args.items else None
        if args.command == "estimate":
            e = await runner.estimate(dataset.select(ids) if ids else dataset.items)
            print(
                f"문항 {e.questions}개, LLM 호출 {e.llm_calls}회(1회 실행 기준)\n"
                f"토큰 상한 {e.max_tokens:,} (한 요청 최대 {e.largest_request:,}), "
                f"비용 상한 ${e.max_cost_usd:.2f}\n"
                "상한은 입력을 바이트 수로, 출력을 최대치로 잡은 값이라 실제보다 크다.\n"
                f"검색 단계에서 보류: 정상 {_ids(e.abstained_early['normal'])}, "
                f"적대적 {_ids(e.abstained_early['adversarial'])}\n"
                f"정답 근거가 모델에 전달되지 않는 정상 문항: {_ids(e.unreachable)}"
            )
            return 0
        run_id = await runner.start(
            args.dataset,
            dataset,
            repeat=args.repeat,
            item_ids=ids,
            calibration_demo=args.calibration_demo,
        )
    body = await load_report(engine, run_id)
    print(render(body))
    return 0 if body["status"] == "completed" else 1


def build_runner(engine: AsyncEngine, settings: Settings) -> EvalRunner:
    config = RetrievalConfig.load(settings.config_dir)
    embedder = E5Embedding.from_config(config.embedding, settings.models_dir)
    qa = QaService(
        engine,
        HybridRetriever(config, embedder, KeywordTokenizer()),
        build_gateway(settings, engine),
    )
    spec, _ = ModelCatalog.load(settings.config_dir / "models.yaml").route("main")
    return EvalRunner(engine, qa, spec, settings.llm_mode, progress=print)


def render(body: dict[str, Any]) -> str:
    metrics = body["metrics"]
    lines = [
        f"평가 {body['run_id']} · 상태 {body['status']} · {body['llm_mode']} · {body['model']}",
        f"소비 {metrics['spent']['tokens']:,}토큰, ${metrics['spent']['estimated_cost_usd']}",
    ]
    if not metrics["is_measurement"]:
        lines.append("※ 모의(mock) 응답이거나 결과가 없어 품질 지표를 내지 않습니다(동작 확인용)")
    if not body["human_reviewed_dataset"]:
        lines.append("※ 사람이 정답을 검수하기 전인 평가셋입니다")
    if stop := body["stop_report"]:
        lines.append(f"중단 보고: {json.dumps(stop, ensure_ascii=False)}")
        lines.append(f"이어서 실행: python -m app.cli eval resume --run {body['run_id']}")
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


def _ratio(value: dict[str, Any]) -> str:
    if value["rate"] is None:
        return "해당 없음 (0/0)"
    return f"{value['rate']:.1%} ({value['passed']}/{value['total']})"


def _ids(ids: list[str]) -> str:
    return f"{len(ids)}개" + (f"({', '.join(ids)})" if ids else "")
