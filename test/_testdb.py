"""실제 Postgres 를 쓰는 테스트의 접속 URL.

`TEST_DATABASE_URL` 이 없으면 테스트를 건너뛴다 — 예전처럼 dev docker-compose DB(localhost:5437)로
떨어지면 테스트가 그 DB 의 행을 지운다. 버리는 DB 를 띄워 head 까지 마이그레이션한 뒤 지정한다:

    TEST_DATABASE_URL=postgresql+asyncpg://user:pw@127.0.0.1:PORT/db pytest -q
"""
import os

import pytest


def require_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL 미설정 — 실제 DB 를 쓰는 테스트를 건너뛴다")
    return url
