"""탐색 에이전트 흐름을 가짜 모델로 돌린다 (네트워크·키 없음).

서버 검증 실패 → 자동 거절 → 다시 제안 → 승인 대기 → 승인 → 카드 확정(내 아이디어는 만들지 않는다) → 최종 출력·judge·비용 기록.
기본(자동 승인) 모드는 test_explore_auto_approve가 본다.
"""

import json
import uuid

import psycopg
import pytest
from anthropic.types import Message
from langchain_anthropic import ChatAnthropic
from psycopg.types.json import Jsonb

from idea_radar import config, db
from idea_radar.agent import build
from idea_radar.agent.build import infra
from idea_radar.agent.runner import Runner

BODY = "Larridin measures AI spend and outcomes for enterprise finance teams. It raised $30M."
KR_SUMMARY = "클라우드핏이 기업의 생성형 AI 지출을 부서별로 보여 주는 서비스를 내놨다"
SCRIPT: list[Message] = []
PAYLOADS: list[dict] = []


def _msg(content, stop="end_turn"):
    return Message.model_validate({
        "id": "msg_" + uuid.uuid4().hex[:8], "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 500}})


def _tool(name, args):
    return _msg([{"type": "thinking", "thinking": "요약", "signature": "sig"},
                 {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:8], "name": name, "input": args}],
                "tool_use")


class FakeAnthropic(ChatAnthropic):
    def _create(self, payload):
        PAYLOADS.append(payload)
        m = SCRIPT.pop(0)

        class Raw:
            headers = {}

            def parse(self_inner):
                return m
        return Raw()


KR_SIMILAR = {"name": "클라우드핏", "what": "AI 지출을 부서별로 보여 준다. 성과 측정은 없다", "item_id": 20,
              "evidence_quote": "기업의 생성형 AI 지출을 부서별로 보여 주는 서비스"}


def _card(quote, kind="아이디어", kr=(KR_SIMILAR,)):
    return {"action": "카드", "card_kind": kind, "reason": "관심 분야와 맞음",
            "novelty": {"similar_in_ledger": [2], "kr_similar": list(kr), "kr_diff": "한국은 지출만 보고 성과는 안 본다",
                        "note": "n"},
            "insights": [{"kind": "옮기기", "text": "t", "item_id": 10, "evidence_quote": quote}],
            "related_ideas": []}


@pytest.fixture
def setup(temp_dsn, monkeypatch):
    PAYLOADS.clear()
    SCRIPT.clear()
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setattr(build, "chat_model", lambda s, task: FakeAnthropic(
        model="claude-sonnet-5-5", api_key="dummy", thinking={"type": "adaptive", "display": "summarized"},
        effort="medium", max_tokens=1000))
    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'larridin', 'Larridin'), "
                  "(2, 'other', 'Other')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, data) VALUES "
                  "(10, 'bridge', 'funding_news', 'u1', 'h1', 'Larridin raises', %s)", (Jsonb({"body": BODY}),))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision) VALUES (10, 0, 1, 'kept')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, summary, status, published_at) "
                  "VALUES (20, 'platum', 'kr_news', 'u20', 'h20', '클라우드핏 출시', %s, 'kr_index', now())",
                  (KR_SUMMARY,))
    settings = config.load()
    settings["agent"]["auto_approve"] = False   # 아래 테스트는 사람 승인 모드. 자동 승인은 따로 본다
    with infra(settings) as inf:
        yield settings, inf, temp_dsn


