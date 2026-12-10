"""Go 레이더 장부 가져오기 (개발·예제·녹화용).

Go 장부(Mac mini에서 읽기 전용으로 덤프한 사본)에서 **수집 허가를 확인한 소스의 데이터만** 가져온다.
- 기사: 허가 소스의 것만. 한국 소스 기사는 상태를 kr_index로 맞춘다.
- 언급(A단계 추출): 가져온 기사에 딸린 것만.
- 회사: 가져온 언급에 나온 회사만. 금지 소스 기사에도 나온 회사는 회사 단위 LLM 결과
  (추천 판정·회사 소개)를 버리고, 한국 비교 후보에 금지 소스 기사가 있으면 한국 비교도 버린다.
  버린 회사는 data.needs_rerun 으로 표시해 우리 B·C단계가 다시 만든다.
다시 돌려도 중복이 생기지 않는다 (기사는 url_hash, 회사는 도메인·이름 키, 언급은 기사×순서).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

# 회사 단위 LLM 결과: 그 회사가 금지 소스 기사에도 나왔으면 버린다.
PROFILE_KEYS = ("profile", "rec_at", "rec_ver", "rec_pending", "rec_reason", "rec_model", "signals")
# 한국 비교 결과: 비교 후보에 금지 소스 기사가 있으면 버린다.
KR_KEYS = ("kr_candidates", "kr_pending", "kr_matches", "kr_backend", "kr_checked_at", "kr_reason",
           "kr_model", "kr_web_searched_at")


@dataclass
class ImportStats:
    items: int = 0
    items_skipped: int = 0
    mentions: int = 0
    companies: int = 0
    companies_existing: int = 0
    profile_dropped: int = 0
    kr_dropped: int = 0
    by_source: dict[str, int] = field(default_factory=dict)


def _json(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def _item_status(status: str, is_kr: bool) -> str:
    if is_kr and status != "dup":
        return "kr_index"
    if status == "llm_submitted":  # Go 쪽 배치는 우리 것이 아니다
        return "llm_pending"
    return status


def import_go(conn: psycopg.Connection, go: psycopg.Connection, permitted: set[str]) -> ImportStats:
    st = ImportStats()
    allowed = sorted(permitted)
    go.row_factory = dict_row

    with conn.transaction():
        # ── 기사 ──
        item_map: dict[int, int] = {}
        go_items = go.execute(
            """
            SELECT id, source_id, signal, country, lang, is_kr, url, url_hash, external_id, title, title_key,
                   summary, body, published_at, event_at, fetched_at, status, status_reason, cycle_week,
                   dup_of, data
            FROM items WHERE source_id = ANY(%s) ORDER BY id
            """,
            (allowed,),
        ).fetchall()
        for it in go_items:
            data = dict(it["data"] or {})
            data.update(
                body=it["body"], lang=it["lang"], country=it["country"], is_kr=it["is_kr"],
                event_at=_json(it["event_at"]), external_id=it["external_id"],
                status_reason=it["status_reason"], cycle_week=it["cycle_week"],
                go={"item_id": it["id"], "dup_of": it["dup_of"], "status": it["status"]},
            )
            row = conn.execute(
                """
                INSERT INTO items (source_id, signal, url, url_hash, title, title_key, summary, status,
                                   published_at, fetched_at, data)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (url_hash) DO NOTHING
                RETURNING id
                """,
                (it["source_id"], it["signal"], it["url"], it["url_hash"], it["title"], it["title_key"],
                 it["summary"], _item_status(it["status"], it["is_kr"]), it["published_at"],
                 it["fetched_at"], Jsonb(data)),
            ).fetchone()
            if row:
                st.items += 1
                st.by_source[it["source_id"]] = st.by_source.get(it["source_id"], 0) + 1
                item_map[it["id"]] = row[0]
            else:
                st.items_skipped += 1
                item_map[it["id"]] = conn.execute(
                    "SELECT id FROM items WHERE url_hash = %s", (it["url_hash"],)
                ).fetchone()[0]
        for it in go_items:
            if it["dup_of"] in item_map:
                conn.execute(
                    "UPDATE items SET dup_of = %s WHERE id = %s AND dup_of IS NULL",
                    (item_map[it["dup_of"]], item_map[it["id"]]),
                )

        # ── 언급 ──
        go_mentions = go.execute(
            "SELECT * FROM mentions WHERE item_id = ANY(%s) ORDER BY id", (list(item_map),)
        ).fetchall()
        go_company_ids = sorted({m["company_id"] for m in go_mentions if m["company_id"] is not None})

        # ── 회사 ──
        tainted = {
            r["company_id"]
            for r in go.execute(
                """
                SELECT DISTINCT m.company_id FROM mentions m JOIN items i ON i.id = m.item_id
                WHERE m.company_id = ANY(%s) AND NOT (i.source_id = ANY(%s))
                """,
                (go_company_ids, allowed),
            )
        }
        company_map: dict[int, int] = {}
        for c in go.execute("SELECT * FROM companies WHERE id = ANY(%s) ORDER BY id", (go_company_ids,)):
            data = dict(c["data"] or {})
            dropped: list[str] = []
            rec, kr_similar = c["rec"], c["kr_similar"]
            if c["id"] in tainted:
                dropped += [k for k in PROFILE_KEYS if k in data]
                for k in PROFILE_KEYS:
                    data.pop(k, None)
                rec = None
                st.profile_dropped += 1
            kr_bad = c["id"] in tainted or any(
                cand.get("from") == "db" and cand.get("source") not in permitted
                for cand in data.get("kr_candidates") or []
            )
            if kr_bad:
                kr_similar = None
                if any(k in data for k in KR_KEYS):
                    dropped += [k for k in KR_KEYS if k in data]
                    for k in KR_KEYS:
                        data.pop(k, None)
                    st.kr_dropped += 1
            else:
                for cand in data.get("kr_candidates") or []:
                    if cand.get("from") == "db" and cand.get("item_id") is not None:
                        cand["go_item_id"] = cand["item_id"]
                        cand["item_id"] = item_map.get(cand["item_id"])
            data["go"] = {"company_id": c["id"], "kr_week": c["kr_week"]}
            if dropped:
                data["needs_rerun"] = True
                data["go"]["dropped"] = dropped

            if c["domain"]:
                existing = conn.execute("SELECT id FROM companies WHERE domain = %s", (c["domain"],)).fetchone()
            else:
                existing = conn.execute(
                    "SELECT id FROM companies WHERE name_key = %s AND domain IS NULL", (c["name_key"],)
                ).fetchone()
            if existing:
                company_map[c["id"]] = existing[0]
                st.companies_existing += 1
                continue
            company_map[c["id"]] = conn.execute(
                """
                INSERT INTO companies (name_key, domain, display_name, country, rec, kr_similar,
                                       first_seen_at, last_seen_at, data)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                """,
                (c["name_key"], c["domain"], c["display_name"], c["country"], rec, kr_similar,
                 c["first_seen_at"], c["last_seen_at"], Jsonb(data)),
            ).fetchone()[0]
            st.companies += 1

        for m in go_mentions:
            data = dict(m["data"] or {})
            data.update(company_name=m["company_name"], backend=m["backend"], model=m["model"],
                        prompt_ver=m["prompt_ver"], go={"mention_id": m["id"]})
            row = conn.execute(
                """
                INSERT INTO mentions (item_id, idx, company_id, decision, discard_reason, country, data, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (item_id, idx) DO NOTHING RETURNING id
                """,
                (item_map[m["item_id"]], m["idx"], company_map.get(m["company_id"]), m["decision"],
                 m["discard_reason"], m["country"], Jsonb(data), m["created_at"]),
            ).fetchone()
            if row:
                st.mentions += 1
    return st
