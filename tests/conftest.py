"""시험용 임시 DB (로컬 Postgres 필요, 없으면 건너뛴다)."""

import uuid

import psycopg
import pytest

ADMIN_DSN = "postgres:///postgres?host=/tmp"


@pytest.fixture
def make_db():
    try:
        admin = psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("로컬 Postgres 없음")
    names = []

    def _make() -> str:
        name = f"idea_radar_test_{uuid.uuid4().hex[:8]}"
        admin.execute(f'CREATE DATABASE "{name}"')
        names.append(name)
        return f"postgres:///{name}?host=/tmp"

    yield _make
    for name in names:
        admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    admin.close()


@pytest.fixture
def temp_dsn(make_db):
    return make_db()
