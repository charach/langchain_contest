"""취향 정리 (DESIGN §2 ⑥): 가짜 클라이언트와 메모리 Store로 이유 모으기·검사·메모 쓰기·대기를 본다 (네트워크 없음)."""

import psycopg
import pytest
from langgraph.store.memory import InMemoryStore
from psycopg.types.json import Jsonb

from idea_radar import config, db, judge, ledger, prefs
from fakeclient import FakeClient


@pytest.fixture
def conn(temp_dsn, monkeypatch):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'a', 'RoboArm'), (2, 'b', 'FabBot')")
        c.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), (2, 'explore', 2, 'done')")
        c.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (1, 1, 'card', %s), (2, 2, 'card', %s)",
                  (Jsonb({"output": {"card_kind": "사업"}}), Jsonb({"output": {"card_kind": "혁신"}})))
        c.execute("INSERT INTO ideas (id, source, active, data) VALUES (5, 'manual', false, %s)",
                  (Jsonb({"title": "공장 로봇 대여", "problem": "설치가 어렵다"}),))
        c.execute("INSERT INTO decisions (id, target, target_id, kind, data) VALUES "
                  "(1, 'card', 1, 'skip', %s), (2, 'card', 2, 'skip', %s), (3, 'idea', 5, 'skip', %s), "
                  "(4, 'card', 1, 'known', %s)",
                  (Jsonb({"note": "하드웨어  설치가 필요함"}), Jsonb({"note": ""}), Jsonb({"note": "현장 설치 하드웨어라 혼자 못 함"}),
                   Jsonb({"note": "이미 앎은 취향이 아니다"})))
        c.execute("UPDATE decisions SET created_at = now() + interval '1 minute' WHERE id = 3")
        yield c


def _settings(auto=True):
    s = config.load()
    s["agent"]["auto_approve"] = auto
    return s


OUT = {"rules": [
    {"rule": "현장 설치 하드웨어가 필요한 아이템은 카드로 내지 않는다.", "evidence": ["D1", "D3"]},
    {"rule": "근거가 하나뿐인 규칙", "evidence": ["D1", "D1"]},
    {"rule": "없는 근거", "evidence": ["D1", "D99"]},
]}


def test_reasons_only_with_notes(conn):
    rs = prefs.reasons(conn)
    assert [r["id"] for r in rs] == ["D3", "D1"]               # 이유 없는 넘기기·이미 앎은 빠진다
    assert rs[1]["note"] == "하드웨어 설치가 필요함" and "RoboArm (사업 카드)" in rs[1]["target"]
    assert "공장 로봇 대여" in rs[0]["target"] and rs[0]["kind"] == "아이디어 보관"
    hist = ledger.get_history(conn)
    names = {(r["target"], r["name"]) for r in hist["my_reactions"]}
    assert ("card", "RoboArm") in names and ("idea", "공장 로봇 대여") in names


def test_run_adds_checked_rules_and_marks_seen(conn):
    s, store, fake = _settings(), InMemoryStore(), FakeClient(OUT)
    out = prefs.run(conn, s, store, fake)
    p = fake.messages.calls[0]
    assert p["model"] == s["prefs"]["model"] and "D1 [카드 넘김]" in p["messages"][0]["content"]
    assert out["added"] == ["- 현장 설치 하드웨어가 필요한 아이템은 카드로 내지 않는다 (근거: D1, D3)"]
    assert len(out["dropped"]) == 1                            # 셋째 규칙은 max_rules(2)에서 잘린다
    mem = prefs.read_memory(store, s["agent"]["user_id"])
    assert mem.startswith(prefs.MEMORY_TITLE) and out["added"][0] in mem
    item = store.get(("users", s["agent"]["user_id"], "memories"), "/preferences.md")
    assert {"content", "encoding", "created_at", "modified_at"} <= set(item.value)   # deepagents 파일 형식
    assert conn.execute("SELECT count(*) FROM llm_calls WHERE kind = 'prefs'").fetchone()[0] == 1
    assert prefs.unseen_count(conn) == 0
    assert "skipped" in prefs.run(conn, s, store, FakeClient(OUT))                   # 새 이유가 없으면 안 돈다
    assert prefs.last_run(conn)["added"] == out["added"]


def test_same_rule_not_added_twice_and_manual_mode_waits(conn):
    s, store = _settings(auto=False), InMemoryStore()
    out = prefs.run(conn, s, store, FakeClient(OUT))
    assert out["added"] == [] and len(out["pending"]) == 1
    assert prefs.read_memory(store, s["agent"]["user_id"]) == ""
    [pend] = prefs.pending(store, s["agent"]["user_id"])
    line = prefs.decide_pending(store, s["agent"]["user_id"], pend["key"], approve=True)
    assert line in prefs.read_memory(store, s["agent"]["user_id"]) and prefs.pending(store, s["agent"]["user_id"]) == []
    kept, dropped = judge.check_prefs(OUT["rules"][:1], {"D1", "D3"}, prefs.read_memory(store, s["agent"]["user_id"]))
    assert kept == [] and "이미 메모에" in dropped[0]


def test_failed_reply_keeps_reasons_unseen(conn):
    s, store = _settings(), InMemoryStore()
    bad = FakeClient({"rules": [{"rule": "x"}]})     # evidence 없음 → 스키마 검증 실패
    with pytest.raises(Exception):
        prefs.run(conn, s, store, bad)
    assert prefs.unseen_count(conn) == 2


def test_check_prefs_line_rules():
    kept, dropped = judge.check_prefs([OUT["rules"][2]], {"D1", "D3"}, "")
    assert kept == [] and "D99" in dropped[0]
    kept, dropped = judge.check_prefs([{"rule": "링크 https://x.example 는 안 된다", "evidence": ["D1", "D2"]},
                                       {"rule": "가" * 190, "evidence": ["D1", "D2"]}], {"D1", "D2"}, "")
    assert kept == [] and len(dropped) == 2


def test_history_clips_explore_reason(conn):
    """탐색 사유는 앞 200자만 준다 (2026-12-14: 40건 전문이 탐색 입력의 절반이었다)."""
    eid = conn.execute("INSERT INTO events (id, kind, status) VALUES (900, 'explore', 'done') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (9000, %s, 'silent', %s)",
                 (eid, Jsonb({"output": {"reason": "흔한 중개 앱이다. " + "가" * 500}})))
    r = next(x for x in ledger.get_history(conn)["explore_runs"] if x["run_id"] == 9000)
    assert len(r["reason"]) == ledger.HISTORY_REASON_CHARS and r["reason"].startswith("흔한 중개 앱이다.")
