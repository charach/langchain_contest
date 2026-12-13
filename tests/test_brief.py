"""Claude 작업 지시서 (DESIGN §2 ③, 2026-12-13 기술 메모 입력): 가짜 클라이언트로 요청 모양·검사·저장·비용·낡음을 본다 (네트워크 없음)."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import brief, budget, config, db
from fakeclient import FakeClient

OUT = {"product": "중소 제조사 반장에게 공정 영상 분석", "first_user": "반장이 휴대폰 영상을 올려 개선안을 본다",
       "scope_in": ["영상 업로드", "동작 구간 표시"], "scope_out": ["MES 연동"],
       "stack": "Python, FastAPI, PostgreSQL, MediaPipe Hands",
       "steps": [{"goal": "표본 영상 20개로 손동작 구간 정확도 재기", "done_when": "구간 F1을 잼", "checks": ["H8"]},
                 {"goal": "실제 영상 분석", "done_when": "개선안 1건 채택", "checks": []}],
       "needs_from_me": ["현장 영상 10개"], "risks": ["가려진 손동작"], "estimate": "사이드로 약 3개월"}
MEMO = {"action": "조사", "run_id": 7,
        "core_tech": [{"element": "손동작 구간 나누기", "state": "공개 데이터셋 F1 0.8", "evidence": [
            {"kind": "paper", "ref_id": "W1", "quote": "q"}]}],
        "reuse": [{"name": "MediaPipe Hands", "kind": "오픈소스", "url": "", "use_for": "손 관절 추출", "note": ""}],
        "unit_cost": {"unit": "영상 1분", "usd_low": 0.01, "usd_high": 0.03, "calc": "프레임 60장 × 장당 단가"},
        "hardest": {"part": "가림 조건의 구간 나누기", "why": "현장 수치 없음", "data_needed": "라인 영상 20시간"},
        "scope_3m": {"core_feasible": True, "in_scope": ["구간 표시"], "out_of_scope": ["MES 연동"], "why": "공개 모델 조립"},
        "hypotheses": [{"id": "H5", "status": "지지", "claim": "내가 만들 수 있다"},
                       {"id": "H8", "status": "모름", "claim": "성숙했다"}]}
SKIP = {"action": "건너뜀", "skip_reason": "흔한 집계 보고서", "run_id": 9}


@pytest.fixture
def conn(temp_dsn, monkeypatch):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO profile (id, data) VALUES (1, %s)",
                  (Jsonb({"skills": ["백엔드"], "how_i_build": ["Claude Code에게 시킨다", "약 3개월"]}),))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s), (2, 'manual', %s), (3, 'manual', %s)",
                  (Jsonb({"title": "동작 분석", "problem": "수작업 공정", "memo": MEMO}),
                   Jsonb({"title": "3개월 어려움", "memo": {**MEMO, "scope_3m": {**MEMO["scope_3m"], "core_feasible": False}}}),
                   Jsonb({"title": "메모 없음"})))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (4, 'manual', %s), (5, 'manual', %s)",
                  (Jsonb({"title": "ROI 리포트", "problem": "AI 도입 효과를 모른다", "memo": SKIP}),
                   Jsonb({"title": "예전 시장 메모", "legacy": {"memo": {"verdict": "조건부"}}})))
        yield c


def test_write_saves_brief_with_cost_and_staleness(conn):
    s = config.load()
    fake = FakeClient(OUT)
    assert sorted(brief.due(conn, 10)) == [1, 4]       # 3개월 어려움·메모 없음·예전 메모만 있는 것은 빠진다
    out = brief.write(conn, s, 1, fake)
    p = fake.messages.calls[0]
    assert p["model"] == s["brief"]["model"] and p["output_config"]["format"]["type"] == "json_schema"
    user = p["messages"][0]["content"]
    assert "Claude Code에게 시킨다" in user and "H8 [모름]" in user and "수작업 공정" in user
    assert "가장 어려운 부분: 가림 조건의 구간 나누기" in user and "MediaPipe Hands" in user and "paper:W1" in user
    assert out["steps"][0]["checks"] == ["H8"] and out["memo_run_id"] == 7
    saved = conn.execute("SELECT data->'build_brief'->>'product' FROM ideas WHERE id = 1").fetchone()[0]
    assert saved == OUT["product"]
    assert conn.execute("SELECT count(*) FROM llm_calls WHERE kind = 'brief'").fetchone()[0] == 1
    assert brief.due(conn, 10) == [4]
    conn.execute("UPDATE ideas SET data = jsonb_set(data, '{memo,run_id}', '8') WHERE id = 1")   # 메모가 바뀜 → 낡음
    assert 1 in brief.due(conn, 10)


def test_skipped_idea_brief_uses_body_only(conn):
    fake = FakeClient({**OUT, "stack": "Python, FastAPI", "steps": [{"goal": "g", "done_when": "d", "checks": []}]})
    brief.write(conn, config.load(), 4, fake)
    user = fake.messages.calls[0]["messages"][0]["content"]
    assert "기술 조사 건너뜀" in user and "흔한 집계 보고서" in user and "AI 도입 효과를 모른다" in user


def test_write_rejects_unknown_hypothesis_and_fold(conn):
    s = config.load()
    bad = {**OUT, "steps": [{"goal": "g", "done_when": "d", "checks": ["H9"]}]}
    with pytest.raises(RuntimeError, match="H9"):
        brief.write(conn, s, 1, FakeClient(bad))
    assert "H9" in conn.execute("SELECT data->>'build_brief_error' FROM ideas WHERE id = 1").fetchone()[0]
    no_reuse = {**OUT, "stack": "Python", "steps": [{"goal": "g", "done_when": "d", "checks": []}]}
    with pytest.raises(RuntimeError, match="가져다 쓸 것"):
        brief.write(conn, s, 1, FakeClient(no_reuse))
    with pytest.raises(RuntimeError, match="risks"):
        brief.write(conn, s, 1, FakeClient({**OUT, "risks": []}))
    with pytest.raises(ValueError, match="3개월"):
        brief.write(conn, s, 2, FakeClient(OUT))
    with pytest.raises(ValueError, match="메모가 없음"):
        brief.write(conn, s, 3, FakeClient(OUT))
    with pytest.raises(ValueError, match="메모가 없음"):
        brief.write(conn, s, 5, FakeClient(OUT))


def test_grade_decides_brief_and_goes_into_input(conn):
    """기간 등급 메모 (2026-12-13): 3개월 이하만 지시서를 쓰고, 입력에 등급과 먼저 만들 범위가 들어간다."""
    graded = {**MEMO, "run_id": 11, "scope_3m": {"in_scope": ["구간 표시"], "out_of_scope": ["MES 연동"]},
              "period": {"grade": "3개월", "driver": "정확도 검증", "why": "현장 영상으로 정확도를 재야 함"}}
    long = {**graded, "run_id": 12, "period": {**graded["period"], "grade": "6개월 이상"}}
    long_skip = {**SKIP, "run_id": 13, "period": {"grade": "혼자서는 어려움", "driver": "하드웨어·연동", "why": "w"}}
    conn.execute("INSERT INTO ideas (id, source, data) VALUES (6, 'manual', %s), (7, 'manual', %s), (8, 'manual', %s)",
                 (Jsonb({"title": "등급 3개월", "memo": graded}), Jsonb({"title": "등급 6개월 이상", "memo": long}),
                  Jsonb({"title": "건너뜀인데 긺", "memo": long_skip})))
    assert sorted(brief.due(conn, 10)) == [1, 4, 6]
    assert brief.writable(graded) and not brief.writable(long) and not brief.writable(long_skip)
    with pytest.raises(ValueError, match="6개월 이상"):
        brief.write(conn, config.load(), 7, FakeClient(OUT))
    fake = FakeClient(OUT)
    brief.write(conn, config.load(), 6, fake)
    user = fake.messages.calls[0]["messages"][0]["content"]
    assert "기간 등급 (핵심 기능 기준" in user and "3개월 — 기간을 좌우하는 것: 정확도 검증" in user
    assert "먼저 만들 것: 구간 표시" in user and "3개월 범위: 핵심" not in user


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
