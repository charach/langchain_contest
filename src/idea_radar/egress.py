"""바깥 웹 요청의 유일한 출구 (DESIGN §4 "수집 예절"). LLM 호출(Anthropic SDK)만 예외다.

- User-Agent는 설정 값(net.user_agent)만 쓴다.
- 같은 사이트(등록 도메인)는 min_interval_sec 간격. robots.txt의 Crawl-delay가 더 길면 그 값을 쓴다.
- robots.txt는 호스트별로 robots_cache_hours 동안 캐시한다. 4xx면 전부 허용, 5xx·타임아웃이면 이번 실행에서
  그 호스트를 건너뛴다(Unavailable). official_api=True(키로 인증하는 공식 API와 arXiv 같은 공개 공식 API)는 robots를 보지 않는다 (간격·UA는 그대로).
- 타임아웃 연결 10초·읽기 20초. 5xx·연결 오류는 max_retries번 다시 보낸다.
  429는 Retry-After를 따르되 max_retry_after_sec보다 길면 이번 실행에서 포기한다.
- 조건부 GET(ETag·Last-Modified) → 304면 not_modified=True. 응답은 max_response_mb까지만 받는다.
- 봇 확인(Cloudflare challenge)이면 Blocked, 그 호스트는 이번 실행(이 Egress 인스턴스)에서 다시 요청하지 않는다.
- 리다이렉트는 직접 따라가며 단계마다 robots·간격·차단 호스트를 다시 본다.
여러 스레드에서 같이 써도 된다 (같은 사이트 요청은 사이트 잠금으로 차례로 보낸다).
"""

from __future__ import annotations

import email.utils
import json as _json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.robotparser import RobotFileParser

import httpx

from .config import Settings
from .normalize import registered_domain

MAX_REDIRECTS = 10
_REDIRECTS = (301, 302, 303, 307, 308)
_ACCEPT_LANGUAGE = "en,ko;q=0.8,ja;q=0.6,*;q=0.5"


_SECRET_PARAM = re.compile(r"([?&](?:servicekey|api_key|apikey|key|token|access_token)=)[^&#\s]*", re.I)


def redact(text: str) -> str:
    """URL 쿼리의 키 값을 가린다. 공식 API 키(KIPRIS ServiceKey, OpenAlex api_key)가 쿼리에 들어가므로
    오류 문장에 남기면 에이전트 도구 결과·체크포인트·trace로 키가 새어 나간다."""
    return _SECRET_PARAM.sub(r"\1***", text)


class EgressError(Exception):
    """egress 오류의 공통 부모. url·status(있으면)를 담는다. 문장과 url의 키 값은 가린다."""

    def __init__(self, message: str, *, url: str | None = None, status: int | None = None):
        super().__init__(redact(message))
        self.url = redact(url) if url else url
        self.status = status


class RobotsDisallowed(EgressError):
    """robots.txt가 금지한 경로."""


class Blocked(EgressError):
    """봇 확인(Cloudflare challenge 등)에 막힘. 이번 실행에서 그 호스트는 건너뛴다."""


class Unavailable(EgressError):
    """타임아웃·연결 오류·재시도 뒤 5xx·크기 초과·긴 Retry-After·robots.txt 확인 불가."""


class HTTPError(EgressError):
    """2xx·3xx·304가 아닌 최종 응답 (404·403 등). 재시도하지 않는다. body: 응답 앞부분 (API 오류 사유용)."""
    body: bytes = b""


class _Headers(dict):
    """키를 소문자로 두는 dict. get·[]·in은 대소문자를 가리지 않는다."""

    def __init__(self, items=()):
        super().__init__((k.lower(), v) for k, v in dict(items).items())

    def __getitem__(self, key: str) -> str:
        return super().__getitem__(key.lower())

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and super().__contains__(key.lower())

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key.lower(), default)


_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.I)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w.:-]+)|<\?xml[^>]+encoding=["']([\w.:-]+)""", re.I)


