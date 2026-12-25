"""로컬 ONNX 토큰 분류 모델(CPU). 글을 외부로 보내지 않는다."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from app.pii.engine import PiiKind, PiiSpan

_MAX_TOKENS = 512
_WINDOW_CHARS = 300
_OVERLAP_CHARS = 60

# 번호류는 정규식·체크섬이 맡고, 모델에서는 문맥이 필요한 유형만 쓴다.
_LABELS = {"NAME": PiiKind.PERSON, "ADDRESS": PiiKind.ADDRESS}


class OnnxNer:
    def __init__(self, model_path: Path, tokenizer_path: Path, config_path: Path) -> None:
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = ort.InferenceSession(
            str(model_path), options, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        # 배포 파일에 256토큰 절단이 켜져 있다. 그대로 두면 뒷부분의 이름을 조용히 놓친다.
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self._labels = [config["id2label"][str(i)] for i in range(len(config["id2label"]))]
        if not _LABELS.keys() <= {label[2:] for label in self._labels}:
            raise ValueError("모델에 이름·주소 라벨이 없습니다")

    def find(self, text: str) -> list[PiiSpan]:
        found: set[PiiSpan] = set()
        for start, end in _windows(text):
            found |= self._find_window(text, start, end)
        return sorted(found)

    def _find_window(self, text: str, offset: int, end: int) -> set[PiiSpan]:
        encoded = self._tokenizer.encode(text[offset:end])
        if len(encoded.ids) > _MAX_TOKENS:
            # 잘라 버리면 뒷부분의 개인정보를 놓치므로 반으로 나눠 다시 본다.
            middle = (offset + end) // 2
            half = min(_OVERLAP_CHARS, (end - offset) // 4)
            return self._find_window(text, offset, middle + half) | self._find_window(
                text, middle - half, end
            )
        feeds = {
            "input_ids": np.array([encoded.ids], dtype=np.int64),
            "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([encoded.type_ids], dtype=np.int64),
        }
        logits = self._session.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[0]
        spans: list[tuple[int, int, str]] = []
        for label_id, (a, b) in zip(np.argmax(logits[0], axis=-1), encoded.offsets, strict=True):
            if a == b:
                continue
            prefix, _, name = self._labels[int(label_id)].partition("-")
            if name not in _LABELS:
                continue
            gap = text[offset + spans[-1][1] : offset + a] if spans else "\n"
            if spans and spans[-1][2] == name and prefix == "I" and not gap.strip(" \t"):
                spans[-1] = (spans[-1][0], b, name)
            else:
                spans.append((a, b, name))
        return {PiiSpan(offset + a, offset + b, _LABELS[name]) for a, b, name in spans}


def _windows(text: str) -> list[tuple[int, int]]:
    """줄·문장 경계에서 자르고 앞뒤를 겹쳐, 경계에 걸린 이름도 한쪽에서는 온전히 보이게 한다."""
    windows, start = [], 0
    while start < len(text):
        end = min(start + _WINDOW_CHARS, len(text))
        if end < len(text):
            breaks = [m.end() for m in re.finditer(r"[.\n]\s", text[start + 150 : end])]
            if breaks:
                end = start + 150 + breaks[-1]
        windows.append((start, end))
        if end == len(text):
            break
        start = end - _OVERLAP_CHARS
    return windows
