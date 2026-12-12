"""egress 예절: robots·간격·재시도·429·조건부 GET·봇 확인·크기 상한 (가짜 전송, 네트워크 없음)."""

import httpx
import pytest

from idea_radar.config import Settings
from idea_radar.egress import Blocked, Egress, HTTPError, RobotsDisallowed, Unavailable

UA = "IdeaRadar/0.1 (test)"


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def make(handler, **net):
    raw = {"net": {"user_agent": UA, "min_interval_sec": 3, "crawl_interval_sec": 5, "max_retries": 2,
                   "max_retry_after_sec": 60, "max_response_mb": 1, "robots_cache_hours": 24, **net}}
    clock = Clock()
    calls: list[httpx.Request] = []

    def record(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return handler(req)

    eg = Egress(Settings(raw=raw, secrets={}), transport=httpx.MockTransport(record), sleep=clock.sleep, clock=clock)
    return eg, calls, clock


ROBOTS = "User-agent: *\nDisallow: /private\n\nUser-agent: IdeaRadar\nDisallow: /no-radar\nCrawl-delay: 7\n"


def test_robots_interval_and_user_agent():
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        return httpx.Response(200, text="ok")

    eg, calls, clock = make(h)
    r = eg.get("https://www.example.com/a", params={"q": "1"})
    assert r.status == 200 and r.text == "ok" and r.url == "https://www.example.com/a?q=1"
    assert all(c.headers["user-agent"] == UA for c in calls)
    with pytest.raises(RobotsDisallowed):
        eg.get("https://www.example.com/no-radar/x")
    # 같은 등록 도메인(다른 서브도메인)도 간격을 지킨다. Crawl-delay 7초가 기본 3초보다 길다
    clock.sleeps.clear()
    eg.get("https://www.example.com/b")
    assert clock.sleeps and clock.sleeps[-1] == pytest.approx(7)
    clock.sleeps.clear()
    eg.get("https://news.example.com/c")   # 다른 호스트: robots.txt를 새로 받는다 (Crawl-delay 7)
    assert sum(clock.sleeps) >= 3
    assert sum(1 for c in calls if c.url.path == "/robots.txt") == 2   # 호스트별 캐시


def test_official_api_skips_robots_but_keeps_interval():
    eg, calls, clock = make(lambda req: httpx.Response(200, json={"ok": True}))
    assert eg.get("https://api.example.org/v1", official_api=True).json() == {"ok": True}
    eg.get("https://api.example.org/v1", official_api=True)
    assert not any(c.url.path == "/robots.txt" for c in calls)
    assert clock.sleeps == [pytest.approx(3)]


def test_retries_5xx_then_unavailable_and_404():
    n = {"x": 0}

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)   # 4xx: 전부 허용
        if req.url.path == "/flaky":
            n["x"] += 1
            return httpx.Response(503 if n["x"] < 3 else 200, text="fine")
        if req.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(500)

    eg, calls, _ = make(h)
    assert eg.get("https://e.com/flaky").text == "fine"
    with pytest.raises(Unavailable) as ei:
        eg.get("https://e.com/down")
    assert ei.value.status == 500
    assert sum(1 for c in calls if c.url.path == "/down") == 3   # 처음 + 재시도 2회
    with pytest.raises(HTTPError) as ei:
        eg.get("https://e.com/missing")
    assert ei.value.status == 404


def test_429_retry_after():
    seq = iter([httpx.Response(429, headers={"Retry-After": "10"}), httpx.Response(200, text="ok")])

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/long":
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return next(seq)

    eg, _, clock = make(h)
    assert eg.get("https://e.com/short").text == "ok"
    assert 10 in clock.sleeps
    with pytest.raises(Unavailable):
        eg.get("https://e.com/long")


def test_conditional_get_and_size_cap():
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/big":
            return httpx.Response(200, content=b"x" * (2 * 1024 * 1024))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"v1"'}, text="<rss/>")

    eg, _, _ = make(h)
    r = eg.get("https://e.com/feed")
    assert r.headers["ETag"] == '"v1"' and not r.not_modified
    r2 = eg.get("https://e.com/feed", etag=r.headers["etag"])
    assert r2.not_modified and r2.status == 304 and r2.content == b""
    with pytest.raises(Unavailable):
        eg.get("https://e.com/big")


def test_challenge_blocks_host_for_run_and_redirect_rechecks_robots():
    def h(req):
        if req.url.host == "cf.example.com":
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment")
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /secret\n")
        if req.url.path == "/go":
            return httpx.Response(302, headers={"Location": "/secret/page"})
        return httpx.Response(200)

    eg, calls, _ = make(h)
    with pytest.raises(Blocked):
        eg.get("https://cf.example.com/a")
    before = len(calls)
    with pytest.raises(Blocked):
        eg.get("https://cf.example.com/b")
    assert len(calls) == before   # 이번 실행에서는 다시 요청하지 않는다
    with pytest.raises(RobotsDisallowed):
        eg.get("https://r.example.net/go")
    assert not any(c.url.path == "/secret/page" for c in calls)


def test_error_messages_hide_api_keys():
    from idea_radar.egress import HTTPError, redact
    url = "https://plus.kipris.or.kr/openapi/rest/x?word=robot&ServiceKey=SECRET123&page=1"
    assert redact(url) == "https://plus.kipris.or.kr/openapi/rest/x?word=robot&ServiceKey=***&page=1"
    assert redact("https://api.openalex.org/works?search=a&api_key=K9") == "https://api.openalex.org/works?search=a&api_key=***"
    e = HTTPError(f"HTTP 500: {url}", url=url, status=500)
    assert "SECRET123" not in str(e) and "SECRET123" not in e.url and "word=robot" in str(e)
