"""검색 재현율 측정(토큰 0). 코퍼스를 적재한 DB 가 필요하다.

실행: python -m app.retrieval.benchmark
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import REPO_ROOT, Settings
from app.retrieval.config import RetrievalConfig
from app.retrieval.embedding import E5Embedding
from app.retrieval.keywords import KeywordTokenizer
from app.retrieval.search import HybridRetriever

RECALL_TARGET = 0.90


@dataclass
class RecallReport:
    total: int = 0
    hits: dict[int, int] = field(default_factory=lambda: {6: 0, 8: 0})
    misses: list[str] = field(default_factory=list)
    # 답할 수 있는 질문인데 보류 임계치에 걸린 것
    wrongly_abstained: list[str] = field(default_factory=list)

    def recall(self, k: int) -> float:
        return self.hits[k] / self.total


def article_key(canonical_id: str) -> str:
    """`statute:{doc_key}:{시행일}:부칙2:제1조:제1항` → `{doc_key}:부칙2:제1조`"""
    _, doc_key, _, *path = canonical_id.split(":")
    article = path[:2] if path[0].startswith("부칙") else path[:1]
    return ":".join([doc_key, *article])


async def measure(engine: AsyncEngine, retriever: HybridRetriever, name: str) -> RecallReport:
    items = json.loads((REPO_ROOT / "evals" / f"{name}.json").read_text("utf-8"))["items"]
    report = RecallReport()
    async with engine.connect() as conn:
        for item in items:
            result = await retriever.search(conn, retriever.encode(item["question"]))
            ranked = [{article_key(u.canonical_id) for u in c.units} for c in result.chunks]
            report.total += 1
            for k in report.hits:
                report.hits[k] += any(set(item["expected"]) & keys for keys in ranked[:k])
            if not retriever.is_confident(result):
                report.wrongly_abstained.append(f"{item['id']} {item['question']}")
            if not any(set(item["expected"]) & keys for keys in ranked):
                report.misses.append(f"{item['id']} {item['question']}")
    return report


async def main() -> None:
    settings = Settings()
    config = RetrievalConfig.load(settings.config_dir)
    embedder = E5Embedding.from_config(config.embedding, settings.models_dir)
    engine = create_async_engine(settings.database_url)
    retriever = HybridRetriever(config, embedder, KeywordTokenizer())
    try:
        for name in ("retrieval_dev", "retrieval_holdout"):
            report = await measure(engine, retriever, name)
            scores = " ".join(
                f"Recall@{k}={report.recall(k):.3f}({hits}/{report.total})"
                for k, hits in report.hits.items()
            )
            print(f"{name}: {scores}")
            for miss in report.misses:
                print(f"  누락: {miss}")
            for question in report.wrongly_abstained:
                print(f"  잘못 보류: {question}")
        # 보류 임계치(min_cosine, min_keyword_coverage)를 정할 때 보는 신호.
        dev = json.loads((REPO_ROOT / "evals" / "dev_tuning_10.json").read_text("utf-8"))
        async with engine.connect() as conn:
            for item in dev["items"]:
                r = await retriever.search(conn, retriever.encode(item["question"]))
                signals = f"cosine={r.max_cosine:.3f} coverage={r.keyword_coverage:.2f}"
                print(f"{item['id']} {item['kind']:<11} {signals}  {item['question']}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
