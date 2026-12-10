"""DB 연결과 마이그레이션.

마이그레이션은 migrations/NNNN_*.sql을 번호 순으로 한 번씩만 적용한다.
적용한 파일은 고치지 않는다 (내용이 바뀌면 오류로 멈춘다).
"""

from __future__ import annotations

import hashlib
from importlib import resources

import psycopg

MIGRATIONS_PACKAGE = "idea_radar.migrations"


def connect(dsn: str, **kwargs) -> psycopg.Connection:
    return psycopg.connect(dsn, **kwargs)


def _migration_files() -> list[tuple[str, str]]:
    files = [
        f for f in resources.files(MIGRATIONS_PACKAGE).iterdir()
        if f.name.endswith(".sql") and f.name[:4].isdigit()
    ]
    return [(f.name, f.read_text(encoding="utf-8")) for f in sorted(files, key=lambda f: f.name)]


def migrate(conn: psycopg.Connection) -> list[str]:
    """아직 적용하지 않은 마이그레이션을 적용하고, 적용한 파일 이름을 돌려준다."""
    with conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name       text PRIMARY KEY,
                sha256     text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
    applied = dict(conn.execute("SELECT name, sha256 FROM schema_migrations").fetchall())

    done: list[str] = []
    for name, sql in _migration_files():
        digest = hashlib.sha256(sql.encode()).hexdigest()
        if name in applied:
            if applied[name] != digest:
                raise RuntimeError(f"이미 적용한 마이그레이션이 바뀌었다: {name}. 새 번호의 파일로 바꿔야 한다.")
            continue
        with conn.transaction():
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)", (name, digest)
            )
        done.append(name)
    return done
