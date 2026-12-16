"""수집 회차: 가짜 사이트(네트워크 없음) → items·fetch_log·sources 상태, 중복·사전 차단·원문 보강."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import psycopg
import pytest

from idea_radar import db, judge, normalize
from idea_radar.collect import run_collect
from idea_radar.collect.fetchers import KST, parse_feed
from idea_radar.config import Settings
from idea_radar.egress import Egress

NOW = datetime.now(timezone.utc)
YEAR = str(NOW.astimezone(KST).year)


def rfc(dt: datetime) -> str:
    return format_datetime(dt)


def rss(*items: tuple[str, str, str, datetime]) -> str:
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link><guid>{link}</guid><pubDate>{rfc(d)}</pubDate>"
        f"<description>{desc}</description><category>Funding</category></item>" for t, link, desc, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'


TWIN = "Acme raises $5M seed round to fix nurse scheduling"
ALPHA = rss(
    (TWIN, "https://alpha.example.com/acme?utm_source=rss", "Acme, a nurse scheduling startup, raised $5M.", NOW),
    ("Weekly newsletter: what we read this week", "https://alpha.example.com/nl", "Links and thoughts.", NOW),
    ("VC firm closes Fund III at $50M for seed bets", "https://alpha.example.com/fund", "A new fund.", NOW),
    ("Oldco raises $1M seed after long silence", "https://alpha.example.com/old", "Old news.", NOW - timedelta(days=60)),
)
BETA = rss((TWIN + " - Beta News", "https://beta.example.com/acme", "Acme raised money.", NOW - timedelta(hours=5)))
KR = rss(("플래닛, 시리즈A 50억원 투자 유치", "https://kr.example.kr/1", "투자 유치", NOW))
ARTICLE = "<html><body><nav>menu</nav><article>" + "<p>" + ("Acme builds scheduling software for nurses. " * 10) + \
    "</p></article></body></html>"
SITEMAP = f"""<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
 xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url><loc>https://sm.example.cn/x</loc>
 <news:news><news:publication_date>{NOW.isoformat()}</news:publication_date>
 <news:title>Startup X raises $10M Series A</news:title></news:news></url></urlset>"""
PRIZE_PAGE = "<html><body><nav>n</nav><h1>Example Prize winners</h1><p>Grand prize: FlowGuard (water sensors).</p></body></html>"



def handler(req: httpx.Request) -> httpx.Response:
    u = str(req.url)
    if req.url.path == "/robots.txt":
        return httpx.Response(404)
    if u == "https://alpha.example.com/feed":
        if req.headers.get("if-none-match") == '"a1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"a1"'}, text=ALPHA)
    pages = {"https://beta.example.com/feed": BETA, "https://kr.example.kr/feed": KR,
             "https://beta.example.com/acme": ARTICLE, "https://sm.example.cn/news-sitemap.xml": SITEMAP,
             "https://prize.example.org/winners": PRIZE_PAGE}
    if u in pages:
        return httpx.Response(200, text=pages[u])
    return httpx.Response(500)


def row(sid, fetch_type="rss", signal="funding_news", country="US", tier="2", feed_url="", adapter="", lang="en"):
    return {"source_id": sid, "country": country, "name": sid, "url": "", "feed_url": feed_url,
            "fetch_type": fetch_type, "signal": signal, "lang": lang, "tier": tier, "paywall": "n", "active": "y",
            "scope": "", "adapter": adapter, "permission": "ok"}


ROWS = [
    row("alpha", feed_url="https://alpha.example.com/feed"),
    row("beta", tier="1", feed_url="https://beta.example.com/feed"),
    row("krnews", country="KR", lang="ko", feed_url="https://kr.example.kr/feed"),
    row("broken", feed_url="https://broken.example.com/feed"),
    row("sm", fetch_type="crawl", adapter="news_sitemap"),
    row("prize", fetch_type="crawl", signal="pitch_winner", adapter="annual_winners_page"),
    row("nocfg", fetch_type="crawl", signal="pitch_winner", adapter="annual_winners_page"),
    {**row("denied", feed_url="https://alpha.example.com/feed"), "permission": "denied"},
]
ADAPTERS = {
    "sm": {"url": "https://sm.example.cn/news-sitemap.xml"},
    "prize": {"event": "Example Prize", "pages": {YEAR: "https://prize.example.org/winners",
                                                   "2001": "https://prize.example.org/old"}},
    "nocfg": {"pages": {}},
}
RAW = {
    "max_tier": 3, "kr_index_max_tier": 2,
    "cycle": {"window_days": 7, "max_age_days": 30},
    "net": {"user_agent": "IdeaRadar/0.1 (test)", "min_interval_sec": 3, "max_retries": 2, "max_workers": 4},
    "sources": {"disable_after_failures": 3, "zero_item_runs_as_failure": 2, "reprobe_days": 30},
    "enrich_body": {"enabled": True, "min_chars": 400, "max_chars": 6000, "max_per_run": 200},
}


@pytest.fixture
def conn(temp_dsn):
    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        yield c


def collect(conn, now=NOW):
    settings = Settings(raw=RAW, secrets={})
    with Egress(settings, transport=httpx.MockTransport(handler), sleep=lambda s: None) as eg:
        return run_collect(conn, settings, eg, now=now, csv_rows=ROWS, adapters=ADAPTERS)


def items(conn) -> dict[str, tuple]:
    rows = conn.execute("SELECT url, status, data->>'status_reason', dup_of, id, signal, data FROM items").fetchall()
    return {r[0]: r[1:] for r in rows}


HN = {"hits": [
    {"objectID": "101", "title": "Launch HN: FlowDesk (YC F26) \u2013 Invoices for plumbers", "url": "https://flowdesk.example",
     "created_at": (NOW - timedelta(days=3)).isoformat(), "author": "someone",
     "story_text": "Hi, we built <a href=\"https://flowdesk.example\">FlowDesk</a>.<p>It writes invoices for plumbers."},
    {"objectID": "102", "title": "Launch HN posts are getting longer", "created_at": NOW.isoformat(), "story_text": ""},
]}


def test_hn_launch(conn):
    import json

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert req.url.host == "hn.algolia.com"   # news.ycombinator.com은 열지 않는다 (원문 보강도)
        return httpx.Response(200, text=json.dumps(HN))
    rows = [row("hn", fetch_type="crawl", signal="launch", country="GLOBAL", adapter="hn_search")]
    opts = {"hn": {"url": "https://hn.algolia.com/api/v1/search_by_date?tags=launch_hn", "title_re": r"^Launch HN:.*\(YC",
                   "detail_re": r"\(YC ([A-Z]+\d+)\)", "detail_prefix": "Y Combinator "}}
    settings = Settings(raw=RAW, secrets={})
    for _ in range(2):   # 두 번째 수집은 같은 글을 다시 넣지 않는다
        with Egress(settings, transport=httpx.MockTransport(h), sleep=lambda s: None) as eg:
            run_collect(conn, settings, eg, now=NOW, csv_rows=rows, adapters=opts)
    it = items(conn)
    status, _, _, _, signal, data = it.pop("https://news.ycombinator.com/item?id=101")
    assert status == "new" and signal == "launch"   # 투자 낱말이 없어도 A단계로 간다
    assert data["signal_detail"] == "Y Combinator F26" and "writes invoices" in data["body"]
    assert data["event_at"].startswith((NOW - timedelta(days=3)).date().isoformat())
    assert "someone" not in str(data)
    assert not it   # 회사 출시 글이 아닌 것은 담지 않는다


def test_collect_cycle(conn):
    rep = collect(conn)
    by = {s.source_id: s for s in rep.sources}
    assert "denied" not in by and "nocfg" in by and by["nocfg"].outcome == "skipped"
    assert by["broken"].outcome == "http_error" and by["broken"].http_status == 500
    assert by["alpha"].found == 4 and by["alpha"].new == 4

    it = items(conn)
    # 같은 기사(제목 키 같고 3일 안): tier가 높은 beta가 대표
    beta_id = it["https://beta.example.com/acme"][3]
    assert it["https://alpha.example.com/acme?utm_source=rss"][:3] == ("dup", "title_twin", beta_id)
    assert it["https://beta.example.com/acme"][0] == "new"
    assert it["https://alpha.example.com/nl"][:2] == ("prefiltered", "no_funding_detail")
    assert it["https://alpha.example.com/fund"][:2] == ("prefiltered", "not_startup_news")
    assert it["https://alpha.example.com/old"][:2] == ("archived", "too_old")
    assert it["https://kr.example.kr/1"][0] == "kr_index"
    assert it["https://sm.example.cn/x"][0] == "new"
    # 연간 결과 페이지: 올해 것만, 페이지 글이 항목 1건
    prize = it["https://prize.example.org/winners"]
    assert prize[0] == "new" and prize[4] == "pitch_winner" and "FlowGuard" in prize[5]["body"]
    assert prize[5]["annual"] is True and prize[5]["year"] == YEAR
    assert "https://prize.example.org/old" not in it
    # 원문 보강: 요약이 짧은 A단계 대상 기사
    beta = it["https://beta.example.com/acme"][5]
    assert "nurses" in beta["body"] and beta["body_fetched_at"]
    # 가져온 장부와 같은 키 규칙
    url_hash = conn.execute("SELECT url_hash FROM items WHERE url = %s",
                            ("https://alpha.example.com/acme?utm_source=rss",)).fetchone()[0]
    assert url_hash == normalize.url_hash("https://alpha.example.com/acme")
    for k in ("body", "lang", "country", "is_kr", "event_at", "external_id", "status_reason", "source_name"):
        assert k in beta

    st = dict(conn.execute("SELECT source_id, consecutive_failures FROM sources").fetchall())
    assert st["broken"] == 1 and st["alpha"] == 0
    alpha_data = conn.execute("SELECT data FROM sources WHERE source_id = 'alpha'").fetchone()[0]
    assert alpha_data["etag"] == '"a1"'
    logs = conn.execute("SELECT source_id, outcome FROM fetch_log").fetchall()
    assert ("alpha", "ok") in logs and ("broken", "http_error") in logs and ("nocfg", "skipped") in logs

    # 두 번째 회차: 조건부 GET, 같은 기사는 다시 들어오지 않고, 연간 페이지는 월 1회만 본다
    rep2 = collect(conn, NOW + timedelta(hours=1))
    by2 = {s.source_id: s for s in rep2.sources}
    assert by2["alpha"].outcome == "not_modified"
    assert by2["beta"].found == 1 and by2["beta"].new == 0
    assert by2["prize"].outcome == "ok" and by2["prize"].found == 0
    assert conn.execute("SELECT consecutive_failures FROM sources WHERE source_id = 'broken'").fetchone()[0] == 2
    # 세 번째 실패에서 자동 비활성화
    rep3 = collect(conn, NOW + timedelta(hours=2))
    assert "broken" in rep3.disabled
    rep4 = collect(conn, NOW + timedelta(hours=3))
    assert {s.source_id: s.outcome for s in rep4.sources}["broken"] == "skipped"


def test_prefilter_rules_and_parsers():
    rules = judge.load_prefilter_rules()   # 실제 config/patterns.yaml·exclude.yaml이 컴파일되는지도 본다
    assert judge.prefilter_reason("Acme raises $5M", "", "funding_news", rules) is None
    assert judge.prefilter_reason("株式会社XがシリーズAで資金調達", "", "funding_news", rules) is None
    assert judge.prefilter_reason("Acme launches an app", "no money", "funding_news", rules) == "no_funding_detail"
    assert judge.prefilter_reason("Top 10 startups to watch", "$5M", "pitch_winner", rules) == "not_startup_news"
    with pytest.raises(Exception):
        parse_feed(b"<html><body>not a feed</body></html>")
    assert normalize.title_key("Acme raises $12M - TechCrunch") == normalize.title_key("ACME Raises $12M")


def test_collect_often_uses_setting_and_skips_while_cycle_runs(temp_dsn, monkeypatch):
    """회차 사이 수집 (DESIGN §4 "자주 받는 소스", 2026-12-14): 설정의 소스만 받고, 회차가 잠금을 잡고 있으면 건너뛴다."""
    import argparse

    from idea_radar import cli, config, db
    monkeypatch.setenv("IDEA_RADAR_DSN", temp_dsn)
    s = config.load()
    seen = []
    monkeypatch.setattr(cli, "_collect", lambda settings, only: seen.append(only) or 0)
    args = argparse.Namespace(only=None, often=True)
    assert cli.cmd_collect(s, args) == 0 and seen == [set(s.raw["collect_often"]["sources"])]
    assert "prtimes-rss" in seen[0]
    with db.run_lock(s.dsn, wait=True):                # 회차가 돌고 있다
        assert cli.cmd_collect(s, args) == 0 and len(seen) == 1
    assert cli.cmd_collect(s, args) == 0 and len(seen) == 2   # 끝나면 다시 받는다
    assert cli.cmd_collect(s, argparse.Namespace(only="bridge", often=True)) == 2