def test_explore_judge_retry_then_approve(setup):
    settings, inf, dsn = setup
    SCRIPT[:] = [
        _tool("get_company", {"company_id": 1}),
        _tool("propose_card", {"card": _card("Sequoia led the round for Larridin")}),   # 원문에 없는 인용
        _tool("propose_card", {"card": _card("measures AI spend and outcomes")}),
    ]
    runner = Runner(settings, inf)
    run_id = runner.start_explore(1)

    with psycopg.connect(dsn) as c:
        acts = c.execute("SELECT id, kind, status, data FROM agent_actions WHERE run_id = %s ORDER BY id",
                         (run_id,)).fetchall()
        action, tool_calls = c.execute("SELECT action, data->'tool_calls' FROM agent_runs WHERE id = %s",
                                       (run_id,)).fetchone()
    assert [(a[1], a[2]) for a in acts] == [("card", "rejected"), ("card", "proposed")]
    assert "원문에 없음" in acts[0][3]["auto_decision"]["message"]
    assert action == "proposal"
    assert tool_calls[0]["name"] == "get_company"
    # 원문 격리: 모델이 받은 get_company 결과가 표시로 감싸져 있다
    sent = json.dumps(PAYLOADS[1]["messages"], ensure_ascii=False)
    assert "trust=\\\"untrusted\\\"" in sent or 'trust="untrusted"' in sent
    # 자동 거절 사유가 모델에 전달됐다
    assert "검증 실패" in json.dumps(PAYLOADS[2]["messages"], ensure_ascii=False)
    # 도구 목록: delete·execute·task 없음, 계획 도구 없음, 예전 propose_idea 없음
    names = {t.get("name") for t in PAYLOADS[0]["tools"]}
    assert {"get_company", "propose_card", "search_korea", "read_file"} <= names
    assert not names & {"delete", "execute", "task", "write_todos", "propose_idea", "web_search"}
    assert PAYLOADS[0]["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in PAYLOADS[0]
    # 출력 스키마: 내 아이디어 초안 없음, 한국 비교 칸 (2026-12-13 저녁)
    out_schema = json.dumps(PAYLOADS[0]["output_config"]["format"]["schema"], ensure_ascii=False)
    assert "idea_draft" not in out_schema and "kr_similar" in out_schema and "kr_diff" in out_schema
    # propose_card의 인자는 카드만 받는다 (보류 실행에서 propose_idea(보류)가 나온 것, 2026-12-13)
    schema = next(t for t in PAYLOADS[0]["tools"] if t.get("name") == "propose_card")["input_schema"]
    card = schema["properties"]["card"]
    card = schema.get("$defs", {}).get(card["$ref"].rsplit("/", 1)[-1], card) if "$ref" in card else card
    action = card["properties"]["action"]
    assert action.get("enum", [action.get("const")]) == ["카드"]
    assert "korea-compare" in json.dumps(PAYLOADS[0]["messages"], ensure_ascii=False)
    # 승인 전에는 아이디어·기술 조사 이벤트를 만들지 않는다 (미리 검증 없앰)
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM events WHERE kind = 'validate'").fetchone()[0] == 0

    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(_card("measures AI spend and outcomes"),
                                                           ensure_ascii=False)}])]
    runner.decide(acts[1][0], {"type": "approve"})
    with psycopg.connect(dsn) as c:
        action, cost, data = c.execute("SELECT action, cost_usd, data FROM agent_runs WHERE id = %s",
                                       (run_id,)).fetchone()
        status = c.execute("SELECT status FROM agent_actions WHERE id = %s", (acts[1][0],)).fetchone()[0]
        assert c.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0          # 카드만 확정, 내 아이디어 없음
        assert c.execute("SELECT count(*) FROM events WHERE kind = 'validate'").fetchone()[0] == 0
        tc = c.execute("SELECT company_id, data->>'trigger' FROM events WHERE kind = 'techcheck'").fetchall()
    assert status == "approved"
    assert action == "card" and data["judge"]["passed"]
    assert data["output"]["novelty"]["kr_similar"][0]["name"] == "클라우드핏"
    assert tc == [(1, "card")]                       # 사람이 승인한 카드도 회사 기술 조사를 건다
    assert "카드가 확정됨" in json.dumps(PAYLOADS[-1]["messages"], ensure_ascii=False)
    assert len(data["invocations"]) == 3 and float(cost) > 0


def test_explore_human_reject_goes_silent_and_to_history(setup):
    """사람 승인 모드에서 카드를 거절하면 사유가 에이전트에 가고(침묵으로 끝), 이력·취향 정리에 남는다."""
    settings, inf, dsn = setup
    from idea_radar import ledger, prefs
    SCRIPT[:] = [_tool("propose_card", {"card": _card("measures AI spend and outcomes", kind="혁신")})]
    runner = Runner(settings, inf)
    run_id = runner.start_explore(1)
    with psycopg.connect(dsn) as c:
        aid, kind, status = c.execute("SELECT id, kind, status FROM agent_actions WHERE run_id = %s",
                                      (run_id,)).fetchone()
    assert (kind, status) == ("card", "proposed")     # 혁신 카드도 승인 도구를 거친다 (2026-12-13 저녁)
    silent = {**_card("measures AI spend and outcomes"), "action": "침묵", "card_kind": None,
              "reason": "사용자가 하드웨어라 거절함", "insights": [],
              "novelty": {"similar_in_ledger": [], "kr_similar": [], "kr_diff": "", "note": ""}}
    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(silent, ensure_ascii=False)}])]
    runner.decide(aid, {"type": "reject", "message": "하드웨어라 맞지 않음"})
    assert "하드웨어라 맞지 않음" in json.dumps(PAYLOADS[-1]["messages"], ensure_ascii=False)
    with psycopg.connect(dsn) as c:
        status, msg = c.execute("SELECT status, data->'decision'->>'message' FROM agent_actions WHERE id = %s",
                                (aid,)).fetchone()
        action = c.execute("SELECT action FROM agent_runs WHERE id = %s", (run_id,)).fetchone()[0]
        assert c.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM events WHERE kind = 'techcheck'").fetchone()[0] == 0
        hist = ledger.get_history(c)
        reasons = prefs.reasons(c)
    assert status == "rejected" and msg == "하드웨어라 맞지 않음" and action == "silent"
    assert hist["rejected_proposals"][0]["title"] == "Larridin"
    assert hist["rejected_proposals"][0]["reason"] == "하드웨어라 맞지 않음"
    assert any("하드웨어라 맞지 않음" in json.dumps(r, ensure_ascii=False, default=str) for r in reasons)


