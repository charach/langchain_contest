"""수집기: fetch_type·adapter별로 소스 1곳을 읽어 항목 목록을 돌려준다 (DB는 건드리지 않는다).

- rss: 피드(조건부 GET). 본문은 피드가 주는 content:encoded만 쓴다 (원문 보강은 cycle.enrich_bodies).
- crawl + news_sitemap: Google 뉴스 사이트맵 (제목·게시일·URL만).
- crawl + annual_winners_page: 연도별 결과 페이지를 월 1회 보고, 글이 바뀌면 페이지 글을 항목 1건으로 (수상 기업 추출은 LLM).
- crawl + lablab: 최근 수상작 중 규모 기준(settings hackathon)을 넘는 대회의 1~3등.
소스·옵션은 config/sources.csv와 config/adapters.yaml로만 정한다. 바깥 요청은 egress로만 한다.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import feedparser

from .. import judge
from ..egress import Egress
from ..normalize import collapse, truncate
from .text import page_text, strip_html

KST = timezone(timedelta(hours=9))
SUMMARY_MAX = 2000
BODY_MAX = 6000
ANNUAL_TEXT_MAX = 30000
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"


class SkipSource(Exception):
    """설정이 없거나 아직 없는 어댑터: 실패로 세지 않고 건너뛴다."""


class ParseError(Exception):
    """응답을 해석할 수 없음 (피드가 아님·엔트리 0개·페이지 구조 변경)."""


@dataclass
class Item:
    url: str
    title: str
    summary: str = ""
    body: str = ""
    external_id: str = ""
    published_at: datetime | None = None
    signal_detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    dedup_key: str = ""   # 비면 정규화 URL로 url_hash를 만든다


@dataclass
class Source:
    """수집기에 넘기는 소스 1곳 (CSV 행 + adapters.yaml 옵션 + 저장된 상태)."""
    id: str
    row: dict[str, str]
    options: dict[str, Any]
    state: dict[str, Any]              # sources.data.state (어댑터 커서)
    settings: dict[str, Any]
    now: datetime
    etag: str | None = None
    last_modified: str | None = None

    @property
    def fetch_type(self) -> str:
        return self.row.get("fetch_type", "")

    @property
    def adapter(self) -> str:
        return self.row.get("adapter", "")

    @property
    def scope(self) -> str:
        if self.row.get("scope"):
            return self.row["scope"]
        return {"partial": "feed_only", "y": "skip"}.get(self.row.get("paywall", ""), "full")


@dataclass
class FetchResult:
    items: list[Item] = field(default_factory=list)
    not_modified: bool = False
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    quiet: bool = False                 # 0건이 정상인 실행 (월 1회 확인을 건너뜀·바뀐 것 없음)
    requests: int = 0
    state: dict[str, Any] = field(default_factory=dict)   # 바뀐 어댑터 상태 (키 단위로 덮어쓴다)
    notes: list[str] = field(default_factory=list)


def _utc(t) -> datetime | None:
    return datetime(*t[:6], tzinfo=timezone.utc) if t else None


def parse_time(s: str | None) -> datetime | None:
    """흔한 날짜 형식 (ISO 8601, RFC 1123, 날짜만)."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        t = parsedate_to_datetime(s)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ── rss ──

def parse_feed(content: bytes, scope: str = "full") -> list[Item]:
    """RSS·Atom 본문을 항목으로. 피드가 아니거나 엔트리가 0개면 ParseError."""
    fp = feedparser.parse(content)
    if not fp.entries:
        if fp.bozo:
            raise ParseError(f"피드 해석 실패: {fp.get('bozo_exception')}")
        raise ParseError("피드 엔트리 0개")
    out: list[Item] = []
    for e in fp.entries:
        link = (e.get("link") or "").strip()
        if not link:
            link = next((lk.get("href", "") for lk in e.get("links", []) if lk.get("href")), "")
        if not link:
            continue
        content_html = e["content"][0].get("value", "") if e.get("content") else ""
        summary_html = e.get("summary") or content_html
        it = Item(url=link, title=strip_html(e.get("title", "")), external_id=(e.get("id") or "").strip() or link,
                  summary=truncate(strip_html(summary_html), SUMMARY_MAX))
        if scope == "full" and content_html:
            it.body = truncate(strip_html(content_html), BODY_MAX)
        it.published_at = _utc(e.get("published_parsed")) or _utc(e.get("updated_parsed"))
        cats = [t.get("term") for t in e.get("tags", []) if t.get("term")]
        if cats:
            it.data["categories"] = cats
        out.append(it)
    if not out:
        raise ParseError("링크가 있는 엔트리 0개")
    return out


