"""Go 장부 가져오기: 허가 소스만, 오염된 회사 단위 결과는 버린다."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import db, importgo

GO_SCHEMA = """
CREATE TABLE items (
    id bigint PRIMARY KEY, source_id text, signal text, country text, lang text, is_kr boolean,
    url text, url_hash text, external_id text, title text, title_key text, summary text, body text,
    published_at timestamptz, event_at timestamptz, fetched_at timestamptz, status text,
    status_reason text, cycle_week text, dup_of bigint, data jsonb);
CREATE TABLE companies (
    id bigint PRIMARY KEY, display_name text, name_key text, domain text, country text,
    first_seen_at timestamptz, last_seen_at timestamptz, kr_similar text, kr_week text, data jsonb, rec text);
CREATE TABLE mentions (
    id bigint PRIMARY KEY, item_id bigint, idx int, company_id bigint, company_name text, country text,
    decision text, discard_reason text, backend text, model text, prompt_ver text, data jsonb,
    created_at timestamptz);
"""

PERMITTED = {"bridge", "platum"}


def _item(id, source, url, is_kr=False, status="extracted", dup_of=None):
    return (id, source, "funding_news", "JP", "ja", is_kr, url, f"h{id}", None, f"title {id}", f"t{id}",
            "summary", "body text", None, "2026-12-01", "2026-12-01", status, None, "2026-W49", dup_of,
            Jsonb({"source_name": source}))


@pytest.fixture
def go_dsn(make_db):
    dsn = make_db()
    with psycopg.connect(dsn) as go:
        go.execute(GO_SCHEMA)
        items = [
            _item(1, "bridge", "https://thebridge.jp/a"),
            _item(2, "bridge", "https://thebridge.jp/a2", status="dup", dup_of=1),
            _item(3, "eu-startups", "https://eu-startups.com/x"),          # 허가 안 된 소스
            _item(4, "platum", "https://platum.kr/k", is_kr=True, status="archived"),
            _item(5, "unicornfactory", "https://unicornfactory.co.kr/u", is_kr=True, status="kr_index"),
        ]
        go.cursor().executemany(f"INSERT INTO items VALUES ({','.join(['%s'] * 21)})", items)
        clean_kr = [{"from": "db", "source": "platum", "item_id": 4}, {"from": "web", "source": "x.kr"}]
        bad_kr = [{"from": "db", "source": "unicornfactory", "item_id": 5}]
        companies = [
            # 10: 허가 소스에만 나옴 → 전부 유지
            (10, "Clean", "clean", "clean.jp", "JP", None, None, "없음", "2026-W49",
             Jsonb({"profile": {"business": "b"}, "rec_reason": "r", "kr_candidates": clean_kr}), "추천"),
            # 11: 금지 소스에도 나옴 → 소개·추천·한국 비교 버림
            (11, "Mixed", "mixed", None, "JP", None, None, "있음", "2026-W49",
             Jsonb({"profile": {"business": "b"}, "rec_reason": "r", "kr_candidates": clean_kr,
                    "homepage_url": "https://mixed.jp"}), "추천"),
            # 12: 허가 소스에만 나오지만 한국 비교 후보에 금지 소스 → 한국 비교만 버림
            (12, "KrBad", "krbad", None, "JP", None, None, "비슷함", "2026-W49",
             Jsonb({"profile": {"business": "b"}, "kr_candidates": bad_kr, "kr_reason": "k"}), "보류"),
            # 13: 금지 소스에만 나옴 → 가져오지 않음
            (13, "Denied", "denied", None, "EU", None, None, None, None, Jsonb({}), "추천"),
        ]
        go.cursor().executemany(f"INSERT INTO companies VALUES ({','.join(['%s'] * 11)})",
                                [c[:5] + ("2026-12-01", "2026-12-01") + c[7:] for c in companies])
        mentions = [
            (100, 1, 0, 10, "Clean", "JP", "kept", None, "anthropic", "haiku", "a-1", Jsonb({"evidence_quote": "q"}), "2026-12-01"),
            (101, 1, 1, 11, "Mixed", "JP", "kept", None, "anthropic", "haiku", "a-1", Jsonb({}), "2026-12-01"),
            (102, 1, 2, 12, "KrBad", "JP", "kept", None, "anthropic", "haiku", "a-1", Jsonb({}), "2026-12-01"),
            (103, 3, 0, 11, "Mixed", "JP", "kept", None, "anthropic", "haiku", "a-1", Jsonb({}), "2026-12-01"),
            (104, 3, 1, 13, "Denied", "EU", "kept", None, "anthropic", "haiku", "a-1", Jsonb({}), "2026-12-01"),
        ]
        go.cursor().executemany(f"INSERT INTO mentions VALUES ({','.join(['%s'] * 13)})", mentions)
    return dsn


def _run(temp_dsn, go_dsn):
    with psycopg.connect(temp_dsn) as conn, psycopg.connect(go_dsn) as go:
        db.migrate(conn)
        return importgo.import_go(conn, go, PERMITTED)


def test_only_permitted_sources(temp_dsn, go_dsn):
    st = _run(temp_dsn, go_dsn)
    assert st.items == 3 and st.mentions == 3 and st.companies == 3
    with psycopg.connect(temp_dsn) as conn:
        assert {r[0] for r in conn.execute("SELECT source_id FROM items")} == PERMITTED
        assert {r[0] for r in conn.execute("SELECT display_name FROM companies")} == {"Clean", "Mixed", "KrBad"}
        # 한국 소스 기사는 kr_index, 중복 기사는 새 id로 이어진다
        assert conn.execute("SELECT status FROM items WHERE source_id = 'platum'").fetchone()[0] == "kr_index"
        dup = conn.execute("SELECT d.dup_of = o.id FROM items d, items o WHERE d.url_hash = 'h2' AND o.url_hash = 'h1'").fetchone()[0]
        assert dup


def test_tainted_company_results_are_dropped(temp_dsn, go_dsn):
    st = _run(temp_dsn, go_dsn)
    assert st.profile_dropped == 1 and st.kr_dropped == 2
    with psycopg.connect(temp_dsn) as conn:
        rows = {r[0]: r[1:] for r in conn.execute("SELECT display_name, rec, kr_similar, data FROM companies")}
    rec, kr, data = rows["Clean"]
    assert rec == "추천" and kr == "없음" and "profile" in data and "needs_rerun" not in data
    platum_id = data["kr_candidates"][0]["item_id"]
    assert platum_id != 4 and data["kr_candidates"][0]["go_item_id"] == 4

    rec, kr, data = rows["Mixed"]
    assert rec is None and kr is None and data["needs_rerun"]
    assert "profile" not in data and "kr_candidates" not in data
    assert data["homepage_url"] == "https://mixed.jp"     # 뉴스 소스가 아닌 홈페이지 정보는 남긴다

    rec, kr, data = rows["KrBad"]
    assert rec == "보류" and kr is None and "profile" in data and "kr_reason" not in data


def test_import_is_idempotent(temp_dsn, go_dsn):
    _run(temp_dsn, go_dsn)
    st = _run(temp_dsn, go_dsn)
    assert st.items == 0 and st.items_skipped == 3 and st.mentions == 0 and st.companies == 0
