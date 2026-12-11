"""특허·논문 검색 (DESIGN §6 `search_patents`·`get_patent`·`search_papers`·`get_paper`, 검증에서만).

- KIPRIS Plus 특허·실용 공개·등록공보 (patUtiModInfoSearchSevice — 서비스 이름 철자가 원래 이렇다).
  getAdvancedSearch(검색)·getBibliographyDetailInfoSearch(상세), 키 파라미터 ServiceKey. 무료 월 1,000회(전 상품 합산).
  공식 예제 URL이 모두 http라 그대로 쓴다.
- OpenAlex works: 키 없이도 된다 (있으면 api_key로 보내 한도가 늘어난다). 초록은 inverted index에서 다시 만든다.
- arXiv API: 3초에 1번, 연결 1개 (egress가 같은 사이트 간격을 지킨다). 키는 없지만 이용 약관을 공개한 공식 API라
  robots.txt(export.arxiv.org는 전체 금지) 대신 그 약관을 따른다 (official_api=True, 2026-12-11 사용자 결정).
바깥 요청은 egress만 한다. 응답은 정규화해 prior_art_cache에 30일 둔다 — judge가 인용을 이 캐시와 대조한다.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .config import Settings
from .egress import EgressError, Egress

KIPRIS_BASE = "http://plus.kipris.or.kr/kipo-api/kipi/patUtiModInfoSearchSevice/"
OPENALEX = "https://api.openalex.org/works"
ARXIV = "http://export.arxiv.org/api/query"
ATOM = {"a": "http://www.w3.org/2005/Atom", "os": "http://a9.com/-/spec/opensearch/1.1/",
        "arxiv": "http://arxiv.org/schemas/atom"}
ABSTRACT_MAX = 1500


class PriorArtError(Exception):
    pass


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _txt(el: ET.Element | None, path: str) -> str:
    if el is None:
        return ""
    found = el.find(path, ATOM)  # 접두어 없는 경로(KIPRIS)에는 영향이 없다
    return (found.text or "").strip() if found is not None and found.text else ""


def _date(s: str) -> str:
    d = _digits(s)
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else s


def openalex_abstract(inv: dict[str, list[int]] | None) -> str:
    if not inv:
        return ""
    pos = sorted((p, w) for w, ps in inv.items() for p in ps)
    return " ".join(w for _, w in pos)


class PriorArt:
    def __init__(self, settings: Settings, conn: psycopg.Connection, egress: Egress | None = None):
        self.settings = settings
        self.conn = conn
        self.cfg = settings.raw.get("prior_art") or {}
        self.cache_days = int(self.cfg.get("cache_days", 30))
        self._egress = egress

    @property
    def egress(self) -> Egress:
        if self._egress is None:
            self._egress = Egress(self.settings)
        return self._egress

    # ── 캐시 ──

    def _cached(self, source: str, query: str) -> Any | None:
        row = self.conn.execute(
            "SELECT data FROM prior_art_cache WHERE source = %s AND query = %s "
            "AND fetched_at > now() - make_interval(days => %s)", (source, query, self.cache_days)).fetchone()
        return row[0]["result"] if row else None

    def _store(self, source: str, query: str, result: Any) -> None:
        self.conn.execute(
            """INSERT INTO prior_art_cache (source, query, data) VALUES (%s, %s, %s)
               ON CONFLICT (source, query) DO UPDATE SET data = EXCLUDED.data, fetched_at = now()""",
            (source, query, Jsonb({"result": result})))

    def _memo(self, source: str, op: str, args: dict, fetch) -> Any:
        query = f"{op}:" + json.dumps(args, ensure_ascii=False, sort_keys=True)
        hit = self._cached(source, query)
        if hit is not None:
            return hit
        result = fetch()
        self._store(source, query, result)
        return result

    # ── KIPRIS ──

    def _kipris_key(self) -> str:
        key = self.settings.secret("KIPRIS_SERVICE_KEY")
        if not key:
            raise PriorArtError("KIPRIS 키(KIPRIS_SERVICE_KEY)가 없다 — 특허 확인 안 함")
        return key

    def _kipris_quota_left(self) -> int:
        limit = int(self.cfg.get("kipris_monthly_limit", 900))
        used = self.conn.execute(
            "SELECT count(*) FROM prior_art_cache WHERE source = 'kipris' "
            "AND fetched_at >= date_trunc('month', now())").fetchone()[0]
        return limit - used

    def _kipris(self, op: str, params: dict) -> ET.Element:
        if self._kipris_quota_left() <= 0:
            raise PriorArtError("KIPRIS 이번 달 호출 한도(설정 kipris_monthly_limit)를 다 썼다")
        resp = self.egress.get(KIPRIS_BASE + op, params={**params, "ServiceKey": self._kipris_key()},
                               official_api=True)
        root = ET.fromstring(resp.content)
        code = _txt(root, "header/resultCode")
        if code and code != "00":
            raise PriorArtError(f"KIPRIS 오류 {code}: {_txt(root, 'header/resultMsg')}")
        return root

    def search_patents(self, query: str, limit: int = 10) -> dict:
        limit = max(1, min(limit, 30))

        def fetch() -> dict:
            root = self._kipris("getAdvancedSearch", {"word": query, "numOfRows": limit, "pageNo": 1,
                                                      "patent": "true", "utility": "true"})
            items = []
            for it in root.iterfind("body/items/item"):
                items.append({
                    "application_number": _digits(_txt(it, "applicationNumber")),
                    "title": _txt(it, "inventionTitle"),
                    "applicant": _txt(it, "applicantName"),
                    "application_date": _date(_txt(it, "applicationDate")),
                    "status": _txt(it, "registerStatus"),
                    "ipc": _txt(it, "ipcNumber"),
                    "abstract": _txt(it, "astrtCont")[:ABSTRACT_MAX],
                })
            total = _txt(root, "count/totalCount") or _txt(root, "body/count/totalCount")
            return {"total": int(total) if total.isdigit() else len(items), "items": items}
        return self._memo("kipris", "search", {"q": query, "n": limit}, fetch)

    def get_patent(self, application_number: str) -> dict:
        num = _digits(application_number)
        if len(num) != 13:
            raise PriorArtError(f"출원번호는 13자리다: {application_number}")

        def fetch() -> dict:
            root = self._kipris("getBibliographyDetailInfoSearch", {"applicationNumber": num})
            item = root.find("body/item")
            s = item.find("biblioSummaryInfoArray/biblioSummaryInfo") if item is not None else None
            if s is None:
                raise PriorArtError(f"특허 {num} 없음")
            return {
                "application_number": num,
                "title": _txt(s, "inventionTitle"),
                "title_en": _txt(s, "inventionTitleEng"),
                "application_date": _date(_txt(s, "applicationDate")),
                "register_status": _txt(s, "registerStatus"),
                "final_disposal": _txt(s, "finalDisposal"),
                "applicants": [{"name": _txt(a, "name"), "country": _txt(a, "country")}
                               for a in item.iterfind("applicantInfoArray/applicantInfo")],
                "ipc": [_txt(i, "ipcNumber") for i in item.iterfind("ipcInfoArray/ipcInfo")],
                "abstract": " ".join(_txt(a, "astrtCont") for a in
                                     item.iterfind("abstractInfoArray/abstractInfo"))[:ABSTRACT_MAX * 2],
                "claims": [_txt(c, "claim")[:600] for c in item.iterfind("claimInfoArray/claimInfo")][:3],
            }
        return self._memo("kipris", "get", {"n": num}, fetch)

    # ── 논문 ──

    def _openalex_params(self, params: dict) -> tuple[dict, bool]:
        key = self.settings.secret("OPENALEX_API_KEY")
        return ({**params, "api_key": key} if key else params), bool(key)

    @staticmethod
    def _openalex_work(w: dict) -> dict:
        loc = w.get("primary_location") or {}
        return {
            "paper_id": (w.get("id") or "").rsplit("/", 1)[-1],
            "title": w.get("display_name") or w.get("title") or "",
            "year": w.get("publication_year"),
            "date": w.get("publication_date"),
            "cited_by": w.get("cited_by_count"),
            "venue": (loc.get("source") or {}).get("display_name"),
            "url": loc.get("landing_page_url") or w.get("doi") or w.get("id"),
            "abstract": openalex_abstract(w.get("abstract_inverted_index"))[:ABSTRACT_MAX],
        }

    def _arxiv_entries(self, params: dict) -> dict:
        resp = self.egress.get(ARXIV, params=params, official_api=True)
        root = ET.fromstring(resp.content)
        out = []
        for e in root.iterfind("a:entry", ATOM):
            aid = _txt(e, "a:id").rsplit("/abs/", 1)[-1]
            title = " ".join(_txt(e, "a:title").split())
            if title == "Error":
                raise PriorArtError("arXiv 오류: " + _txt(e, "a:summary"))
            out.append({
                "paper_id": "arxiv:" + re.sub(r"v\d+$", "", aid),
                "title": title,
                "date": _txt(e, "a:published")[:10],
                "year": int(_txt(e, "a:published")[:4] or 0) or None,
                "authors": [_txt(a, "a:name") for a in e.iterfind("a:author", ATOM)][:5],
                "category": (e.find("arxiv:primary_category", ATOM).get("term")
                             if e.find("arxiv:primary_category", ATOM) is not None else None),
                "url": f"https://arxiv.org/abs/{aid}",
                "abstract": " ".join(_txt(e, "a:summary").split())[:ABSTRACT_MAX],
            })
        total = _txt(root, "os:totalResults")
        return {"total": int(total) if total.isdigit() else len(out), "items": out}

    def search_papers(self, query: str, source: str = "openalex", since_year: int | None = None,
                      limit: int = 10) -> dict:
        limit = max(1, min(limit, 25))
        if source == "arxiv":
            def fetch_arxiv() -> dict:
                words = " AND ".join(f"all:{w}" for w in query.split() if w)
                q = words if not since_year else f"{words} AND submittedDate:[{since_year}01010000 TO 299912312359]"
                return self._arxiv_entries({"search_query": q, "start": 0, "max_results": limit,
                                            "sortBy": "relevance", "sortOrder": "descending"})
            return self._memo("arxiv", "search", {"q": query, "y": since_year, "n": limit}, fetch_arxiv)

        def fetch() -> dict:
            params: dict[str, Any] = {"search": query, "per_page": limit,
                                      "select": "id,doi,display_name,publication_year,publication_date,"
                                                "cited_by_count,primary_location,abstract_inverted_index"}
            if since_year:
                params["filter"] = f"from_publication_date:{since_year}-01-01"
            params, keyed = self._openalex_params(params)
            data = self.egress.get(OPENALEX, params=params, official_api=keyed).json()
            return {"total": (data.get("meta") or {}).get("count"),
                    "items": [self._openalex_work(w) for w in data.get("results") or []]}
        return self._memo("openalex", "search", {"q": query, "y": since_year, "n": limit}, fetch)

    def get_paper(self, paper_id: str) -> dict:
        pid = paper_id.strip()
        if pid.startswith("arxiv:"):
            def fetch_arxiv() -> dict:
                res = self._arxiv_entries({"id_list": pid.removeprefix("arxiv:"), "max_results": 1})
                if not res["items"]:
                    raise PriorArtError(f"논문 {pid} 없음")
                return res["items"][0]
            return self._memo("arxiv", "get", {"id": pid}, fetch_arxiv)
        pid = pid.rsplit("/", 1)[-1]
        if not re.fullmatch(r"W\d+", pid):
            raise PriorArtError(f"논문 id는 OpenAlex W숫자 또는 arxiv:번호다: {paper_id}")

        def fetch() -> dict:
            params, keyed = self._openalex_params({})
            return self._openalex_work(self.egress.get(f"{OPENALEX}/{pid}", params=params or None,
                                                       official_api=keyed).json())
        return self._memo("openalex", "get", {"id": pid}, fetch)


def safe(call) -> Any:
    """도구에서 쓴다: 실패를 에이전트가 읽을 수 있는 문장으로 돌려준다 (H7·H8은 '모름'으로 둔다)."""
    try:
        return call()
    except (PriorArtError, EgressError, ET.ParseError, ValueError) as e:
        return {"error": f"{type(e).__name__}: {e}", "hint": "이 근거는 '모름'으로 두고 prior_art.skipped_reason에 적는다"}
