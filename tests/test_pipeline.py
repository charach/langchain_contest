"""배치 파이프라인 (A·C·B) 시험. 가짜 Anthropic 클라이언트를 쓴다 (네트워크·API·비용 없음)."""

import json
from types import SimpleNamespace as NS

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import companies, config, db, judge
from idea_radar.pipeline import run, stages
from idea_radar.pipeline.llm import BatchAPI

BODY = ("Berlin-based Lumora raised a €3.5 million seed round led by Northfield Capital to help dental clinics "
        "automate insurance claims. Kettlewise, the London logistics startup, closed a $120 million Series C.")


def test_name_key_and_domain():
    assert companies.name_key("Acme Health GmbH") == "acmehealth"
    assert companies.name_key("株式会社ミモザケア") == "ミモザケア"
    assert companies.name_key("Kettle Labs, Inc.") == "kettlelabs"
    assert companies.registered_domain("https://app.foo.co.uk/x") == "foo.co.uk"
    assert companies.registered_domain("www.lumora.de") == "lumora.de"
    assert companies.registered_domain("https://github.com/x/y") is None


def test_judge_mention_rules():
    rules = judge.MentionRules(big_keys=frozenset({"google"}), max_round_rank=judge.ROUND_RANK["series_b"],
                               max_amount_usd=50e6, noise_titles=())
    base = {"company_name": "Lumora", "evidence_quote": "Lumora raised a €3.5 million seed round", "round": "seed",
            "amount": 3.5e6, "investors": [], "company_type": "startup", "country": "DE"}

    def j(m=None, signal="funding_news", funding=True, kr=False):
        return judge.judge_mention({**base, **(m or {})}, signal=signal, title="t", text=BODY,
                                   is_funding_event=funding, source_is_kr=kr, rules=rules)

    assert j() == ("kept", None)
    assert j({"company_name": ""}) == ("discarded", "no_company")
    assert j({"company_name": "Zentrix"}) == ("discarded", "name_not_in_text")
    assert j({"evidence_quote": "Lumora raised $90 million from Sequoia"}) == ("discarded", "evidence_mismatch")
    # 제목과 본문을 이어 붙인 인용도 문장마다 원문에 있으면 통과
    assert j({"evidence_quote": "Lumora raised a €3.5 million seed round. Kettlewise, the London logistics startup"})[0] == "kept"
    assert j(kr=True) == ("kr_index", None)
    big = judge.judge_mention({**base, "company_name": "Google", "evidence_quote": "Google raised a $3 million seed"},
                              signal="funding_news", title="t", text="Google raised a $3 million seed round.",
                              is_funding_event=True, source_is_kr=False, rules=rules)
    assert big == ("discarded", "big_company")
    assert j({"company_type": "investor"}) == ("discarded", "not_startup")
    assert j({"round": "series_c"}) == ("discarded", "too_late_stage")
    assert j({"amount_usd": 120e6}) == ("discarded", "too_late_stage")
    assert j(funding=False) == ("discarded", "not_funding_event")
    assert j({"round": None, "amount": None}) == ("discarded", "no_funding_detail")
    assert j({"is_winner": False}, signal="pitch_winner") == ("discarded", "not_winner")
    assert j({"is_winner": True}, signal="pitch_winner") == ("kept", None)
    # 출시 글(launch)은 투자·수상 정보가 없어도 남긴다. 나머지 규칙은 같다
    assert j({"round": None, "amount": None}, signal="launch", funding=False) == ("kept", None)
    assert j({"round": "series_c"}, signal="launch", funding=False) == ("discarded", "too_late_stage")
    assert j({"evidence_quote": "Lumora launched on Mars"}, signal="launch", funding=False)[1] == "evidence_mismatch"
    assert judge.to_usd(1.7e8, "JPY") == pytest.approx(1.7e8 * 0.0066)


# ── 가짜 클라이언트 ──

