# 백엔드

```bash
cp ../.env.example ../.env            # 비밀번호 변경
docker compose -f ../docker-compose.yml up -d db
uv sync
uv run alembic upgrade head           # app_owner 계정
uv run python -m app.cli budget seed  # 예산 정책 초기값(전부 pending → 실호출 거부)
uv run python -m app.core.model_files # 로컬 모델(개인정보 탐지 15MB, 임베딩 490MB) 설치
uv run python -m app.cli corpus ingest
uv run python -m app.cli user create --email a@example.com --name 이름 --role practitioner
uv run uvicorn app.main:app           # 작업 프로세스는 1개만(검수 중 원본을 메모리에만 둔다)
```

### 계정 추가 (이미 쓰던 DB)

`app_console`(평가 화면 전용)이 없는 DB 는 마이그레이션 0008 이 멈춘다. `.env` 에 `APP_CONSOLE_PASSWORD` 와
`CONSOLE_DATABASE_URL` 을 더한 뒤 한 번만 실행한다. 자료는 지워지지 않고, 있던 계정의 비밀번호도 그대로다.

```bash
docker compose -f ../docker-compose.yml up -d db   # 새 환경 변수로 컨테이너만 다시 만든다
docker compose -f ../docker-compose.yml exec db bash /docker-entrypoint-initdb.d/10-init.sh
uv run alembic upgrade head
```

## 테스트 (실호출 0)

```bash
uv run pytest && uv run ruff check . && uv run mypy
```

로컬 PostgreSQL 16 + pgvector 가 있으면 임시 클러스터를 자동으로 띄운다. 없으면 관리자 URL 을 준다.

```bash
TEST_ADMIN_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres uv run pytest
```

이미 `app_owner`/`app_runtime`/`app_console` 이 있는 서버라면 세 계정의 비밀번호가 `TEST_ROLE_PASSWORD`(기본 `test`)와 같아야 한다.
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

이름·주소 문맥은 로컬 NER 모델이 맡는다. 모델 파일은 저장소에 넣지 않으므로 처음 한 번
받아야 한다. 버전과 SHA-256 은 `config/pii_model.yaml` 에 고정되어 있다.

```bash
uv run python -m app.core.model_files
```

파일이 없거나 해시가 다르면 `PiiEngineUnavailableError` 로 문서 접수를 막고, 모델이 필요한 테스트는
건너뛴다고 표시한다. 모델·규칙을 바꾸면 `evals/pii_benchmark.json` 기준(재현율 98%, 정밀도 90%)을
다시 확인한다.

```bash
uv run python -m app.pii.benchmark   # 운영 중인 규칙의 회귀용(benchmark)·확인용(holdout) 점수. DB 가 필요하다
```

예외 규칙(`allow_patterns`, `not_person`)은 DB 의 버전(`pii_rule_versions`)이 기준이고 `관리 > 개인정보 규칙` 에서 바꾼다.
위 기준을 넘고 확인용 재현율이 지금 버전보다 낮아지지 않아야 저장되며, 저장하면 다음 요청부터 바로 쓴다.

`evals/pii_holdout.json` 은 규칙을 고칠 때 보지 않는 확인용이다.

## 검색

- `app/retrieval/`: e5-small 임베딩(정확 코사인, 청크별 최댓값) + 형태소 BM25 → RRF 순위 결합 → 상위 8개.
- `config/legal_terms.yaml`: 일상어를 법령 용어로 넓히는 질의용 사전.
- 보류 1차 판단은 RRF 가 아니라 `min_cosine`·`min_keyword_coverage` 로 하고, 둘 다 낮을 때만 LLM 을
  부르지 않는다. 나머지는 LLM 지시와 `CitationVerifier` 가 맡는다.
- 검색 방식을 바꾸면 `uv run python -m app.retrieval.benchmark` 로 Recall@8 0.90 이상을 확인한다.
  `evals/retrieval_holdout.json` 은 고칠 때 보지 않는 확인용이다.

공개 자료의 출처와 정제 방법은 `corpus/housing_lease/README.md` 에 있다.

법령을 등록할 때는 항·호의 줄바꿈을 보존해야 한다. 줄바꿈이 사라진 글에서는 호를 찾지 못한다.

## 평가 (Eval)

`evals/scenario_a_50.json` 은 시나리오 A 50문항(정상 35, 적대적 15)이다. 모범 답안과 채점 기준은 아직
사람이 검수하지 않았다. 검수 전 점수는 참고값으로만 쓴다.
튜닝에는 이와 겹치지 않는 `dev_tuning_10` 만 쓰고 시나리오 A 50문항 전체는 확인용으로 남긴다.

```bash
uv run python -m app.cli eval estimate --help   # LLM 을 부르지 않고 호출 수·토큰·비용 상한 계산
uv run python -m app.cli eval run --help        # 기본은 모의 실행이며 측정값으로 표시하지 않는다
uv run python -m app.cli eval resume --help     # 예산 중단 지점부터 이어서 실행
uv run python -m app.cli eval report --help     # 정확도·보류율·토큰·반복성
uv run python -m app.cli eval review --help     # 사람 판정 기록
```