def test_explore_auto_approve(setup):
    """기본 모드: judge를 통과한 제안은 서버가 자동 승인하고 같은 실행에서 끝까지 간다. 내 아이디어는 만들지 않는다."""
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    SCRIPT[:] = [
        _tool("propose_card", {"card": _card("Sequoia led the round for Larridin")}),   # 원문에 없는 인용 → 자동 거절
        _tool("propose_card", {"card": _card("measures AI spend and outcomes")}),      # 통과 → 자동 승인
        _msg([{"type": "text", "text": json.dumps(_card("measures AI spend and outcomes"), ensure_ascii=False)}]),
    ]
    run_id = Runner(settings, inf).start_explore(1)
    with psycopg.connect(dsn) as c:
        acts = c.execute("SELECT kind, status, data->'auto_decision'->>'type' FROM agent_actions "
                         "WHERE run_id = %s ORDER BY id", (run_id,)).fetchall()
        action = c.execute("SELECT action FROM agent_runs WHERE id = %s", (run_id,)).fetchone()[0]
        n_ideas = c.execute("SELECT count(*) FROM ideas").fetchone()[0]
        ev = c.execute("SELECT count(*) FROM events WHERE kind = 'validate'").fetchone()[0]
        proposed = c.execute("SELECT count(*) FROM agent_actions WHERE status = 'proposed'").fetchone()[0]
    assert acts == [("card", "rejected", "reject"), ("card", "approved", "approve")]
    assert action == "card" and proposed == 0
    assert n_ideas == 0 and ev == 0
    assert "자동 승인되어 카드가 확정됨" in json.dumps(PAYLOADS[-1]["messages"], ensure_ascii=False)


def test_explore_korea_empty_needs_search(setup):
    """한국에서 비슷한 곳이 비면 이 실행에서 search_korea를 부른 기록이 있어야 한다 (2026-12-13 저녁)."""
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    empty = _card("measures AI spend and outcomes", kr=())
    empty["novelty"]["note"] = "한국: 찾지 못함 (검색어: AI 지출)"
    SCRIPT[:] = [
        _tool("propose_card", {"card": empty}),                                  # 검색 기록 없음 → 자동 거절
        _tool("search_korea", {"query": "AI 성과 측정"}),
        _tool("propose_card", {"card": empty}),                                  # 검색했으니 통과
        _msg([{"type": "text", "text": json.dumps(empty, ensure_ascii=False)}]),
    ]
    run_id = Runner(settings, inf).start_explore(1)
    with psycopg.connect(dsn) as c:
        acts = c.execute("SELECT status, data->'auto_decision'->>'message' FROM agent_actions WHERE run_id = %s "
                         "ORDER BY id", (run_id,)).fetchall()
        action = c.execute("SELECT action FROM agent_runs WHERE id = %s", (run_id,)).fetchone()[0]
    assert acts[0][0] == "rejected" and "search_korea" in acts[0][1]
    assert acts[1][0] == "approved" and action == "card"


def test_explore_silent_proposal_is_rejected_and_run_stays_silent(setup):
    """침묵 판단을 propose_card로 내면 서버가 거절하고, 실행 결과는 최종 출력(침묵)을 따른다 (2026-12-12 버그)."""
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    silent = {**_card("measures AI spend and outcomes"), "action": "침묵", "card_kind": None,
              "reason": "관심 없음", "insights": []}
    SCRIPT[:] = [
        _tool("propose_card", {"card": silent}),
        _msg([{"type": "text", "text": json.dumps(silent, ensure_ascii=False)}]),
    ]
    run_id = Runner(settings, inf).start_explore(1)
    with psycopg.connect(dsn) as c:
        acts = c.execute("SELECT status, data->'auto_decision'->>'message' FROM agent_actions WHERE run_id = %s",
                         (run_id,)).fetchall()
        action = c.execute("SELECT action FROM agent_runs WHERE id = %s", (run_id,)).fetchone()[0]
    assert acts[0][0] == "rejected" and "카드일 때만" in acts[0][1]
    assert action == "silent"


