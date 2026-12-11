"""특허·논문 클라이언트: 파싱·캐시·judge 대조 (바깥 요청 없이 MockTransport)."""

import httpx

from idea_radar import config, db, judge
from idea_radar.egress import Egress
from idea_radar.prior_art import PriorArt, openalex_abstract

KIPRIS_SEARCH = """<?xml version="1.0" encoding="UTF-8"?><response><header><successYN>Y</successYN>
<resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header><body><items><item>
<indexNo>1</indexNo><registerStatus>등록</registerStatus><inventionTitle>작업자 동작 분석 장치</inventionTitle>
<ipcNumber>G06T 7/20 | G06Q 50/04</ipcNumber><applicationNumber>1020210012345</applicationNumber>
<applicationDate>20210128</applicationDate><astrtCont>영상에서 작업자의 관절 위치를 추정하여 표준 작업 시간을 산출한다.</astrtCont>
<applicantName>주식회사 예시</applicantName></item></items></body>
<count><numOfRows>10</numOfRows><pageNo>1</pageNo><totalCount>1</totalCount></count></response>"""

OPENALEX = {"meta": {"count": 1}, "results": [{
    "id": "https://openalex.org/W123", "display_name": "Pose-based assembly time estimation",
    "publication_year": 2023, "publication_date": "2023-05-01", "cited_by_count": 42,
    "primary_location": {"landing_page_url": "https://example.org/p", "source": {"display_name": "J. Mfg"}},
    "abstract_inverted_index": {"We": [0], "estimate": [1], "assembly": [2], "time": [3]}}]}

ARXIV = """<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"
xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" xmlns:arxiv="http://arxiv.org/schemas/atom">
<opensearch:totalResults>1</opensearch:totalResults><entry><id>http://arxiv.org/abs/2401.01234v2</id>
<published>2024-01-03T00:00:00Z</published><title>Video  motion
 study</title><summary>We study motion from video.</summary><author><name>A. B</name></author>
<arxiv:primary_category term="cs.CV"/></entry></feed>"""


def handler(calls):
    def h(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if "kipris" in req.url.host:
            assert req.url.params["ServiceKey"] == "k"
            return httpx.Response(200, content=KIPRIS_SEARCH.encode(), headers={"content-type": "text/xml"})
        if "openalex" in req.url.host:
            return httpx.Response(200, json=OPENALEX)
        return httpx.Response(200, content=ARXIV.encode(), headers={"content-type": "application/atom+xml"})
    return h


def test_prior_art(temp_dsn):
    s = config.load()
    s.secrets.clear()
    s.secrets["KIPRIS_SERVICE_KEY"] = "k"
    calls: list[str] = []
    eg = Egress(s, transport=httpx.MockTransport(handler(calls)), sleep=lambda _: None)
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        pa = PriorArt(s, conn, eg)
        r = pa.search_patents("작업 동작 분석")
        assert r["items"][0]["application_number"] == "1020210012345"
        assert r["items"][0]["application_date"] == "2021-01-28"
        n = len(calls)
        assert pa.search_patents("작업 동작 분석") == r and len(calls) == n  # 캐시
        p = pa.search_papers("assembly time")
        assert p["items"][0]["paper_id"] == "W123" and p["items"][0]["abstract"] == "We estimate assembly time"
        a = pa.search_papers("motion", source="arxiv")
        assert a["items"][0]["paper_id"] == "arxiv:2401.01234" and a["items"][0]["title"] == "Video motion study"

        res = judge.JudgeResult()
        judge.check_evidence(conn, res, "H7", "patent", "1020210012345", "관절 위치를 추정하여", None)
        judge.check_evidence(conn, res, "H8", "paper", "W123", "estimate assembly time", None)
        assert res.passed, res.errors
        judge.check_evidence(conn, res, "H8", "paper", "W999", "x", None)
        assert not res.passed


def test_abstract():
    assert openalex_abstract({"b": [1], "a": [0, 2]}) == "a b a"
    assert openalex_abstract(None) == ""


def test_arxiv_follows_api_terms_not_robots(temp_dsn):
    """export.arxiv.org의 robots.txt는 전체 금지지만, arXiv API는 공개 공식 API라 약관을 따른다 (2026-12-11 결정)."""
    calls: list[str] = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, content=ARXIV.encode(), headers={"content-type": "application/atom+xml"})

    s = config.load()
    eg = Egress(s, transport=httpx.MockTransport(h), sleep=lambda _: None)
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        a = PriorArt(s, conn, eg).search_papers("motion", source="arxiv")
    assert a["items"][0]["paper_id"] == "arxiv:2401.01234"
    assert not any(c.endswith("/robots.txt") for c in calls)
