"""웹 화면: 임시 DB에서 페이지가 뜨는지, 결정·반응·등록·프로필 폼이 맞게 쓰는지 (모델 호출 없음)."""

import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_anthropic import ChatAnthropic
from psycopg.types.json import Jsonb

from idea_radar import config, db
from idea_radar.agent import build
from idea_radar.agent.runner import Runner
from idea_radar.web.app import create_app
from idea_radar.web.feedback import LangSmith

BODY = "Larridin measures AI spend and outcomes for enterprise finance teams."
EVIL = "<script>alert(1)</script>"


def _card(reason="관심 분야와 맞음"):
    return {"action": "카드", "card_kind": "아이디어", "reason": reason,
            "novelty": {"similar_in_ledger": [2], "kr_exists": "없음", "note": "n"},
            "insights": [{"kind": "옮기기", "text": "t", "item_id": 10,
                          "evidence_quote": "measures AI spend and outcomes"}],
            "related_ideas": [],
            "idea_draft": {"title": "AI 비용 대시보드", "problem": "p", "customer": "c", "approach": "a",
                           "why_now": "w", "korea_diff": "k"}}


def _memo():
    """기술 가능성 메모 (2026-12-13: 시장 검증 메모를 바꿨다). 웹 근거 링크에 javascript: 가 섞여도 링크가 되지 않아야 한다."""
    ev = {"kind": "ledger", "ref_id": "10", "quote": "measures AI spend"}
    return {"action": "조사", "skip_reason": "",
            "core_tech": [{"element": "청구서에서 AI 비용 항목 뽑기", "state": "표 추출 정확도 95% (영수증 데이터셋)",
                           "evidence": [ev, {"kind": "web", "ref_id": "javascript:alert(1)", "quote": "q"}]}],
            "reuse": [{"name": "OpenCost", "kind": "오픈소스", "url": "", "use_for": "비용 집계", "note": "링크 확인 안 함"}],
            "unit_cost": {"unit": "청구서 1장", "usd_low": 0.001, "usd_high": 0.01, "calc": "Haiku 1회 × 장당", "evidence": []},
            "hardest": {"part": "회사마다 다른 청구서 형식", "why": "형식이 수십 종", "data_needed": "청구서 표본 50장"},
            "scope_3m": {"core_feasible": True, "in_scope": ["비용 수집"], "out_of_scope": ["성과 측정"], "why": "추출은 기존 모델로 된다"},
            "needs_from_me": ["청구서 표본"], "unverified": ["성과 지표 자동 측정"],
            "hypotheses": [{"id": "H5", "status": "지지", "claim": "혼자 3개월에 핵심이 된다", "evidence": [ev]},
                           {"id": "H8", "status": "모름", "claim": "추출 수준이 논문으로 확인된다", "evidence": []}],
            "patent_note": "특허: 확인 안 함(키 없음)"}


BRIEF = {"product": "AI 비용 대시보드를 중소기업 CFO에게", "first_user": "CFO가 월 AI 비용을 본다",
         "scope_in": ["비용 수집"], "scope_out": [], "risks": [], "stack": "Python",
         "steps": [{"goal": "데모 화면", "done_when": "CFO 3명이 봄", "checks": ["H5"]}],
         "needs_from_me": ["CFO 인터뷰"], "estimate": "3개월", "memo_run_id": 3}