def _msg(payload, stop="end_turn"):
    return NS(stop_reason=stop,
              content=[NS(type="thinking", thinking=""), NS(type="text", text=json.dumps(payload, ensure_ascii=False))],
              usage=NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=500, cache_creation_input_tokens=0,
                       cache_creation=None, server_tool_use=None))


class FakeBatches:
    def __init__(self, responder, prefix="msgbatch_"):
        self.responder = responder
        self.prefix = prefix
        self.created: dict[str, list[dict]] = {}

    def create(self, requests):
        bid = f"{self.prefix}{len(self.created) + 1}"
        self.created[bid] = list(requests)
        return NS(id=bid, processing_status="in_progress")

    def retrieve(self, batch_id):
        return NS(id=batch_id, processing_status="ended",
                  request_counts=NS(processing=0, succeeded=len(self.created[batch_id]), errored=0, canceled=0, expired=0))

    def results(self, batch_id):
        for r in self.created[batch_id]:
            out = self.responder(r["custom_id"], r["params"])
            if out == "errored":
                yield NS(custom_id=r["custom_id"],
                         result=NS(type="errored", error=NS(error=NS(type="api_error", message="boom"))))
            else:
                yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=_msg(out)))


def fake_api(responder, prefix="msgbatch_"):
    batches = FakeBatches(responder, prefix)
    return BatchAPI(NS(messages=NS(batches=batches))), batches


MENTION = {"company_name": "Lumora", "company_name_native": None, "website": "https://www.lumora.de",
           "country": "DE", "one_liner_ko": "치과가 보험 청구를 자동으로 처리하게 해 준다", "target_customer_ko": "치과 의원",
           "customer_type": "B2B", "category": "헬스케어", "round": "seed", "amount": 3500000, "currency": "EUR",
           "investors": ["Northfield Capital"], "award_prize": None, "is_winner": None,
           "evidence_quote": "Berlin-based Lumora raised a €3.5 million seed round led by Northfield Capital",
           "keywords_ko": ["치과", "보험 청구"], "company_type": "startup"}


def responder(custom_id, params):
    stage = custom_id[0]
    if stage == "a":
        late = {**MENTION, "company_name": "Kettlewise", "website": None, "country": "GB", "round": "series_c",
                "amount": 120e6, "currency": "USD",
                "evidence_quote": "Kettlewise, the London logistics startup, closed a $120 million Series C"}
        return {"is_funding_event": True, "mentions": [MENTION, late]}
    if stage == "c":
        return {"rec": "추천", "rec_reason": "치과 보험 청구 자동화를 한국 치과용으로 좁힐 수 있다."}
    if stage == "t":
        ids = [int(x.split(" | ")[0]) for x in params["messages"][0]["content"].split("곳, id | 산업 | 한 줄 요약):\n")[1]
               .splitlines() if x.strip()]
        return {"new_themes": [{"key": "N1", "name": "치과 보험 청구 자동화", "description": "치과의 보험 청구를 대신한다"}],
                "assignments": [{"company_id": i, "theme": "N1"} for i in ids]}
    return {"business": {"text": "치과 보험 청구 자동화", "from": "article"},
            "product": {"text": "청구 자동화 SaaS", "from": "article"},
            "bm": {"text": "치과가 구독료를 내는 것으로 보인다.", "from": "inferred"}, "competitors": [],
            "kr_similar": "비슷함", "matches": [{"name": "덴탈청구", "from": "db", "candidate_id": 1, "note": "같은 문제"}],
            "reason_ko": "비슷한 한국 서비스가 있다."}


@pytest.fixture
def settings():
    s = config.load()
    raw = dict(s.raw) | {"llm": dict(s["llm"]) | {"batch_poll_sec": 0}}
    return config.Settings(raw=raw, secrets={})