def fetch_rss(eg: Egress, src: Source) -> FetchResult:
    feed_url = src.row.get("feed_url", "")
    if not feed_url:
        raise SkipSource("feed_url 없음")
    resp = eg.get(feed_url, headers={"Accept": FEED_ACCEPT}, etag=src.etag, last_modified=src.last_modified)
    res = FetchResult(http_status=resp.status, requests=1, etag=resp.headers.get("etag"),
                      last_modified=resp.headers.get("last-modified"))
    if resp.not_modified:
        res.not_modified = True
        return res
    res.items = parse_feed(resp.content, src.scope)
    return res


# ── news_sitemap ──

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, *path: str) -> str:
    cur: ET.Element | None = el
    for name in path:
        cur = next((c for c in cur if _local(c.tag) == name), None) if cur is not None else None
    return (cur.text or "").strip() if cur is not None else ""


def parse_sitemap(content: bytes) -> tuple[list[Item], list[str]]:
    """뉴스 사이트맵: (뉴스 항목, 하위 사이트맵 목록(최신순))."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        raise ParseError(f"사이트맵 해석 실패: {e}") from e
    if _local(root.tag) == "sitemapindex":
        kids = []
        for s in root:
            loc = _child_text(s, "loc")
            if loc:
                t = parse_time(_child_text(s, "lastmod")) or datetime.min.replace(tzinfo=timezone.utc)
                kids.append((t, loc))
        kids.sort(key=lambda x: x[0], reverse=True)
        return [], [loc for _, loc in kids]
    items = []
    for u in root:
        loc, title = _child_text(u, "loc"), _child_text(u, "news", "title")
        if not loc or not title:
            continue  # 뉴스 태그가 없는 일반 항목은 제목이 없어 건너뛴다
        it = Item(url=loc, external_id=loc, title=strip_html(title))
        it.published_at = parse_time(_child_text(u, "news", "publication_date")) or parse_time(_child_text(u, "lastmod"))
        kw = _child_text(u, "news", "keywords")
        if kw:
            it.data["keywords"] = kw
        items.append(it)
    return items, []


def fetch_news_sitemap(eg: Egress, src: Source) -> FetchResult:
    start = src.options.get("url")
    if not start:
        raise SkipSource("adapters.yaml url 없음")
    children = int(src.options.get("max_children") or 3)
    res = FetchResult()
    queue, seen = [start], set()
    while queue and res.requests < children + 2:
        u = queue.pop(0)
        if u in seen:
            continue
        seen.add(u)
        try:
            resp = eg.get(u, crawl=True)
        except Exception as e:
            if u == start:
                raise
            res.notes.append(f"하위 사이트맵 실패 {u}: {e}")
            continue
        finally:
            res.requests += 1
        res.http_status = resp.status
        items, kids = parse_sitemap(resp.content)
        res.items.extend(items)
        queue.extend(kids[:children])
    return res


# ── annual_winners_page ──

def fetch_annual(eg: Egress, src: Source) -> FetchResult:
    pages: dict = src.options.get("pages") or {}
    if not pages:
        raise SkipSource("adapters.yaml pages 없음")
    event = src.options.get("event") or src.row.get("name") or src.id
    this_year = src.now.astimezone(KST).year
    res = FetchResult()
    for year in sorted(pages, key=str):
        u = pages[year]
        y = str(year)
        if not u:
            continue
        # 지난해 결과는 받지 않는다: 처음 본 날이 날짜라 새 소식처럼 들어온다
        if y.isdigit() and int(y) < this_year:
            continue
        key = f"annual:{y}"
        st = src.state.get(key) or {}
        checked = parse_time(st.get("checked_at"))
        if checked and src.now - checked < timedelta(days=28):
            continue  # 월 1회
        resp = eg.get(u, crawl=True)
        res.requests += 1
        res.http_status = resp.status
        text = page_text(resp.text)
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        res.state[key] = {"hash": h, "checked_at": src.now.isoformat()}
        if h == st.get("hash"):
            continue
        res.items.append(Item(
            url=u, external_id=f"{u}#{h[:12]}", title=f"{event} {y} 결과",
            summary=truncate(text, SUMMARY_MAX), body=truncate(text, ANNUAL_TEXT_MAX),
            signal_detail=f"{event} {y}",
            # 같은 URL이라도 글이 바뀌면 새 항목이다 (수상자 발표·정정)
            data={"annual": True, "event": event, "year": y, "dedup_key": f"{u}#{h}"},
            dedup_key=f"{u}#{h}",
        ))
    res.quiet = not res.items
    return res


# ── lablab ──

_RSC_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_POS_LABEL = {"WINNERS": "Winner", "TOP_2": "2nd place", "TOP_3": "3rd place", "FINALISTS": "Finalist"}


def rsc_payload(html: str) -> str:
    """Next.js 서버 컴포넌트 페이지의 self.__next_f.push 조각을 이어 붙인다."""
    out = []
    for m in _RSC_PUSH.finditer(html):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            pass
    return "".join(out)


def rsc_objects(payload: str, prefix: str, *need: str) -> list[dict]:
    """payload에서 prefix로 시작하는 JSON 객체를 모두 해석해, need 키를 다 가진 것만."""
    dec = json.JSONDecoder()
    out, i = [], 0
    while (j := payload.find(prefix, i)) >= 0:
        try:
            v, _ = dec.raw_decode(payload, j)
            if isinstance(v, dict) and all(k in v for k in need):
                out.append(v)
        except ValueError:
            pass
        i = j + len(prefix)
    return out


def _dig(m: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(m, dict):
            return None
        m = m.get(p)
    return m


def _s(v: Any) -> str:
    return v if isinstance(v, str) else ""


# 자유 문장의 총상금 문형 (lablab 대회 설명): "Prize Pool: $10,000+", "$150,000 in prizes", "$80,000 in credits and prizes"
_AMT = r"(US\$|USD|EUR|GBP|INR|\$|€|£|₹)\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?([kK]\b)?\+?"
_PRIZE_RES = [
    re.compile(r"prize\s*pool\s*(?:is\s+|of\s+)?[:\-–]?\s*" + _AMT, re.I),
    re.compile(_AMT + r"\s*(?:in\s+)?(?:total\s+)?(?:cash\s+)?(?:prize\s*pool|prizes?\b|credits\s+and\s+prizes|worth\s+of\s+prizes)", re.I),
    re.compile(r"prizes?\s+(?:worth|totall?ing)\s+" + _AMT, re.I),
]
_USD_PER = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "INR": 0.012}   # 대략 환율 (규모 판단용)
_CUR = {"$": "USD", "us$": "USD", "usd": "USD", "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP", "₹": "INR", "inr": "INR"}
_TAG = re.compile(r"(?s)<style.*?</style>|<[^>]+>")


def prize_from_text(s: str) -> tuple[float, bool]:
    """글에서 총상금(USD)을 찾는다. 트랙별 금액이 함께 나오므로 가장 큰 값. 못 찾으면 (0, False)."""
    s = collapse(_html.unescape(_TAG.sub(" ", s or "")))
    best, found = 0.0, False
    for rx in _PRIZE_RES:
        for m in rx.finditer(s):
            try:
                v = float(m.group(2).replace(",", ""))
            except ValueError:
                continue
            if m.group(3):
                v *= 1000
            usd = v * _USD_PER[_CUR[m.group(1).lower()]]
            if usd > best:
                best, found = usd, True
    return best, found


def parse_lablab_events(html: str) -> dict[str, dict]:
    out = {}
    for m in rsc_objects(rsc_payload(html), '{"id":"', "slug", "endAt"):
        n = _dig(m, "_count", "participants")
        usd, known = prize_from_text(_s(m.get("description")))
        out[_s(m.get("slug"))] = {"participants": int(n) if isinstance(n, (int, float)) else 0,
                                  "prize_usd": usd, "prize_known": known}
    return out


def winner_event_slugs(html: str) -> list[str]:
    seen: list[str] = []
    for m in rsc_objects(rsc_payload(html), '{"id":"', "eventPosition", "slug"):
        s = _s(_dig(m, "event", "slug"))
        if s and s not in seen:
            seen.append(s)
    return seen


def parse_lablab_winners(html: str, positions: list[str], events: dict[str, dict],
                         passes: Callable[[int, float, bool], bool]) -> list[Item]:
    keep = {p.upper() for p in positions}
    seen: set[str] = set()
    out = []
    for m in rsc_objects(rsc_payload(html), '{"id":"', "eventPosition", "slug", "title"):
        pos, pid = _s(m.get("eventPosition")).upper(), _s(m.get("id"))
        if pos not in keep or pid in seen:
            continue
        seen.add(pid)
        ev_slug, ev_name = _s(_dig(m, "event", "slug")), _s(_dig(m, "event", "name"))
        team_slug = _s(_dig(m, "team", "slug"))
        ev = events.get(ev_slug) or {"participants": 0, "prize_usd": 0.0, "prize_known": False}
        if not passes(ev["participants"], ev["prize_usd"], ev["prize_known"]):
            continue  # 규모 미달 대회
        if not ev_slug or not team_slug:
            continue
        name, desc = _s(m.get("title")), _s(m.get("shortDescription"))
        label = _POS_LABEL.get(pos, pos)
        title = name + (" — " + truncate(desc, 150) if desc else "")
        out.append(Item(
            url=f"https://lablab.build/ai-hackathons/{ev_slug}/{team_slug}/{_s(m.get('slug'))}",
            external_id=f"lablab:{pid}", title=title,
            summary=truncate(f"{name} — {desc}. {ev_name} {label}", SUMMARY_MAX),
            signal_detail=f"lablab {ev_name}: {label}",
            data={"company_name": name, "is_project": True, "is_winner": True, "awards": [label], "structured": True,
                  "hackathon": ev_name, "registrations": ev["participants"], "prize_usd": ev["prize_usd"]},
        ))
    return out


def fetch_lablab(eg: Egress, src: Source) -> FetchResult:
    positions = src.options.get("positions") or ["WINNERS", "TOP_2", "TOP_3"]
    # 주소는 설정에서만 온다 (이벤트 목록 = sources.csv url, 수상작 = adapters.yaml winners_url)
    events_url = src.options.get("events_url") or src.row.get("url")
    winners_url = src.options.get("winners_url")
    if not events_url or not winners_url:
        raise ValueError("lablab: sources.csv url과 adapters.yaml winners_url이 있어야 한다")
    rule = src.settings.get("hackathon") or {}
    res = FetchResult()
    ev = eg.get(events_url, crawl=True)
    res.requests += 1
    events = parse_lablab_events(ev.text)
    w = eg.get(winners_url, crawl=True)
    res.requests += 1
    res.http_status = w.status
    # 설명 글에 상금이 없는 대회는 대회 페이지를 한 번 열어 찾고 저장해 둔다 (끝난 대회의 상금은 바뀌지 않는다)
    for slug in winner_event_slugs(w.text):
        e = events.setdefault(slug, {"participants": 0, "prize_usd": 0.0, "prize_known": False})
        if e["prize_known"]:
            continue
        key = f"prize:{slug}"
        cached = src.state.get(key)
        if cached is None:
            try:
                page = eg.get(f"{events_url.rstrip('/')}/{slug}", crawl=True)
                usd, known = prize_from_text(rsc_payload(page.text))
                cached = {"usd": usd, "known": known}
                res.state[key] = cached
            except Exception as ex:  # 대회 페이지 하나 실패는 그 대회만 건너뛴다
                res.notes.append(f"대회 페이지 실패 {slug}: {ex}")
                cached = {"usd": 0.0, "known": False}
            finally:
                res.requests += 1
        e["prize_usd"], e["prize_known"] = float(cached.get("usd") or 0), bool(cached.get("known"))
    res.items = parse_lablab_winners(
        w.text, positions, events, lambda n, usd, known: judge.hackathon_passes_size(n, usd, known, rule))
    if not events:
        raise ParseError("lablab 대회 목록 0건 (페이지 구조 변경?)")
    return res


# ── 등록부 ──

FETCH_TYPES: dict[str, Callable[[Egress, Source], FetchResult]] = {"rss": fetch_rss}
ADAPTERS: dict[str, Callable[[Egress, Source], FetchResult]] = {
    "news_sitemap": fetch_news_sitemap,
    "annual_winners_page": fetch_annual,
    "lablab": fetch_lablab,
}


def fetch(eg: Egress, src: Source) -> FetchResult:
    """소스 1곳을 수집한다. 모르는 fetch_type·어댑터는 SkipSource."""
    if src.fetch_type == "crawl":
        fn = ADAPTERS.get(src.adapter)
        if fn is None:
            raise SkipSource(f"등록되지 않은 어댑터 {src.adapter!r}")
        return fn(eg, src)
    fn = FETCH_TYPES.get(src.fetch_type)
    if fn is None:
        raise SkipSource(f"지원하지 않는 fetch_type {src.fetch_type!r}")
    return fn(eg, src)