def _memo(url="https://example.com/a"):
    """기술 가능성 메모 (2026-12-13). reuse 링크는 이 실행의 웹 검색 결과에 있어야 한다."""
    ev = [{"kind": "ledger", "ref_id": "10", "quote": "measures AI spend and outcomes"}]
    return {"action": "조사", "skip_reason": "",
            "core_tech": [{"element": "AI 지출 집계", "state": "청구서 API로 집계 가능",
                           "evidence": ev + [{"kind": "web", "ref_id": "https://example.com/a", "quote": "아무 문장"}]}],
            "reuse": [{"name": "OpenCost", "kind": "오픈소스", "url": url, "use_for": "비용 집계", "note": ""}],
            "unit_cost": {"unit": "기업 1곳·월", "usd_low": 1.0, "usd_high": 3.0, "calc": "API 호출 1만 번 × 단가", "evidence": []},
            "hardest": {"part": "성과 지표와 비용 연결", "why": "회사마다 성과 정의가 다름", "data_needed": "고객사 KPI 표"},
            "scope_3m": {"in_scope": ["비용 집계"], "out_of_scope": ["ERP 연동"]},
            "period": {"grade": "1개월", "driver": "코드", "why": "공개 API 조립"},      # core_feasible은 서버가 등급에서 만든다
            "needs_from_me": ["고객사 KPI 표"], "unverified": ["웹 근거는 원문 대조 못 함"],
            "hypotheses": [{"id": "H5", "status": "지지", "claim": "만들 수 있다", "evidence": ev},
                           {"id": "H8", "status": "모름", "claim": "성숙", "evidence": []}],
            "patent_note": "특허: 확인 안 함(키 없음)"}


