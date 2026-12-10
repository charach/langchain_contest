"""URL 정규화·URL 해시·제목 키·등록 도메인 (DESIGN §4 "중복 제거").

Go 레이더(internal/normalize)와 같은 규칙이라, 가져온 장부의 url_hash·title_key와 새로 수집한 것이 맞물린다.
회사명 키는 여기 두지 않는다 (판정 파이프라인 쪽).
"""

from __future__ import annotations

import hashlib
import ipaddress
import unicodedata
from urllib.parse import parse_qsl, quote, quote_plus, urlsplit

import tldextract

# 오프라인: 공개 접미사 목록을 받으러 나가지 않고 패키지에 든 사본만 쓴다.
_TLD = tldextract.TLDExtract(cache_dir=None, suffix_list_urls=(), fallback_to_snapshot=True)

_DROP_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "igshid", "amp", "outputtype"}
_PATH_SAFE = "/%!$&'()*+,;=:@[]-._~"


def url(raw: str) -> str:
    """중복 판정용 정규화 URL: https, 소문자, www.·m.·amp. 제거, AMP 경로 제거, 추적 파라미터(utm_* 등) 제거,
    쿼리 정렬, 프래그먼트·끝 / 제거."""
    raw = (raw or "").strip()
    try:
        p = urlsplit(raw)
        host = p.hostname or ""
        port = p.port
    except ValueError:
        return raw.lower()
    if not p.netloc or not host:
        return raw.lower()
    for prefix in ("www.", "m.", "amp."):
        host = host.removeprefix(prefix)
    if port and port not in (80, 443):
        host += f":{port}"
    path = quote(p.path, safe=_PATH_SAFE).lower()
    path = path.removesuffix("/amp").removesuffix("/amp/")
    path = path.replace("/amp/", "/", 1).rstrip("/")
    groups: dict[str, list[str]] = {}
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        lk = k.lower()
        if lk.startswith("utm_") or lk in _DROP_PARAMS:
            continue
        groups.setdefault(k, []).append(v)
    qs = [f"{quote_plus(k.lower())}={quote_plus(v)}" for k in sorted(groups) for v in sorted(groups[k])]
    out = f"https://{host}{path}"
    return out + ("?" + "&".join(qs) if qs else "")


def url_hash(key: str) -> str:
    """정규화 URL(또는 어댑터가 정한 중복 키)의 sha256 앞 32자."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _is_word(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LN"


def title_key(title: str) -> str:
    """제목 비교 키: NFKC → 소문자 → 끝의 ' - 매체명'·' | 매체명' 제거 → 문자·숫자만."""
    t = unicodedata.normalize("NFKC", title or "").lower()
    for sep in (" - ", " | "):
        i = t.rfind(sep)
        if i >= 0 and len(t[:i].encode("utf-8")) > 10:  # Go와 같이 바이트 위치로 잰다
            t = t[:i]
    return "".join(ch for ch in t if _is_word(ch))


def collapse(s: str) -> str:
    """NFKC 후 공백을 하나로 줄이고 앞뒤를 자른다."""
    return " ".join(unicodedata.normalize("NFKC", s or "").split())


def truncate(s: str, n: int) -> str:
    return s if n <= 0 else s[:n]


def registered_domain(url_or_host: str) -> str:
    """등록 도메인(eTLD+1). IP·localhost 같은 것은 호스트를 그대로, 모르면 ''."""
    s = (url_or_host or "").strip().lower()
    if not s:
        return ""
    host = urlsplit(s if "://" in s else "//" + s).hostname or ""
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if "." not in host:
        return host
    return _TLD(host).top_domain_under_public_suffix or ""


# 회사 사이트로 보기 어려운 공용 도메인 (Go normalize.Domain과 같은 목록)
_HOSTING = {"linkedin.com", "twitter.com", "x.com", "facebook.com", "crunchbase.com", "devpost.com", "github.com",
            "ycombinator.com", "notion.site", "medium.com", "google.com", "apple.com"}


def company_domain(site: str) -> str:
    """회사 사이트 주소의 등록 도메인. 공용 호스팅 도메인·IP·모르는 값은 ''."""
    d = registered_domain(site)
    if not d or "." not in d or d in _HOSTING:
        return ""
    try:
        ipaddress.ip_address(d)
        return ""
    except ValueError:
        return d
