"""NER 모델 파일 내려받기와 무결성 확인.

실행: python -m app.pii.model_files
서버는 모델을 스스로 내려받지 않는다. 파일이 없거나 해시가 다르면 업로드를 막는다.
"""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class NerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str
    revision: str
    license: str
    files: dict[str, str]  # 저장소 안 경로 → sha256
    model: str
    tokenizer: str
    config: str

    def directory(self, models_dir: Path) -> Path:
        return models_dir / self.repo.replace("/", "__") / self.revision

    def verify(self, models_dir: Path) -> Path:
        directory = self.directory(models_dir)
        for name, expected in self.files.items():
            if hashlib.sha256((directory / name).read_bytes()).hexdigest() != expected:
                raise ValueError(f"모델 파일의 해시가 다릅니다: {name}")
        return directory


def fetch(ner: NerConfig, models_dir: Path) -> Path:
    directory = ner.directory(models_dir)
    for name, expected in ner.files.items():
        url = f"https://huggingface.co/{ner.repo}/resolve/{ner.revision}/{name}"
        with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - https 고정
            data = response.read()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"내려받은 파일의 해시가 다릅니다: {name}")
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return ner.verify(models_dir)


if __name__ == "__main__":
    from app.core.config import Settings
    from app.pii.engine import PiiRules

    settings = Settings()
    rules = PiiRules.load(settings.config_dir / "pii_rules.yaml")
    print(f"모델 준비 완료: {fetch(rules.ner, settings.models_dir)}")
