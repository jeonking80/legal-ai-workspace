from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.core.model_files import PinnedModel


class SearchParams(BaseModel):
    """설정 버전마다 달라지는 값."""

    model_config = ConfigDict(extra="forbid")
    context_chunks: int = Field(gt=0, le=8)
    precedent_chunks: int = Field(ge=0, le=4)
    precedent_margin: float = Field(ge=0, le=1)
    min_cosine: float = Field(ge=0, le=1)
    min_keyword_coverage: float = Field(ge=0, le=1)


class RetrievalConfig(SearchParams):
    version: str
    embedding: PinnedModel
    top_k: int = Field(gt=0)
    rrf_k: int = Field(gt=0)

    # 일상어 형태소 → 법령 용어(legal_terms.yaml)
    legal_terms: Mapping[str, str]

    @classmethod
    def load(cls, config_dir: Path) -> RetrievalConfig:
        raw = yaml.safe_load((config_dir / "retrieval.yaml").read_text(encoding="utf-8"))
        terms = yaml.safe_load((config_dir / "legal_terms.yaml").read_text(encoding="utf-8"))
        return cls.model_validate({**raw, "legal_terms": terms})
