"""테스트용 임시 PostgreSQL. TEST_ADMIN_DATABASE_URL 이 있으면 그 서버에 임시 DB 를 만든다."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_CANDIDATES = [Path("/usr/lib/postgresql/16/bin"), Path("/opt/homebrew/opt/postgresql@16/bin")]


def _bin_dir() -> Path:
    for path in _CANDIDATES:
        if (path / "initdb").exists():
            return path
    found = shutil.which("initdb")
    if found:
        return Path(found).resolve().parent
    raise RuntimeError(
        "PostgreSQL 16 이 필요합니다. docker compose up -d db 후 "
        "TEST_ADMIN_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres 를 "
        "설정하거나 로컬에 PostgreSQL 16 을 설치하세요."
    )


@contextmanager
def admin_url() -> Iterator[str]:
    if url := os.environ.get("TEST_ADMIN_DATABASE_URL"):
        yield url
        return
    bin_dir = _bin_dir()
    # initdb 는 root 로 실행할 수 없다.
    prefix = ["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []
    base = Path(tempfile.mkdtemp(prefix="legalai-pg-"))
    if prefix:
        shutil.chown(base, "postgres", "postgres")
    data = base / "data"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def run(*args: str) -> None:
        subprocess.run([*prefix, *args], check=True, capture_output=True, cwd="/")

    run(str(bin_dir / "initdb"), "-D", str(data), "-U", "postgres", "-A", "trust", "-E", "UTF8")
    opts = f"-p {port} -c listen_addresses=127.0.0.1 -k {base} -c fsync=off"
    pg_ctl = str(bin_dir / "pg_ctl")
    run(pg_ctl, "-D", str(data), "-o", opts, "-l", str(base / "log"), "-w", "start")
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        run(pg_ctl, "-D", str(data), "-m", "immediate", "stop")
        shutil.rmtree(base, ignore_errors=True)
