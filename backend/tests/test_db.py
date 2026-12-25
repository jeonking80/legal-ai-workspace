import os
import subprocess
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.conftest import BACKEND


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_logs SET event_type='x'",
        "DELETE FROM audit_logs",
        "TRUNCATE audit_logs",
        "UPDATE token_usage_ledger SET input_tokens=0",
        "DELETE FROM token_usage_ledger",
        "UPDATE budget_policies SET max_tokens=999999999",
        "UPDATE budget_policies SET calibration_status='calibrated'",
        "DELETE FROM budget_policies",
    ],
)
async def test_runtime_account_cannot_tamper(runtime, sql: str) -> None:
    async with runtime.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied|must be owner"):
            await conn.execute(text(sql))


def test_models_match_migrations(db_urls) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=BACKEND,
        env={**os.environ, "OWNER_DATABASE_URL": db_urls["owner"]},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
