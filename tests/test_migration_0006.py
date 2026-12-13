"""0006: 옛 시장 검증 메모·분석을 legacy로 옮기고, 옛 메모가 있던 활성 아이디어를 기술 조사 대기에 다시 넣는다."""

from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from idea_radar import db

import idea_radar

SQL_FILE = Path(idea_radar.__file__).parent / "migrations" / "0006_feasibility.sql"


def _sql() -> str:
    return SQL_FILE.read_text()


def test_moves_old_memo_and_requeues(temp_dsn):
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        old = {"title": "옛것", "memo": {"verdict": "조건부", "hypotheses": []}, "build_brief": {"product": "p"},
               "analysis": {"similar": "s"}, "memo_updates": [{"x": 1}], "watch_terms": {"problem": ["a"]}}
        new = {"title": "새것", "memo": {"action": "조사", "core_tech": []}, "build_brief": {"product": "q"},
               "watch_terms": {"problem": ["b"], "fields_hash": "h"}}
        c.execute("INSERT INTO ideas (id, source, active, data) VALUES (1, 'manual', true, %s), "
                  "(2, 'manual', true, %s), (3, 'manual', false, %s), (4, 'manual', true, %s)",
                  (Jsonb(old), Jsonb(new), Jsonb(old), Jsonb(old)))
        # 4번은 이미 조사 대기가 있다
        c.execute("INSERT INTO events (kind, idea_id, status) VALUES ('validate', 4, 'pending')")
        c.execute(_sql())

        d1 = c.execute("SELECT data FROM ideas WHERE id = 1").fetchone()[0]
        assert set(d1) == {"title", "legacy"}
        assert d1["legacy"]["memo"] == old["memo"] and d1["legacy"]["build_brief"] == old["build_brief"]
        assert d1["legacy"]["analysis"] == old["analysis"] and d1["legacy"]["watch_terms"] == old["watch_terms"]
        assert d1["legacy"]["moved_by"] == "0006_feasibility"

        d2 = c.execute("SELECT data FROM ideas WHERE id = 2").fetchone()[0]
        assert d2 == new                                    # 새 형식은 그대로

        q = "SELECT idea_id, count(*) FROM events WHERE kind = 'validate' AND status = 'pending' GROUP BY 1 ORDER BY 1"
        assert c.execute(q).fetchall() == [(1, 1), (4, 1)]  # 보관(3)은 다시 넣지 않고, 4는 겹쳐 넣지 않는다

        c.execute(_sql())                                   # 다시 돌려도 바뀌지 않는다
        assert c.execute("SELECT data FROM ideas WHERE id = 1").fetchone()[0]["legacy"]["memo"] == old["memo"]
        assert c.execute(q).fetchall() == [(1, 1), (4, 1)]
