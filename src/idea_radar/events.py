"""에이전트 이벤트: 감시 대상 고르기와 대기 이벤트 처리.

- explore 이벤트는 파이프라인이 B단계 뒤에 만든다 (새 추천 회사).
- validate 이벤트(기술 가능성 조사)는 화면에서 아이디어를 등록·수정할 때, 그리고 카드 후보가 승인될 때 만든다.
- watch 이벤트는 여기서 만든다: 아이디어의 감시 검색어(watch_terms, 한국어 고객·문제 쪽)로 최근 들어온 회사의
  한국어 칸을 찾아, 문제·방식 쪽이 맞는 것만 고른다 (LLM 없이 싸게 거르고, 진짜 겹치는지는 watch.py가 Haiku 1회로 가린다).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from .budget import BudgetExceeded



def register_manual_idea(conn: psycopg.Connection, fields: dict, via: str | None = None) -> int:
    """직접 등록 (웹 [직접 등록]·텔레그램): manual 아이디어 + 기술 조사 대기 이벤트.
    에이전트 도구가 아니라 사람이 쓰는 경로다."""
    data, reason = dict(fields), {"reason": "manual"}
    if via:
        data["via"] = reason["via"] = via
    with conn.transaction():
        idea_id = conn.execute("INSERT INTO ideas (source, data) VALUES ('manual', %s) RETURNING id",
                               (Jsonb(data),)).fetchone()[0]
        conn.execute("INSERT INTO events (kind, idea_id, status, data) VALUES ('validate', %s, 'pending', %s)",
                     (idea_id, Jsonb(reason)))
    return idea_id


def _hit(term: str, doc: str) -> bool:
    """검색어의 단어가 모두 들어 있으면 맞은 것으로 센다 (대소문자 무시)."""
    return all(w in doc for w in term.lower().split())


def match_watch(conn: psycopg.Connection, since_days: int = 14, min_hits: int = 1,
                max_per_idea: int = 3) -> list[tuple[int, int]]:
    """최근 들어온 회사 × 감시 검색어가 있는 아이디어 → watch 이벤트 (DESIGN §2 ④, LLM 없음).
    회사의 한국어 칸(한 줄 요약·대상 고객·키워드·산업)에서만 찾는다. 문제·방식 쪽이 1개 이상 맞고
    전체로 min_hits개 이상 맞아야 후보다. 같은 회사×아이디어는 한 번만 만든다. 기본값은 settings.yaml watch와 같다."""
    ideas = conn.execute(
        """SELECT i.id, i.data->'watch_terms', e.company_id
           FROM ideas i LEFT JOIN agent_runs r ON r.id = (i.data->>'from_run_id')::bigint
           LEFT JOIN events e ON e.id = r.event_id
           WHERE i.active AND jsonb_array_length(coalesce(i.data->'watch_terms'->'problem', '[]'::jsonb)) > 0"""
    ).fetchall()
    if not ideas:
        return []
    docs = {cid: (doc or "").lower() for cid, doc in conn.execute(
        """SELECT c.id, string_agg(concat_ws(' ', m.data->>'one_liner_ko', m.data->>'target_customer_ko',
                                             m.data->>'keywords_ko', m.data->>'category'), ' ')
           FROM companies c JOIN mentions m ON m.company_id = c.id AND m.decision = 'kept'
           WHERE c.first_seen_at > now() - make_interval(days => %s)
           GROUP BY c.id""", (since_days,))}
    created = []
    for idea_id, terms, source_company in ideas:
        customer, problem = (terms or {}).get("customer") or [], (terms or {}).get("problem") or []
        scored: list[tuple[int, int, list[str]]] = []
        for cid, doc in docs.items():
            if cid == source_company:
                continue
            hp = [t for t in problem if _hit(t, doc)]
            hc = [t for t in customer if _hit(t, doc)]
            if hp and len(hp) + len(hc) >= min_hits:
                scored.append((len(hp) + len(hc), cid, hp + hc))
        existing = {r[0] for r in conn.execute(
            "SELECT company_id FROM events WHERE kind = 'watch' AND idea_id = %s", (idea_id,))}
        for n, cid, hits in sorted(scored, key=lambda x: -x[0])[:max_per_idea]:
            if cid in existing:
                continue
            row = conn.execute(
                "INSERT INTO events (kind, company_id, idea_id, data) VALUES ('watch', %s, %s, %s) "
                "ON CONFLICT DO NOTHING RETURNING id",
                (cid, idea_id, Jsonb({"score": n, "hits": hits})),
            ).fetchone()
            if row:
                created.append((cid, idea_id))
    return created


@dataclass
class RunStats:
    done: list[int] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)
    deferred: str | None = None   # 예산 부족 등으로 남긴 이유


def run_pending(runner, conn: psycopg.Connection, limit: int = 10,
                kinds: tuple[str, ...] = ("explore", "validate", "watch"), retries: int = 0) -> RunStats:
    """대기 이벤트를 오래된 것부터 최대 limit건 처리한다. 예산이 모자라면 멈추고 남긴다 (다음 실행에서 이어 한다).
    한 건씩 다시 조회하므로, 처리 중에 생긴 이벤트(카드의 미리 검증)도 같은 실행에서 돈다.
    오류로 실패한 이벤트는 retries번까지 대기로 되돌린다. 같은 실행에서는 다시 잡지 않으므로 다음 회차에 새 thread로 돈다."""
    st = RunStats()
    seen: list[int] = []
    while len(seen) < limit:
        row = conn.execute(
            "SELECT id, kind, company_id, idea_id FROM events WHERE status = 'pending' AND kind = ANY(%s) "
            "AND NOT (id = ANY(%s)) ORDER BY created_at, id LIMIT 1", (list(kinds), seen)).fetchone()
        if row is None:
            break
        event_id, kind, company_id, idea_id = row
        seen.append(event_id)
        try:
            if kind == "explore":
                runner.start_explore(company_id, event_id=event_id)
            elif kind == "validate":
                runner.start_validate(idea_id, event_id=event_id)
            else:   # 감시: 에이전트가 아니라 Haiku 1회 거르기 (2026-12-13)
                from . import watch
                watch.check(conn, runner.s, event_id, runner.brief_client)
            st.done.append(event_id)
        except BudgetExceeded as e:
            st.deferred = str(e)
            break
        except Exception as e:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
            conn.execute(
                """UPDATE events SET
                       status = CASE WHEN coalesce((data->>'retries')::int, 0) < %s THEN 'pending' ELSE 'failed' END,
                       data = data || jsonb_build_object(
                           'error', %s::text,
                           'retries', coalesce((data->>'retries')::int, 0)
                                      + CASE WHEN coalesce((data->>'retries')::int, 0) < %s THEN 1 ELSE 0 END)
                   WHERE id = %s""", (retries, repr(e)[:500], retries, event_id))
            st.failed.append((event_id, repr(e)[:200]))
    return st


def run_watch(conn: psycopg.Connection, settings, limit: int | None = None, client=None) -> RunStats:
    """회차의 "감시 거르기" 단계: 대기 중인 감시 이벤트를 Haiku로 거른다 (에이전트 없음, DESIGN §2 ④).
    예산이 모자라면 멈추고 남긴다. 실패한 이벤트는 실패로 둔다 (retry-failed로 되돌린다)."""
    from . import watch

    st = RunStats()
    n = int(limit if limit is not None else settings["watch"].get("cycle_limit", 20))
    rows = conn.execute("SELECT id FROM events WHERE status = 'pending' AND kind = 'watch' ORDER BY created_at, id LIMIT %s",
                        (n,)).fetchall()
    for (event_id,) in rows:
        try:
            watch.check(conn, settings, event_id, client)
            st.done.append(event_id)
        except BudgetExceeded as e:
            st.deferred = str(e)
            break
        except Exception as e:  # noqa: BLE001
            conn.execute("UPDATE events SET status = 'failed', data = data || jsonb_build_object('error', %s::text) "
                         "WHERE id = %s", (repr(e)[:500], event_id))
            st.failed.append((event_id, repr(e)[:200]))
    return st


def retry_failed(conn: psycopg.Connection, kinds: tuple[str, ...] = ("explore", "validate", "watch")) -> list[int]:
    """실패한 이벤트를 대기로 되돌린다 (재시도 횟수도 0으로). 다음 run-events·회차가 새 thread로 돈다.
    거절된 후보·보관한 아이디어의 검증은 되돌리지 않는다."""
    rows = conn.execute(
        """UPDATE events e SET status = 'pending', data = (e.data - 'error') || '{"retries": 0}'::jsonb
           WHERE e.status = 'failed' AND e.kind = ANY(%s)
             AND (e.kind <> 'validate' OR EXISTS (
                   SELECT 1 FROM ideas i WHERE i.id = e.idea_id
                     AND (i.active OR (i.data->>'candidate' = 'true' AND i.data->>'rejected' IS NULL))))
           RETURNING e.id""", (list(kinds),)).fetchall()
    return [r[0] for r in rows]