@pytest.fixture
def web(temp_dsn, monkeypatch, tmp_path):
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    monkeypatch.setenv("IDEA_RADAR_SECRETS_FILE", str(tmp_path / "none.env"))
    for k in ("LANGSMITH_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setattr(build, "chat_model", lambda s, task: ChatAnthropic(
        model="claude-sonnet-5-5", api_key="dummy", max_tokens=1000))
    calls: list = []
    monkeypatch.setattr(Runner, "decide", lambda self, action_id, decision: calls.append((action_id, decision)))

    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'larridin', 'Larridin'), "
                  "(2, 'other', %s)", (EVIL,))
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, data) VALUES "
                  "(10, 'bridge', 'funding_news', 'javascript:alert(1)', 'h1', %s, %s)", (EVIL, Jsonb({"body": BODY})))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (10, 0, 1, 'kept', %s)",
                  (Jsonb({"one_liner_ko": "AI 비용 측정"}),))
        c.execute("INSERT INTO ideas (id, source, data) VALUES (5, 'agent', %s)", (Jsonb({"title": "AI 비용"}),))
        c.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                  "(2, 'explore', 2, 'done')")
        c.execute("INSERT INTO events (id, kind, idea_id, status) VALUES (3, 'validate', 5, 'done')")
        trace = str(uuid.uuid4())
        c.execute("INSERT INTO agent_runs (id, event_id, action, trace_id, cost_usd, data) VALUES "
                  "(1, 1, 'proposal', %s, 0.05, %s), (2, 2, 'silent', NULL, 0.01, %s), (3, 3, 'proposal', NULL, 0.4, %s)",
                  (trace, Jsonb({"thread_id": "explore-1", "task": "explore", "trace_ids": [trace],
                                 "tool_calls": [{"name": "get_company", "args": {"company_id": 1}, "ms": 3}]}),
                   Jsonb({"thread_id": "explore-2", "output": {"action": "침묵", "reason": f"흔함 {EVIL}",
                                                                "novelty": _card()["novelty"]}}),
                   Jsonb({"thread_id": "validate-3", "task": "validate"})))
        c.execute("INSERT INTO agent_actions (id, run_id, kind, thread_id, status, data) VALUES "
                  "(1, 1, 'idea', 'explore-1', 'proposed', %s), (2, 3, 'memo', 'validate-3', 'proposed', %s)",
                  (Jsonb({"tool": "propose_idea", "index": 0, "interrupt_id": "i1", "args": {"card": _card(EVIL)},
                          "judge": {"passed": True, "errors": [], "warnings": []}}),
                   Jsonb({"tool": "save_memo", "index": 0, "interrupt_id": "i2",
                          "args": {"idea_id": 5, "memo": _memo()},
                          "judge": {"passed": True, "errors": [], "warnings": [], "web_evidence": 1}})))
        for seq in ("ideas_id_seq", "events_id_seq", "agent_runs_id_seq", "agent_actions_id_seq"):
            c.execute("SELECT setval(%s, 10)", (seq,))

    app = create_app(config.load())
    with TestClient(app) as client:
        yield client, app, temp_dsn, calls


def _wait(app):
    for _ in range(100):
        if not app.state.jobs.any_active():
            return
        time.sleep(0.02)
    raise AssertionError("결정 처리가 끝나지 않음")


def test_pages_render_and_escape(web):
    client, _, _, _ = web
    for path in ["/", "/ideas", "/ideas/5", "/ideas/5?view=memo", "/pending", "/runs", "/runs/1", "/runs/3", "/profile",
                 "/companies"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert EVIL not in r.text, path            # 기사·에이전트 글은 이스케이프된다
        assert 'href="javascript:' not in r.text, path
    home = client.get("/").text
    assert "&lt;script&gt;" in home and "AI 비용 대시보드" in home and "침묵·보류" in home
    idea = client.get("/ideas/5?view=memo").text
    assert "새 기술 메모 제안" in idea and "웹 근거" in idea and "3개월 가능" in idea
    assert "회사마다 다른 청구서 형식" in idea                  # 가장 어려운 부분은 늘 보인다
    assert "Claude 작업 지시서" not in idea                     # 제안 중인 메모에는 지시서가 없다
    with psycopg.connect(web[2]) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (9, 'manual', %s)",
                  (Jsonb({"title": "AI 비용 2", "memo": {**_memo(), "run_id": 3}, "build_brief": BRIEF}),))
    idea6 = client.get("/ideas/9?view=memo").text
    assert "Claude 작업 지시서" in idea6 and "data-copy=" in idea6 and "# AI 비용 2: 첫 버전 만들기" in idea6
    assert "만드는 방식" in client.get("/profile").text
    assert client.get("/ideas/999").status_code == 404


