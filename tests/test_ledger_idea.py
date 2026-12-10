import psycopg
from psycopg.types.json import Jsonb

from idea_radar import db, ledger


def test_get_idea_with_source_card(temp_dsn):
    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'g', 'Gilbreth')")
        c.execute("INSERT INTO events (id, kind, company_id) VALUES (1, 'explore', 1)")
        c.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (3, 1, 'card', %s)",
                  (Jsonb({"output": {"insights": [{"kind": "옮기기"}], "novelty": {"kr_exists": "없음"}}}),))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'agent', %s)",
                  (Jsonb({"title": "t", "problem": "p", "from_run_id": 3}),))
        got = ledger.get_idea(c, 1)
        assert got["title"] == "t" and got["memo"] is None
        assert got["from_card"]["company"] == "Gilbreth" and got["from_card"]["insights"][0]["kind"] == "옮기기"
        assert "error" in ledger.get_idea(c, 99)
