"""예제 장부 (DESIGN §9): 공개 레포에 넣을 약 50곳. 기사 원문은 넣지 않는다.

넣는 것: 회사(이름·나라·추천 판정과 우리 LLM이 쓴 소개·한국 비교), 기사 제목·링크·게시일,
기사에서 뽑은 짧은 인용(언급의 evidence_quote, 300자까지). 기사 본문 자리에는 그 인용만 둔다
(그래서 예제에서도 judge의 인용 대조가 그대로 돈다). 여러 회사를 다룬 기사도 한 기사에서 가져오는
인용은 합쳐 600자까지다: 앞 순위 회사의 인용부터 남기고, 넘치는 인용은 본문과 언급 양쪽에서 뺀다. 홈페이지 본문(homepage_text)은 뺀다.
한국 비교 인덱스는 최근 한국 기사 제목·링크만 넣는다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import ROOT

EXAMPLES_DIR = ROOT / "examples"
QUOTE_MAX = 300
ITEM_QUOTE_MAX = 600  # 한 기사에서 가져오는 인용 합계
SUMMARY_MAX = 200  # 피드 요약도 짧은 인용 길이까지만 (search_startups가 제목·요약을 본다)
DROP_COMPANY_KEYS = {"homepage_text", "go"}


def _clip(s: Any, n: int) -> str | None:
    return None if s is None else str(s)[:n]


def limit_quotes(mentions: list[dict], rank: dict[int, int]) -> dict[int, list[str]]:
    """언급의 인용을 300자로 자르고, 기사마다 합계 600자까지만 남긴다 (rank가 작은 회사부터).
    남지 못한 언급은 data.evidence_quote를 지운다. 기사 id → 남긴 인용 목록을 돌려준다."""
    quotes: dict[int, list[str]] = {}
    used: dict[int, int] = {}
    for m in sorted(mentions, key=lambda m: (rank.get(m["company_id"], len(rank)), m["id"])):
        q = _clip(m["data"].get("evidence_quote"), QUOTE_MAX)
        if not q:
            continue
        if used.get(m["item_id"], 0) + len(q) > ITEM_QUOTE_MAX:
            m["data"] = {k: v for k, v in m["data"].items() if k != "evidence_quote"}
            continue
        used[m["item_id"]] = used.get(m["item_id"], 0) + len(q)
        m["data"] = {**m["data"], "evidence_quote": q}
        quotes.setdefault(m["item_id"], []).append(q)
    return quotes


def export(conn: psycopg.Connection, n: int = 300, kr_items: int = 150, path: Path | None = None) -> Path:
    cur = conn.cursor(row_factory=dict_row)
    # 에이전트가 이미 본 회사 → 추천 → 보류 → 제외 순으로 n곳
    ids = [r["id"] for r in cur.execute(
        """SELECT c.id FROM companies c
           WHERE EXISTS (SELECT 1 FROM mentions m WHERE m.company_id = c.id AND m.decision = 'kept')
           ORDER BY (EXISTS (SELECT 1 FROM events e WHERE e.company_id = c.id)) DESC,
                    CASE c.rec WHEN '추천' THEN 0 WHEN '혁신' THEN 1 WHEN '보류' THEN 2 WHEN '제외' THEN 3 ELSE 4 END,
                    c.last_seen_at DESC NULLS LAST
           LIMIT %s""", (n,))]
    companies = cur.execute("SELECT * FROM companies WHERE id = ANY(%s) ORDER BY id", (ids,)).fetchall()
    mentions = cur.execute("SELECT * FROM mentions WHERE company_id = ANY(%s) ORDER BY id", (ids,)).fetchall()
    item_ids = sorted({m["item_id"] for m in mentions})
    items = cur.execute("SELECT * FROM items WHERE id = ANY(%s) ORDER BY id", (item_ids,)).fetchall()
    quotes = limit_quotes(mentions, {cid: i for i, cid in enumerate(ids)})
    kr = cur.execute(
        "SELECT * FROM items WHERE status = 'kr_index' ORDER BY published_at DESC NULLS LAST LIMIT %s",
        (kr_items,)).fetchall()

    def item_out(r: dict, body: str | None) -> dict:
        d = r["data"] or {}
        return {"id": r["id"], "source_id": r["source_id"], "signal": r["signal"], "url": r["url"],
                "url_hash": r["url_hash"], "title": r["title"], "title_key": r["title_key"],
                "summary": _clip(r["summary"], SUMMARY_MAX) or "", "status": r["status"],
                "published_at": r["published_at"], "fetched_at": r["fetched_at"],
                "data": {k: d.get(k) for k in ("lang", "country", "is_kr") if k in d} | {"body": body or ""}}

    out = {
        "note": "예제 장부. 기사 원문은 넣지 않았다 (제목·링크·짧은 인용만). 회사 소개·추천 이유는 이 프로젝트의 LLM이 쓴 것이다.",
        "companies": [{**{k: c[k] for k in ("id", "name_key", "domain", "display_name", "country", "rec",
                                            "kr_similar", "first_seen_at", "last_seen_at")},
                       "data": {k: v for k, v in (c["data"] or {}).items() if k not in DROP_COMPANY_KEYS}}
                      for c in companies],
        "mentions": [{k: m[k] for k in ("id", "item_id", "idx", "company_id", "decision", "discard_reason",
                                        "country", "data")} for m in mentions],
        "items": [item_out(r, "\n".join(quotes.get(r["id"], []))) for r in items]
                 + [item_out(r, None) for r in kr],
    }
    path = path or EXAMPLES_DIR / "ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return path


def load(conn: psycopg.Connection, path: Path | None = None) -> dict:
    """빈 DB(마이그레이션만 된 것)에 예제 장부를 넣는다. id를 그대로 쓰고 시퀀스를 맞춘다."""
    data = json.loads((path or EXAMPLES_DIR / "ledger.json").read_text(encoding="utf-8"))
    for it in data["items"]:
        conn.execute(
            """INSERT INTO items (id, source_id, signal, url, url_hash, title, title_key, summary, status,
                                  published_at, fetched_at, data)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s::timestamptz, now()),%s) ON CONFLICT DO NOTHING""",
            (it["id"], it["source_id"], it["signal"], it["url"], it["url_hash"], it["title"], it["title_key"],
             it.get("summary", ""), it["status"], it["published_at"], it["fetched_at"], Jsonb(it["data"])))
    for c in data["companies"]:
        conn.execute(
            """INSERT INTO companies (id, name_key, domain, display_name, country, rec, kr_similar, first_seen_at,
                                      last_seen_at, data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (c["id"], c["name_key"], c["domain"], c["display_name"], c["country"], c["rec"], c["kr_similar"],
             c["first_seen_at"], c["last_seen_at"], Jsonb(c["data"])))
    for m in data["mentions"]:
        conn.execute(
            """INSERT INTO mentions (id, item_id, idx, company_id, decision, discard_reason, country, data)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (m["id"], m["item_id"], m["idx"], m["company_id"], m["decision"], m["discard_reason"], m["country"],
             Jsonb(m["data"])))
    for t in ("items", "companies", "mentions"):
        conn.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), (SELECT coalesce(max(id), 1) FROM {t}))")
    return {k: len(data[k]) for k in ("companies", "mentions", "items")}
