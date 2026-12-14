"""회사 기술 조사 (DESIGN §2 ③-1, 2026-12-13): 출력 스키마, judge 검사, 이벤트 넣기·순서, 재생 비용 추정 (모델 호출 없음)."""

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

from idea_radar import config, db, events, judge, replay
from idea_radar.schemas import TechcheckOutput

BODY = "Larridin measures AI spend and outcomes for enterprise finance teams."
FIELDS = ["claim", "claim_evidence", "elements", "verdict", "undecided", "why", "hardest", "unverified"]


def _tc(**over):
    base = {"claim": "AI 지출과 성과를 함께 잰다",
            "claim_evidence": [{"kind": "ledger", "ref_id": "10", "quote": "measures AI spend and outcomes"}],
            "elements": [{"element": "비용 모으기", "state": "공개 API로 모을 수 있다",
                          "evidence": [{"kind": "ledger", "ref_id": "11", "quote": "billing API for AI spend"}]}],
            "verdict": "가능", "undecided": "해당 없음", "why": "공개 API로 된다", "hardest": "성과와 비용 잇기",
            "unverified": []}
    return TechcheckOutput.model_validate({**base, **over})


def test_schema_small_and_all_required():
    s = TechcheckOutput.model_json_schema()
    assert list(s["properties"]) == FIELDS                    # 판정이 이유보다 앞
    assert set(s["required"]) == set(FIELDS)                  # 선택 칸 없음
    assert s["properties"]["verdict"]["enum"] == ["가능", "과장 가능성", "판단 불가", "건너뜀"]
    assert s["properties"]["undecided"]["enum"] == ["주장 모호", "근거 부족", "해당 없음"]   # 2026-12-14
    assert {"Evidence", "TechElement"} <= set(s["$defs"])     # 기술 메모의 모양을 그대로 쓴다


@pytest.fixture
def conn(temp_dsn):
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'larridin', 'Larridin'), "
                  "(2, 'other', 'Other'), (3, 'third', 'Third')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, data) VALUES "
                  "(10, 'bridge', 'funding_news', 'u1', 'h1', 'Larridin raises', %s), "
                  "(11, 'bridge', 'funding_news', 'u2', 'h2', 'Other raises', %s)",
                  (Jsonb({"body": BODY}), Jsonb({"body": "Other offers a billing API for AI spend."})))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision) VALUES (10, 0, 1, 'kept'), "
                  "(11, 0, 2, 'kept')")
        yield c


def test_judge_passes_and_catches(conn):
    assert judge.judge_techcheck(conn, _tc(), 1, None).passed
    # 주장 인용이 다른 회사 기사(11)에서 왔다
    r = judge.judge_techcheck(conn, _tc(claim_evidence=[{"kind": "ledger", "ref_id": "11",
                                                          "quote": "billing API for AI spend"}]), 1, None)
    assert not r.passed and "이 회사 기사가 아님" in r.summary()
    # 원문에 없는 주장 인용, 웹을 주장 근거로
    assert "원문에 없음" in judge.judge_techcheck(conn, _tc(claim_evidence=[
        {"kind": "ledger", "ref_id": "10", "quote": "the first fully autonomous"}]), 1, None).summary()
    assert "kind=ledger" in judge.judge_techcheck(conn, _tc(claim_evidence=[
        {"kind": "web", "ref_id": "https://x.example", "quote": "measures AI spend"}]), 1, None).summary()
    # 가능·과장 가능성인데 요소 근거가 없다 → 실패, 판단 불가면 통과
    bare = [{"element": "비용 모으기", "state": "모름", "evidence": []}]
    assert "근거가 하나도 없음" in judge.judge_techcheck(conn, _tc(elements=bare, verdict="과장 가능성"), 1, None).summary()
    assert judge.judge_techcheck(conn, _tc(elements=bare, verdict="판단 불가", undecided="근거 부족"), 1, None).passed
    # 빈 칸
    r = judge.judge_techcheck(conn, _tc(why=" ", hardest="", claim="", claim_evidence=[], elements=[]), 1, None)
    for msg in ("판정 이유", "hardest", "claim", "claim_evidence", "elements"):
        assert msg in r.summary(), msg
    # 웹 근거는 이 실행의 검색 결과에 있어야 한다
    web = [{"element": "e", "state": "s", "evidence": [{"kind": "web", "ref_id": "https://nowhere.example", "quote": "q"}]}]
    assert "웹 검색 결과에" in judge.judge_techcheck(conn, _tc(elements=web), 1, 999).summary()


def test_judge_undecided_kind(conn):
    """판단 불가면 종류(주장 모호·근거 부족)가 있어야 하고, 다른 판정이면 해당 없음이어야 한다 (2026-12-14)."""
    assert judge.judge_techcheck(conn, _tc(verdict="판단 불가", undecided="주장 모호"), 1, None).passed
    assert "주장 모호·근거 부족" in judge.judge_techcheck(conn, _tc(verdict="판단 불가"), 1, None).summary()
    assert "해당 없음이 아님" in judge.judge_techcheck(conn, _tc(undecided="근거 부족"), 1, None).summary()
    skip = dict(claim="중개 앱", claim_evidence=[], elements=[], verdict="건너뜀", hardest="", why="흔한 앱")
    assert "해당 없음이 아님" in judge.judge_techcheck(conn, _tc(**skip, undecided="주장 모호"), 1, None).summary()


