import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import db, judge
from idea_radar.schemas import (Evidence, Existing, Experiment, ExploreOutput, Hypothesis, IdeaDraft, Insight,
                                Match, Novelty, PriorArt, SelfCheck, ValidateOutput, WatchOutput, Affected)

BODY = "Larridin は現地時間2日、Pelion Ventures が主導するシリーズ A ラウンドで3,000万ドルを調達したと発表した。 It measures “AI spend” and outcomes."


def test_quote_in():
    assert judge.quote_in("Pelion Ventures が主導する", BODY)
    assert judge.quote_in("Larridin は 現地時間 2日", BODY)                 # 띄어쓰기 차이
    assert judge.quote_in('measures "AI spend" and outcomes', BODY)          # 따옴표 차이
    assert judge.quote_in("Larridin は現地時間2日 … 3,000万ドルを調達", BODY)  # 말줄임표 조각
    assert not judge.quote_in("3,000万ドルを調達 … Larridin は現地時間", BODY)  # 순서가 틀림
    assert not judge.quote_in("Sequoia が主導する", BODY)
    assert not judge.quote_in("ドル", BODY)                                  # 너무 짧음


@pytest.fixture
def conn(temp_dsn):
    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        c.execute("INSERT INTO companies (id, name_key, display_name) VALUES (1, 'larridin', 'Larridin'), (2, 'other', 'Other')")
        c.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title, data) VALUES "
                  "(10, 'bridge', 'funding_news', 'u1', 'h1', 'Larridin raises', %s), "
                  "(11, 'bridge', 'funding_news', 'u2', 'h2', 'Other raises', %s)",
                  (Jsonb({"body": BODY}), Jsonb({"body": "Other builds robots for farms."})))
        c.execute("INSERT INTO mentions (item_id, idx, company_id, decision) VALUES (10, 0, 1, 'kept'), (11, 0, 2, 'kept')")
        c.execute("INSERT INTO ideas (id, source, data) VALUES (5, 'manual', '{}')")
        yield c


DRAFT = IdeaDraft(title="t", problem="p", customer="c", approach="a", why_now="w", korea_diff="k")


def _card(quote="Pelion Ventures が主導する", item_id=10, similar=(2,), kind="아이디어", draft=DRAFT):
    return ExploreOutput(
        action="카드", card_kind=kind, reason="r",
        novelty=Novelty(similar_in_ledger=list(similar), kr_exists="없음", note="n"),
        insights=[Insight(kind="옮기기", text="t", item_id=item_id, evidence_quote=quote)],
        idea_draft=draft)


def test_explore_card(conn):
    assert judge.judge_explore(conn, _card(), 1).passed
    r = judge.judge_explore(conn, _card(quote="Sequoia が主導するラウンド"), 1)
    assert not r.passed and "원문에 없음" in r.summary()
    r = judge.judge_explore(conn, _card(item_id=11, quote="Other builds robots for farms"), 1)
    assert not r.passed and "이 회사 기사가 아님" in r.summary()
    assert not judge.judge_explore(conn, _card(similar=(99,)), 1).passed


def test_explore_card_kinds(conn):
    # 사업 카드도 초안이 있어야 하고, 혁신 카드는 초안 없이 참고용으로만 낸다 (DESIGN §2 ①)
    assert judge.judge_explore(conn, _card(kind="사업"), 1).passed
    assert "초안이 없음" in judge.judge_explore(conn, _card(kind="사업", draft=None), 1).summary()
    assert judge.judge_explore(conn, _card(kind="혁신", draft=None), 1).passed
    assert not judge.judge_explore(conn, _card(kind="혁신"), 1).passed
    assert "카드 종류" in judge.judge_explore(conn, _card(kind=None), 1).summary()


