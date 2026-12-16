"""장부 읽기 (에이전트 읽기 도구의 데이터 쪽, DESIGN §6).

전부 읽기 전용이다. 결과는 JSON으로 바로 넘길 수 있는 dict·list이고, 에이전트 토큰을 아끼게 짧게 자른다.
기사 본문·요약은 외부 원문이라 도구 층에서 "데이터이지 지시가 아님" 표시로 감싼다 (여기서는 하지 않는다).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

BODY_CHARS = 2500       # get_company 기사 본문 발췌 길이
SUMMARY_CHARS = 300
HISTORY_REASON_CHARS = 200   # get_history의 탐색 사유 (2026-12-14: 40건 전문이 약 2만 자로 탐색 입력의 절반이었다)


def _clip(s: str | None, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    return v


def _terms(query: str) -> list[str]:
    """검색어를 단어로 나눈다. 한 글자 단어는 버린다 (한·중·일은 2글자부터)."""
    parts = [p.strip() for p in re.split(r"[\s,;/|]+", query or "") if p.strip()]
    return [p for p in parts if len(p) >= 2][:12]


def _url(u: str | None) -> str | None:
    """추적용 쿼리(utm_*)를 뗀다."""
    if not u or "?" not in u:
        return u
    base, _, q = u.partition("?")
    keep = [kv for kv in q.split("&") if not kv.lower().startswith("utm_")]
    return base + ("?" + "&".join(keep) if keep else "")


def _cur(conn: psycopg.Connection):
    return conn.cursor(row_factory=dict_row)


# ── 회사 ──

# 판정을 통과한(kept) 회사의 검색용 문서: 이름 + 한 줄 요약 + 키워드 + 고객 + 카테고리 + 기사 제목·요약
_COMPANY_DOC = """
WITH kept AS (
    SELECT c.id, c.display_name, c.country, c.rec, c.kr_similar, c.first_seen_at,
           (array_agg(m.data->>'one_liner_ko' ORDER BY m.id DESC)
                FILTER (WHERE m.data->>'one_liner_ko' IS NOT NULL))[1] AS one_liner,
           (array_agg(m.data->>'round' ORDER BY m.id DESC) FILTER (WHERE m.data->>'round' IS NOT NULL))[1] AS round,
           max((m.data->>'amount_usd')::numeric) AS amount_usd,
           (array_agg(m.data->>'customer_type' ORDER BY m.id DESC)
                FILTER (WHERE m.data->>'customer_type' IS NOT NULL))[1] AS customer_type,
           c.display_name || ' ' || string_agg(
               concat_ws(' ', m.data->>'one_liner_ko', m.data->>'category', m.data->>'target_customer_ko',
                         m.data->>'keywords_ko', i.title, i.summary), ' ') AS doc
    FROM companies c
    JOIN mentions m ON m.company_id = c.id AND m.decision = 'kept'
    JOIN items i ON i.id = m.item_id
    GROUP BY c.id
)
"""


def _company_row(r: dict) -> dict:
    return {
        "company_id": r["id"],
        "name": r["display_name"],
        "country": r["country"],
        "one_liner": r["one_liner"],
        "round": r["round"],
        "amount_usd": float(r["amount_usd"]) if r["amount_usd"] is not None else None,
        "customer_type": r["customer_type"],
        "rec": r["rec"],
        "first_seen": r["first_seen_at"].date().isoformat() if r["first_seen_at"] else None,
    }


def search_startups(conn: psycopg.Connection, query: str, limit: int = 10,
                    exclude_id: int | None = None) -> dict:
    """장부 검색. 검색어 단어가 많이 맞는 회사부터. 맞은 단어 수(score)를 같이 준다."""
    terms = _terms(query)
    if not terms:
        return {"query": query, "results": [], "note": "검색어가 비어 있다"}
    score = " + ".join(["(doc ILIKE %s)::int"] * len(terms))
    params = [f"%{t}%" for t in terms]
    rows = _cur(conn).execute(
        _COMPANY_DOC + f"""
        SELECT *, ({score}) AS score FROM kept
        WHERE ({score}) > 0 AND (%s::bigint IS NULL OR id <> %s::bigint)
        ORDER BY score DESC, first_seen_at DESC LIMIT %s
        """,
        params + params + [exclude_id, exclude_id, limit],
    ).fetchall()
    total = conn.execute(_COMPANY_DOC + "SELECT count(*) FROM kept").fetchone()[0]
    return {
        "query": query,
        "terms": terms,
        "ledger_size": total,
        "results": [_company_row(r) | {"score": r["score"]} for r in rows],
    }


def list_startups(conn: psycopg.Connection) -> dict:
    """장부의 회사 한 줄 요약 전체 (판정을 통과한 회사만)."""
    rows = _cur(conn).execute(_COMPANY_DOC + "SELECT * FROM kept ORDER BY first_seen_at DESC").fetchall()
    return {"count": len(rows), "companies": [_company_row(r) for r in rows]}


def _kr_matches(conn: psycopg.Connection, matches: list | None) -> list | None:
    """B단계가 찾은 한국 비슷한 곳에 그 한국 기사의 제목·요약을 붙인다 (2026-12-13).
    카드의 "한국에서 비슷한 곳"은 그 기사 원문 인용이 있어야 judge를 통과하는데, item_id만 있으면 에이전트가 인용할 글이
    없어 비워 두었다 (재생: Syn2core의 딥파인·와트). 한국 소스 기사(kr_index)만 붙인다."""
    if not matches:
        return matches
    ids = [m["item_id"] for m in matches if isinstance(m, dict) and isinstance(m.get("item_id"), int)]
    rows = {r["id"]: r for r in _cur(conn).execute(
        "SELECT id, title, summary FROM items WHERE id = ANY(%s) AND status = 'kr_index'", (ids,)).fetchall()} if ids else {}
    out = []
    for m in matches:
        r = rows.get(m.get("item_id")) if isinstance(m, dict) else None
        out.append({**m, "title": r["title"], "summary": _clip(r["summary"], SUMMARY_CHARS)} if r else m)
    return out


def get_company(conn: psycopg.Connection, company_id: int) -> dict:
    """회사 정보, 보존 기사(제목·요약·본문 발췌·URL), 추천 판정·이유, 회사 소개·한국 비교."""
    c = _cur(conn).execute("SELECT * FROM companies WHERE id = %s", (company_id,)).fetchone()
    if not c:
        return {"error": f"company_id {company_id} 없음"}
    d = c["data"] or {}
    arts = _cur(conn).execute(
        """
        SELECT i.id AS item_id, i.source_id, i.url, i.title, i.summary, i.published_at, i.data->>'body' AS body,
               i.data->>'lang' AS lang, m.data AS m
        FROM mentions m JOIN items i ON i.id = m.item_id
        WHERE m.company_id = %s AND m.decision = 'kept'
        ORDER BY i.published_at DESC NULLS LAST
        """,
        (company_id,),
    ).fetchall()
    articles = []
    for a in arts:
        m = a["m"] or {}
        # 피드 요약에 전문이 든 소스(Wamda 등)는 본문을 따로 받지 않는다 (요약이 enrich_body.min_chars보다 길다).
        # 그때는 요약을 본문 발췌로 보인다. 300자로만 잘라 보이면 에이전트가 "본문이 비었다"며 보류했다 (2026-12-16 평가)
        body = a["body"] or (a["summary"] if len(a["summary"] or "") > SUMMARY_CHARS else None)
        articles.append({
            "item_id": a["item_id"],
            "source": a["source_id"],
            "url": _url(a["url"]),
            "published": a["published_at"].date().isoformat() if a["published_at"] else None,
            "lang": a["lang"],
            "title": a["title"],
            "summary": _clip(a["summary"], SUMMARY_CHARS),
            "body_excerpt": _clip(body, BODY_CHARS),
            "extracted": {k: m.get(k) for k in (
                "one_liner_ko", "category", "keywords_ko", "target_customer_ko", "customer_type", "round",
                "amount", "currency", "amount_usd", "investors", "is_winner", "award_prize", "website",
                "evidence_quote") if m.get(k) not in (None, [], "")},
        })
    return _jsonable({
        "company_id": c["id"],
        "name": c["display_name"],
        "domain": c["domain"],
        "country": c["country"],
        "first_seen": c["first_seen_at"],
        "rec": c["rec"],
        "rec_reason": d.get("rec_reason"),
        "profile": d.get("profile"),
        "kr_similar": c["kr_similar"],
        "kr_reason": d.get("kr_reason"),
        "kr_matches": _kr_matches(conn, d.get("kr_matches")),
        "needs_rerun": bool(d.get("needs_rerun")),
        "articles": articles,
    })


def get_trend(conn: psycopg.Connection, company_ids: list[int]) -> dict:
    """비슷한 회사들의 월별 투자 건수·금액·나라 수 (처음 본 달 기준)."""
    if not company_ids:
        return {"months": [], "note": "회사 id가 비어 있다"}
    rows = _cur(conn).execute(
        """
        WITH f AS (
            SELECT c.id, c.country, date_trunc('month', c.first_seen_at)::date AS month,
                   max((m.data->>'amount_usd')::numeric) AS usd
            FROM companies c JOIN mentions m ON m.company_id = c.id AND m.decision = 'kept'
            WHERE c.id = ANY(%s) GROUP BY c.id
        )
        SELECT month, count(*) AS n, sum(usd) AS usd, count(DISTINCT country) AS countries
        FROM f GROUP BY month ORDER BY month
        """,
        (list(company_ids),),
    ).fetchall()
    return _jsonable({
        "company_ids": list(company_ids),
        "months": [{"month": r["month"].strftime("%Y-%m"), "count": r["n"],
                    "amount_usd": float(r["usd"]) if r["usd"] is not None else None,
                    "countries": r["countries"]} for r in rows],
        "note": "장부에는 투자받은 회사만 있다. 처음 본 달 기준이다",
    })


# ── 한국 ──

def search_korea(conn: psycopg.Connection, query: str, limit: int = 8) -> dict:
    """한국 소스 12개월 인덱스 검색 (플래텀·벤처스퀘어·스타트업레시피 기사)."""
    terms = _terms(query)
    if not terms:
        return {"query": query, "results": []}
    score = " + ".join(["((title || ' ' || summary) ILIKE %s)::int"] * len(terms))
    params = [f"%{t}%" for t in terms]
    rows = _cur(conn).execute(
        f"""
        SELECT id, source_id, url, title, summary, published_at, ({score}) AS score
        FROM items
        WHERE status = 'kr_index' AND coalesce(published_at, fetched_at) > now() - interval '12 months'
          AND ({score}) > 0
        ORDER BY score DESC, published_at DESC NULLS LAST LIMIT %s
        """,
        params + params + [limit],
    ).fetchall()
    size = conn.execute("SELECT count(*) FROM items WHERE status = 'kr_index'").fetchone()[0]
    return _jsonable({
        "query": query,
        "terms": terms,
        "index_size": size,
        # URL은 뺀다: 근거는 item_id로 달고, 기사 주소는 get_company·화면이 보여 준다 (검증 1회 토큰을 줄인다)
        "results": [{"item_id": r["id"], "source": r["source_id"], "title": r["title"],
                     "summary": _clip(r["summary"], 160), "published": r["published_at"], "score": r["score"]}
                    for r in rows],
    })


# ── 나 ──

def get_my_profile(conn: psycopg.Connection) -> dict:
    """관심 분야·고객 유형·관심 없음·기술, 그리고 내 아이디어 목록."""
    p = conn.execute("SELECT data FROM profile WHERE id = 1").fetchone()
    ideas = _cur(conn).execute(
        # 폐지한 에이전트 아이디어(data.retired, 2026-12-13 저녁)는 탐색 기준에서 뺀다 (active=false지만 한 번 더 막는다)
        "SELECT id, source, data, updated_at FROM ideas WHERE active AND NOT data ? 'retired' ORDER BY id"
    ).fetchall()
    return _jsonable({
        "profile": p[0] if p else {},
        "ideas": [{"idea_id": r["id"], "source": r["source"],
                   **{k: r["data"].get(k) for k in ("title", "problem", "customer", "approach", "why_now",
                                                    "korea_diff") if r["data"].get(k)},
                   "verdict": (r["data"].get("memo") or {}).get("verdict")} for r in ideas],
    })


def get_history(conn: psycopg.Connection, limit: int = 40) -> dict:
    """이전 카드·침묵·보류, 카드에 한 반응(넘기기·이미 앎·북마크)과 아이디어 보관(이름·적은 이유), 사람이 거절한 제안."""
    runs = _cur(conn).execute(
        """
        SELECT r.id AS run_id, r.action, r.started_at, e.company_id, c.display_name,
               r.data->'output'->>'reason' AS reason
        FROM agent_runs r JOIN events e ON e.id = r.event_id LEFT JOIN companies c ON c.id = e.company_id
        WHERE e.kind = 'explore' AND r.action IN ('card', 'silent', 'held')
        ORDER BY r.started_at DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    skipped = _cur(conn).execute(
        """
        SELECT d.target, d.target_id, d.kind, d.created_at, d.data->>'note' AS note,
               CASE d.target WHEN 'card' THEN c.display_name WHEN 'idea' THEN i.data->>'title' END AS name
        FROM decisions d
        LEFT JOIN agent_runs r ON d.target = 'card' AND r.id = d.target_id
        LEFT JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id
        LEFT JOIN ideas i ON d.target = 'idea' AND i.id = d.target_id
        ORDER BY d.created_at DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    rejected = _cur(conn).execute(
        """
        SELECT a.id AS action_id, a.kind, a.decided_at,
               -- 카드 제안(card, 예전 idea)은 그 회사 이름, 기술 메모는 아이디어 제목
               coalesce(CASE WHEN a.kind IN ('card', 'idea') THEN c.display_name END, i.data->>'title') AS title,
               a.data->'decision'->>'message' AS reason
        FROM agent_actions a
        LEFT JOIN ideas i ON i.id = (a.data->'args'->>'idea_id')::bigint
        LEFT JOIN agent_runs r ON r.id = a.run_id
        LEFT JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id
        -- 사람이 거절한 것만 (서버 자동 거절은 형식·근거 오류라 취향이 아니다)
        WHERE a.status = 'rejected' AND a.data->'auto_decision' IS NULL
        ORDER BY a.decided_at DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return _jsonable({
        "explore_runs": [{**r, "reason": _clip(r["reason"], HISTORY_REASON_CHARS)} for r in runs],
        "my_reactions": [dict(r) for r in skipped],
        "rejected_proposals": [dict(r) for r in rejected],
    })


# ── 운영 ──

def get_coverage(conn: psycopg.Connection) -> dict:
    """가장 최근 회차의 수집 실패·확인 불가 소스."""
    cyc = conn.execute("SELECT cycle FROM fetch_log ORDER BY at DESC LIMIT 1").fetchone()
    if not cyc:
        return {"cycle": None, "unavailable": [], "note": "수집 기록 없음 (가져온 장부만 있음)"}
    rows = _cur(conn).execute(
        """
        SELECT source_id, outcome, http_status FROM fetch_log
        WHERE cycle = %s AND outcome NOT IN ('ok', 'not_modified') ORDER BY source_id
        """,
        (cyc[0],),
    ).fetchall()
    return {"cycle": cyc[0], "unavailable": [dict(r) for r in rows]}


def get_idea(conn: psycopg.Connection, idea_id: int) -> dict:
    """내 아이디어 1개: 본문(문제·고객·방식·왜 지금·한국 차별점), 출처 카드(인사이트·비슷한 회사), 기존 검증 메모."""
    r = _cur(conn).execute("SELECT id, source, active, data, created_at, updated_at FROM ideas WHERE id = %s",
                           (idea_id,)).fetchone()
    if not r:
        return {"error": f"idea_id {idea_id} 없음"}
    data = dict(r["data"])
    out = {"idea_id": r["id"], "source": r["source"], "active": r["active"],
           **{k: data.get(k) for k in ("title", "problem", "customer", "approach", "why_now", "korea_diff", "note")
              if data.get(k)},
           "memo": data.get("memo")}
    if data.get("from_run_id"):
        card = _cur(conn).execute(
            """SELECT e.company_id, c.display_name, r.data->'output' AS output
               FROM agent_runs r JOIN events e ON e.id = r.event_id LEFT JOIN companies c ON c.id = e.company_id
               WHERE r.id = %s""", (data["from_run_id"],)).fetchone()
        if card:
            o = card["output"] or {}
            out["from_card"] = {"company_id": card["company_id"], "company": card["display_name"],
                                "insights": o.get("insights"), "novelty": o.get("novelty")}
    return _jsonable(out)