def test_ideas_grouped_by_grade(web):
    """기간 등급 (2026-12-13): 목록은 등급별로 묶이고, 메모 결론 줄에 등급·좌우하는 것, 6개월 이상이면 지시서 없음."""
    client, _, dsn, _ = web
    def graded(grade, driver="데이터 확보"):
        m = {**_memo(), "run_id": 3, "scope_3m": {"in_scope": ["비용 수집"], "out_of_scope": ["성과 측정"]},
             "period": {"grade": grade, "driver": driver, "why": f"{grade} 이유"}}
        return Jsonb({"title": f"등급 {grade}", "memo": m})
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, data) VALUES (21, 'manual', %s), (22, 'manual', %s), (23, 'manual', %s)",
                  (graded("6개월 이상"), graded("1개월", "코드"),
                   Jsonb({"title": "건너뛴 것", "memo": {"action": "건너뜀", "skip_reason": "흔한 웹 앱",
                                                         "period": {"grade": "2주 이내", "driver": "코드", "why": "폼뿐"}}})))
    page = client.get("/ideas").text
    heads = [page.index(f"<span>{g}</span>") for g in ("2주 이내", "1개월", "6개월 이상", "조사 전")]
    assert heads == sorted(heads)                       # 짧은 등급부터, 조사 전은 그 뒤
    assert "건너뜀 · 2주 이내" in page
    long = client.get("/ideas/21?view=memo").text
    assert "기간을 좌우하는 것" in long and "6개월 이상 이유" in long and "먼저 만들 범위" in long
    assert "지시서를 쓰지 않았다" in long and "3개월 범위" not in long
    short = client.get("/ideas/22?view=memo").text
    assert "지시서를 쓰지 않았다" not in short


def test_card_filters_and_selection(web):
    client, _, _, _ = web
    for path in ["/?status=pending", "/?status=approved", "/?status=skipped", "/?kind=옮기기&kr=없음&bm=1",
                 "/?run=2", "/?run=999", "/?status=nope", "/ideas", "/runs?task=explore"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert EVIL not in r.text, path
    assert "AI 비용 대시보드" in client.get("/?status=pending&kind=옮기기").text      # 필터에 맞는 카드
    assert "AI 비용 대시보드" not in client.get("/?status=approved").text           # 승인한 카드 없음
    quiet = client.get("/?run=2").text                                               # 침묵 실행의 상세
    assert "왜 카드가 안 됐나" in quiet and "흔함 &lt;script&gt;" in quiet
    assert 'aria-current="true"' in client.get("/ideas").text                      # 첫 아이디어를 고른다


def test_card_type_filter_and_innovation_card(web):
    # 카드 종류 (사업·아이디어·혁신, 2026-12-12): 혁신 카드는 초안 없이 참고용으로 뜬다
    client, _, dsn, _ = web
    inno = {**_card(), "card_kind": "혁신", "reason": "혁신: 새 측정 방식", "idea_draft": None}
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO events (id, kind, company_id, status) VALUES (20, 'explore', 1, 'done')")
        c.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (20, 20, 'card', %s)",
                  (Jsonb({"thread_id": "explore-20", "output": inno}),))
    page = client.get("/?ck=혁신").text
    assert "혁신 카드는 참고용" in page and "무엇이 혁신적인가" in page
    assert "AI 비용 대시보드" not in page                     # 아이디어 카드는 걸러진다
    assert "AI 비용 대시보드" in client.get("/?ck=아이디어&status=pending").text
    assert client.get("/?ck=nope").status_code == 200

    # [내 아이디어로]: 카드 내용으로 채운 [직접 등록] 칸이 열리고, 등록하면 카드와 이어진다
    assert 'href="/ideas?from_run=20#new"' in page
    form = client.get("/ideas?from_run=20").text
    assert '<details class="more" id="new" open>' in form and 'name="from_run" value="20"' in form
    assert "혁신: 새 측정 방식" in form and "AI 비용 측정" in form and "Larridin의 혁신 카드에서 가져옴" in form
    assert "<details class=\"more\" id=\"new\" open>" not in client.get("/ideas?from_run=2").text  # 침묵은 카드가 아님
    r = client.post("/ideas", data={"title": "측정 SaaS", "from_run": "20"}, follow_redirects=False)
    assert r.status_code == 303
    with psycopg.connect(dsn) as c:
        iid, d = c.execute("SELECT id, data FROM ideas WHERE data->>'from_run_id' = '20'").fetchone()
        assert d["card_kind"] == "혁신" and d["via"] == "card"
        assert c.execute("SELECT 1 FROM events WHERE kind = 'validate' AND idea_id = %s", (iid,)).fetchone()
    assert f"내 아이디어 {iid} 보기" in client.get("/?ck=혁신").text
    assert client.post("/ideas", data={"title": "또", "from_run": "20"}).status_code == 409   # 두 번 잇지 않는다