@dataclass
class Response:
    url: str                    # 리다이렉트를 따라간 최종 URL
    status: int
    headers: dict[str, str]     # 키는 소문자 (조회는 대소문자 무시)
    content: bytes
    not_modified: bool = False

    @property
    def text(self) -> str:
        enc = None
        m = _CHARSET.search(self.headers.get("content-type", "") or "")
        if m:
            enc = m.group(1)
        else:
            m2 = _META_CHARSET.search(self.content[:4096])
            if m2:
                enc = (m2.group(1) or m2.group(2)).decode("ascii", "ignore")
        try:
            return self.content.decode(enc or "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.content)


@dataclass
class _Raw:
    url: httpx.URL
    status: int
    headers: _Headers
    content: bytes


def _ua_token(ua: str) -> str:
    """'IdeaRadar/0.1 (...)' → robots 매칭용 이름 'IdeaRadar'."""
    parts = ua.split()
    return parts[0].split("/", 1)[0] if parts else "*"


def _is_challenge(raw: _Raw) -> bool:
    if raw.status < 400:
        return False
    if raw.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if raw.status in (403, 429, 503) and "cloudflare" in raw.headers.get("server", "").lower():
        head = raw.content[:20000]
        return b"challenge-platform" in head or b"<title>Just a moment" in head
    return False


def _retry_after(value: str | None) -> float:
    v = (value or "").strip()
    if not v:
        return 0.0
    if v.isdigit():
        return float(v)
    try:
        t = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return 0.0
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (t - datetime.now(timezone.utc)).total_seconds()


def _backoff(attempt: int) -> float:
    return float(2 ** (attempt + 1))


class Egress:
    """예절을 지키는 HTTP GET 클라이언트. transport·sleep·clock은 시험에서 바꿔 끼운다."""

    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] | None = None, clock: Callable[[], float] | None = None):
        net = settings["net"]
        self.user_agent: str = net["user_agent"]
        self.min_interval = float(net.get("min_interval_sec", 3))
        self.crawl_interval = float(net.get("crawl_interval_sec", self.min_interval))
        self.max_retries = int(net.get("max_retries", 2))
        self.max_retry_after = float(net.get("max_retry_after_sec", 60))
        self.max_bytes = int(float(net.get("max_response_mb", 5)) * 1024 * 1024)
        self.robots_ttl = float(net.get("robots_cache_hours", 24)) * 3600
        connect, read = float(net.get("connect_timeout_sec", 10)), float(net.get("read_timeout_sec", 20))
        self._client = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(read, connect=connect, read=read, write=read, pool=connect),
            follow_redirects=False,
            headers={"User-Agent": self.user_agent, "Accept-Language": _ACCEPT_LANGUAGE},
        )
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._ua = _ua_token(self.user_agent)
        self._mu = threading.Lock()
        self._site_locks: dict[str, threading.RLock] = {}
        self._last: dict[str, float] = {}
        self._robots: dict[str, tuple[RobotFileParser | None, float]] = {}
        self._down: set[str] = set()      # robots.txt를 확인할 수 없는 호스트 (이번 실행)
        self._blocked: set[str] = set()   # 봇 확인에 막힌 호스트 (이번 실행)

    # ── 바깥 인터페이스 ──

    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            official_api: bool = False, etag: str | None = None, last_modified: str | None = None,
            crawl: bool = False) -> Response:
        """GET 1번 (리다이렉트·재시도 포함). crawl=True면 크롤링 간격(crawl_interval_sec)을 쓴다."""
        target = httpx.URL(url)
        if params:
            target = target.copy_merge_params(params)
        if target.scheme not in ("http", "https") or not target.host:
            raise EgressError(f"잘못된 URL: {url}", url=url)
        hdrs = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent"}
        if etag:
            hdrs["If-None-Match"] = etag
        if last_modified:
            hdrs["If-Modified-Since"] = last_modified
        for _ in range(MAX_REDIRECTS + 1):
            raw = self._hop(target, hdrs, official_api=official_api, crawl=crawl)
            loc = raw.headers.get("location")
            if raw.status in _REDIRECTS and loc:
                target = raw.url.join(loc)
                if target.scheme not in ("http", "https"):
                    raise EgressError(f"이상한 리다이렉트: {target}", url=url)
                continue
            if raw.status == 304:
                return Response(str(raw.url), 304, raw.headers, b"", not_modified=True)
            if 200 <= raw.status < 300:
                return Response(str(raw.url), raw.status, raw.headers, raw.content)
            err = HTTPError(f"HTTP {raw.status}: {raw.url}", url=str(raw.url), status=raw.status)
            err.body = raw.content[:2000]
            raise err
        raise EgressError(f"리다이렉트가 너무 많음: {url}", url=url)

    def post_json(self, url: str, payload: Any, *, official_api: bool = False) -> Response:
        """POST(JSON) 1번. 키로 인증하는 공식 API(텔레그램 메시지 보내기 등)에만 쓴다. 리다이렉트는 따라가지 않는다.
        간격·UA·재시도는 GET과 같다."""
        if not official_api:
            raise EgressError("POST는 키로 인증하는 공식 API에만 쓴다", url=url)
        target = httpx.URL(url)
        if target.scheme != "https" or not target.host:
            raise EgressError(f"잘못된 URL: {url}", url=url)
        self._check_host(target)
        site = self._site(target)
        body = _json.dumps(payload, ensure_ascii=False).encode()
        with self._site_lock(site):
            raw = self._send(target, {"Content-Type": "application/json"}, site, self.min_interval,
                             method="POST", body=body)
        if 200 <= raw.status < 300:
            return Response(str(raw.url), raw.status, raw.headers, raw.content)
        err = HTTPError(f"HTTP {raw.status}: {raw.url}", url=str(raw.url), status=raw.status)
        err.body = raw.content[:2000]
        raise err

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "Egress":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── 내부 ──

    @staticmethod
    def _host_key(u: httpx.URL) -> str:
        return f"{u.scheme}://{u.netloc.decode('ascii', 'ignore').lower()}"

    @staticmethod
    def _site(u: httpx.URL) -> str:
        return registered_domain(u.host) or u.host

    def _site_lock(self, site: str) -> threading.RLock:
        with self._mu:
            lock = self._site_locks.get(site)
            if lock is None:
                lock = self._site_locks[site] = threading.RLock()
            return lock

    def _check_host(self, u: httpx.URL) -> None:
        key = self._host_key(u)
        with self._mu:
            if key in self._blocked:
                raise Blocked(f"봇 확인에 막혀 이번 실행에서 건너뛰는 호스트: {u.host}", url=str(u))
            if key in self._down:
                raise Unavailable(f"robots.txt를 확인할 수 없어 이번 실행에서 건너뛰는 호스트: {u.host}", url=str(u))

    def _hop(self, u: httpx.URL, headers: dict, *, official_api: bool, crawl: bool) -> _Raw:
        self._check_host(u)
        site = self._site(u)
        with self._site_lock(site):
            delay = 0.0
            if not official_api:
                rp = self._robots_for(u)
                if rp is not None:
                    if not rp.can_fetch(self._ua, str(u)):
                        raise RobotsDisallowed(f"robots.txt가 금지한 경로: {u}", url=str(u))
                    cd = rp.crawl_delay(self._ua)
                    delay = float(cd) if cd else 0.0
            interval = max(self.min_interval, self.crawl_interval if crawl else 0.0, delay)
            return self._send(u, headers, site, interval)

    def _wait(self, site: str, interval: float) -> None:
        with self._mu:
            last = self._last.get(site)
        if last is not None:
            w = last + interval - self._clock()
            if w > 0:
                self._sleep(w)
        with self._mu:
            self._last[site] = self._clock()  # 간격은 요청을 보낸 시각부터 잰다

    def _once(self, u: httpx.URL, headers: dict, method: str = "GET", body: bytes | None = None) -> _Raw:
        with self._client.stream(method, u, headers=headers, content=body) as r:
            n = r.headers.get("content-length")
            if n and n.isdigit() and int(n) > self.max_bytes:
                raise Unavailable(f"응답이 크기 상한({self.max_bytes >> 20}MB)을 넘음: {u}", url=str(u), status=r.status_code)
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > self.max_bytes:
                    raise Unavailable(f"응답이 크기 상한({self.max_bytes >> 20}MB)을 넘음: {u}", url=str(u),
                                      status=r.status_code)
            return _Raw(r.url, r.status_code, _Headers(r.headers.items()), bytes(buf))

    def _send(self, u: httpx.URL, headers: dict, site: str, interval: float, *, method: str = "GET",
              body: bytes | None = None) -> _Raw:
        """간격을 지키며 보내고, 5xx·연결 오류·429를 재시도한다. 사이트 잠금을 잡은 채로 부른다."""
        last_err: EgressError | None = None
        for attempt in range(self.max_retries + 1):
            self._wait(site, interval)
            pause = _backoff(attempt)
            try:
                raw = self._once(u, headers, method, body)
            except Unavailable:
                raise
            except httpx.HTTPError as e:  # 타임아웃·연결 오류
                last_err = Unavailable(f"{type(e).__name__}: {u}", url=str(u))
            else:
                if _is_challenge(raw):
                    with self._mu:
                        self._blocked.add(self._host_key(u))
                    raise Blocked(f"봇 확인(challenge) HTTP {raw.status}: {u}", url=str(u), status=raw.status)
                if raw.status == 429:
                    ra = _retry_after(raw.headers.get("retry-after"))
                    if ra > self.max_retry_after:
                        raise Unavailable(f"429 Retry-After {ra:.0f}초가 상한보다 김: {u}", url=str(u), status=429)
                    last_err = Unavailable(f"HTTP 429: {u}", url=str(u), status=429)
                    if ra > 0:
                        pause = ra
                elif raw.status >= 500:
                    last_err = Unavailable(f"HTTP {raw.status}: {u}", url=str(u), status=raw.status)
                else:
                    return raw
            if attempt < self.max_retries:
                self._sleep(pause)
        assert last_err is not None
        raise last_err

    def _robots_for(self, u: httpx.URL) -> RobotFileParser | None:
        """호스트의 robots.txt (None이면 전부 허용). 사이트 잠금을 잡은 채로 부른다."""
        key = self._host_key(u)
        with self._mu:
            hit = self._robots.get(key)
        if hit and self._clock() - hit[1] < self.robots_ttl:
            return hit[0]
        ru = httpx.URL(key + "/robots.txt")
        rp: RobotFileParser | None = None
        try:
            for _ in range(5):  # robots.txt 리다이렉트 (http→https, www 등)
                raw = self._send(ru, {}, self._site(ru), self.min_interval)
                loc = raw.headers.get("location")
                if raw.status in _REDIRECTS and loc:
                    ru = ru.join(loc)
                    continue
                break
            if 200 <= raw.status < 300:
                rp = RobotFileParser()
                rp.parse(raw.content.decode("utf-8", errors="replace").splitlines())
            elif 400 <= raw.status < 500:
                rp = None  # 4xx: 전부 허용
            else:
                raise Unavailable(f"robots.txt HTTP {raw.status}", url=str(ru), status=raw.status)
        except Blocked:
            # 봇 확인 페이지는 진짜 robots.txt가 아니다: 허용으로 보지 않고 캐시하지 않는다
            raise
        except EgressError as e:
            with self._mu:
                self._down.add(key)
            raise Unavailable(f"robots.txt를 확인할 수 없음 ({u.host}): {e}", url=str(u), status=e.status) from e
        with self._mu:
            self._robots[key] = (rp, self._clock())
        return rp