def test_judge_skip_needs_only_reason(conn):
    skip = dict(claim="중개 앱", claim_evidence=[], elements=[], verdict="건너뜀", hardest="", unverified=[])
    assert judge.judge_techcheck(conn, _tc(**skip, why="흔한 중개 웹 앱"), 1, None).passed
    assert "건너뛴 이유" in judge.judge_techcheck(conn, _tc(**skip, why=""), 1, None).summary()
    assert judge.techcheck_verdict({"verdict": "과장 가능성"}) == "과장 가능성"
    assert judge.techcheck_verdict({"verdict": "3개월"}) is None and judge.techcheck_verdict(None) is None


def test_queue_techcheck_once_per_card_company(conn):
    conn.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                 "(2, 'explore', 2, 'done'), (3, 'explore', 3, 'done')")
    conn.execute("INSERT INTO agent_runs (id, event_id, action) VALUES (1, 1, 'card'), (2, 2, 'silent'), (3, 3, 'card')")
    conn.execute("SELECT setval('events_id_seq', 10)")
    conn.execute("INSERT INTO mentions (item_id, idx, company_id, decision) VALUES (10, 1, 3, 'kept')")
    assert events.queue_techcheck(conn, 3) == [3]            # 탐색이 카드를 낼 때: 그 회사만
    assert events.queue_techcheck(conn) == [1]               # 채우기: 카드 있고 조사 없는 회사 (침묵한 2는 빼고)
    assert events.queue_techcheck(conn) == []                # 다시 돌려도 같다
    conn.execute("UPDATE events SET status = 'failed' WHERE kind = 'techcheck' AND company_id = 1")
    assert events.queue_techcheck(conn) == []                # 실패도 다시 넣지 않는다 (retry-failed로)
    assert events.retry_failed(conn) and conn.execute(
        "SELECT status FROM events WHERE kind = 'techcheck' AND company_id = 1").fetchone()[0] == "pending"


def test_queue_and_run_skip_company_without_kept_article(conn):
    """남은 기사(kept 언급)가 없는 회사는 넣지 않고, 대기 중에 기사가 빠지면 LLM 없이 취소한다 (2026-12-14, Nebuly)."""
    conn.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                 "(2, 'explore', 2, 'done'), (3, 'explore', 3, 'done')")
    conn.execute("INSERT INTO agent_runs (id, event_id, action) VALUES (1, 1, 'card'), (2, 2, 'card'), (3, 3, 'card')")
    conn.execute("SELECT setval('events_id_seq', 10)")
    assert events.queue_techcheck(conn, 3) == []             # 회사 3은 언급이 아예 없다
    assert events.queue_techcheck(conn, 2) == [2]            # 기사가 있을 때 들어간 이벤트
    conn.execute("UPDATE mentions SET decision = 'discarded' WHERE company_id = 2")   # 그 뒤 규칙 재적용으로 폐기
    assert events.queue_techcheck(conn) == [1]
    calls = []

    class Stub:
        def start_techcheck(self, cid, event_id=None):
            calls.append(cid)

    st = events.run_pending(Stub(), conn, limit=1, kinds=("techcheck",))
    assert calls == [1] and len(st.done) == 1 and len(st.cancelled) == 1   # 취소는 상한(1)에 세지 않는다
    status, note = conn.execute("SELECT status, data->>'cancelled' FROM events WHERE kind = 'techcheck' AND company_id = 2"
                                ).fetchone()
    assert status == "done" and "남은 기사 없음" in note
    assert not conn.execute("SELECT 1 FROM agent_runs r JOIN events e ON e.id = r.event_id "
                            "WHERE e.kind = 'techcheck'").fetchone()


def test_run_pending_puts_techcheck_last(conn):
    conn.execute("INSERT INTO ideas (id, source) VALUES (5, 'manual')")
    conn.execute("INSERT INTO events (kind, company_id, idea_id, created_at) VALUES "
                 "('techcheck', 1, NULL, now() - interval '2 hours'), ('validate', NULL, 5, now() - interval '1 hour'), "
                 "('explore', 2, NULL, now())")
    calls = []

    class Stub:
        def start_explore(self, cid, event_id=None):
            calls.append(("explore", cid))

        def start_validate(self, iid, event_id=None):
            calls.append(("validate", iid))

        def start_techcheck(self, cid, event_id=None):
            calls.append(("techcheck", cid))

    st = events.run_pending(Stub(), conn, kinds=("explore", "validate", "techcheck"))
    assert calls == [("validate", 5), ("explore", 2), ("techcheck", 1)] and len(st.done) == 3


def test_scenario_runs_techcheck_after_first_card_and_estimates_it():
    steps = yaml.safe_load(replay.SCENARIO.read_text(encoding="utf-8"))["steps"]
    names = [next(iter(s)) for s in steps]
    first = names.index("explore")
    assert steps[first]["explore"]["company_id"] == 232     # Syn2core
    tc = next(i for i, s in enumerate(steps) if "run-events" in s and s["run-events"].get("kinds") == ["techcheck"])
    assert first < tc < names.index("explore", first + 1)
    settings = config.load()
    est = float(settings["agent"]["estimate_usd"]["techcheck"])
    assert est > 0
    assert replay._estimate(settings, [{"run-events": {"kinds": ["techcheck"], "limit": 1}}]) == est
    assert replay._estimate(settings, [{"techcheck": {"company_id": 232}}]) == est