def test_feasibility_red_team_todo_and_memo(setup):
    """기술 메모는 최종 출력이다. 반론·계획 도구는 설정으로 켠다 (agent.feasibility).
    서버 검사 실패(지어낸 링크) → 같은 thread에 사유 → 고친 메모 → 사람 승인 대기 → 승인하면 저장 (에이전트 재개 없음)."""
    settings, inf, dsn = setup
    settings.secrets.pop("KIPRIS_SERVICE_KEY", None)
    settings["agent"]["feasibility"] = {"red_team": True, "todo": True, "notes": True}
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'agent', %s)", (Jsonb({"title": "AI 비용"}),))
    web_msg = _msg([
        {"type": "thinking", "thinking": "요약", "signature": "sig"},
        {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "ai spend"}},
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
         "content": [{"type": "web_search_result", "url": "https://example.com/a", "title": "A",
                      "encrypted_content": "x", "page_age": None}]},
        {"type": "tool_use", "id": "toolu_g", "name": "get_idea", "input": {"idea_id": 1}}], "tool_use")
    SCRIPT[:] = [
        web_msg,
        _tool("task", {"description": "아이디어 1, 초안 요약", "subagent_type": "red-team"}),
        _msg([{"type": "text", "text": json.dumps({"objections": [
            {"strength": "중", "target": "OpenCost", "objection": "o", "evidence_kind": "none"}]},
            ensure_ascii=False)}]),                                       # 반론 서브에이전트
        _msg([{"type": "text", "text": json.dumps(_memo("https://nowhere.example"), ensure_ascii=False)}]),  # 지어낸 링크
        _msg([{"type": "text", "text": json.dumps(_memo(), ensure_ascii=False)}]),
    ]
    runner = Runner(settings, inf)
    run_id = runner.start_validate(1)
    assert not SCRIPT
    with psycopg.connect(dsn) as c:
        web = c.execute("SELECT url, data->>'query' FROM web_evidence WHERE run_id = %s", (run_id,)).fetchall()
        acts = c.execute("SELECT id, kind, status, data FROM agent_actions WHERE run_id = %s ORDER BY id",
                         (run_id,)).fetchall()
        action, saved, flags = c.execute("SELECT r.action, i.data->'memo', r.data->'feasibility_flags' "
                                         "FROM agent_runs r, ideas i WHERE r.id = %s AND i.id = 1", (run_id,)).fetchone()
    assert web == [("https://example.com/a", "ai spend")]
    assert flags == {"red_team": True, "todo": True, "notes": True}
    assert [(a[1], a[2]) for a in acts] == [("memo", "rejected"), ("memo", "proposed")]
    assert "검색 결과에 없음" in acts[0][3]["auto_decision"]["message"]
    assert acts[1][3]["judge"]["web_evidence"] == 1 and acts[1][3]["args"]["idea_id"] == 1
    assert action == "proposal" and saved is None          # 승인 전에는 저장하지 않는다
    assert "objections" in json.dumps(PAYLOADS[3]["messages"], ensure_ascii=False)
    assert "서버 검증 실패" in json.dumps(PAYLOADS[4]["messages"][-1], ensure_ascii=False)
    names = {t.get("name") for t in PAYLOADS[0]["tools"]}
    assert {"task", "write_todos", "web_search", "get_idea", "get_company", "search_startups", "search_papers"} <= names
    assert not names & {"save_memo", "search_patents", "get_patent", "search_korea", "get_trend", "get_history",
                        "list_startups", "propose_memo_update"}   # 시장 도구 없음, 키가 없으면 특허 도구도 없다
    first = json.dumps(PAYLOADS[0]["messages"], ensure_ascii=False)
    assert "KIPRIS 키 없음" in first and "write_todos" in first and "/work/evidence.md" in first and "red-team" in first
    assert "서버가 미리 읽어 둔" in first and "[get_idea]" in first and "source_data" in first   # 미리 넣기
    red_tools = {t.get("name") for t in PAYLOADS[2]["tools"]}                                    # 반론 서브에이전트
    assert {"search_papers", "web_search"} <= red_tools
    assert not red_tools & {"get_company", "get_idea", "search_korea", "search_startups"}

    runner.decide(acts[1][0], {"type": "approve"})          # 모델을 다시 부르지 않는다 (SCRIPT가 비어 있다)
    with psycopg.connect(dsn) as c:
        hardest = c.execute("SELECT data->'memo'->'hardest'->>'part' FROM ideas WHERE id = 1").fetchone()[0]
        action, v = c.execute("SELECT action, verdict FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
        status = c.execute("SELECT status FROM agent_actions WHERE id = %s", (acts[1][0],)).fetchone()[0]
    assert hardest == "성과 지표와 비용 연결" and action == "memo" and v == "1개월" and status == "approved"


def test_feasibility_default_flags_auto_approve_and_brief(setup):
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    settings.secrets.pop("KIPRIS_SERVICE_KEY", None)
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'agent', %s)", (Jsonb({"title": "AI 비용"}),))
    memo = _memo()
    memo["core_tech"][0]["evidence"] = memo["core_tech"][0]["evidence"][:1]     # 장부 근거만
    memo["reuse"][0]["url"] = ""                                                # 링크를 못 봤으면 비운다
    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(memo, ensure_ascii=False)}])]
    from fakeclient import FakeClient
    brief = {"product": "p", "first_user": "u", "scope_in": ["a"], "scope_out": [], "stack": "Python, OpenCost",
             "steps": [{"goal": "g", "done_when": "d", "checks": ["H5"]}], "needs_from_me": [], "risks": ["r"],
             "estimate": "3개월"}
    runner = Runner(settings, inf)
    runner.brief_client = FakeClient(brief)
    run_id = runner.start_validate(1)
    names = {t.get("name") for t in PAYLOADS[0]["tools"]}
    assert not names & {"task", "write_todos"}                                  # 기본은 반론·계획 도구 끔
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT data->'build_brief'->>'product' FROM ideas WHERE id = 1").fetchone()[0] == "p"
        action, v = c.execute("SELECT action, verdict FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
        acts = c.execute("SELECT status FROM agent_actions WHERE run_id = %s", (run_id,)).fetchall()
    assert action == "memo" and v == "1개월" and acts == [("approved",)]
    assert "기간 등급 (핵심 기능 기준" in json.dumps(runner.brief_client.messages.calls, ensure_ascii=False)   # 지시서 입력에 등급


def test_feasibility_skip_is_silent_and_brief_from_body(setup):
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s)",
                  (Jsonb({"title": "AI 도입 ROI 리포트", "problem": "도입 효과를 모른다"}),))
    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(
        {"action": "건너뜀", "skip_reason": "흔한 집계·보고서 웹 앱",
         "period": {"grade": "2주 이내", "driver": "코드", "why": "입력 폼과 표뿐"}}, ensure_ascii=False)}])]
    from fakeclient import FakeClient
    fake = FakeClient({"product": "p", "first_user": "u", "scope_in": ["a"], "scope_out": [], "stack": "Python",
                       "steps": [{"goal": "g", "done_when": "d", "checks": []}], "needs_from_me": [], "risks": ["r"],
                       "estimate": "1개월"})
    runner = Runner(settings, inf)
    runner.brief_client = fake
    run_id = runner.start_validate(1)
    with psycopg.connect(dsn) as c:
        memo = c.execute("SELECT data->'memo' FROM ideas WHERE id = 1").fetchone()[0]
        action, v = c.execute("SELECT action, verdict FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
        has_brief = c.execute("SELECT data ? 'build_brief' FROM ideas WHERE id = 1").fetchone()[0]
    assert memo["action"] == "건너뜀" and memo["skip_reason"] and action == "silent" and v == "건너뜀 · 2주 이내"
    sent = json.dumps(fake.messages.calls, ensure_ascii=False)
    assert has_brief and "기술 조사 건너뜀" in sent and "2주 이내" in sent


def test_feasibility_long_grade_saves_memo_without_brief(setup):
    """기간 등급이 3개월보다 길면 메모는 저장하되 작업 지시서는 쓰지 않는다 (2026-12-13 기간 등급)."""
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    settings.secrets.pop("KIPRIS_SERVICE_KEY", None)
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'agent', %s)", (Jsonb({"title": "AI 비용"}),))
    memo = _memo()
    memo["core_tech"][0]["evidence"] = memo["core_tech"][0]["evidence"][:1]
    memo["reuse"][0]["url"] = ""
    memo["period"] = {"grade": "6개월 이상", "driver": "데이터 확보", "why": "고객사 KPI 표를 모아 맞추는 데 오래 걸림"}
    memo["hypotheses"][0]["status"] = "반박"
    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(memo, ensure_ascii=False)}])]
    from fakeclient import FakeClient
    runner = Runner(settings, inf)
    runner.brief_client = FakeClient({})
    run_id = runner.start_validate(1)
    with psycopg.connect(dsn) as c:
        saved, has_brief = c.execute("SELECT data->'memo'->'period'->>'grade', data ? 'build_brief' FROM ideas WHERE id = 1").fetchone()
        action, v = c.execute("SELECT action, verdict FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
    assert saved == "6개월 이상" and action == "memo" and v == "6개월 이상"
    assert not has_brief    # 지시서 호출 없음 (감시 검색어 호출은 같은 가짜 클라이언트를 쓸 수 있다)
    assert not any("작업 지시서" in json.dumps(c, ensure_ascii=False) for c in runner.brief_client.messages.calls)


def test_watch_match_and_haiku_filter(setup):
    """감시: 키워드 매칭(LLM 없음) → Haiku 거르기 → judge → 참고 목록 (에이전트 없음, 2026-12-13)."""
    settings, inf, dsn = setup
    from fakeclient import FakeClient
    from idea_radar import events
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("UPDATE mentions SET data = %s WHERE item_id = 10", (Jsonb({
            "one_liner_ko": "기업의 AI 지출과 성과를 함께 측정해 준다", "keywords_ko": ["AI 지출", "성과 측정"],
            "target_customer_ko": "대기업 재무 담당", "category": "AI·데이터"}),))
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (3, 'noise', 'Noise')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                  "(11, 'bridge', 'funding_news', 'u2', 'h2', 'AI spend outcomes in enterprise')")   # 기사 제목은 안 본다
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (11, 0, 3, 'kept', %s)",
                  (Jsonb({"one_liner_ko": "대기업 인사 담당자에게 급여 관리를 제공한다", "category": "HR"}),))   # 고객 쪽만 맞음
        c.execute("UPDATE companies SET first_seen_at = now()")
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s)", (Jsonb({
            "title": "AI 비용", "watch_terms": {"customer": ["대기업", "재무"], "problem": ["AI 지출", "ROI"]}}),))
        assert events.match_watch(c) == [(1, 1)]
        assert events.match_watch(c) == []          # 같은 회사×아이디어는 한 번만
        runner = Runner(settings, inf)
        fake = FakeClient({"level": "비슷함", "note": "같은 AI 지출 측정, 고객은 대기업 재무",
                           "item_id": 10, "evidence_quote": "measures AI spend and outcomes"})
        runner.brief_client = fake
        st = events.run_pending(runner, c, kinds=("watch",))
        assert st.done and not st.failed and not SCRIPT and not PAYLOADS   # 에이전트(모델)를 부르지 않는다
        refs = c.execute("SELECT data->'refs' FROM ideas WHERE id = 1").fetchone()[0]
        result = c.execute("SELECT status, data->'result' FROM events WHERE kind = 'watch'").fetchone()
        assert "Larridin" in fake.messages.calls[0]["messages"][0]["content"]
        assert c.execute("SELECT count(*) FROM llm_calls WHERE kind = 'watch'").fetchone()[0] == 1
    assert [(r["company_id"], r["level"], r["item_id"]) for r in refs] == [(1, "비슷함", 10)]
    assert result[0] == "done" and result[1]["added"] is True