@pytest.fixture
def conn(temp_dsn):
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        c.execute("INSERT INTO sources (source_id, active, fetch_type, signal, data) VALUES "
                  "('eu-news', true, 'rss', 'funding_news', %s)", (Jsonb({"csv": {"name": "EU News", "country": "DE"}}),))
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, summary, status, published_at, data) "
                  "VALUES (1, 'eu-news', 'funding_news', 'https://eu.example/a', 'h1', 'Lumora raises seed', '', 'new', "
                  "now(), %s)", (Jsonb({"body": BODY}),))
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, summary, status, published_at) "
                  "VALUES (2, 'platum', 'funding_news', 'https://platum.kr/1', 'h2', '덴탈청구, 치과 보험 청구 자동화 출시', "
                  "'치과 보험 청구를 자동으로', 'kr_index', now())")
        yield c


def test_pipeline_end_to_end(conn, settings):
    api, batches = fake_api(responder)
    rep = run.run(conn, settings, api, sleep=lambda s: None)
    assert [s for s, _ in rep.submitted] == ["a", "c", "t", "b"], rep.lines

    # 요청 모양: 구조화 출력, 고정 시스템 프롬프트 캐시, thinking·tool_choice 없음, 단계별 모델
    reqs = {bid: r for bid, r in batches.created.items()}
    a_req = reqs["msgbatch_1"][0]
    assert a_req["custom_id"] == "a-1"
    p = a_req["params"]
    assert p["model"] == "claude-haiku-5-5"
    assert p["output_config"]["format"]["type"] == "json_schema"
    assert p["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert p["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "thinking" not in p and "tool_choice" not in p
    c_req = reqs["msgbatch_2"][0]["params"]
    assert c_req["model"] == "claude-sonnet-5-5"
    assert list(c_req["output_config"]["format"]["schema"]["properties"]) == ["rec", "rec_reason"]
    t_req = reqs["msgbatch_3"][0]
    assert t_req["custom_id"].startswith("t-") and "모드: build" in t_req["params"]["messages"][0]["content"]
    b_req = reqs["msgbatch_4"][0]["params"]
    assert "덴탈청구" in b_req["messages"][0]["content"]          # 한국 후보 (kr_index 전문 검색)

    # 기사·언급·회사
    assert conn.execute("SELECT status, data->'extraction'->>'n_mentions' FROM items WHERE id = 1").fetchone() == (
        "extracted", "2")
    ms = conn.execute("SELECT idx, decision, discard_reason, company_id IS NOT NULL, data->>'amount_usd' "
                      "FROM mentions WHERE item_id = 1 ORDER BY idx").fetchall()
    assert ms[0][:4] == (0, "kept", None, True) and float(ms[0][4]) == pytest.approx(3.5e6 * 1.08)
    assert ms[1][:4] == (1, "discarded", "too_late_stage", False)
    c = conn.execute("SELECT id, name_key, domain, rec, kr_similar, data FROM companies").fetchall()
    assert len(c) == 1
    cid, key, dom, rec, kr, data = c[0]
    assert (key, dom, rec, kr) == ("lumora", "lumora.de", "추천", "비슷함")
    assert data["rec_reason"] and data["rec_ver"] == "c-0.4" and data["profile"]["bm"]["from"] == "inferred"
    assert data["kr_candidates"][0]["item_id"] == 2 and data["kr_matches"][0]["item_id"] == 2
    assert data["signals"] == ["funding_news: Seed · €3.5M · Northfield Capital (EU News)"]
    assert not any(k in data for k in ("rec_batch", "kr_batch"))

    # 에이전트로 넘기는 이벤트
    assert conn.execute("SELECT kind, company_id, status, data->>'trigger' FROM events").fetchall() == [
        ("explore", cid, "pending", "new_company")]

    # 배치 기록: 실제 사용량 비용, 요청 id ↔ 대상
    bs = conn.execute("SELECT stage, status, cost_usd, data FROM llm_batches ORDER BY id").fetchall()
    assert [(b[0], b[1]) for b in bs] == [("a", "ended"), ("c", "ended"), ("t", "ended"), ("b", "ended")]
    assert all(float(b[2]) > 0 for b in bs)
    assert bs[0][3]["targets"] == {"a-1": {"item_id": 1, "prompt_ver": "a-0.4"}}
    assert bs[0][3]["usage"]["output_tokens"] == 200 and bs[0][3]["counts"]["ok"] == 1

    # 다시 돌려도 낼 일이 없고, 같은 배치를 다시 회수해도 두 번 적용하지 않는다
    assert run.run(conn, settings, api, sleep=lambda s: None).submitted == []
    rep2 = run.Report()
    b1 = conn.execute("SELECT data FROM llm_batches WHERE batch_id = 'msgbatch_1'").fetchone()[0]
    run.apply_batch(conn, settings, api, "msgbatch_1", "a", b1, rep2)
    assert rep2.applied["a_skipped"] == 1 and rep2.applied["a_ok"] == 0
    assert conn.execute("SELECT count(*) FROM mentions").fetchone()[0] == 2

    # 같은 회사의 새 기사 → 같은 회사에 묶이고, 에이전트가 침묵·갱신을 판단하도록 새 기사 이벤트
    conn.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, status, data) VALUES "
                 "(3, 'eu-news', 'funding_news', 'https://eu.example/b', 'h3', 'Lumora', 'new', %s)",
                 (Jsonb({"body": BODY}),))
    conn.execute("UPDATE events SET status = 'done'")
    run.run(conn, settings, api, sleep=lambda s: None)
    assert conn.execute("SELECT count(*) FROM companies").fetchone()[0] == 1
    assert conn.execute("SELECT data->>'trigger', data->>'item_id' FROM events WHERE status = 'pending'").fetchall() == [
        ("new_article", "3")]


