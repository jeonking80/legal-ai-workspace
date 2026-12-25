#!/bin/bash
# 계정 분리: app_owner(마이그레이션·로컬 운영자 CLI) / app_runtime(API 서버).
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U postgres -d "$POSTGRES_DB" \
  -v owner_pw="$APP_OWNER_PASSWORD" -v runtime_pw="$APP_RUNTIME_PASSWORD" -v db="$POSTGRES_DB" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
CREATE ROLE app_owner LOGIN PASSWORD :'owner_pw';
CREATE ROLE app_runtime LOGIN PASSWORD :'runtime_pw';
GRANT CONNECT ON DATABASE :"db" TO app_owner, app_runtime;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO app_owner;
GRANT USAGE ON SCHEMA public TO app_runtime;
SQL
