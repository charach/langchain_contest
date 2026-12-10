"""회사 이름 키·등록 도메인·회사 병합 (DESIGN §4 "중복 제거").

같은 회사: 등록 도메인이 같거나, 도메인이 없으면 회사명 키가 같다.
회사명 키 = NFKC → 소문자 → 법인 접미사 제거 → 공백·구두점 제거 (Go 레이더 normalize.CompanyKey를 옮김).
해커톤·피칭 프로젝트는 프로젝트 페이지 단위로 묶는다 (이름 키 + "@" + 페이지 주소 해시 12자리, Go dedup.ProjectKey).
가져온 Go 장부의 회사와 같은 키가 나와야 한다 (tests/test_pipeline.py에서 확인).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlsplit

import psycopg
import yaml
from psycopg.types.json import Jsonb

from .config import ROOT

# ── 회사명 키 ──

_CJK_SUFFIXES = ("株式会社", "合同会社", "有限会社", "股份有限公司", "有限责任公司", "有限公司", "(주)", "㈜", "주식회사", "유한회사")
# 법인 접미사. 긴 것부터 (정규식 alternation은 앞의 것이 먼저 맞는다).
_CORP_SUFFIXES = (
    "股份有限公司", "有限责任公司", "有限公司", "株式会社", "合同会社", "有限会社", "(주)", "㈜", "주식회사", "유한회사",
    "incorporated", "corporation", "limited", "company", "gmbh", "inc", "ltd", "llc", "plc", "corp", "co",
    "ag", "sas", "sarl", "sa", "bv", "nv", "oy", "oyj", "ab", "as", "asa", "aps", "pte", "pty", "kk", "srl", "spa", "se",
)
# 영문 접미사는 앞뒤가 공백·구두점·끝이어야 한다 (Go RE2의 \s는 ASCII 공백뿐이라 그대로 맞춘다).
_CORP_RE = re.compile(
    r"(?i)(^|[ \t\n\f\r,.\-()])(" + "|".join(re.escape(s) for s in _CORP_SUFFIXES) + r")\.?($|[ \t\n\f\r,.\-()])"
)


def name_key(name: str) -> str:
    t = unicodedata.normalize("NFKC", name or "").lower()
    for s in _CJK_SUFFIXES:
        t = t.replace(s, " ")
    for _ in range(3):
        n = _CORP_RE.sub(r"\1\3", t)
        if n == t:
            break
        t = n
    return "".join(ch for ch in t if unicodedata.category(ch)[0] in "LN")


# ── 등록 도메인 ──

# 2단계 공용 접미사 (예: co.uk). 등록 도메인을 셋째 라벨까지 본다.
_SECOND_LEVEL = {
    "co.uk", "org.uk", "ac.uk", "co.jp", "ne.jp", "or.jp", "co.kr", "or.kr", "com.cn", "net.cn", "com.sg", "com.au",
    "net.au", "co.in", "co.il", "com.br", "com.tw", "com.hk", "co.nz", "com.my", "co.id", "com.vn",
}
# 회사 사이트로 보기 어려운 공용 도메인
_PLATFORM = {
    "linkedin.com", "twitter.com", "x.com", "facebook.com", "crunchbase.com", "devpost.com", "github.com",
    "ycombinator.com", "notion.site", "medium.com", "google.com", "apple.com",
}


def registered_domain(site: str | None) -> str | None:
    """사이트 주소에서 등록 도메인 (www.·app. 등 하위 이름 제거). 모르거나 공용 플랫폼이면 None."""
    site = (site or "").strip().lower()
    if not site:
        return None
    if "://" not in site:
        site = "https://" + site
    try:
        host = (urlsplit(site).hostname or "").rstrip(".")
    except ValueError:
        return None
    if not host or "." not in host:
        return None
    labels = host.split(".")
    n = 3 if len(labels) >= 3 and ".".join(labels[-2:]) in _SECOND_LEVEL else 2
    d = ".".join(labels[-n:])
    return None if d in _PLATFORM else d


# ── 프로젝트 키 ──

_DROP_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "igshid"}


def _go_url(raw: str) -> str:
    """Go 레이더 normalize.URL과 같은 정규화 (프로젝트 키가 가져온 장부와 같게 나오도록)."""
    raw = (raw or "").strip()
    try:
        u = urlsplit(raw)
        port = u.port
    except ValueError:
        return raw.lower()
    if not u.hostname:
        return raw.lower()
    host = u.hostname.lower()
    for p in ("www.", "m.", "amp."):
        host = host.removeprefix(p)
    if port and port not in (80, 443):
        host += f":{port}"
    path = u.path.lower()
    path = path.removesuffix("/amp").removesuffix("/amp/").replace("/amp/", "/", 1).rstrip("/")
    q: dict[str, list[str]] = {}
    for k, v in parse_qsl(u.query, keep_blank_values=True):
        lk = k.lower()
        if lk.startswith("utm_") or lk in _DROP_PARAMS or lk in ("amp", "outputtype"):
            continue
        q.setdefault(k, []).append(v)
    qs = [f"{quote_plus(k.lower(), safe='~')}={quote_plus(v, safe='~')}" for k in sorted(q) for v in sorted(q[k])]
    return "https://" + host + path + ("?" + "&".join(qs) if qs else "")


def project_key(key: str, project_url: str) -> str:
    return key + "@" + hashlib.sha256(_go_url(project_url).encode()).hexdigest()[:12]


# ── 별칭 ──

@lru_cache(maxsize=4)
def _aliases(path: str) -> dict[str, str]:
    p = Path(path)
    if not p.is_file():
        return {}
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {name_key(k): str(v) for k, v in raw.items()}


def canonical_name(name: str, aliases_path: Path | None = None) -> str:
    """config/aliases.yaml의 별칭이면 대표 이름으로 바꾼다."""
    name = (name or "").strip()
    return _aliases(str(aliases_path or ROOT / "config" / "aliases.yaml")).get(name_key(name), name)


# ── 병합 ──

def upsert(conn: psycopg.Connection, *, display_name: str, website: str | None, country: str | None,
           is_project: bool = False, project_url: str | None = None, signal_line: str | None = None,
           seen_at: datetime | None = None) -> int:
    """회사를 찾거나 만들고 id를 돌려준다. 이름이 같아도 양쪽 도메인이 다르면 다른 회사다.

    호출하는 쪽이 트랜잭션을 연다. 같은 회사를 동시에 두 번 만들지 않게 키 단위로 잠근다.
    """
    display = canonical_name(display_name)
    key = name_key(display)
    domain = registered_domain(website)
    if is_project and project_url:
        key, domain = project_key(key, project_url), None
    country = (country or "").strip().upper() or None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"company:{key}|{domain or ''}",))

    row = None
    if domain:
        row = conn.execute("SELECT id FROM companies WHERE domain = %s ORDER BY id LIMIT 1", (domain,)).fetchone()
    if row is None and key:
        row = conn.execute(
            "SELECT id FROM companies WHERE name_key = %s AND (%s::text IS NULL OR domain IS NULL OR domain = %s) "
            "ORDER BY (domain IS NULL) DESC, id LIMIT 1",
            (key, domain, domain),
        ).fetchone()
    signals = [signal_line] if signal_line else []
    if row is None:
        return conn.execute(
            """
            INSERT INTO companies (name_key, domain, display_name, country, first_seen_at, last_seen_at, data)
            VALUES (%s, %s, %s, %s, coalesce(%s, now()), coalesce(%s, now()), %s) RETURNING id
            """,
            (key, domain, display, country, seen_at, seen_at, Jsonb({"signals": signals})),
        ).fetchone()[0]
    cid = row[0]
    # 이름 키로 찾은 도메인 없는 회사에 도메인이 생기면 채운다 (다른 회사가 이미 그 도메인이면 그대로 둔다)
    conn.execute(
        """
        UPDATE companies SET
            last_seen_at = greatest(last_seen_at, coalesce(%(seen)s, now())),
            first_seen_at = least(first_seen_at, coalesce(%(seen)s, now())),
            domain = CASE WHEN domain IS NULL AND %(dom)s::text IS NOT NULL
                          AND NOT EXISTS (SELECT 1 FROM companies o WHERE o.domain = %(dom)s) THEN %(dom)s ELSE domain END,
            country = coalesce(country, %(country)s),
            data = jsonb_set(data, '{signals}', (
                SELECT coalesce(jsonb_agg(DISTINCT v), '[]'::jsonb)
                FROM jsonb_array_elements_text(coalesce(data->'signals', '[]'::jsonb) || %(sig)s::jsonb) v))
        WHERE id = %(id)s
        """,
        {"seen": seen_at, "dom": domain, "country": country, "sig": Jsonb(signals), "id": cid},
    )
    return cid