@pytest.mark.parametrize("rec, explored", [("혁신", True), ("제외", False)])
def test_innovation_rec_goes_to_explore(conn, settings, rec, explored):
    # 혁신(직접은 못 하지만 혁신적, 2026-12-12)도 추천처럼 B단계와 탐색으로 간다. 제외는 멈춘다
    def resp(custom_id, params):
        if custom_id[0] == "c":
            return {"rec": rec, "rec_reason": "r"}
        return responder(custom_id, params)
    api, _ = fake_api(resp)
    rep = run.run(conn, settings, api, sleep=lambda s: None)
    assert ("b" in [s for s, _ in rep.submitted]) is explored
    assert conn.execute("SELECT rec FROM companies").fetchone()[0] == rec
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'explore'").fetchone()[0] == int(explored)


def test_failures_retry_and_budget(conn, settings):
    api, batches = fake_api(lambda cid, p: "errored")
    run.submit(conn, settings, api, only=("a",))
    run.collect(conn, settings, api)
    st = conn.execute("SELECT status, data->>'llm_attempts', data ? 'llm_batch' FROM items WHERE id = 1").fetchone()
    assert st == ("llm_pending", "1", False)            # 다시 낼 수 있다
    for _ in range(2):
        run.submit(conn, settings, api, only=("a",))
        run.collect(conn, settings, api)
    assert conn.execute("SELECT status FROM items WHERE id = 1").fetchone()[0] == "llm_error"
    assert len(batches.created) == 3                     # max_attempts 3번 뒤에는 내지 않는다
    assert run.submit(conn, settings, api).submitted == []

    # 예산이 모자라면 제출하지 않는다
    conn.execute("UPDATE items SET status = 'new', data = '{\"body\": \"x\"}' WHERE id = 1")
    poor = config.Settings(raw=dict(settings.raw) | {"llm": dict(settings["llm"]) | {"weekly_budget_usd": 0}},
                           secrets={})
    rep = run.submit(conn, poor, api, only=("a",))
    assert rep.submitted == [] and "주간 예산 부족" in rep.lines[0]
    assert len(batches.created) == 3


