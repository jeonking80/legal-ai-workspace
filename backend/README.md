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
