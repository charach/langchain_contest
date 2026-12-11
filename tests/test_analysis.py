"""아이디어 분석 (DESIGN §2 ②-1): 가짜 클라이언트로 요청 모양·검사·저장·비용·낡음을 본다 (네트워크 없음)."""

import json

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import analysis, budget, config, db, judge


class FakeMessages:
    def __init__(self, out):
        self.out = out
        self.calls: list[dict] = []

    def create(self, **params):
        self.calls.append(params)
        return {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": json.dumps(self.out)}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 2000, "output_tokens": 800, "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 6000}}


class FakeClient:
    def __init__(self, out):
        self.messages = FakeMessages(out)


OUT = {"similar": "Gilbreth[C1]는 영상으로 동작 분석을 한다. 없는 회사[C999]도 있다.",
       "strengths": "한국 중소 제조 현장은 비어 있다.", "recommend": "Other[C2]의 가격 모델을 빌려온다. Gilbreth[C1]도 본다."}


@pytest.fixture
def conn(temp_dsn, monkeypatch):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name, country) VALUES "
                  "(1, 'gilbreth', 'Gilbreth', 'us'), (2, 'other', 'Other|Co', 'jp'), (3, 'nolink', 'NoKept', 'de')")
        c.execute("INSERT INTO themes (id, name) VALUES (1, '제조 현장 AI 분석')")
        c.execute("UPDATE companies SET theme_id = 1 WHERE id = 1")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                  "(10, 's', 'funding_news', 'https://a.example/1', 'h1', 't1'), "
                  "(11, 's', 'funding_news', 'https://a.example/2', 'h2', 't2')")
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES "
                  "(10, 0, 1, 'kept', %s), (11, 0, 2, 'kept', %s), (11, 1, 3, 'discarded', %s)",
                  (Jsonb({"one_liner_ko": "영상으로 수작업 동작 분석", "category": "AI·데이터", "round": "seed"}),
                   Jsonb({"one_liner_ko": "공장 교육\n앱", "category": "교육"}),
                   Jsonb({"one_liner_ko": "버린 회사"})))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (5, 'manual', %s), (6, 'manual', %s)",
                  (Jsonb({"title": "휴대폰 영상 동작 분석", "problem": "현장 개선이 느리다"}), Jsonb({"title": "다른 아이디어"})))
        c.execute("INSERT INTO ideas (id, source, active, data) VALUES (7, 'agent', false, %s)",
                  (Jsonb({"title": "보관함"}),))
        yield c


def test_check_analysis_drops_unknown_ids():
    clean, res = judge.check_analysis(OUT, {1, 2})
    assert res.passed and "[C999]" not in clean["similar"] and "[C1]" in clean["similar"]
    assert res.warnings and "999" in res.warnings[0]
    _, bad = judge.check_analysis({**OUT, "strengths": " "}, {1, 2})
    assert not bad.passed


def test_analyze_stores_text_cost_and_staleness(conn):
    settings = config.load()
    client = FakeClient(OUT)
    out = analysis.analyze(conn, settings, 5, client)
    p = client.messages.calls[0]
    # 요청: 지시문 + 장부(캐시), 구조화 출력, 보존 회사만, 다른 활성 아이디어 제목
    assert p["model"] == settings["analysis"]["model"] and "_prompt_ver" not in p
    assert p["system"][1]["cache_control"] == {"type": "ephemeral"} and "cache_control" not in p["system"][0]
    ledger = p["system"][1]["text"]
    assert "C1 | Gilbreth | AI·데이터 | 제조 현장 AI 분석 | US | seed | 영상으로 수작업 동작 분석" in ledger
    assert "Other/Co" in ledger and "공장 교육 앱" in ledger and "NoKept" not in ledger
    user = p["messages"][0]["content"]
    assert "휴대폰 영상 동작 분석" in user and "다른 아이디어" in user and "보관함" not in user
    assert p["output_config"]["format"]["schema"]["required"] == ["similar", "strengths", "recommend"]
    # 저장·검사·비용
    assert out["companies"] == 2 and "[C999]" not in out["similar"] and out["warnings"]
    saved = conn.execute("SELECT data->'analysis' FROM ideas WHERE id = 5").fetchone()[0]
    assert saved["similar"] == out["similar"] and saved["fields_hash"] == analysis.fields_hash({"title": "휴대폰 영상 동작 분석", "problem": "현장 개선이 느리다"})
    cost = float(conn.execute("SELECT sum(cost_usd) FROM llm_calls WHERE kind = 'analysis' AND ref_id = 5").fetchone()[0])
    assert cost > 0 and abs(budget.spent_last_7_days(conn) - cost) < 1e-4       # 주간 예산에 든다
    # 낡음·대상
    assert analysis.due(conn, 10) == [6]                                          # 분석 없는 활성 아이디어만
    conn.execute("UPDATE ideas SET data = data || '{\"problem\": \"바뀜\"}' WHERE id = 5")
    assert analysis.is_stale(conn.execute("SELECT data FROM ideas WHERE id = 5").fetchone()[0])
    assert set(analysis.due(conn, 10)) == {5, 6}


def test_analyze_budget_and_failure(conn):
    settings = config.load()
    settings["llm"]["weekly_budget_usd"] = 0.01
    with pytest.raises(budget.BudgetExceeded):
        analysis.analyze(conn, settings, 5, FakeClient(OUT))
    settings["llm"]["weekly_budget_usd"] = 15
    with pytest.raises(RuntimeError):
        analysis.analyze(conn, settings, 5, FakeClient({**OUT, "recommend": ""}))
    err, cost = conn.execute("SELECT data->>'analysis_error', (SELECT count(*) FROM llm_calls) FROM ideas WHERE id = 5").fetchone()
    assert "recommend" in err and cost == 1                                       # 실패해도 비용은 남는다
    ok, failed = analysis.run_due(conn, settings, client=FakeClient(OUT), say=lambda *_: None)
    assert (ok, failed) == (2, 0)
    assert conn.execute("SELECT data ? 'analysis_error' FROM ideas WHERE id = 5").fetchone()[0] is False