def test_explore_existing_card_is_update_and_skip_blocks(conn):
    conn.execute("INSERT INTO events (id, kind, company_id) VALUES (1, 'explore', 1)")
    conn.execute("INSERT INTO agent_runs (id, event_id, action) VALUES (7, 1, 'card')")
    r = judge.judge_explore(conn, _card(), 1)
    assert r.passed and r.update_of == 7
    conn.execute("INSERT INTO decisions (target, target_id, kind) VALUES ('card', 7, 'skip')")
    assert not judge.judge_explore(conn, _card(), 1).passed


def _memo(ev_quote="3,000万ドルを調達", target="H2"):
    return ValidateOutput(
        verdict="조건부", condition="H2가 확인되면",
        hypotheses=[Hypothesis(id="H1", status="모름", claim="c"),
                    Hypothesis(id="H2", status="지지", claim="c",
                               evidence=[Evidence(kind="ledger", ref_id="10", quote=ev_quote)])],
        existing=[Existing(company_id=1, level="비슷함", same="s", diff="d", item_id=10,
                           evidence_quote="Pelion Ventures が主導する")],
        prior_art=PriorArt(tech_startup=False, skipped_reason="운영형"),
        next_experiments=[Experiment(target_hypothesis=target, method="m", detail="d")],
        coverage_note="c", self_check=SelfCheck(passed=True, rounds=1))


def test_validate(conn):
    r = judge.judge_validate(conn, _memo(), run_id=None)
    assert r.passed and r.warnings           # 다음 실험 1개라 경고만
    assert not judge.judge_validate(conn, _memo(ev_quote="1億円を調達した"), None).passed
    assert not judge.judge_validate(conn, _memo(target="H9"), None).passed


def test_validate_verdict_consistency(conn):
    def with_verdict(verdict, condition="", h1="모름"):
        m = _memo()
        m.verdict, m.condition = verdict, condition
        m.hypotheses[0] = Hypothesis(id="H1", status=h1, claim="c",
                                     evidence=[] if h1 == "모름" else
                                     [Evidence(kind="ledger", ref_id="10", quote="3,000万ドルを調達")])
        return judge.judge_validate(conn, m, None)

    assert with_verdict("해볼 만함").passed
    assert not with_verdict("해볼 만함", h1="반박").passed        # 반박이 있는데 해볼 만함
    assert with_verdict("접기 권장", h1="반박").passed
    assert not with_verdict("접기 권장").passed                    # 반박이 없는데 접기 권장
    assert not with_verdict("조건부", "고객 인터뷰에서 확인되면").passed   # 가설 번호 없음
    assert not with_verdict("조건부", "H9가 확인되면").passed       # 메모에 없는 가설
    assert with_verdict("조건부", "H1이 확인되면 해볼 만함, 아니면 접기").passed


def test_validate_web_evidence_counted(conn):
    conn.execute("INSERT INTO events (id, kind, idea_id) VALUES (2, 'validate', 5)")
    conn.execute("INSERT INTO agent_runs (id, event_id) VALUES (8, 2)")
    conn.execute("INSERT INTO web_evidence (run_id, url, data) VALUES (8, 'https://ex.com/a', %s)",
                 (Jsonb({"title": "Market", "quote": "The market grew 40% in 2026 according to the survey."}),))
    m = _memo()
    m.hypotheses[0] = Hypothesis(id="H1", status="지지", claim="c",
                                 evidence=[Evidence(kind="web", ref_id="https://ex.com/a", quote="market grew 40% in 2026")])
    r = judge.judge_validate(conn, m, run_id=8)
    assert r.passed and r.web_evidence == 1
    assert not judge.judge_validate(conn, m, run_id=None).passed


def test_watch(conn):
    ok = WatchOutput(action="제안", reason="r", match=Match(company_id=1, idea_id=5, item_id=10,
                     evidence_quote="Pelion Ventures が主導する"),
                     affected=[Affected(hypothesis_id="H4", change="반박 추가")], memo_patch="p")
    assert judge.judge_watch(conn, ok, 1, 5).passed
    assert not judge.judge_watch(conn, ok, 2, 5).passed
    assert judge.judge_watch(conn, WatchOutput(action="침묵", reason="키워드만 같음"), 1, 5).passed