def test_watch_filter_drops_unrelated_and_bad_quote(setup):
    settings, inf, dsn = setup
    from fakeclient import FakeClient
    from idea_radar import watch
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (1, 'manual', %s)", (Jsonb({"title": "AI 비용"}),))
        c.execute("INSERT INTO events (id, kind, company_id, idea_id) VALUES (50, 'watch', 1, 1), (51, 'watch', 2, 1), "
                  "(52, 'watch', 2, 1) ON CONFLICT DO NOTHING")
        r = watch.check(c, settings, 50, FakeClient({"level": "무관", "note": "말만 겹침", "item_id": 0, "evidence_quote": ""}))
        assert r["added"] is False
        r = watch.check(c, settings, 51, FakeClient({"level": "같음", "note": "n", "item_id": 10,
                                                     "evidence_quote": "measures AI spend and outcomes"}))
        assert r["added"] is False and "이 회사 기사가 아님" in r["judge"]["errors"][0]   # 회사 2의 기사가 아니다
        assert c.execute("SELECT data->'refs' FROM ideas WHERE id = 1").fetchone()[0] is None
        settings["watch"]["filter"] = False                                    # 사용자 기본안: LLM 없이 더한다
        c.execute("UPDATE events SET status = 'pending' WHERE id = 50")
        r = watch.check(c, settings, 50, None)
        assert r["added"] and c.execute("SELECT data->'refs'->0->>'level' FROM ideas WHERE id = 1").fetchone()[0] == "모름"


