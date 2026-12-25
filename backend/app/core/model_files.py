"""로컬 모델 파일(개인정보 탐지·임베딩) 내려받기와 무결성 확인.

실행: python -m app.core.model_files
서버는 모델을 스스로 내려받지 않는다. 파일이 없거나 해시가 다르면 해당 기능을 막는다.
"""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

from pydantic import BaseModel, ConfigDict


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class PinnedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str
    revision: str
    license: str
    files: dict[str, str]  # 저장소 안 경로 → sha256
    model: str
    tokenizer: str

    def directory(self, models_dir: Path) -> Path:
        return models_dir / self.repo.replace("/", "__") / self.revision

    def verify(self, models_dir: Path) -> Path:
        directory = self.directory(models_dir)
        for name, expected in self.files.items():
            if _sha256(directory / name) != expected:
                raise ValueError(f"모델 파일의 해시가 다릅니다: {name}")
        return directory

    def fetch(self, models_dir: Path) -> Path:
        directory = self.directory(models_dir)
        for name, expected in self.files.items():
            target = directory / name
            if target.is_file() and _sha256(target) == expected:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            url = f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{name}"
            with (
                urllib.request.urlopen(url, timeout=120) as response,  # noqa: S310 - https 고정
                partial.open("wb") as out,
            ):
                while block := response.read(1 << 20):
                    out.write(block)
            if _sha256(partial) != expected:
                partial.unlink()
                raise ValueError(f"내려받은 파일의 해시가 다릅니다: {name}")
            partial.replace(target)
        return directory


if __name__ == "__main__":
    from app.core.config import Settings
    from app.pii.engine import PiiRules
    from app.retrieval.config import RetrievalConfig

    settings = Settings()
    for pinned in (
        PiiRules.load(settings.config_dir / "pii_rules.yaml").ner,
        RetrievalConfig.load(settings.config_dir).embedding,
    ):
        print(f"모델 준비 완료: {pinned.fetch(settings.models_dir)}")
