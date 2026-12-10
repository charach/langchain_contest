"""마이그레이션 시험. 임시 DB를 만들고 지운다 (로컬 Postgres 필요)."""

import psycopg
import pytest

from idea_radar import db


def test_migrate_is_idempotent(temp_dsn):
    with psycopg.connect(temp_dsn) as conn:
        first = db.migrate(conn)
        assert first and first[0] == "0001_init.sql"
        assert db.migrate(conn) == []
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )}
    for t in ("sources", "items", "mentions", "companies", "llm_batches", "profile", "ideas",
              "events", "agent_runs", "agent_actions", "decisions", "prior_art_cache", "web_evidence"):
        assert t in tables


def test_changed_migration_is_refused(temp_dsn):
    with psycopg.connect(temp_dsn) as conn:
        db.migrate(conn)
        conn.execute("UPDATE schema_migrations SET sha256 = 'x' WHERE name = '0001_init.sql'")
        conn.commit()
        with pytest.raises(RuntimeError):
            db.migrate(conn)


def test_company_identity_rules(temp_dsn):
    with psycopg.connect(temp_dsn) as conn:
        db.migrate(conn)
        ins = "INSERT INTO companies (name_key, domain, display_name) VALUES (%s, %s, %s)"
        conn.execute(ins, ("acme", "acme.com", "Acme"))
        conn.execute(ins, ("acmehealth", None, "Acme Health"))
        conn.execute(ins, ("acme", None, "Acme"))  # 도메인 있는 같은 이름은 따로 둘 수 있다
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(ins, ("other", "acme.com", "Other"))