def test_chat_model_drops_thinking_bound_to_old_tools():
    # 승인을 기다리는 사이 도구 목록이 바뀌어도 이어 가게: 다른 대화에 묶인 thinking 블록은 버린다
    # (2026-12-11 검증 4건이 이 400으로 오류). 베타 헤더가 없으면 block_binding 필드가 400이다
    from idea_radar import config
    m = build.chat_model(config.load(), "validate")
    assert m.thinking["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert build.THINKING_BINDING_BETA in m.betas


# ── 회사 기술 조사 (DESIGN §2 ③-1, 2026-12-13) ──

TC_FIELDS = {"claim", "claim_evidence", "elements", "verdict", "undecided", "why", "hardest", "unverified"}


def _tc(quote="measures AI spend and outcomes", verdict="가능", web=True):
    """회사 기술 조사 출력. 주장 인용은 회사 1의 기사(item 10) 원문에 있어야 한다."""
    ev = [{"kind": "web", "ref_id": "https://example.com/a", "quote": "아무 문장"}] if web else []
    return {"claim": "AI 지출과 성과를 함께 잰다", "claim_evidence": [{"kind": "ledger", "ref_id": "10", "quote": quote}],
            "elements": [{"element": "청구서에서 AI 비용 모으기", "state": "공개 청구 API로 모을 수 있다", "evidence": ev}],
            "verdict": verdict, "undecided": "근거 부족" if verdict == "판단 불가" else "해당 없음",
            "why": "비용 집계는 공개 API로 되지만 성과 연결은 회사마다 다르다",
            "hardest": "성과 지표와 비용을 잇는 것", "unverified": ["회사 내부 기술은 보지 못함"]}


def test_techcheck_queued_by_card_then_runs(setup):
    """카드가 나오면 그 회사에 회사 기술 조사 이벤트가 생기고(회사당 한 번), 에이전트 이벤트 단계가 돌린다.
    검증 실패(원문에 없는 주장 인용) → 같은 thread에 사유 → 고친 결과 → 자동 승인으로 회사에 저장."""
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    settings.secrets.pop("KIPRIS_SERVICE_KEY", None)
    from idea_radar import events
    card = _card("measures AI spend and outcomes")
    SCRIPT[:] = [_tool("propose_card", {"card": card}),
                 _msg([{"type": "text", "text": json.dumps(card, ensure_ascii=False)}])]
    runner = Runner(settings, inf)
    runner.start_explore(1)
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute("SELECT company_id, status, data->>'trigger' FROM events WHERE kind = 'techcheck'"
                         ).fetchall() == [(1, "pending", "card")]
        assert events.queue_techcheck(c) == []          # 회사당 한 번 (채우기 단계도 다시 넣지 않는다)

    PAYLOADS.clear()
    web_msg = _msg([
        {"type": "thinking", "thinking": "요약", "signature": "sig"},
        {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "ai spend api"}},
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
         "content": [{"type": "web_search_result", "url": "https://example.com/a", "title": "A",
                      "encrypted_content": "x", "page_age": None}]},
        {"type": "tool_use", "id": "toolu_s", "name": "search_startups", "input": {"query": "AI spend"}}], "tool_use")
    SCRIPT[:] = [web_msg,
                 _msg([{"type": "text", "text": json.dumps(_tc("Sequoia led the round"), ensure_ascii=False)}]),
                 _msg([{"type": "text", "text": json.dumps(_tc(), ensure_ascii=False)}])]
    with psycopg.connect(dsn, autocommit=True) as c:
        st = events.run_pending(runner, c, kinds=("techcheck",))
    assert st.done and not st.failed and not SCRIPT
    with psycopg.connect(dsn) as c:
        run_id, action, verdict, data = c.execute(
            "SELECT r.id, r.action, r.verdict, r.data FROM agent_runs r JOIN events e ON e.id = r.event_id "
            "WHERE e.kind = 'techcheck'").fetchone()
        acts = c.execute("SELECT kind, status, data->'auto_decision'->>'type' FROM agent_actions WHERE run_id = %s "
                         "ORDER BY id", (run_id,)).fetchall()
        saved = c.execute("SELECT data->'techcheck' FROM companies WHERE id = 1").fetchone()[0]
        status = c.execute("SELECT status FROM events WHERE kind = 'techcheck'").fetchone()[0]
    assert acts == [("techcheck", "rejected", "reject"), ("techcheck", "approved", "approve")]
    assert action == "memo" and verdict == "가능" and status == "done"
    assert saved["verdict"] == "가능" and saved["run_id"] == run_id and saved["hardest"]
    assert data["judge"]["passed"] and data["judge"]["web_evidence"] == 1
    assert "서버 검증 실패" in json.dumps(PAYLOADS[2]["messages"][-1], ensure_ascii=False)
    # 도구: 회사·장부·논문·웹만. 내 아이디어·프로필·승인 도구·계획·반론 없음, 키가 없으면 특허도 없다
    names = {t.get("name") for t in PAYLOADS[0]["tools"]}
    assert {"get_company", "search_startups", "search_papers", "get_paper", "web_search"} <= names
    assert not names & {"get_idea", "get_my_profile", "propose_card", "task", "write_todos", "search_korea",
                        "get_history", "search_patents", "get_patent"}
    first = json.dumps(PAYLOADS[0]["messages"], ensure_ascii=False)
    assert "회사 기술 조사 이벤트" in first and "[get_company 1]" in first and "source_data" in first
    assert "KIPRIS 키 없음" in first
    # 출력 스키마: 칸 8개, 전부 필수 (기술 메모 스키마와 따로)
    fmt = PAYLOADS[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema" and set(fmt["schema"]["properties"]) == TC_FIELDS
    assert set(fmt["schema"].get("required") or []) == TC_FIELDS


def test_techcheck_skip_and_human_approval(setup):
    """건너뜀은 침묵으로 남는다. 사람 승인 모드면 승인 대기로 두고, 승인하면 (에이전트 재개 없이) 저장한다."""
    settings, inf, dsn = setup                     # 사람 승인 모드
    skip = {"claim": "AI 지출 대시보드", "claim_evidence": [], "elements": [], "verdict": "건너뜀", "undecided": "해당 없음",
            "why": "흔한 집계·보고서 웹 앱", "hardest": "", "unverified": []}
    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(skip, ensure_ascii=False)}])]
    runner = Runner(settings, inf)
    run_id = runner.start_techcheck(1)
    with psycopg.connect(dsn) as c:
        aid, status = c.execute("SELECT id, status FROM agent_actions WHERE run_id = %s AND kind = 'techcheck'",
                                (run_id,)).fetchone()
        action = c.execute("SELECT action FROM agent_runs WHERE id = %s", (run_id,)).fetchone()[0]
        assert c.execute("SELECT data ? 'techcheck' FROM companies WHERE id = 1").fetchone()[0] is False
    assert status == "proposed" and action == "proposal"
    runner.decide(aid, {"type": "approve"})          # 모델을 다시 부르지 않는다 (SCRIPT가 비어 있다)
    with psycopg.connect(dsn) as c:
        saved = c.execute("SELECT data->'techcheck'->>'verdict' FROM companies WHERE id = 1").fetchone()[0]
        action, verdict = c.execute("SELECT action, verdict FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
    assert saved == "건너뜀" and action == "silent" and verdict == "건너뜀"


def test_techcheck_off_does_not_queue(setup):
    settings, inf, dsn = setup
    settings["agent"]["auto_approve"] = True
    settings["agent"]["techcheck"] = {"on_card": False}
    card = _card("measures AI spend and outcomes")
    SCRIPT[:] = [_tool("propose_card", {"card": card}),
                 _msg([{"type": "text", "text": json.dumps(card, ensure_ascii=False)}])]
    Runner(settings, inf).start_explore(1)
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM events WHERE kind = 'techcheck'").fetchone()[0] == 0
