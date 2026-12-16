"""배치 단계 A(추출)·C(추천)·B(회사 소개·한국 비교): 대상 고르기, 요청 만들기, 결과 적용.

상태 (DESIGN §4 "판정 단계"):
- items: new → llm_pending(배치 제출, data.llm_batch) → extracted / 실패면 다시 llm_pending,
  llm.max_attempts번 실패하면 llm_error. 배치가 끝났는데 llm_pending으로 남은 것은 다시 낸다.
- mentions: A단계 결과마다 1행. 판정(judge.judge_mention)을 바로 적용해 kept·discarded(사유)·kr_index.
  kept·kr_index는 회사에 묶는다 (companies.upsert).
- companies: rec IS NULL이고 kept 언급이 있으면 C단계 (data.rec_batch로 제출 중 표시).
  rec가 추천·혁신이고 kr_similar IS NULL이면 B단계 (data.kr_batch). B가 끝나면 explore 이벤트를 만든다.
- 실패한 회사는 data.rec_attempts·kr_attempts를 올리고 max_attempts에 닿으면 더 내지 않는다.
결과 적용은 대상의 배치 표시가 그 배치일 때만 한다 (다시 회수해도 두 번 적용하지 않는다).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .. import companies, judge
from ..config import Settings
from . import schemas
from .llm import Req, Result, annual_system, fill, load_prompt

STAGE_A_SIGNALS = ("funding_news", "pitch_winner", "launch")
# 출시 글에만 붙는 안내. A단계 시스템 프롬프트는 투자 기사 기준이라 그대로면 회사를 비워 두는 일이 있다 (2026-12-16 시험: 6건 중 3건)
LAUNCH_NOTE = ("launch (회사가 직접 쓴 출시 글. 투자 사실이 없어도 글을 쓴 회사 1곳을 mentions에 넣고, "
               "evidence_quote는 title을 그대로 복사한다)")
ARTICLES = 3              # C·B단계에 넣는 최근 보존 기사 수
ARTICLE_CHARS = 1500      # 기사 한 건 본문 최대 글자 (C·B)
A_TEXT_CHARS = 20000      # A단계 원문 최대 글자
ANNUAL_TEXT_CHARS = 60000
CANDIDATE_SUMMARY = 150
EST_OUT = {"a": 900, "c": 600, "b": 1500, "t": 8000}   # 요청당 예상 출력 토큰 (생각 포함). T는 회사 수백 곳 배정
DEFAULTS = {
    "a": {"model": "claude-haiku-5-5", "effort": "low", "max_tokens": 8000, "annual_max_tokens": 32000},
    "c": {"model": "claude-sonnet-5-5", "effort": "low", "max_tokens": 8000},
    "b": {"model": "claude-sonnet-5-5", "effort": "low", "max_tokens": 8000, "kr_candidates": 8},
    "t": {"model": "claude-sonnet-5-5", "effort": "low", "max_tokens": 32000, "max_themes": 40,
          "build_limit": 800, "assign_limit": 300},
}


def stage_cfg(settings: Settings, stage: str) -> dict:
    return DEFAULTS[stage] | (settings["llm"].get(f"stage_{stage}") or {})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(s: str | None, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n]


def _cur(conn: psycopg.Connection):
    return conn.cursor(row_factory=dict_row)


@dataclass
class Work:
    """한 단계에서 제출할 묶음."""
    stage: str
    model: str
    prompt_ver: str
    reqs: list[Req] = field(default_factory=list)
    targets: dict[str, dict] = field(default_factory=dict)   # custom_id → {"item_id": n} / {"company_id": n}
    extra: dict[str, Any] = field(default_factory=dict)       # 제출 때 대상에 저장할 값 (B: 한국 후보)


_OPEN = "NOT EXISTS (SELECT 1 FROM llm_batches b WHERE b.batch_id = {col} AND b.status = 'submitted')"


# ══ A단계: 추출 ══

def _item_text(it: dict) -> str:
    body, summary = (it["data"] or {}).get("body") or "", it["summary"] or ""
    return body if len(body) > len(summary) else summary


def _judge_text(it: dict) -> str:
    """판정 규칙 2·3이 보는 원문: 제목 + 요약 + 본문 (+ 구조화 소스가 데이터로 준 회사명)."""
    d = it["data"] or {}
    return "\n".join(x for x in (it["title"], it["summary"], d.get("body"), d.get("company_name")) if x)


def _is_annual(it: dict) -> bool:
    return bool((it["data"] or {}).get("annual")) or (it.get("src") or {}).get("adapter") == "annual_winners_page"


def build_a(conn: psycopg.Connection, settings: Settings, limit: int) -> Work:
    cfg = stage_cfg(settings, "a")
    pa, pw = load_prompt("stage_a.md"), load_prompt("annual_winners.md")
    w = Work("a", cfg["model"], pa.version)
    rows = _cur(conn).execute(
        f"""
        SELECT i.id, i.source_id, i.signal, i.url, i.title, i.summary, i.published_at, i.data, s.data->'csv' AS src
        FROM items i LEFT JOIN sources s ON s.source_id = i.source_id
        WHERE i.signal = ANY(%s)
          AND (i.status = 'new' OR (i.status = 'llm_pending'
               AND (i.data->>'llm_batch' IS NULL OR {_OPEN.format(col="i.data->>'llm_batch'")})))
        ORDER BY i.id LIMIT %s
        """,
        (list(STAGE_A_SIGNALS), limit),
    ).fetchall()
    sys_a, sys_w = pa.system_text(), annual_system(pa, pw)
    for it in rows:
        d, src = it["data"] or {}, it["src"] or {}
        src_name = d.get("source_name") or src.get("name") or it["source_id"]
        cid = f"a-{it['id']}"
        if _is_annual(it):
            year = d.get("year") or (it["published_at"].year if it["published_at"] else "")
            user = fill(pw.user, {"event": d.get("event") or src_name, "year": year, "source_name": src_name,
                                  "url": it["url"], "page_text": _clip(_item_text(it), ANNUAL_TEXT_CHARS)})
            w.reqs.append(Req(cid, cfg["model"], sys_w, user, schemas.EXTRACTION, cfg["annual_max_tokens"],
                              cfg.get("effort")))
        else:
            user = fill(pa.user, {
                "signal": LAUNCH_NOTE if it["signal"] == "launch" else it["signal"], "source_name": src_name,
                "source_country": d.get("country") or src.get("country") or "",
                "signal_detail": d.get("signal_detail") or "", "title": it["title"],
                "published_at": it["published_at"].date().isoformat() if it["published_at"] else "",
                "text": _clip(_item_text(it), A_TEXT_CHARS)})
            w.reqs.append(Req(cid, cfg["model"], sys_a, user, schemas.EXTRACTION, cfg["max_tokens"], cfg.get("effort")))
        w.targets[cid] = {"item_id": it["id"], "prompt_ver": pw.version if _is_annual(it) else pa.version}
    return w


def mark_a(conn: psycopg.Connection, w: Work, batch_id: str) -> None:
    ids = [t["item_id"] for t in w.targets.values()]
    conn.execute("UPDATE items SET status = 'llm_pending', data = data || jsonb_build_object('llm_batch', %s::text) "
                 "WHERE id = ANY(%s)", (batch_id, ids))


def _round_label(r: str) -> str:
    if r in ("pre-seed", "seed"):
        return r.capitalize()
    if r == "series_e_plus":
        return "Series E+"
    if r.startswith("series_"):
        return "Series " + r[len("series_"):].upper()
    return r[:1].upper() + r[1:]


def _fmt_amount(v: float, cur: str) -> str:
    sym = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥", "INR": "₹", "KRW": "₩"}.get(cur.upper(),
                                                                                              cur.upper() + " ")
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if v >= div:
            return f"{sym}{v / div:.1f}".removesuffix(".0") + unit
    return f"{sym}{v:.1f}".removesuffix(".0")


def signal_line(it: dict, m: dict) -> str:
    """회사에 쌓이는 근거 한 줄 (funding_news: Series A · $12M · Accel (BRIDGE))."""
    d, src = it["data"] or {}, it.get("src") or {}
    parts = [d["signal_detail"]] if d.get("signal_detail") else []
    if m.get("round"):
        parts.append(_round_label(m["round"]))
    if m.get("amount") is not None:
        parts.append(_fmt_amount(float(m["amount"]), m.get("currency") or ""))
    inv = [i for i in m.get("investors") or [] if i]
    if inv:
        parts.append(", ".join(inv[:3]))
    if m.get("award_prize") and m["award_prize"] not in " ".join(parts):
        parts.append(m["award_prize"])
    return f"{it['signal']}: {' · '.join(parts)} ({d.get('source_name') or src.get('name') or it['source_id']})"


def _event(conn: psycopg.Connection, company_id: int, data: dict, only_if_none: bool) -> int | None:
    """explore 이벤트 (에이전트에 넘기는 곳). 같은 회사의 탐색이 이미 있으면 만들지 않는다.

    only_if_none: 어떤 상태든 탐색 이벤트가 있으면 안 만든다 (새 회사). 아니면 대기·실행 중인 것만 본다 (새 기사).
    """
    statuses = ["pending", "running", "done", "failed"] if only_if_none else ["pending", "running"]
    if conn.execute("SELECT 1 FROM events WHERE kind = 'explore' AND company_id = %s AND status = ANY(%s)",
                    (company_id, statuses)).fetchone():
        return None
    return conn.execute("INSERT INTO events (kind, company_id, status, data) VALUES ('explore', %s, 'pending', %s) "
                        "RETURNING id", (company_id, Jsonb(data))).fetchone()[0]


def apply_a(conn: psycopg.Connection, settings: Settings, batch_id: str, target: dict, r: Result,
            model: str) -> str:
    """A단계 결과 1건. 돌려주는 값: ok / failed / skipped (이미 적용함). 호출하는 쪽이 트랜잭션을 연다."""
    it = _cur(conn).execute(
        """SELECT i.id, i.source_id, i.signal, i.url, i.title, i.summary, i.status, i.published_at, i.fetched_at,
                  i.data, s.data->'csv' AS src
           FROM items i LEFT JOIN sources s ON s.source_id = i.source_id WHERE i.id = %s FOR UPDATE OF i""",
        (target["item_id"],)).fetchone()
    if not it or it["status"] != "llm_pending" or (it["data"] or {}).get("llm_batch") != batch_id:
        return "skipped"
    ex = r.data if r.ok else None
    if r.ok and not (isinstance(ex, dict) and isinstance(ex.get("mentions"), list)):
        r = Result(r.custom_id, False, error="스키마 불일치", usage=r.usage)
    if not r.ok:
        fail_item(conn, settings, it["id"], r.error)
        return "failed"

    d, src = it["data"] or {}, it["src"] or {}
    rules = judge.load_mention_rules()
    text, is_funding = _judge_text(it), bool(ex.get("is_funding_event"))
    source_is_kr = bool(d.get("is_kr")) or (src.get("country") or "").upper() == "KR"
    seen = it["published_at"] or it["fetched_at"]
    n = conn.execute("SELECT count(*) FROM mentions WHERE item_id = %s", (it["id"],)).fetchone()[0]
    # 이미 언급이 있는 기사(다시 추출)는 기존 언급을 그대로 둔다 (에이전트 기록이 그 언급을 가리킬 수 있다)
    for idx, m in enumerate(ex["mentions"] if n == 0 else []):
        if not isinstance(m, dict):
            continue
        m = dict(m)
        usd = judge.to_usd(m.get("amount"), m.get("currency"))
        if usd is not None:
            m["amount_usd"] = usd
        m.update(source="llm", backend="anthropic", model=model, prompt_ver=target.get("prompt_ver"),
                 batch_id=batch_id)
        decision, reason = judge.judge_mention(m, signal=it["signal"], title=it["title"], text=text,
                                               is_funding_event=is_funding, source_is_kr=source_is_kr, rules=rules)
        company_id = None
        if decision != judge.DISCARDED:
            company_id = companies.upsert(
                conn, display_name=m.get("company_name") or "", website=m.get("website"), country=m.get("country"),
                signal_line=signal_line(it, m), seen_at=seen)
        mid = conn.execute(
            """INSERT INTO mentions (item_id, idx, company_id, decision, discard_reason, country, data)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (item_id, idx) DO NOTHING RETURNING id""",
            (it["id"], idx, company_id, decision, reason, (m.get("country") or "").upper() or None, Jsonb(m)),
        ).fetchone()
        n += 1
        if decision == judge.KEPT and company_id and mid:
            # 이미 추천·B단계를 마친 회사의 새 기사: 에이전트가 침묵·갱신을 판단하게 넘긴다
            c = conn.execute("SELECT rec, kr_similar FROM companies WHERE id = %s", (company_id,)).fetchone()
            if c and c[0] in schemas.REC_PASS and c[1] is not None:
                _event(conn, company_id, {"trigger": "new_article", "item_id": it["id"], "mention_id": mid[0]},
                       only_if_none=False)
    extraction = {"is_funding_event": is_funding, "n_mentions": n, "model": model,
                  "prompt_ver": target.get("prompt_ver"), "batch_id": batch_id, "at": _now()}
    conn.execute(
        "UPDATE items SET status = 'extracted', data = (data - 'llm_batch' - 'llm_error') || jsonb_build_object("
        "'extraction', %s::jsonb) WHERE id = %s", (Jsonb(extraction), it["id"]))
    return "ok"


def fail_item(conn: psycopg.Connection, settings: Settings, item_id: int, reason: str) -> None:
    conn.execute(
        """
        UPDATE items SET
            status = CASE WHEN coalesce((data->>'llm_attempts')::int, 0) + 1 >= %(max)s THEN 'llm_error'
                          ELSE 'llm_pending' END,
            data = (data - 'llm_batch') || jsonb_build_object(
                'llm_attempts', coalesce((data->>'llm_attempts')::int, 0) + 1, 'llm_error', %(reason)s::text)
        WHERE id = %(id)s
        """,
        {"max": settings["llm"]["max_attempts"], "reason": reason[:500], "id": item_id},
    )


# ══ 회사 입력 (C·B 공통) ══

def company_input(conn: psycopg.Connection, company_id: int) -> dict:
    """회사의 kept 언급에서 가장 최근 설명·키워드·사이트, 최근 보존 기사 ARTICLES건."""
    ms = _cur(conn).execute(
        "SELECT m.data FROM mentions m WHERE m.company_id = %s AND m.decision = 'kept' ORDER BY m.id",
        (company_id,)).fetchall()
    best: dict = {}
    kw: list[str] = []
    site = ""
    for r in ms:
        m = r["data"] or {}
        if m.get("one_liner_ko") or not best:
            best = m
        for k in m.get("keywords_ko") or []:
            if k and k not in kw:
                kw.append(k)
        if (m.get("website") or "").strip():
            site = m["website"].strip()
    arts = _cur(conn).execute(
        """
        SELECT DISTINCT ON (i.id) i.id, i.source_id, i.title, i.summary, i.published_at, i.fetched_at, i.data->>'body' AS body
        FROM mentions m JOIN items i ON i.id = m.item_id
        WHERE m.company_id = %s AND m.decision = 'kept'
        """, (company_id,)).fetchall()
    arts.sort(key=lambda a: a["published_at"] or a["fetched_at"], reverse=True)
    lines = []
    for n, a in enumerate(arts[:ARTICLES], 1):
        when = (a["published_at"] or a["fetched_at"]).date().isoformat()
        body = a["body"] if len(a["body"] or "") > len(a["summary"] or "") else a["summary"]
        lines.append(f"{n}. [{when} {a['source_id']}] {a['title']}\n{_clip(body, ARTICLE_CHARS)}")
    return {"best": best, "keywords": kw, "site": site, "articles": "\n".join(lines) or "(없음)",
            "n_articles": min(len(arts), ARTICLES)}


def _or(v: Any, default: str) -> str:
    s = ", ".join(v) if isinstance(v, list) else str(v or "")
    return s if s.strip() else default


# ══ C단계: 추천 ══

def build_c(conn: psycopg.Connection, settings: Settings, limit: int) -> Work:
    cfg = stage_cfg(settings, "c")
    p = load_prompt("stage_c.md")
    w = Work("c", cfg["model"], p.version)
    rows = _cur(conn).execute(
        f"""
        SELECT c.id, c.display_name, c.country, c.data FROM companies c
        WHERE c.rec IS NULL
          AND EXISTS (SELECT 1 FROM mentions m WHERE m.company_id = c.id AND m.decision = 'kept')
          AND (c.data->>'rec_batch' IS NULL OR {_OPEN.format(col="c.data->>'rec_batch'")})
          AND coalesce((c.data->>'rec_attempts')::int, 0) < %s
        ORDER BY c.id LIMIT %s
        """, (settings["llm"]["max_attempts"], limit)).fetchall()
    system = p.system_text()
    for c in rows:
        ci = company_input(conn, c["id"])
        b = ci["best"]
        user = fill(p.user, {
            "display_name": c["display_name"], "country": c["country"] or "국가 모름",
            "category": _or(b.get("category"), "기타"), "customer_type": _or(b.get("customer_type"), "unknown"),
            "target_customer_ko": _or(b.get("target_customer_ko"), "모름"),
            "one_liner_ko": _or(b.get("one_liner_ko"), "모름"), "keywords_ko": _or(ci["keywords"], "—"),
            "signals": _or(" / ".join((c["data"] or {}).get("signals") or []), "—"),
            "n_articles": ci["n_articles"], "articles": ci["articles"]})
        cid = f"c-{c['id']}"
        w.reqs.append(Req(cid, cfg["model"], system, user, schemas.RECOMMEND, cfg["max_tokens"], cfg.get("effort")))
        w.targets[cid] = {"company_id": c["id"]}
    return w


def mark_companies(conn: psycopg.Connection, w: Work, batch_id: str) -> None:
    key = {"c": "rec_batch", "b": "kr_batch"}[w.stage]
    for cid, t in w.targets.items():
        extra = w.extra.get(cid) or {}
        conn.execute("UPDATE companies SET data = data || %s WHERE id = %s",
                     (Jsonb({key: batch_id, **extra}), t["company_id"]))


def _lock_company(conn: psycopg.Connection, company_id: int, key: str, batch_id: str) -> dict | None:
    c = _cur(conn).execute("SELECT id, rec, kr_similar, data FROM companies WHERE id = %s FOR UPDATE",
                           (company_id,)).fetchone()
    if not c or (c["data"] or {}).get(key) != batch_id:
        return None
    return c


def _fail_company(conn: psycopg.Connection, company_id: int, stage: str, reason: str) -> None:
    key = {"c": "rec", "b": "kr"}[stage]
    conn.execute(
        f"""UPDATE companies SET data = (data - '{key}_batch') || jsonb_build_object(
                '{key}_attempts', coalesce((data->>'{key}_attempts')::int, 0) + 1, '{key}_error', %s::text)
            WHERE id = %s""", (reason[:500], company_id))


def apply_c(conn: psycopg.Connection, settings: Settings, batch_id: str, target: dict, r: Result,
            model: str, prompt_ver: str) -> str:
    c = _lock_company(conn, target["company_id"], "rec_batch", batch_id)
    if c is None:
        return "skipped"
    rr = r.data if r.ok else None
    if r.ok and not (isinstance(rr, dict) and rr.get("rec") in schemas.RECS):
        r = Result(r.custom_id, False, error="스키마 불일치")
    if not r.ok:
        _fail_company(conn, c["id"], "c", r.error)
        return "failed"
    data = {"rec_reason": (rr.get("rec_reason") or "").strip(), "rec_ver": prompt_ver, "rec_model": model,
            "rec_at": _now()}
    drop = "data - 'rec_batch' - 'rec_attempts' - 'rec_error' - 'rec_pending'"
    if rr["rec"] not in schemas.REC_PASS:
        drop += " - 'needs_rerun'"   # B단계를 받지 않으니 다시 만들 것이 없다
    conn.execute(f"UPDATE companies SET rec = %s, data = ({drop}) || %s WHERE id = %s",
                 (rr["rec"], Jsonb(data), c["id"]))
    return "ok"


# ══ B단계: 회사 소개·한국 비교 ══

def ts_query(words: list[str]) -> str:
    """키워드를 접두 검색 OR로 묶는다 ('배달:* | 병원:*'). 글자·숫자만 남긴다."""
    seen: list[str] = []
    for w in words:
        for tok in str(w).split():
            t = "".join(ch for ch in tok.lower() if ch.isalnum())
            if t and t not in seen:
                seen.append(t)
    return " | ".join(f"{t}:*" for t in seen)


def kr_candidates(conn: psycopg.Connection, keywords: list[str], k: int) -> list[dict]:
    """한국 소스(kr_index) 기사 12개월 전문 검색 상위 k개 (Go 레이더 SearchKR, 제목+요약)."""
    q = ts_query(keywords)
    if not q:
        return []
    rows = _cur(conn).execute(
        """
        SELECT id, source_id, title, summary, url, coalesce(published_at, fetched_at) AS at, ts_rank(search_tsv, q) AS r
        FROM items, to_tsquery('simple', %s) q
        WHERE status = 'kr_index' AND search_tsv @@ q
          AND coalesce(published_at, fetched_at) > now() - interval '12 months'
        ORDER BY r DESC, at DESC LIMIT %s
        """, (q, k)).fetchall()
    return [{"n": n, "from": "db", "item_id": r["id"], "title": r["title"], "url": r["url"],
             "date": r["at"].date().isoformat(), "source": r["source_id"],
             "summary": _clip(r["summary"], CANDIDATE_SUMMARY)} for n, r in enumerate(rows, 1)]


def build_b(conn: psycopg.Connection, settings: Settings, limit: int) -> Work:
    cfg = stage_cfg(settings, "b")
    p = load_prompt("stage_b.md")
    w = Work("b", cfg["model"], p.version)
    rows = _cur(conn).execute(
        f"""
        SELECT c.id, c.display_name, c.country, c.domain, c.data FROM companies c
        WHERE c.rec IN ('추천', '혁신') AND c.kr_similar IS NULL
          AND EXISTS (SELECT 1 FROM mentions m WHERE m.company_id = c.id AND m.decision = 'kept')
          AND (c.data->>'kr_batch' IS NULL OR {_OPEN.format(col="c.data->>'kr_batch'")})
          AND coalesce((c.data->>'kr_attempts')::int, 0) < %s
        ORDER BY c.id LIMIT %s
        """, (settings["llm"]["max_attempts"], limit)).fetchall()
    system = p.system_text()
    for c in rows:
        ci = company_input(conn, c["id"])
        b = ci["best"]
        cands = kr_candidates(conn, ci["keywords"], int(cfg["kr_candidates"]))
        lines = [f"{x['n']}. [DB {x['date']} {x['source']}] {x['title']} — {x['summary']}" for x in cands]
        user = fill(p.user, {
            "display_name": c["display_name"], "country": c["country"] or "",
            "website": ci["site"] or c["domain"] or "(모름)",
            "target_customer_ko": b.get("target_customer_ko") or "", "customer_type": b.get("customer_type") or "",
            "category": b.get("category") or "", "keywords_ko": ", ".join(ci["keywords"]),
            "n_articles": ci["n_articles"], "articles": ci["articles"],
            "k": len(cands), "candidates": "\n".join(lines) or "(후보 없음)"})
        cid = f"b-{c['id']}"
        w.reqs.append(Req(cid, cfg["model"], system, user, schemas.PROFILE_KR, cfg["max_tokens"], cfg.get("effort")))
        w.targets[cid] = {"company_id": c["id"]}
        w.extra[cid] = {"kr_candidates": cands}   # 결과 회수 때 다시 검색하지 않도록 제출 때 저장
    return w


def apply_b(conn: psycopg.Connection, settings: Settings, batch_id: str, target: dict, r: Result,
            model: str, prompt_ver: str) -> str:
    c = _lock_company(conn, target["company_id"], "kr_batch", batch_id)
    if c is None:
        return "skipped"
    kr = r.data if r.ok else None
    if r.ok and not (isinstance(kr, dict) and kr.get("kr_similar") in schemas.KR_SIMILAR):
        r = Result(r.custom_id, False, error="스키마 불일치")
    if not r.ok:
        _fail_company(conn, c["id"], "b", r.error)
        return "failed"
    by_n = {x["n"]: x for x in (c["data"] or {}).get("kr_candidates") or []}
    matches = []
    for m in kr.get("matches") or []:
        m = dict(m)
        cand = by_n.get(m.get("candidate_id")) if m.get("from") == "db" else None
        if cand:
            m["item_id"] = cand.get("item_id")
        matches.append(m)
    now = _now()
    data: dict[str, Any] = {"kr_matches": matches, "kr_reason": kr.get("reason_ko") or "", "kr_backend": "anthropic",
                            "kr_model": model, "kr_ver": prompt_ver, "kr_checked_at": now, "kr_pending": False}
    if (kr.get("business") or {}).get("text"):
        data["profile"] = {k: kr.get(k) for k in ("business", "product", "bm", "competitors")} | {"made_at": now}
    conn.execute(
        "UPDATE companies SET kr_similar = %s, data = (data - 'kr_batch' - 'kr_attempts' - 'kr_error' - 'needs_rerun') "
        "|| %s WHERE id = %s", (kr["kr_similar"], Jsonb(data), c["id"]))
    _event(conn, c["id"], {"trigger": "new_company", "batch_id": batch_id}, only_if_none=True)
    return "ok"


# ══ T단계: 아이템 주제 묶기 (분석 화면용, DESIGN §4) ══

def theme_candidates(conn: psycopg.Connection, settings: Settings, limit: int) -> list[dict]:
    """주제가 없는 판정 통과 회사와 가장 최근 보존 언급의 한 줄 요약·카테고리 (최근에 들어온 회사부터)."""
    return _cur(conn).execute(
        f"""
        SELECT c.id, m.data->>'category' AS category, m.data->>'one_liner_ko' AS one_liner
        FROM companies c
        JOIN LATERAL (SELECT data FROM mentions WHERE company_id = c.id AND decision = 'kept'
                      ORDER BY id DESC LIMIT 1) m ON true
        WHERE c.theme_id IS NULL
          AND coalesce(m.data->>'one_liner_ko', '') <> ''
          AND (c.data->>'theme_batch' IS NULL OR {_OPEN.format(col="c.data->>'theme_batch'")})
          AND coalesce((c.data->>'theme_attempts')::int, 0) < %s
        ORDER BY c.first_seen_at DESC, c.id DESC LIMIT %s
        """, (settings["llm"]["max_attempts"], limit)).fetchall()


def build_t(conn: psycopg.Connection, settings: Settings, limit: int) -> Work:
    """요청 1개만 낸다: 여러 요청이 같은 주제를 따로 만들지 않게. 남은 회사는 다음 제출이 맡는다."""
    cfg = stage_cfg(settings, "t")
    p = load_prompt("stage_t.md")
    w = Work("t", cfg["model"], p.version)
    themes = _cur(conn).execute("SELECT id, name, data->>'description' AS description FROM themes ORDER BY id").fetchall()
    mode = "assign" if themes else "build"
    rows = theme_candidates(conn, settings, min(limit, int(cfg["assign_limit" if themes else "build_limit"])))
    if not rows:
        return w
    max_themes = int(cfg["max_themes"])
    user = fill(p.user, {
        "mode": mode, "n": len(rows),
        "themes": "\n".join(f"T{t['id']} | {t['name']} | {t['description'] or ''}" for t in themes) or "(없음)",
        "companies": "\n".join(f"{r['id']} | {r['category'] or '기타'} | {_clip(r['one_liner'], 200)}" for r in rows)})
    system = fill(p.system_text(), {"max_themes": max_themes, "new_allowed": max(max_themes - len(themes), 0)})
    cid = f"t-{rows[0]['id']}-{len(rows)}"
    w.reqs.append(Req(cid, cfg["model"], system, user, schemas.THEMES, int(cfg["max_tokens"]), cfg.get("effort")))
    w.targets[cid] = {"company_ids": [r["id"] for r in rows], "mode": mode}
    return w


def mark_t(conn: psycopg.Connection, w: Work, batch_id: str) -> None:
    for t in w.targets.values():
        conn.execute("UPDATE companies SET data = data || %s WHERE id = ANY(%s)",
                     (Jsonb({"theme_batch": batch_id}), t["company_ids"]))


def _fail_theme(conn: psycopg.Connection, company_ids: list[int], reason: str, batch_id: str | None = None) -> None:
    conn.execute(
        """UPDATE companies SET data = (data - 'theme_batch') || jsonb_build_object(
               'theme_attempts', coalesce((data->>'theme_attempts')::int, 0) + 1, 'theme_error', %s::text)
           WHERE id = ANY(%s) AND (%s::text IS NULL OR data->>'theme_batch' = %s)""",
        (reason[:500], company_ids, batch_id, batch_id))


def apply_t(conn: psycopg.Connection, settings: Settings, batch_id: str, target: dict, r: Result,
            model: str, prompt_ver: str) -> str:
    ids = [int(x) for x in target["company_ids"]]
    mine = {row[0] for row in conn.execute(
        "SELECT id FROM companies WHERE id = ANY(%s) AND data->>'theme_batch' = %s FOR UPDATE", (ids, batch_id))}
    if not mine:
        return "skipped"
    out = r.data if r.ok else None
    if r.ok and not (isinstance(out, dict) and isinstance(out.get("assignments"), list)):
        r = Result(r.custom_id, False, error="스키마 불일치")
    if not r.ok:
        _fail_theme(conn, list(mine), r.error, batch_id)
        return "failed"
    max_themes = int(stage_cfg(settings, "t")["max_themes"])
    keys: dict[str, int] = {f"T{tid}": tid for (tid,) in conn.execute("SELECT id FROM themes")}
    for t in out.get("new_themes") or []:
        name = (t.get("name") or "").strip()
        key = (t.get("key") or "").strip()
        if not name or not key.startswith("N"):
            continue
        row = conn.execute("SELECT id FROM themes WHERE name = %s", (name,)).fetchone()
        if row is None:
            if len(keys) >= max_themes and name != "기타":
                continue   # 상한: 이 주제에 배정된 회사는 다음 회차에 기존 주제로 다시 배정한다
            row = conn.execute("INSERT INTO themes (name, data) VALUES (%s, %s) RETURNING id",
                               (name, Jsonb({"description": (t.get("description") or "").strip(),
                                             "batch_id": batch_id, "prompt_ver": prompt_ver, "model": model}))
                               ).fetchone()
        keys[key] = row[0]
    by_name = {name: tid for tid, name in conn.execute("SELECT id, name FROM themes")}

    def resolve(theme: str) -> int | None:
        """key(T·N) → 주제 이름 → "기타"(없으면 만든다) 순서로 찾는다. 모델이 key 대신 이름을 적기도 한다."""
        if theme in keys:
            return keys[theme]
        if theme in by_name:
            return by_name[theme]
        if theme == "기타":
            row = conn.execute("INSERT INTO themes (name, data) VALUES ('기타', %s) ON CONFLICT (name) DO UPDATE "
                               "SET name = EXCLUDED.name RETURNING id",
                               (Jsonb({"description": "어느 주제에도 묶이지 않은 회사", "batch_id": batch_id}),)).fetchone()
            by_name["기타"] = row[0]
            return row[0]
        return None

    done: set[int] = set()
    for a in out["assignments"]:
        cid, theme = a.get("company_id"), (a.get("theme") or "").strip()
        tid = resolve(theme) if cid in mine and cid not in done else None
        if tid is not None:
            conn.execute("UPDATE companies SET theme_id = %s, data = data - 'theme_batch' - 'theme_attempts' "
                         "- 'theme_error' WHERE id = %s", (tid, cid))
            done.add(cid)
    left = list(mine - done)
    if left:
        _fail_theme(conn, left, "배정 없음 또는 없는 주제", batch_id)
    return "ok" if done else "failed"


def rebuild_themes(conn: psycopg.Connection) -> int:
    """주제를 모두 지운다 (회사의 theme_id는 FK로 비워진다). 다음 T단계 제출이 build로 다시 만든다."""
    n = conn.execute("DELETE FROM themes").rowcount
    conn.execute("UPDATE companies SET data = data - 'theme_attempts' - 'theme_error' "
                 "WHERE data ? 'theme_attempts' OR data ? 'theme_error'")
    return n


BUILD = {"a": build_a, "c": build_c, "b": build_b, "t": build_t}


def mark(conn: psycopg.Connection, w: Work, batch_id: str) -> None:
    {"a": mark_a, "t": mark_t}.get(w.stage, mark_companies)(conn, w, batch_id)


def apply(conn: psycopg.Connection, settings: Settings, stage: str, batch_id: str, target: dict, r: Result,
          model: str, prompt_ver: str) -> str:
    if stage == "a":
        return apply_a(conn, settings, batch_id, target, r, model)
    if stage == "c":
        return apply_c(conn, settings, batch_id, target, r, model, prompt_ver)
    if stage == "t":
        return apply_t(conn, settings, batch_id, target, r, model, prompt_ver)
    return apply_b(conn, settings, batch_id, target, r, model, prompt_ver)


def fail_target(conn: psycopg.Connection, settings: Settings, stage: str, target: dict, reason: str) -> None:
    """적용 중 예외 등으로 결과를 못 쓴 대상: 시도 횟수만 올리고 배치 표시를 지운다."""
    if stage == "a":
        fail_item(conn, settings, target["item_id"], reason)
    elif stage == "t":
        _fail_theme(conn, target["company_ids"], reason)
    else:
        _fail_company(conn, target["company_id"], stage, reason)


