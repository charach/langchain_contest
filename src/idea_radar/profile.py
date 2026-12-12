"""내 프로필: YAML 파일 → profile 테이블(행 1개)."""

from __future__ import annotations

from pathlib import Path

import psycopg
import yaml
from psycopg.types.json import Jsonb

FIELDS = ("interests", "customers", "not_interested", "skills", "directions", "how_i_build")


def load(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    unknown = set(raw) - set(FIELDS)
    if unknown:
        raise ValueError(f"알 수 없는 항목: {sorted(unknown)} (쓸 수 있는 것: {FIELDS})")
    out = {}
    for key in FIELDS:
        val = raw.get(key) or []
        if not isinstance(val, list) or not all(isinstance(v, str) and v.strip() for v in val):
            raise ValueError(f"{key}는 비어 있지 않은 문장 목록이어야 한다")
        out[key] = [v.strip() for v in val]
    return out


def save(conn: psycopg.Connection, data: dict) -> None:
    conn.execute(
        """
        INSERT INTO profile (id, data, updated_at) VALUES (1, %s, now())
        ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, updated_at = now()
        """,
        (Jsonb(data),),
    )