def test_decide_runs_in_background(web):
    client, app, _, calls = web
    r = client.post("/actions/1/decide", data={"type": "approve", "next": "/#run-1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?msg=")
    _wait(app)
    assert calls == [(1, {"type": "approve"})]
    job = app.state.jobs.recent()[0]
    assert job.status == "done" and job.trace_id and not job.feedback_sent   # 키가 없으면 피드백을 보내지 않는다

    client.post("/actions/2/decide", data={"type": "reject", "message": "근거가 약함"})
    _wait(app)
    assert calls[-1] == (2, {"type": "reject", "message": "근거가 약함"})


def test_decide_edit(web):
    client, app, _, calls = web
    # 카드 화면의 초안 고치기
    client.post("/actions/1/decide", data={"type": "edit", "draft_title": "고친 제목", "draft_problem": "고친 문제"})
    _wait(app)
    action_id, decision = calls[-1]
    assert decision["type"] == "edit"
    assert decision["args"]["card"]["idea_draft"]["title"] == "고친 제목"
    assert decision["args"]["card"]["idea_draft"]["customer"] == "c"
    # JSON이 틀리면 결정하지 않고 사유를 보인다
    n = len(calls)
    r = client.post("/actions/2/decide", data={"type": "edit", "args": "{not json"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    r = client.post("/actions/2/decide", data={"type": "edit", "args": '{"idea_id": 5, "memo": {}}'},
                    follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert len(calls) == n


def test_react_toggle_and_origin(web):
    client, _, dsn, _ = web
    client.post("/cards/1/react", data={"kind": "skip"})
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT kind FROM decisions WHERE target = 'card' AND target_id = 1").fetchall() == [("skip",)]
    assert "넘긴 카드" in client.get("/").text
    client.post("/cards/1/react", data={"kind": "skip"})
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
    r = client.post("/cards/1/react", data={"kind": "bookmark"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    assert client.post("/cards/1/react", data={"kind": "nope"}).status_code == 400


def test_manual_idea_and_edit(web):
    client, _, dsn, _ = web
    r = client.post("/ideas", data={"title": "직접 쓴 아이디어", "problem": "문제", "note": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    idea_id = int(r.headers["location"].split("?")[0].rsplit("/", 1)[1])
    client.post(f"/ideas/{idea_id}", data={"title": "고친 아이디어", "problem": ""})
    with psycopg.connect(dsn) as c:
        src, data = c.execute("SELECT source, data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
        events = c.execute("SELECT kind, status, data->>'reason' FROM events WHERE idea_id = %s",
                           (idea_id,)).fetchall()
    assert src == "manual" and data["title"] == "고친 아이디어" and not data.get("problem")
    assert events == [("validate", "pending", "manual")]      # 대기 중이면 다시 넣지 않는다
    r = client.post("/ideas", data={"title": "  "}, follow_redirects=False)
    assert "err=" in r.headers["location"]


def test_companies_ledger_search_and_filters(web):
    """회사 장부: 판정 통과 회사 전부, 검색(한 줄 요약·키워드 등), 필터, 무한 스크롤 조각."""
    client, _, dsn, _ = web
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO companies (id, name_key, display_name, rec, first_seen_at) VALUES "
                  "(3, 'fab', 'FabEye', '추천', now() - interval '2 days'), (4, 'cash', 'CashBot', '제외', now() - interval '200 days')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                  "(20, 'bridge', 'funding_news', 'https://x.example/a?utm_source=y', 'h20', 'FabEye raises seed')")
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES "
                  "(20, 0, 3, 'kept', %s), (20, 1, 4, 'kept', %s)",
                  (Jsonb({"one_liner_ko": "공장 영상으로 조립 오류를 찾는다", "keywords_ko": ["조립 검사"], "category": "제조",
                          "target_customer_ko": "중소 제조사", "amount_usd": 2000000, "round": "seed"}),
                   Jsonb({"one_liner_ko": "가상자산 거래를 돕는다", "category": "핀테크", "investors": ["Acme VC"]})))
    page = client.get("/companies").text
    assert "FabEye" in page and "CashBot" in page and "Larridin" in page and "중소 제조사" in page
    assert "https://x.example/a" in page and "utm_source" not in page              # 기사 링크는 추적 쿼리를 뗀다
    r = client.get("/companies", params={"q": "조립 검사"}).text
    assert "FabEye" in r and "CashBot" not in r
    assert "CashBot" in client.get("/companies", params={"q": "acme"}).text        # 투자자로도 찾는다
    r = client.get("/companies", params={"rec": "추천", "period": "30"}).text
    assert "FabEye" in r and "CashBot" not in r and "Larridin" not in r
    assert "<b>FabEye</b>" not in client.get("/companies", params={"category": "핀테크"}).text   # 같은 기사 제목에는 나온다
    frag = client.get("/companies", params={"part": "rows", "offset": 0}).text
    assert "co-row" in frag and "<html" not in frag
    assert client.get("/companies", params={"rec": "nope", "sort": "x"}).status_code == 200


def test_profile_save(web):
    client, _, dsn, _ = web
    client.post("/profile", data={"interests": "AI 에이전트\n\n 제조 ", "skills": "백엔드"})
    with psycopg.connect(dsn) as c:
        data = c.execute("SELECT data FROM profile WHERE id = 1").fetchone()[0]
    assert data["interests"] == ["AI 에이전트", "제조"] and data["skills"] == ["백엔드"]
    assert data["not_interested"] == []
    assert "제조" in client.get("/profile").text


def test_langsmith_feedback_score():
    sent = []

    class Fake:
        def create_feedback(self, **kw):
            sent.append(kw)

    ls = LangSmith("p", enabled=True)
    ls._client = Fake()
    assert ls.send_decision("t1", "reject", "별로") and ls.send_decision("t2", "edit")
    assert [(s["trace_id"], s["key"], s["score"], s["comment"]) for s in sent] == \
        [("t1", "user_decision", 0, "별로"), ("t2", "user_decision", 1, None)]
    assert not LangSmith("p", enabled=False).send_decision("t", "approve")


def test_analysis_page(web):
    client, _, dsn, _ = web
    assert "아직 주제가 없다" in client.get("/analysis").text
    with psycopg.connect(dsn, autocommit=True) as c:
        tid = c.execute("INSERT INTO themes (name, data) VALUES (%s, %s) RETURNING id",
                        (EVIL, Jsonb({"description": EVIL}))).fetchone()[0]
        c.execute("UPDATE companies SET theme_id = %s, rec = '추천', first_seen_at = now() WHERE id = 1", (tid,))
        c.execute("UPDATE mentions SET data = data || %s WHERE company_id = 1",
                  (Jsonb({"category": "AI·데이터", "customer_type": "B2B", "country": "US"}),))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (10, 1, 2, 'kept', %s)",
                  (Jsonb({"one_liner_ko": EVIL, "category": "헬스케어", "customer_type": "nope"}),))
    for path in ["/analysis", "/analysis?scope=rec", "/analysis?period=30", "/analysis?scope=nope&period=x",
                 "/analysis?category=AI·데이터", f"/analysis?theme={tid}", "/analysis?customer=모름&country=모름"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert EVIL not in r.text and 'href="javascript:' not in r.text, path
    page = client.get("/analysis").text
    assert "회사 <strong>2</strong>곳 (추천 1)" in page and "&lt;script&gt;" in page
    rec = client.get("/analysis?scope=rec").text
    assert "회사 <strong>1</strong>곳" in rec and "Larridin" in rec
    picked = client.get("/analysis?category=헬스케어").text
    assert "Larridin" not in picked.split('id="companies"')[1]                  # 목록은 고른 산업만
    assert 'href="/analysis"' in picked or "/analysis?" in picked
    # 고른 산업을 다시 누르면 조건이 풀린다
    assert 'class="chip sm sel" href="/analysis"' in picked


def test_ideas_list_hides_card_candidates(web):
    """승인 전·거절한 카드 후보는 내 아이디어 목록과 사이드바 숫자에 들어가지 않는다 (DESIGN §2 ③)."""
    client, _, dsn, _ = web
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO ideas (id, source, active, data) VALUES (6, 'agent', false, %s), (7, 'agent', false, %s)",
                  (Jsonb({"title": "후보 아이디어", "candidate": True}),
                   Jsonb({"title": "거절한 후보", "candidate": True, "rejected": True})))
    page = client.get("/ideas").text
    assert "후보 아이디어" not in page and "거절한 후보" not in page
    assert 'title="내 아이디어 목록">1</span>' in page                         # 숫자 = 목록 줄 수
    assert page.count('class="row compact') == 1
    cand = client.get("/ideas/6").text                                          # 카드에서 여는 상세는 뜬다
    assert "카드 후보 · 승인 전 미리 검증" in cand


def test_memo_tab_skips_checkpoint_history(web, monkeypatch):
    """메모 탭은 판단 단계(체크포인트 이력)를 읽지 않는다. 추론 과정 탭에서만 읽는다."""
    from idea_radar.web import agentstate
    calls: list = []
    real = agentstate.thread_steps
    monkeypatch.setattr(agentstate, "thread_steps", lambda g, t: calls.append(t) or real(g, t))
    client, _, _, _ = web
    assert client.get("/ideas/5").status_code == 200 and calls == []
    assert client.get("/ideas/5?view=trace").status_code == 200 and calls == ["validate-3"]


def test_idea_archive_and_restore(web):
    """보관 ↔ 되살리기 (2026-12-13: 분석 탭은 기능과 함께 지웠다)."""
    client, app, dsn, _ = web
    # 보관 ↔ 되살리기. 보관하면 대기 중인 검증이 끝난다
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO events (id, kind, idea_id, status) VALUES (8, 'validate', 5, 'pending')")
    r = client.post("/ideas/5/archive", data={"note": " 하드웨어가  필요해 혼자 못 함 "}, follow_redirects=False)
    assert r.status_code == 303
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT active FROM ideas WHERE id = 5").fetchone()[0] is False
        # 보관 이유는 이력·취향 정리에 쓰인다
        assert c.execute("SELECT data->>'note' FROM decisions WHERE target = 'idea' AND target_id = 5 "
                         "AND kind = 'skip'").fetchone()[0] == "하드웨어가 필요해 혼자 못 함"
        assert c.execute("SELECT status, data->>'cancelled' FROM events WHERE id = 8").fetchone() == ("done", "보관한 아이디어")
    assert "되살리기" in client.get("/ideas/5").text and "보관됨" in client.get("/ideas").text
    assert "하드웨어가 필요해 혼자 못 함" in client.get("/profile").text       # 취향 정리를 기다리는 이유
    client.post("/ideas/5/archive")
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT active FROM ideas WHERE id = 5").fetchone()[0] is True
        assert c.execute("SELECT count(*) FROM decisions WHERE target = 'idea'").fetchone()[0] == 0


def test_long_lists_page_and_infinite_scroll(web):
    """카드함·기록·분석 회사 목록은 한 쪽(40줄)만 그리고, data-more 조각으로 이어 붙인다. 서버 검색은 전체에서."""
    from idea_radar.web.app import LIST_PAGE
    client, _, dsn, _ = web
    n_quiet = LIST_PAGE + 5
    with psycopg.connect(dsn) as c:
        for i in range(n_quiet):
            cid = 100 + i
            c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (%s, %s, %s)",
                      (cid, f"co{cid}", f"Quiet{cid}"))
            c.execute("INSERT INTO events (id, kind, company_id, status) VALUES (%s, 'explore', %s, 'done')",
                      (100 + i, cid))
            c.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (%s, %s, 'silent', %s)",
                      (100 + i, 100 + i, Jsonb({"output": {"action": "침묵", "reason": "흔함"}})))
    home = client.get("/").text
    assert home.count('class="qrow"') == LIST_PAGE and 'data-more="/?part=quiet&amp;offset=40"' in home
    frag = client.get("/?part=quiet&offset=40")
    assert frag.status_code == 200 and "<html" not in frag.text
    assert frag.text.count('class="qrow"') == n_quiet + 1 - LIST_PAGE and "data-more" not in frag.text   # +1: 원래 침묵 1건
    assert client.get("/?qn=80").text.count('class="qrow"') == n_quiet + 1                                  # JS 없이 더 보기
    # 서버 검색: 화면에 안 붙은 줄도 찾는다
    found = client.get("/?q=quiet144").text
    assert found.count('class="qrow"') == 1 and "Quiet144" in found
    # 뒤쪽 줄을 고르면 그 줄까지 그린다
    assert 'id="row-144"' in client.get("/?run=144").text
    # 기록: DB에서 한 쪽씩
    runs = client.get("/runs").text
    assert runs.count("<tr data-item") == LIST_PAGE and 'data-more="/runs?part=runs&amp;offset=40"' in runs
    rest = client.get("/runs?part=runs&offset=40").text
    assert rest.count("<tr data-item") == n_quiet + 3 - LIST_PAGE and "<html" not in rest
    assert client.get("/runs?q=quiet144").text.count("<tr data-item") == 1
    assert client.get("/runs?task=validate").text.count("<tr data-item") == 1


def test_analysis_chart_helpers():
    from datetime import datetime, timedelta, timezone

    from idea_radar.web import data
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(40):
        recent = i < 20
        rows.append({"id": i, "display_name": f"c{i}", "theme_id": (1 if (recent and i < 15) or (not recent and i < 23) else 2),
                     "first_seen_at": now - timedelta(days=3 if recent else 30), "category": "핀테크" if i % 2 else "AI·데이터",
                     "amount_usd": 1e6 * (i + 1) if i % 3 else None, "round": "시드" if i % 4 == 0 else None,
                     "round_key": ["seed", "series_a", "series_c", None][i % 4]})
    info = {1: {"name": "뜨는 주제"}, 2: {"name": "지는 주제"}}
    mo = data._momentum(rows, info)
    assert mo["n_recent"] == 20 and mo["n_prior"] == 20
    up = next(r for r in mo["rows"] if r["id"] == 1)
    assert up["recent"] == 75 and up["prior"] == 15 and up["sig"] and mo["rows"][0]["id"] == 1  # 15/20 vs 3/20
    assert data._momentum(rows[:22], info)["rows"] == []                                        # 그 전이 5곳 미만
    am = data._amounts(rows)
    assert all(0 <= p["f"] <= 1 for c in am["cats"] for p in c["points"])
    assert [t["v"] for t in am["ticks"]] == ["$1M", "$10M", "$100M"]
    st = data._stages(rows, ["AI·데이터", "핀테크"])
    ai = {p["key"]: p["n"] for p in st["rows"][0]["parts"]}
    assert ai == {"seed": 10, "b_plus": 10} and round(sum(p["pct"] for p in st["rows"][1]["parts"])) == 100


def test_force_quiet_run_to_card(web, monkeypatch):
    client, app, dsn, _ = web
    page = client.get("/?run=2").text
    assert 'action="/runs/2/force"' in page and "카드로 강제" in page
    assert client.post("/runs/1/force", data={"next": "/"}, follow_redirects=False).status_code == 409   # 카드가 된 실행은 안 된다
    assert client.post("/runs/99/force", data={"next": "/"}, follow_redirects=False).status_code == 404

    # 러너: 과제 문장 뒤에 "카드로 내라"를 붙이고 원래 실행을 forced_from으로 남긴다
    seen: list = []
    monkeypatch.setattr(Runner, "_invoke", lambda self, task, inp, event_id, run_id, thread_id, auto_rejects=0:
                        seen.append((task, inp["messages"][0]["content"], run_id)))
    r = client.post("/runs/2/force", data={"next": "/?run=2"}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    for _ in range(100):
        if seen:
            break
        time.sleep(0.02)
    task, msg, new_run = seen[0]
    assert task == "explore" and "company_id=2" in msg and "카드로 내라" in msg
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute("SELECT data->>'forced_from' FROM agent_runs WHERE id = %s", (new_run,)).fetchone()[0] == "2"
        c.execute("UPDATE agent_runs SET action = 'card', data = data || %s WHERE id = %s",
                  (Jsonb({"output": _card()}), new_run))
    time.sleep(0.05)
    quiet = client.get("/?run=2").text
    assert f"실행 #{new_run}</a>" in quiet and 'action="/runs/2/force"' not in quiet
    forced = client.get(f"/?run={new_run}").text
    assert ">강제</span>" in forced and "실행 #2</a>을 카드로 강제했다" in forced


def test_force_respects_budget(web, monkeypatch):
    client, app, _, _ = web
    from idea_radar import budget
    monkeypatch.setattr(budget, "spent_last_7_days", lambda conn: 10_000.0)
    r = client.post("/runs/2/force", data={"next": "/"}, follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]


def test_eval_label_page(web, monkeypatch, tmp_path):
    """탐색 라벨 화면 (2026-12-13): CSV 줄을 회사 소개와 함께 보여 주고, 누르면 CSV에 저장한다.
    에이전트 결과(카드 여부)는 숨긴다. 라벨은 card·silent·빈 값만."""
    from idea_radar import evals
    client, _, _, _ = web
    monkeypatch.setattr(evals, "EVAL_DIR", tmp_path)
    assert "라벨 파일이 없다" in client.get("/eval").text
    (tmp_path / "explore.csv").write_text(
        "company_id,name,country,rec,one_liner,label\n1,Larridin,,추천,AI 비용 측정,\n2,Other,,보류,x,\n", encoding="utf-8")
    page = client.get("/eval").text
    assert "0</strong> / 2" in page and "AI 비용 측정" in page and 'id="c1"' in page
    assert "탐색 기록" not in page and "카드 보기" not in page        # 에이전트 결과를 보여 주지 않는다
    r = client.post("/eval/explore/1", data={"label": "card", "next": "2"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/eval#c2"
    assert [x["label"] for x in evals.label_rows("explore")] == ["card", ""]
    assert "1</strong> / 2" in client.get("/eval").text
    assert client.post("/eval/explore/1", data={"label": "bogus"}).status_code == 400
    assert client.post("/eval/explore/99", data={"label": "card"}).status_code == 400
    client.post("/eval/explore/1", data={"label": ""})
    assert [x["label"] for x in evals.label_rows("explore")] == ["", ""]
