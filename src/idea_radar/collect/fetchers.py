"""수집기: fetch_type·adapter별로 소스 1곳을 읽어 항목 목록을 돌려준다 (DB는 건드리지 않는다).

- rss: 피드(조건부 GET). 본문은 피드가 주는 content:encoded만 쓴다 (원문 보강은 cycle.enrich_bodies).
- crawl + news_sitemap: Google 뉴스 사이트맵 (제목·게시일·URL만).
- crawl + annual_winners_page: 연도별 결과 페이지를 월 1회 보고, 글이 바뀌면 페이지 글을 항목 1건으로 (수상 기업 추출은 LLM).
- crawl + hn_search: Hacker News 검색 API(JSON). Launch HN 글의 제목·본문·기수 (2026-12-16).
소스·옵션은 config/sources.csv와 config/adapters.yaml로만 정한다. 바깥 요청은 egress로만 한다.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import feedparser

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


# ── hn_search (Hacker News 검색 API: Launch HN 같은 회사 출시 글) ──

def fetch_hn_search(eg: Egress, src: Source) -> FetchResult:
    """공개 검색 API(JSON) 한 번으로 글 목록과 본문을 받는다. 댓글과 글쓴이는 담지 않는다."""
    url = src.options.get("url")
    if not url:
        raise SkipSource("adapters.yaml url 없음")
    title_re = re.compile(src.options.get("title_re") or ".")
    detail_re = re.compile(src.options["detail_re"]) if src.options.get("detail_re") else None
    resp = eg.get(url, crawl=True)
    res = FetchResult(http_status=resp.status, requests=1)
    try:
        hits = json.loads(resp.text)["hits"]
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"검색 결과 JSON이 아님: {e}") from e
    for h in hits:
        title = collapse(h.get("title") or "")
        if not h.get("objectID") or not title_re.search(title):
            continue
        body = strip_html(h.get("story_text") or "")
        if h.get("url"):
            body = f"{body}\nLink: {h['url']}".strip()
        m = detail_re.search(title) if detail_re else None
        res.items.append(Item(
            url=f"https://news.ycombinator.com/item?id={h['objectID']}", external_id=str(h["objectID"]), title=title,
            summary=truncate(body, SUMMARY_MAX), body=truncate(body, BODY_MAX),
            published_at=parse_time(h.get("created_at")),
            signal_detail=(src.options.get("detail_prefix") or "") + m.group(1) if m else ""))
    return res


# ── 등록부 ──

FETCH_TYPES: dict[str, Callable[[Egress, Source], FetchResult]] = {"rss": fetch_rss}
ADAPTERS: dict[str, Callable[[Egress, Source], FetchResult]] = {
    "news_sitemap": fetch_news_sitemap,
    "annual_winners_page": fetch_annual,
    "hn_search": fetch_hn_search,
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
