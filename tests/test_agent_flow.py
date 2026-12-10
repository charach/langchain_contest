"""탐색 에이전트 흐름을 가짜 모델로 돌린다 (네트워크·키 없음).

서버 검증 실패 → 자동 거절 → 다시 제안 → 승인 대기 → 승인 → 아이디어 등록 → 최종 출력·judge·비용 기록.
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


def _card(quote):
    return {"action": "카드", "reason": "관심 분야와 맞음",
            "novelty": {"similar_in_ledger": [2], "kr_exists": "없음", "note": "n"},
            "insights": [{"kind": "옮기기", "text": "t", "item_id": 10, "evidence_quote": quote}],
            "related_ideas": [],
            "idea_draft": {"title": "AI 비용 대시보드", "problem": "p", "customer": "c", "approach": "a",
                           "why_now": "w", "korea_diff": "k"}}


@pytest.fixture
def setup(temp_dsn, monkeypatch):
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
    settings = config.load()
    with infra(settings) as inf:
        yield settings, inf, temp_dsn


def test_explore_judge_retry_then_approve(setup):
    settings, inf, dsn = setup
    SCRIPT[:] = [
        _tool("get_company", {"company_id": 1}),
        _tool("propose_idea", {"card": _card("Sequoia led the round for Larridin")}),   # 원문에 없는 인용
        _tool("propose_idea", {"card": _card("measures AI spend and outcomes")}),
    ]
    runner = Runner(settings, inf)
    run_id = runner.start_explore(1)

    with psycopg.connect(dsn) as c:
        acts = c.execute("SELECT id, kind, status, data FROM agent_actions WHERE run_id = %s ORDER BY id",
                         (run_id,)).fetchall()
        action, tool_calls = c.execute("SELECT action, data->'tool_calls' FROM agent_runs WHERE id = %s",
                                       (run_id,)).fetchone()
    assert [(a[1], a[2]) for a in acts] == [("idea", "rejected"), ("idea", "proposed")]
    assert "원문에 없음" in acts[0][3]["auto_decision"]["message"]
    assert action == "proposal"
    assert tool_calls[0]["name"] == "get_company"
    # 원문 격리: 모델이 받은 get_company 결과가 표시로 감싸져 있다
    sent = json.dumps(PAYLOADS[1]["messages"], ensure_ascii=False)
    assert "trust=\\\"untrusted\\\"" in sent or 'trust="untrusted"' in sent
    # 자동 거절 사유가 모델에 전달됐다
    assert "검증 실패" in json.dumps(PAYLOADS[2]["messages"], ensure_ascii=False)
    # 도구 목록: delete·execute·task 없음, 계획 도구 없음
    names = {t.get("name") for t in PAYLOADS[0]["tools"]}
    assert {"get_company", "propose_idea", "read_file"} <= names
    assert not names & {"delete", "execute", "task", "write_todos"}
    assert PAYLOADS[0]["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in PAYLOADS[0]

    SCRIPT[:] = [_msg([{"type": "text", "text": json.dumps(_card("measures AI spend and outcomes"),
                                                           ensure_ascii=False)}])]
    runner.decide(acts[1][0], {"type": "approve"})
    with psycopg.connect(dsn) as c:
        action, cost, data = c.execute("SELECT action, cost_usd, data FROM agent_runs WHERE id = %s",
                                       (run_id,)).fetchone()
        ideas = c.execute("SELECT source, data->>'title' FROM ideas").fetchall()
        status = c.execute("SELECT status FROM agent_actions WHERE id = %s", (acts[1][0],)).fetchone()[0]
    assert ideas == [("agent", "AI 비용 대시보드")]
    assert status == "approved"
    assert action == "card" and data["judge"]["passed"]
    assert len(data["invocations"]) == 3 and float(cost) > 0
