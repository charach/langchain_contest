import psycopg

from idea_radar import config, evals


def test_precision_recall():
    f = evals.precision_recall_for("explore")
    outs = [{"prediction": "card"}, {"prediction": "card"}, {"prediction": "silent"}, {"prediction": "silent"}]
    refs = [{"label": "card"}, {"label": "silent"}, {"label": "card"}, {"label": "silent"}]
    assert {d["key"]: d["score"] for d in f(outs, refs)} == {"precision": 0.5, "recall": 0.5}


def test_eval_db_is_a_copy(temp_dsn, monkeypatch):
    monkeypatch.delenv("IDEA_RADAR_DSN", raising=False)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        c.execute("CREATE TABLE t (x int)")
        c.execute("INSERT INTO t VALUES (7)")
    s = config.load()
    s = type(s)(raw={**s.raw, "db": {**s.raw["db"], "dsn": temp_dsn}}, secrets={})
    with evals.eval_settings(s) as es:
        assert es.dsn != temp_dsn
        with psycopg.connect(es.dsn) as c:
            assert c.execute("SELECT x FROM t").fetchone()[0] == 7
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    admin = make_conninfo(**{**conninfo_to_dict(temp_dsn), "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{conninfo_to_dict(es.dsn)["dbname"]}"')


def test_scrub_history_only_in_eval_copy(temp_dsn, monkeypatch):
    """라벨 회사의 예전 탐색(카드로 강제한 것 포함)을 평가 사본에서만 지운다 (2026-12-16). 다른 회사 기록은 남긴다."""
    import pytest
    from psycopg.types.json import Jsonb

    from idea_radar import db, ledger
    monkeypatch.delenv("IDEA_RADAR_DSN", raising=False)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name, data) VALUES (1, 'a', 'A', %s), (2, 'b', 'B', '{}')",
                  (Jsonb({"techcheck": {"verdict": "가능"}}),))
        c.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                  "(2, 'techcheck', 1, 'done'), (3, 'explore', 2, 'done')")
        c.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (1, 1, 'card', %s), (2, 2, 'memo', '{}'), "
                  "(3, 3, 'silent', '{}')", (Jsonb({"output": {"reason": "정답"}}),))
        c.execute("INSERT INTO agent_actions (run_id, kind, status, thread_id) VALUES (1, 'card', 'approved', 't')")
        c.execute("INSERT INTO web_evidence (run_id, url) VALUES (2, 'https://x')")
        c.execute("INSERT INTO decisions (target, target_id, kind) VALUES ('card', 1, 'bookmark')")
    with pytest.raises(ValueError):
        evals.scrub_history(temp_dsn, [1])                      # 원본에는 쓰지 않는다
    s = config.load()
    s = type(s)(raw={**s.raw, "db": {**s.raw["db"], "dsn": temp_dsn}}, secrets={})
    with evals.eval_settings(s) as es:
        assert evals.scrub_history(es.dsn, [1]) == 2
        with psycopg.connect(es.dsn) as c:
            hist = ledger.get_history(c)
            assert [r["company_id"] for r in hist["explore_runs"]] == [2] and hist["my_reactions"] == []
            assert c.execute("SELECT data ? 'techcheck' FROM companies WHERE id = 1").fetchone()[0] is False
    with psycopg.connect(temp_dsn) as c:                       # 원본은 그대로
        assert c.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == 3
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    admin = make_conninfo(**{**conninfo_to_dict(temp_dsn), "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{conninfo_to_dict(es.dsn)["dbname"]}"')
