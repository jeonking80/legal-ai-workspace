"""로컬 CPU 임베딩. 글을 외부로 보내지 않는다."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from app.core.errors import AppError
from app.core.model_files import PinnedModel

MAX_INPUT_TOKENS = 512
SEGMENT_TOKENS = 450
OVERLAP_TOKENS = 50


class EmbeddingUnavailableError(AppError):
    code = "EMBEDDING_UNAVAILABLE"
    http_status = 503


class EmbeddingTokenLimitError(AppError):
    code = "EMBEDDING_TOKEN_LIMIT"
    http_status = 422


@dataclass(frozen=True)
class Segment:
    content_with_prefix: str
    token_count: int
    vector: list[float]


class EmbeddingProvider(Protocol):
    name: str

    def embed_passage(self, text: str) -> list[Segment]:
        """한도를 넘는 글은 겹치게 나눠 여러 벡터로 돌려준다. 조용히 자르지 않는다."""
        ...

    def embed_query(self, text: str) -> list[float]: ...


class E5Embedding:
    """multilingual-e5: 질의 `query: `, 색인 `passage: ` 접두어 필수, 평균 풀링 + 정규화."""

    def __init__(self, name: str, model_path: Path, tokenizer_path: Path) -> None:
        self.name = name
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self._session = ort.InferenceSession(
            str(model_path), options, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()

    @classmethod
    def from_config(cls, pinned: PinnedModel, models_dir: Path) -> E5Embedding:
        try:
            directory = pinned.verify(models_dir)
            return cls(
                f"{pinned.repo}@{pinned.revision[:12]}",
                directory / pinned.model,
                directory / pinned.tokenizer,
            )
        except Exception as err:
            raise EmbeddingUnavailableError("임베딩 모델을 불러올 수 없습니다") from err

    def embed_passage(self, text: str) -> list[Segment]:
        out = []
        for part in self._split(text):
            prefixed = f"passage: {part}"
            vector, count = self._embed(prefixed)
            out.append(Segment(prefixed, count, vector))
        return out

    def embed_query(self, text: str) -> list[float]:
        return self._embed(f"query: {text}")[0]

    def _split(self, text: str) -> list[str]:
        offsets = self._tokenizer.encode(text, add_special_tokens=False).offsets
        if len(offsets) <= SEGMENT_TOKENS:
            return [text]
        parts, first = [], 0
        while True:
            last = min(first + SEGMENT_TOKENS, len(offsets))
            start = offsets[first][0]
            end = offsets[last - 1][1]
            if last < len(offsets):
                # 뒤쪽 절반에 문장·줄 경계가 있으면 거기서 끊는다.
                middle = offsets[(first + last) // 2][0]
                breaks = [m.end() for m in re.finditer(r"\n|[.!?](?=\s)", text[middle:end])]
                if breaks:
                    end = middle + breaks[-1]
                    while offsets[last - 1][0] >= end:
                        last -= 1
            parts.append(text[start:end].strip())
            if last >= len(offsets):
                return parts
            first = max(first + 1, last - OVERLAP_TOKENS)

    def _embed(self, text: str) -> tuple[list[float], int]:
        encoded = self._tokenizer.encode(text)
        count = len(encoded.ids)
        if count > MAX_INPUT_TOKENS:
            raise EmbeddingTokenLimitError(
                f"임베딩 입력이 {count}토큰으로 한도({MAX_INPUT_TOKENS})를 넘습니다"
            )
        feeds = {
            "input_ids": np.array([encoded.ids], dtype=np.int64),
            "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([encoded.type_ids], dtype=np.int64),
        }
        hidden = self._session.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[0]
        pooled = np.asarray(hidden)[0].mean(axis=0)  # 배치 1, 패딩 없음
        return [float(x) for x in pooled / np.linalg.norm(pooled)], count
