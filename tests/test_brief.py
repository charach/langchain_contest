"""Claude 작업 지시서 (DESIGN §2 ③): 가짜 클라이언트로 요청 모양·검사·저장·비용·낡음을 본다 (네트워크 없음)."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import brief, budget, config, db
from test_analysis import FakeClient

OUT = {"product": "중소 제조사 반장에게 공정 영상 분석", "first_user": "반장이 휴대폰 영상을 올려 개선안을 본다",
       "scope_in": ["영상 업로드", "동작 구간 표시"], "scope_out": ["MES 연동"], "stack": "Python, FastAPI, PostgreSQL",
       "steps": [{"goal": "가짜 영상으로 도는 데모", "done_when": "반장 3명이 써 봄", "checks": ["H1"]},
                 {"goal": "실제 영상 분석", "done_when": "개선안 1건 채택", "checks": []}],
       "needs_from_me": ["현장 영상 10개"], "risks": ["가려진 손동작"], "estimate": "사이드로 약 3개월"}
MEMO = {"verdict": "조건부", "condition": "H1이 확인되면 해볼 만함, 아니면 접기", "run_id": 7,
        "hypotheses": [{"id": "H1", "status": "모름", "claim": "고객이 분명하다"},
                       {"id": "H5", "status": "지지", "claim": "내가 만들 수 있다"}],
        "next_experiments": [{"target_hypothesis": "H1", "method": "인터뷰", "detail": "반장 3명"}]}


@pytest.fixture
def conn(temp_dsn, monkeypatch):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO profile (id, data) VALUES (1, %s)",
                  (Jsonb({"skills": ["백엔드"], "how_i_build": ["Claude Code에게 시킨다", "약 3개월"]}),))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s), (2, 'manual', %s), (3, 'manual', %s)",
                  (Jsonb({"title": "동작 분석", "problem": "수작업 공정", "memo": MEMO}),
                   Jsonb({"title": "접기", "memo": {**MEMO, "verdict": "접기 권장"}}),
                   Jsonb({"title": "메모 없음"})))
        yield c


def test_write_saves_brief_with_cost_and_staleness(conn):
    s = config.load()
    fake = FakeClient(OUT)
    assert brief.due(conn, 10) == [1]
    out = brief.write(conn, s, 1, fake)
    p = fake.messages.calls[0]
    assert p["model"] == s["brief"]["model"] and p["output_config"]["format"]["type"] == "json_schema"
    user = p["messages"][0]["content"]
    assert "Claude Code에게 시킨다" in user and "H1 [모름]" in user and "수작업 공정" in user
    assert out["steps"][0]["checks"] == ["H1"] and out["memo_run_id"] == 7
    saved = conn.execute("SELECT data->'build_brief'->>'product' FROM ideas WHERE id = 1").fetchone()[0]
    assert saved == OUT["product"]
    assert conn.execute("SELECT count(*) FROM llm_calls WHERE kind = 'brief'").fetchone()[0] == 1
    assert brief.due(conn, 10) == []
    conn.execute("UPDATE ideas SET data = jsonb_set(data, '{memo,run_id}', '8') WHERE id = 1")   # 메모가 바뀜 → 낡음
    assert brief.due(conn, 10) == [1]


def test_write_rejects_unknown_hypothesis_and_fold(conn):
    s = config.load()
    bad = {**OUT, "steps": [{"goal": "g", "done_when": "d", "checks": ["H9"]}]}
    with pytest.raises(RuntimeError, match="H9"):
        brief.write(conn, s, 1, FakeClient(bad))
    assert "H9" in conn.execute("SELECT data->>'build_brief_error' FROM ideas WHERE id = 1").fetchone()[0]
    with pytest.raises(ValueError, match="접기"):
        brief.write(conn, s, 2, FakeClient(OUT))
    with pytest.raises(ValueError, match="메모가 없음"):
        brief.write(conn, s, 3, FakeClient(OUT))


def test_schema_is_strict():
    def objs(o):
        if isinstance(o, dict):
            if o.get("type") == "object" and "properties" in o:
                yield o
            for v in o.values():
                yield from objs(v)
        elif isinstance(o, list):
            for v in o:
                yield from objs(v)
    for o in objs(brief.SCHEMA):
        assert o["additionalProperties"] is False and set(o["required"]) == set(o["properties"])


def test_budget_blocks(conn):
    s = config.load()
    s["llm"]["weekly_budget_usd"] = 0
    with pytest.raises(budget.BudgetExceeded):
        brief.write(conn, s, 1, FakeClient(OUT))
