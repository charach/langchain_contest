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