def test_company_upsert_dedup(conn):
    with conn.transaction():
        a = companies.upsert(conn, display_name="Lumora GmbH", website=None, country="de")
        b = companies.upsert(conn, display_name="LUMORA", website="https://lumora.de", country=None)
        c = companies.upsert(conn, display_name="Lumora", website="lumora.de/en", country=None)
        d = companies.upsert(conn, display_name="Lumora", website="https://lumora.io", country=None)
    assert a == b == c          # 이름 키로 찾고, 도메인이 생기면 채운다
    assert d != a               # 이름이 같아도 도메인이 다르면 다른 회사
    assert conn.execute("SELECT country, domain FROM companies WHERE id = %s", (a,)).fetchone() == ("DE", "lumora.de")


def _kept_company(conn, cid, one_liner, category="헬스케어"):
    conn.execute("INSERT INTO companies (id, name_key, display_name) VALUES (%s, %s, %s)", (cid, f"c{cid}", f"C{cid}"))
    conn.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (1, %s, %s, 'kept', %s)",
                 (cid, cid, Jsonb({"one_liner_ko": one_liner, "category": category})))


def test_themes_build_then_assign(conn, settings):
    _kept_company(conn, 1, "치과 보험 청구를 자동화한다")
    _kept_company(conn, 2, "병원 보험 청구를 자동화한다")
    _kept_company(conn, 3, "공장 작업자 동작을 영상으로 분석한다", "AI·데이터")

    def build(custom_id, params):
        return {"new_themes": [{"key": "N1", "name": "의료 보험 청구 자동화", "description": "d"},
                               {"key": "N2", "name": "기타", "description": "d"}],
                "assignments": [{"company_id": 1, "theme": "N1"}, {"company_id": 2, "theme": "N1"},
                                {"company_id": 3, "theme": "N9"}]}          # 없는 주제 → 배정 안 됨
    api, batches = fake_api(build)
    run.run(conn, settings, api, sleep=lambda s: None, only=("t",))
    rows = dict(conn.execute("SELECT c.id, t.name FROM companies c LEFT JOIN themes t ON t.id = c.theme_id").fetchall())
    assert rows[1] == rows[2] == "의료 보험 청구 자동화"
    # 3은 배정 실패로 시도 횟수가 올라가 다시 나간다 (max_attempts까지)
    assert rows[3] is None
    n_t = len(batches.created)
    assert n_t == settings["llm"]["max_attempts"]
    assert conn.execute("SELECT (data->>'theme_attempts')::int FROM companies WHERE id = 3").fetchone()[0] == n_t

    # assign: 기존 주제 key(T<id>)를 받아 새 회사만 붙인다
    _kept_company(conn, 4, "약국 보험 청구를 자동화한다")
    _kept_company(conn, 5, "반려견 산책을 중개한다", "생활·소비자앱")
    tid = conn.execute("SELECT id FROM themes WHERE name = '의료 보험 청구 자동화'").fetchone()[0]
    seen = {}

    def assign(custom_id, params):
        seen["user"] = params["messages"][0]["content"]
        return {"new_themes": [], "assignments": [{"company_id": 4, "theme": f"T{tid}"},
                                                  {"company_id": 5, "theme": "기타"}]}   # key 대신 이름
    api2, _ = fake_api(assign, prefix="msgbatch_b")
    run.run(conn, settings, api2, sleep=lambda s: None, only=("t",))
    assert "모드: assign" in seen["user"] and f"T{tid} | 의료 보험 청구 자동화" in seen["user"]
    assert "4 | 헬스케어 | 약국 보험 청구를 자동화한다" in seen["user"] and "\n1 | " not in seen["user"]
    assert conn.execute("SELECT theme_id FROM companies WHERE id = 4").fetchone()[0] == tid
    assert conn.execute("SELECT t.name FROM companies c JOIN themes t ON t.id = c.theme_id WHERE c.id = 5"
                        ).fetchone()[0] == "기타"

    # rebuild: 주제를 지우면 theme_id가 비고 시도 횟수도 지워진다
    stages.rebuild_themes(conn)
    assert conn.execute("SELECT count(*) FROM companies WHERE theme_id IS NOT NULL OR data ? 'theme_attempts'"
                        ).fetchone()[0] == 0


