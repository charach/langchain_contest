"""수집 회차: 가짜 사이트(네트워크 없음) → items·fetch_log·sources 상태, 중복·사전 차단·원문 보강."""

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import psycopg
import pytest

from idea_radar import db, judge, normalize
from idea_radar.collect import run_collect
from idea_radar.collect.fetchers import KST, parse_feed, prize_from_text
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


def rsc(*objs: dict) -> str:
    payload = json.dumps("".join(json.dumps(o, separators=(",", ":")) for o in objs))
    return f"<html><script>self.__next_f.push([1,{payload}])</script></html>"


LABLAB_EVENTS = rsc({"id": "e1", "slug": "agents-hack", "endAt": "2026-12-01", "name": "Agents Hack",
                     "description": "Prize pool: $20,000", "_count": {"participants": 500}},
                    {"id": "e2", "slug": "tiny-hack", "endAt": "2026-12-01", "name": "Tiny", "description": "fun",
                     "_count": {"participants": 50}})
LABLAB_WINNERS = rsc(
    {"id": "p1", "slug": "medbot", "title": "MedBot", "shortDescription": "AI triage", "eventPosition": "WINNERS",
     "event": {"slug": "agents-hack", "name": "Agents Hack"}, "team": {"slug": "team-x"}},
    {"id": "p2", "slug": "fin", "title": "Finalist", "shortDescription": "x", "eventPosition": "FINALISTS",
     "event": {"slug": "agents-hack", "name": "Agents Hack"}, "team": {"slug": "team-y"}},
    {"id": "p3", "slug": "small", "title": "Small", "shortDescription": "x", "eventPosition": "WINNERS",
     "event": {"slug": "tiny-hack", "name": "Tiny"}, "team": {"slug": "team-z"}})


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
             "https://prize.example.org/winners": PRIZE_PAGE, "https://lablab.build/ai-hackathons": LABLAB_EVENTS,
             "https://lablab.build/apps/recent-winners": LABLAB_WINNERS,
             "https://lablab.build/ai-hackathons/tiny-hack": "<html>no prize info</html>"}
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
    {**row("lablab-ai", fetch_type="crawl", signal="hackathon_winner", adapter="lablab"),
     "url": "https://lablab.build/ai-hackathons"},
    row("nocfg", fetch_type="crawl", signal="pitch_winner", adapter="annual_winners_page"),
    {**row("denied", feed_url="https://alpha.example.com/feed"), "permission": "denied"},
]
ADAPTERS = {
    "sm": {"url": "https://sm.example.cn/news-sitemap.xml"},
    "prize": {"event": "Example Prize", "pages": {YEAR: "https://prize.example.org/winners",
                                                   "2001": "https://prize.example.org/old"}},
    "lablab-ai": {"positions": ["WINNERS", "TOP_2", "TOP_3"], "winners_url": "https://lablab.build/apps/recent-winners"},
    "nocfg": {"pages": {}},
}
RAW = {
    "max_tier": 3, "kr_index_max_tier": 2,
    "cycle": {"window_days": 7, "max_age_days": 30},
    "net": {"user_agent": "IdeaRadar/0.1 (test)", "min_interval_sec": 3, "max_retries": 2, "max_workers": 4},
    "sources": {"disable_after_failures": 3, "zero_item_runs_as_failure": 2, "reprobe_days": 30},
    "hackathon": {"require_prize": True, "min_registrants": 200, "min_prize_usd": 10000},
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
    # lablab: 상금 기준을 넘는 대회의 수상작만 (결선·소규모 대회 제외)
    lab = [u for u in it if "lablab.build" in u]
    assert lab == ["https://lablab.build/ai-hackathons/agents-hack/team-x/medbot"]
    lab_data = it[lab[0]][5]
    assert lab_data["is_winner"] and lab_data["prize_usd"] == 20000 and lab_data["external_id"] == "lablab:p1"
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
    assert judge.prefilter_reason("Acme launches an app", "", "hackathon_winner", rules) is None
    assert judge.prefilter_reason("Top 10 startups to watch", "$5M", "pitch_winner", rules) == "not_startup_news"
    assert judge.hackathon_passes_size(50, 20000, True, RAW["hackathon"])
    assert not judge.hackathon_passes_size(5000, 0, False, RAW["hackathon"])
    assert prize_from_text("🏆 $10,000 Prize Pool ($5k cash + $5k credits)") == (10000, True)
    assert prize_from_text("$150k in prizes") == (150000, True)
    with pytest.raises(Exception):
        parse_feed(b"<html><body>not a feed</body></html>")
    assert normalize.title_key("Acme raises $12M - TechCrunch") == normalize.title_key("ACME Raises $12M")
