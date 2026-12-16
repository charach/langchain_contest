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


def test_get_company_shows_long_feed_summary_as_body(temp_dsn):
    """피드 요약에 전문이 든 기사(Wamda 등, 본문을 따로 받지 않음)는 요약을 본문 발췌로 보인다 (2026-12-16)."""
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'a', 'A')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, summary, data) VALUES "
                  "(1, 'wamda', 'funding_news', 'https://x/1', 'h1', 't', %s, '{}'), "
                  "(2, 's', 'funding_news', 'https://x/2', 'h2', 't', '짧은 요약', %s)",
                  ("전문 " * 1000, Jsonb({"body": "따로 받은 본문"})))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision) VALUES (1, 0, 1, 'kept'), (2, 0, 1, 'kept')")
        arts = {a["item_id"]: a for a in ledger.get_company(c, 1)["articles"]}
    assert len(arts[1]["body_excerpt"]) == ledger.BODY_CHARS and len(arts[1]["summary"]) == ledger.SUMMARY_CHARS
    assert arts[2]["body_excerpt"] == "따로 받은 본문"
