"""감시 검색어 (DESIGN §2 ④, 2026-12-13 아이디어 본문 입력): 가짜 클라이언트로 요청 모양·정리·저장·낡음을 본다 (네트워크 없음)."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import config, db, events, watchterms
from fakeclient import FakeClient

OUT = {"customer": ["중소 제조사", "생산관리", "중소 제조사", "공"],
       "problem": ["손글씨 서식", "점검표", " 문서  인식 ", "제조사 현장 AI"]}   # 마지막은 고객 쪽 단어가 섞여 버린다


@pytest.fixture
def conn(temp_dsn, monkeypatch):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'a', 'A'), (2, 'b', 'B'), (3, 'c', 'C')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                  "(10, 's', 'funding_news', 'u1', 'h1', 't'), (11, 's', 'funding_news', 'u2', 'h2', 't'), "
                  "(12, 's', 'funding_news', 'u3', 'h3', 'handwritten checklist OCR')")
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES "
                  "(10, 0, 1, 'kept', %s), (11, 0, 2, 'kept', %s), (12, 0, 3, 'kept', %s)",
                  (Jsonb({"one_liner_ko": "공장의 손글씨 점검표를 읽어 데이터로 바꿔 준다", "keywords_ko": ["문서 인식"],
                          "target_customer_ko": "중소 제조사 생산관리 담당"}),
                   Jsonb({"one_liner_ko": "중소 제조사에 생산관리 교육을 제공한다"}),          # 고객 쪽만 맞음
                   Jsonb({"one_liner_ko": "병원 예약을 관리해 준다"})))                         # 기사 제목만 맞음
        c.execute("UPDATE companies SET first_seen_at = now()")
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s), (2, 'manual', %s)",
                  (Jsonb({"title": "손글씨 서식", "problem": "종이 점검표를 옮겨 적는다"}),
                   Jsonb({"note": ""})))
        yield c


def test_write_cleans_and_saves_then_match_uses_korean_fields_only(conn):
    s = config.load()
    fake = FakeClient(OUT)
    assert sorted(watchterms.due(conn, 10)) == [1, 2]
    out = watchterms.write(conn, s, 1, fake)
    p = fake.messages.calls[0]
    user = p["messages"][0]["content"]
    assert p["model"] == s["watch_terms"]["model"] and "공장의 손글씨 점검표" in user  # 장부 말투 예
    assert "종이 점검표를 옮겨 적는다" in user                                        # 입력은 아이디어 본문
    assert out["customer"] == ["중소 제조사", "생산관리"] and out["problem"] == ["손글씨 서식", "점검표", "문서 인식"]
    assert out["fields_hash"] and watchterms.due(conn, 10) == [2] and not watchterms.is_due(conn, 1)
    assert conn.execute("SELECT count(*) FROM llm_calls WHERE kind = 'watch_terms'").fetchone()[0] == 1
    assert events.match_watch(conn) == [(1, 1)]                  # 2는 고객 쪽만, 3은 기사 제목만 맞아 빠진다
    hits = conn.execute("SELECT data->'hits' FROM events WHERE company_id = 1").fetchone()[0]
    assert "점검표" in hits and "문서 인식" in hits
    assert events.match_watch(conn) == []
    conn.execute("UPDATE ideas SET data = data || '{\"problem\": \"바뀐 문제\"}'::jsonb WHERE id = 1")
    assert watchterms.is_due(conn, 1)                            # 본문이 바뀌면 낡는다


def test_write_needs_body_and_problem_terms(conn):
    s = config.load()
    with pytest.raises(ValueError, match="본문이 없음"):
        watchterms.write(conn, s, 2, FakeClient(OUT))
    with pytest.raises(RuntimeError, match="문제"):
        watchterms.write(conn, s, 1, FakeClient({"customer": ["제조"], "problem": ["", "x"]}))
    assert "문제" in conn.execute("SELECT data->>'watch_terms_error' FROM ideas WHERE id = 1").fetchone()[0]
