"""소스 목록: config/sources.csv 읽기와 DB 동기화.

소스를 켜고 끄는 것은 CSV만 고친다 (코드 수정 없음). 수집 허가 근거도 CSV에 있다 (DESIGN §4).
"""

from __future__ import annotations

import csv
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from .config import ROOT

DEFAULT_CSV = ROOT / "config" / "sources.csv"


def load(path: Path | None = None) -> list[dict[str, str]]:
    with open(path or DEFAULT_CSV, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def permitted_ids(rows: list[dict[str, str]]) -> set[str]:
    """켜져 있고 수집 허가를 확인한 소스만."""
    return {r["source_id"] for r in rows if r["active"] == "y" and r.get("permission") == "ok"}


def sync(conn: psycopg.Connection, rows: list[dict[str, str]]) -> int:
    """CSV 행을 sources 표에 맞춘다. 수집 상태(feed_status·실패 횟수)는 건드리지 않는다.
    CSV에서 뺀 소스는 꺼짐으로 바꾼다 (지우지 않는다: 예전 기사가 가리킨다)."""
    with conn.transaction():
        for r in rows:
            conn.execute(
                """
                INSERT INTO sources (source_id, active, fetch_type, signal, data)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (source_id) DO UPDATE SET
                    active = EXCLUDED.active,
                    fetch_type = EXCLUDED.fetch_type,
                    signal = EXCLUDED.signal,
                    data = sources.data || jsonb_build_object('csv', EXCLUDED.data->'csv'),
                    updated_at = now()
                """,
                (
                    r["source_id"],
                    r["active"] == "y" and r.get("permission") == "ok",
                    r["fetch_type"],
                    r["signal"],
                    Jsonb({"csv": r}),
                ),
            )
        conn.execute("UPDATE sources SET active = false, updated_at = now() WHERE active AND NOT (source_id = ANY(%s))",
                     ([r["source_id"] for r in rows],))
    return len(rows)