실측은 사용자가 승인한 뒤 `ALLOW_LIVE_LLM=true`, `LLM_MODE=live` 와 `--confirm-live` 를 모두 주어야 시작한다.
50문항 1회는 10분 넘게 걸린다. 결과는 문항마다 DB 에 저장되므로 지워지지 않는 DB(`docker compose` 의 `db`)에서
돌리고, 중간에 끊기면 새로 시작하지 말고 `eval resume` 으로 잇는다.
한도에 닿으면 `paused_budget` 으로 멈추고 소비량·초과 항목·중단 지점을 출력한다.

`evals/scenario_b_drafts.json` 은 시나리오 B 서면 초안 6건(내용증명 4, 의견서 2)이다. 같은 명령에 `--dataset` 으로
고르며, 정답과 채점 기준은 아직 사람이 검수하지 않았다. 초안은 사람이 다섯 축(당사자·쟁점·인용·논리·형식)을
0~2점으로 매겨야 통과 여부가 정해진다.

```bash
uv run python -m app.cli eval estimate --dataset scenario_b_drafts
# 초안 1건 상한(draft_agent) 실측: demo_temp 와 request 상한이 있어야 하고, 1건·1회만 허용한다
uv run python -m app.cli eval run --dataset scenario_b_drafts --items b-04 --calibration-demo --confirm-live
uv run python -m app.cli budget calibration-report
uv run python -m app.cli eval review --run <ID> --item b-04 --scores 2,1,2,2,1 --reason "..."
```

초안의 한 요청은 질의응답보다 크다. `estimate` 의 "한 요청 최대" 토큰과 비용이 `request` 의 두 상한보다 작은지 먼저 본다.

### 평가 화면

로그인한 뒤 머리글의 `평가`(`/evals`)에서 실행 목록, 두 실행의 비교, 정답지 검수를 본다. 조회는 모두, 판정·점수·오류 분류·
검수는 검토자만 한다. 화면에서 평가를 실행하지는 않는다. 검수 기록은 문항의 해시에 묶여, 문항을 고치면 그 문항만 다시
검수하면 된다. 틀린 문항은 `evals/*.json` 을 고친다.

- 형식상 실패(응답 잘림·형식 오류·공급자 오류)로 생긴 보류는 통과로 세지 않는다.
- 인용은 ID 가 아니라 인용한 구절의 위치가 기대한 조항 안에 있는지로 판정한다.
- `eval resume` 은 공급자 장애로 답을 받지 못한 문항도 다시 묻는다. 같은 실행을 동시에 두 번 돌릴 수 없다.
- 금지 표현에는 맞는 부연 설명이 걸리지 않을 문구만 적는다. 예/아니요 결론은 극성으로 판정한다.
- 정답 인용 ID 가 색인에 없으면 실행하지 않는다.

### 관리 화면

관리자로 로그인하면 머리글에 `관리`(`/admin`)가 보인다. 감사 기록, 사용자 역할, 예산 한도와 중단 해제, 개인정보 규칙,
공개 자료의 버전을 다룬다. 계정 만들기, 시연 누적 구간(`--new-window`), 자료 등록은 명령줄에서만 한다.
마지막 관리자가 로그인할 수 없게 되면 `app_owner` 계정으로 DB 를 직접 고쳐야 한다.

### 작업 시간과 성과

검토자와 관리자의 머리글에 `성과`(`/roi`)가 보인다. 손으로 끝낸 과업의 시간을 한 건씩 등록하면 도구로 한 시간과 견준다.

- 초안은 사실관계를 접수한 때부터 승인까지 저절로 잰다. 질의응답은 답 위의 `필요한 답을 확인했습니다` 를 눌러야 끝난다.
- 목표는 끝낼 때까지 걸린 시간의 중앙값으로 판정한다. 승인되거나 답을 확인한 과업만 센다.
- 파일럿만 보려면 과업을 시작한 날로 기간을 고른다. 손으로 한 시간은 기간과 상관없이 모두 쓴다.

### 설정 버전과 화면에서의 평가

- 지시문의 업무 규칙과 검색 수치는 DB 의 설정 버전이 기준이다. `평가 > 설정 버전` 에서 새 버전을 만들고, 평가를 통과하면 운영으로 바꾼다. 고정 문구는 `app/aiconfig/templates.py` 에 있다.
- 화면의 평가 실행은 `LLM_MODE=live` 와 `ALLOW_LIVE_LLM=true` 인 서버에서만 된다. 최대 비용을 확인해야 시작한다.
- 명령줄은 `eval run`·`eval estimate` 에 `--config v2` 로 버전을 고른다. 생략하면 운영 중인 버전이다.
- 화면과 명령줄을 합쳐 한 번에 하나만 돈다. `eval resume` 은 처음 시작할 때의 버전을 쓴다.
