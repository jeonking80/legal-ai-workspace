# 백엔드

```bash
cp ../.env.example ../.env            # 비밀번호 변경
docker compose -f ../docker-compose.yml up -d db
uv sync
uv run alembic upgrade head           # app_owner 계정
uv run python -m app.cli budget seed  # 예산 정책 초기값(전부 pending → 실호출 거부)
```

## 테스트 (실호출 0)

```bash
uv run pytest && uv run ruff check . && uv run mypy
```

로컬 PostgreSQL 16 + pgvector 가 있으면 임시 클러스터를 자동으로 띄운다. 없으면 관리자 URL 을 준다.

```bash
TEST_ADMIN_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres uv run pytest
```

이미 `app_owner`/`app_runtime` 이 있는 서버라면 두 계정의 비밀번호가 `TEST_ROLE_PASSWORD`(기본 `test`)와 같아야 한다.
별도 테스트 서버 사용을 권장한다.

## 실측 시연과 상한 확정 (사용자 승인 후에만)

1. `budget set-limit --scope demo_temp --max-tokens N --new-window --reason ...` 로 임시 상한과 새 누적 구간을 정한다.
   이전 시연에서 잠겼다면 이어서 `budget unlock --scope demo_temp ...` 이 필요하다.
2. 시연 후 `budget calibration-report` 를 본다. 예약치는 한국어에서 실측보다 크므로 상한은
   `실측 x 여유율` 과 `min_request_limit`/`min_task_limit` 중 **큰 값** 이상으로 잡는다.
3. `request`, 해당 작업, `daily`, `monthly` 를 모두 `--calibrated` 로 확정해야 일반 호출이 열린다.
4. 1회성 추가 허용량(`--one-time-override-tokens`)은 부여한 날·달이 지나면 사라진다.

## 문서 처리와 개인정보 탐지

- `app/ingestion/parsers.py`: PDF·DOCX·MD·TXT → 정규화 텍스트. 스캔 PDF 는 422, HWP 등은 415.
- `app/ingestion/legal_chunker.py`: 조·항·호·특약·별표 인용 단위와 검색 청크.
- `app/citations/verifier.py`: LLM 이 낸 인용을 기준본과 글자 단위로 대조한다.
- `app/pii/`: 탐지 엔진, 가명 치환, 검수 중 원본 임시 보관소(메모리, 30분).

이름·주소 문맥은 로컬 NER 모델이 맡는다. 모델 파일(약 15MB)은 저장소에 넣지 않으므로 처음 한 번
받아야 한다. 버전과 SHA-256 은 `config/pii_rules.yaml` 에 고정되어 있다.

```bash
uv run python -m app.pii.model_files
```

파일이 없거나 해시가 다르면 `PiiEngineUnavailableError` 로 문서 접수를 막고, 모델이 필요한 테스트는
건너뛴다고 표시한다. 모델·규칙을 바꾸면 `evals/pii_benchmark.json` 기준(재현율 98%, 정밀도 90%)을
다시 확인한다.

```bash
uv run python -m app.pii.benchmark   # 회귀용(benchmark)과 확인용(holdout) 점수
```

`evals/pii_holdout.json` 은 규칙을 고칠 때 보지 않는 확인용이다.

법령을 등록할 때는 항·호의 줄바꿈을 보존해야 한다. 줄바꿈이 사라진 글에서는 호를 찾지 못한다.
