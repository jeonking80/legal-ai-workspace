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