def test_stage_caps_and_excluded_signals():
    """판정 4c·4d (2026-12-13 결정): 시리즈 A·$20M까지, 해커톤 수상작은 받지 않는다. 기본 설정 파일 값을 본다."""
    rules = judge.load_mention_rules()
    assert rules.max_round_rank == judge.ROUND_RANK["series_a"] and rules.max_amount_usd == 20e6
    assert "hackathon_winner" in rules.exclude_signals
    base = {"company_name": "Lumora", "evidence_quote": "Lumora raised a €3.5 million seed round", "round": "seed",
            "amount": 3.5e6, "investors": [], "company_type": "startup", "country": "DE", "is_winner": True}

    def j(m=None, signal="funding_news"):
        return judge.judge_mention({**base, **(m or {})}, signal=signal, title="t", text=BODY,
                                   is_funding_event=True, source_is_kr=False, rules=rules)

    assert j({"round": "series_a", "amount_usd": 20e6}) == ("kept", None)
    assert j({"round": "series_b"}) == ("discarded", "too_late_stage")
    assert j({"amount_usd": 21e6}) == ("discarded", "too_late_stage")
    assert j(signal="hackathon_winner") == ("discarded", "signal_off")
    assert j(signal="pitch_winner") == ("kept", None)


def test_rejudge(temp_dsn):
    rules = judge.MentionRules(big_keys=frozenset(), max_round_rank=judge.ROUND_RANK["series_a"],
                               max_amount_usd=20e6, noise_titles=(), exclude_signals=frozenset({"hackathon_winner"}))
    with psycopg.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        for n, sig in enumerate(["funding_news", "funding_news", "hackathon_winner", "funding_news"], 1):
            conn.execute("INSERT INTO items (id, source_id, signal, url, url_hash) VALUES (%s, 's', %s, %s, %s)",
                         (n, sig, f"https://x/{n}", f"h{n}"))
        for cid in (1, 2, 3):
            conn.execute("INSERT INTO companies (id, name_key, display_name) VALUES (%s, %s, %s)", (cid, f"c{cid}", f"C{cid}"))
        # 회사 1: 시드(남음) + 시리즈 B(폐기) → 회사는 남는다 / 회사 2: 해커톤뿐 → 빠진다 / 회사 3: $30M → 빠진다
        for mid, item, cid, data in [(1, 1, 1, {"round": "seed"}), (2, 2, 1, {"round": "series_b"}),
                                     (3, 3, 2, {}), (4, 4, 3, {"amount_usd": 30e6})]:
            conn.execute("INSERT INTO mentions (id, item_id, idx, company_id, decision, data) VALUES (%s,%s,0,%s,'kept',%s)",
                         (mid, item, cid, Jsonb(data)))
        conn.execute("INSERT INTO events (kind, company_id) VALUES ('explore', 2), ('explore', 1)")

        preview = judge.rejudge(conn, rules, dry_run=True)
        assert preview == {"checked": 4, "dropped": {"too_late_stage": 2, "signal_off": 1}, "companies_gone": 2,
                           "events_closed": 0}
        assert conn.execute("SELECT count(*) FROM mentions WHERE decision = 'kept'").fetchone()[0] == 4

        res = judge.rejudge(conn, rules)
        assert res == {**preview, "events_closed": 1}
        got = dict(conn.execute("SELECT id, discard_reason FROM mentions WHERE decision = 'discarded'").fetchall())
        assert got == {2: "too_late_stage", 3: "signal_off", 4: "too_late_stage"}
        assert conn.execute("SELECT data->'rejudged'->>'from' FROM mentions WHERE id = 3").fetchone()[0] == "kept"
        ev = dict(conn.execute("SELECT company_id, status FROM events").fetchall())
        assert ev == {2: "done", 1: "pending"}   # 회사 1은 시드 언급이 남아 탐색 대기도 남는다
        assert judge.rejudge(conn, rules)["dropped"] == {}   # 다시 돌려도 바뀌는 것 없음
