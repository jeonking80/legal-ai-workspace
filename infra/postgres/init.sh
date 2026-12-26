#!/bin/bash
# 계정 분리: app_owner(마이그레이션·로컬 운영자 CLI) / app_runtime(API 서버) / app_console(평가 화면).
# 새 볼륨에서는 자동으로 돈다. 이미 쓰던 DB 에는 다시 실행해도 된다: 없는 계정만 만들고
# 있는 계정의 비밀번호는 바꾸지 않는다.
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U postgres -d "$POSTGRES_DB" -v db="$POSTGRES_DB" \
  -v owner_pw="$APP_OWNER_PASSWORD" -v runtime_pw="$APP_RUNTIME_PASSWORD" \
  -v console_pw="$APP_CONSOLE_PASSWORD" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', name, password)
FROM (VALUES ('app_owner', :'owner_pw'), ('app_runtime', :'runtime_pw'), ('app_console', :'console_pw'))
  AS wanted (name, password)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name)
\gexec
GRANT CONNECT ON DATABASE :"db" TO app_owner, app_runtime, app_console;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO app_owner;
GRANT USAGE ON SCHEMA public TO app_runtime, app_console;
SQL
