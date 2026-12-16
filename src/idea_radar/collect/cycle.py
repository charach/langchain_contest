"""수집 1회차: 허가 소스 수집 → 저장 → 중복·상태 분류 → 사전 차단 → 원문 보강 (DESIGN §4).

items 상태 (A단계로 넘기는 것은 new 그대로 둔다):
- 같은 정규화 URL은 url_hash 유일 제약으로 다시 들어오지 않는다 (같은 소스·external_id도).
- dup: 제목 키가 같고 게시일이 3일 안인 기사 (dup_of = 대표 기사). 대표는 tier·본문·요약 길이로 고른다.
- kr_index: 한국 소스 (LLM에 보내지 않는다).
- archived: 들어온 지 window_days 넘은 new (outside_window), 게시일이 들어온 날보다 max_age_days 넘게 이른 글 (too_old).
- prefiltered: 판정 규칙 0·0b (judge.prefilter_reason). 사유는 data.status_reason.
소스 상태(sources): feed_status, consecutive_failures, disabled_at, data의 etag·last_modified·state·last_error 등.
네트워크는 스레드로 동시에(같은 사이트는 egress가 차례로), DB 쓰기는 호출한 스레드에서만 한다.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import psycopg
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .. import judge, normalize, sources
from ..config import ROOT, Settings
from ..egress import Blocked, Egress, EgressError, HTTPError, RobotsDisallowed, Unavailable
from .fetchers import KST, FetchResult, Item, ParseError, SkipSource, Source, fetch
from .text import article_text

TITLE_MAX = 500
TWIN_MIN_KEY = 12          # 이보다 짧은 제목 키는 제목 중복을 보지 않는다
TWIN_DAYS = 3
ENRICH_DEFAULTS = {"enabled": True, "min_chars": 400, "max_chars": 6000, "max_per_run": 200}


@dataclass
class SourceReport:
    source_id: str
    outcome: str
    http_status: int | None = None
    found: int = 0
    new: int = 0
    statuses: dict[str, int] = field(default_factory=dict)   # 이번에 들어온 항목의 분류 결과
    note: str = ""


@dataclass
class CycleReport:
    cycle: str
    sources: list[SourceReport] = field(default_factory=list)
    not_targeted: dict[str, str] = field(default_factory=dict)   # 허가 소스 중 대상이 아닌 것과 이유
    stale_archived: int = 0
    enriched: int = 0
    enrich_failed: int = 0
    disabled: list[str] = field(default_factory=list)


def cycle_id(now: datetime) -> str:
    return now.astimezone(KST).strftime("%Y-%m-%dT%H")


def iso_week(now: datetime) -> str:
    y, w, _ = now.astimezone(KST).isocalendar()
    return f"{y:04d}-W{w:02d}"


def load_adapters(path: Path | None = None) -> dict[str, Any]:
    p = path or ROOT / "config" / "adapters.yaml"
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.is_file() else {}


# ── 대상 고르기 ──

def _ts(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    try:
        t = datetime.fromisoformat(str(v))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def static_reason(row: dict[str, str], settings: Settings) -> str | None:
    """CSV만 보고 수집 대상이 아닌 이유 (허가 소스 중에서)."""
    max_tier = int(settings.raw.get("max_tier") or 9)
    if row.get("country") == "KR":
        max_tier = max(max_tier, int(settings.raw.get("kr_index_max_tier") or 0))
    tier = int(row.get("tier") or 9)
    if tier > max_tier:
        return f"tier {tier} > max_tier {max_tier}"
    if row.get("fetch_type") == "manual":
        return "fetch_type=manual"
    if row.get("signal") == "report":
        return "signal=report"
    if row.get("paywall") == "y" or row.get("scope") == "skip":
        return "scope=skip"
    if row.get("fetch_type") == "rss" and not row.get("feed_url"):
        return "feed_url 없음"
    if row.get("fetch_type") == "crawl" and not row.get("adapter"):
        return "crawl인데 adapter 없음"
    return None


# ── 저장 ──

def insert_item(conn: psycopg.Connection, row: dict[str, str], it: Item, now: datetime, cycle: str) -> int | None:
    """항목 1건을 new로 넣는다. 이미 있으면(같은 url_hash, 같은 소스·external_id) None."""
    event = now
    # 뉴스는 게시일, 목록·수상작처럼 날짜가 없거나 늦게 발표되는 항목은 처음 본 날
    if it.published_at and not (row["fetch_type"] == "crawl" and row["signal"] not in ("funding_news", "launch")):
        event = it.published_at
    if event > now + timedelta(days=1):
        event = now  # 미래 날짜는 처음 본 날로
    ext = it.external_id or it.url
    data = dict(it.data)
    data.update(body=it.body, lang=row.get("lang", ""), country=row.get("country", ""),
                is_kr=row.get("country") == "KR", event_at=event.isoformat(), external_id=ext,
                status_reason="", source_name=row.get("name", ""), cycle=cycle)
    if it.signal_detail:
        data["signal_detail"] = it.signal_detail
    key = it.dedup_key or normalize.url(it.url)
    title = normalize.truncate(it.title, TITLE_MAX)
    r = conn.execute(
        """
        INSERT INTO items (source_id, signal, url, url_hash, title, title_key, summary, status,
                           published_at, fetched_at, data)
        SELECT %s, %s, %s, %s, %s, %s, %s, 'new', %s, %s, %s
        WHERE NOT EXISTS (SELECT 1 FROM items WHERE source_id = %s AND data->>'external_id' = %s)
        ON CONFLICT (url_hash) DO NOTHING
        RETURNING id
        """,
        (row["source_id"], row["signal"], it.url, normalize.url_hash(key), title, normalize.title_key(it.title),
         it.summary, it.published_at, now, Jsonb(data), row["source_id"], ext),
    ).fetchone()
    return r[0] if r else None


# ── 소스 상태 ──

def record_health(conn: psycopg.Connection, sid: str, fetch_type: str, outcome: str, *, found: int, error: str,
                  res: FetchResult | None, settings: Settings, now: datetime) -> bool:
    """수집 결과로 소스 상태를 고친다. 자동 비활성화되면 True (Go RecordSourceHealth와 같은 규칙)."""
    cfg = settings.raw.get("sources") or {}
    disable_after = int(cfg.get("disable_after_failures") or 3)
    zero_as_fail = int(cfg.get("zero_item_runs_as_failure") or 2)
    reprobe = timedelta(days=int(cfg.get("reprobe_days") or 30))
    cur = conn.execute("SELECT consecutive_failures, disabled_at, data FROM sources WHERE source_id = %s FOR UPDATE",
                       (sid,)).fetchone()
    fails, disabled_at, data = cur[0], cur[1], dict(cur[2] or {})
    if res is not None and res.state:
        data["state"] = {**(data.get("state") or {}), **res.state}
    feed_status = None
    if outcome == "skipped":
        conn.execute("UPDATE sources SET data = %s, updated_at = now() WHERE source_id = %s", (Jsonb(data), sid))
        return False
    if outcome == "robots_blocked":  # 실패로 세지 않는다 (허가 기준이 깨진 것이라 사람이 본다)
        data["last_error"] = error
        conn.execute("UPDATE sources SET feed_status = 'robots_blocked', data = %s, updated_at = now() "
                     "WHERE source_id = %s", (Jsonb(data), sid))
        return False
    if outcome == "challenge":  # 실패로 세지 않고 다음 실행에 다시 본다
        data["last_error"] = error
        data["challenged_runs"] = int(data.get("challenged_runs") or 0) + 1
        data.setdefault("challenged_since", now.isoformat())
        if disabled_at:
            data["next_probe_at"] = (now + reprobe).isoformat()
        conn.execute("UPDATE sources SET data = %s, updated_at = now() WHERE source_id = %s", (Jsonb(data), sid))
        return False
    ok = outcome in ("ok", "not_modified")
    zero = int(data.get("zero_item_runs") or 0)
    if ok and outcome == "ok" and not (res and res.quiet) and fetch_type == "crawl" and data.get("ever_succeeded") \
            and found == 0:
        zero += 1
        if zero >= zero_as_fail:  # 조용한 고장
            ok, error = False, f"조용한 고장: {zero}회 연속 0건"
    elif ok and found > 0:
        zero = 0
    data["zero_item_runs"] = zero
    if ok:
        for k in ("last_error", "challenged_runs", "challenged_since", "next_probe_at", "disabled_reason"):
            data.pop(k, None)
        data.update(ever_succeeded=True, last_success_at=now.isoformat())
        if res is not None and res.etag:
            data["etag"] = res.etag
        if res is not None and res.last_modified:
            data["last_modified"] = res.last_modified
        conn.execute("UPDATE sources SET consecutive_failures = 0, disabled_at = NULL, feed_status = 'ok', "
                     "data = %s, updated_at = now() WHERE source_id = %s", (Jsonb(data), sid))
        return False
    data["last_error"] = error
    if outcome == "parse_error":
        feed_status = "not_feed"
    if disabled_at:  # 재시험 실패: 다음 재시험을 미룬다
        data["next_probe_at"] = (now + reprobe).isoformat()
        conn.execute("UPDATE sources SET data = %s, feed_status = COALESCE(%s, feed_status), updated_at = now() "
                     "WHERE source_id = %s", (Jsonb(data), feed_status, sid))
        return False
    fails += 1
    disabled = fails >= disable_after
    if disabled:
        data["disabled_reason"] = f"연속 실패 {fails}회: {error}"
        data["next_probe_at"] = (now + reprobe).isoformat()
    conn.execute(
        "UPDATE sources SET consecutive_failures = %s, disabled_at = CASE WHEN %s THEN %s ELSE disabled_at END, "
        "feed_status = COALESCE(%s, feed_status), data = %s, updated_at = now() WHERE source_id = %s",
        (fails, disabled, now, feed_status, Jsonb(data), sid))
    return disabled


def classify(err: BaseException) -> str:
    """예외 → fetch_log.outcome."""
    if isinstance(err, SkipSource):
        return "skipped"
    if isinstance(err, RobotsDisallowed):
        return "robots_blocked"
    if isinstance(err, Blocked):
        return "challenge"
    if isinstance(err, Unavailable):  # 재시도 뒤 5xx·429는 http_error, 타임아웃·연결 오류·크기 초과는 timeout
        return "http_error" if (err.status or 0) >= 429 else "timeout"
    if isinstance(err, ParseError):
        return "parse_error"
    if isinstance(err, (HTTPError, EgressError)):
        return "http_error"
    return "error"


# ── 분류 ──

def _better(a: dict, b: dict, tiers: dict[str, int]) -> bool:
    """a가 b보다 대표로 나은가: tier가 높고(숫자가 작고), 본문이 있고, 요약이 긴 쪽. 같으면 먼저 들어온 쪽."""
    ta, tb = tiers.get(a["source_id"], 9), tiers.get(b["source_id"], 9)
    if ta != tb:
        return ta < tb
    if a["has_body"] != b["has_body"]:
        return a["has_body"]
    if len(a["summary"]) != len(b["summary"]):
        return len(a["summary"]) > len(b["summary"])
    return a["id"] < b["id"]


_ITEM_COLS = """i.id, i.source_id, i.status, i.dup_of, i.title, i.title_key, i.summary, i.signal, i.fetched_at,
    COALESCE(i.data->>'body', '') <> '' AS has_body, COALESCE(i.data->>'body', '') AS body,
    COALESCE((i.data->>'is_kr')::boolean, false) AS is_kr,
    COALESCE((i.data->>'event_at')::timestamptz, i.published_at, i.fetched_at) AS event_at"""


def _set_status(conn: psycopg.Connection, item_id: int, status: str, reason: str = "", dup_of: int | None = None,
                extra: dict | None = None) -> None:
    conn.execute("UPDATE items SET status = %s, dup_of = %s, data = data || %s WHERE id = %s",
                 (status, dup_of, Jsonb({"status_reason": reason, **(extra or {})}), item_id))


def triage(conn: psycopg.Connection, item_ids: list[int], settings: Settings, rules: judge.PrefilterRules,
           tiers: dict[str, int], now: datetime) -> dict[int, str]:
    """새 항목을 dup / kr_index / archived / prefiltered / new(A단계 대상)로 나눈다. 항목별 결과 상태."""
    cyc = settings.raw.get("cycle") or {}
    window = timedelta(days=int(cyc.get("window_days") or 7))
    max_age = timedelta(days=int(cyc.get("max_age_days") or 30))
    week = {"cycle_week": iso_week(now)}
    out: dict[int, str] = {}
    cur = conn.cursor(row_factory=dict_row)
    try:
        for iid in sorted(item_ids):
            it = cur.execute(f"SELECT {_ITEM_COLS} FROM items i WHERE i.id = %s", (iid,)).fetchone()
            if it is None or it["status"] != "new":
                continue
            # 같은 기사: 제목 키가 같고 게시일이 3일 안
            if len(it["title_key"]) >= TWIN_MIN_KEY:
                twins = cur.execute(
                    f"""SELECT {_ITEM_COLS} FROM items i
                        WHERE i.title_key = %s AND i.id <> %s AND i.status <> 'dup'
                          AND abs(extract(epoch FROM COALESCE((i.data->>'event_at')::timestamptz, i.published_at,
                                                              i.fetched_at) - %s)) <= %s
                        ORDER BY i.id""",
                    (it["title_key"], iid, it["event_at"], TWIN_DAYS * 86400)).fetchall()
                if twins:
                    done = next((t for t in twins if t["status"] != "new"), None)
                    if done is not None:  # 이미 처리한 쪽이 대표
                        _set_status(conn, iid, "dup", "title_twin", done["dup_of"] or done["id"])
                        out[iid] = "dup"
                        continue
                    best = it
                    for t in twins:
                        if _better(t, best, tiers):
                            best = t
                    if best["id"] != iid:
                        _set_status(conn, iid, "dup", "title_twin", best["id"])
                        out[iid] = "dup"
                        continue
                    for t in twins:
                        _set_status(conn, t["id"], "dup", "title_twin", iid)
                        out[t["id"]] = "dup"
            # 한국 소스는 한국 비교 인덱스로만 쓴다 (LLM에 보내지 않는다)
            if it["is_kr"]:
                _set_status(conn, iid, "kr_index")
                out[iid] = "kr_index"
                continue
            fetched = min(it["fetched_at"], now)
            if fetched < now - window:
                _set_status(conn, iid, "archived", "outside_window")
                out[iid] = "archived"
                continue
            if it["event_at"] < fetched - max_age:  # 다시 나온 옛 글
                _set_status(conn, iid, "archived", "too_old")
                out[iid] = "archived"
                continue
            reason = judge.prefilter_reason(it["title"], f"{it['summary']}\n{it['body']}", it["signal"], rules)
            if reason:
                _set_status(conn, iid, "prefiltered", reason, extra=week)
                out[iid] = "prefiltered"
                continue
            _set_status(conn, iid, "new", extra=week)
            out[iid] = "new"
    finally:
        cur.close()
    return out


def archive_stale(conn: psycopg.Connection, settings: Settings, now: datetime) -> int:
    """처리 범위(들어온 지 window_days)를 지난 new 항목을 보관한다."""
    days = int((settings.raw.get("cycle") or {}).get("window_days") or 7)
    cur = conn.execute(
        """UPDATE items SET status = 'archived', data = data || '{"status_reason": "outside_window"}'
           WHERE status = 'new' AND fetched_at < %s""", (now - timedelta(days=days),))
    return cur.rowcount


# ── 원문 보강 ──

def _same_site(url: str, row: dict[str, str]) -> bool:
    """수집 허가는 소스 사이트 단위로 확인했다. 피드가 다른 사이트 기사를 가리키면 그 원문은 열지 않는다."""
    site = normalize.registered_domain(url)
    return bool(site) and site in {normalize.registered_domain(row.get(k) or "") for k in ("url", "feed_url")}


def enrich_bodies(conn: psycopg.Connection, eg: Egress, item_ids: list[int], rows: dict[str, dict[str, str]],
                  settings: Settings, now: datetime, workers: int) -> tuple[int, int]:
    """A단계 대상(new) 중 요약·본문이 짧은 피드 기사(rss·뉴스 사이트맵, scope=full)의 원문을 한 번 읽어 본문을 채운다.
    실패해도 계속한다 (그 기사는 요약만으로 A단계에 간다). (성공, 실패) 수."""
    cfg = {**ENRICH_DEFAULTS, **(settings.raw.get("enrich_body") or {})}
    if not cfg["enabled"] or not item_ids:
        return 0, 0
    min_chars, max_chars = int(cfg["min_chars"]), int(cfg["max_chars"])
    cands = conn.execute(
        """SELECT id, source_id, url FROM items
           WHERE id = ANY(%s) AND status = 'new' AND NOT data ? 'body_fetched_at'
             AND char_length(summary) < %s AND char_length(COALESCE(data->>'body', '')) < %s
           ORDER BY id""", (item_ids, min_chars, min_chars)).fetchall()
    jobs = []
    for iid, sid, url in cands:
        r = rows.get(sid) or {}
        scope = r.get("scope") or {"partial": "feed_only", "y": "skip"}.get(r.get("paywall", ""), "full")
        if scope == "full" and (r.get("fetch_type") == "rss" or r.get("adapter") == "news_sitemap") \
                and _same_site(url, r):
            jobs.append((iid, url))
    jobs = jobs[: int(cfg["max_per_run"])]

    def work(job):
        iid, url = job
        try:
            return iid, article_text(eg.get(url).text, max_chars), None
        except Exception as e:  # noqa: BLE001 — 기사 하나 실패는 기록만
            return iid, "", f"{type(e).__name__}: {e}"

    ok = failed = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for iid, text, err in ex.map(work, jobs):
            data: dict[str, Any] = {"body_fetched_at": now.isoformat()}
            if text:
                data["body"] = text
                ok += 1
            else:
                failed += 1
            if err:
                data["body_error"] = err
            conn.execute("UPDATE items SET data = data || %s WHERE id = %s", (Jsonb(data), iid))
    return ok, failed


# ── 회차 ──

def run_collect(conn: psycopg.Connection, settings: Settings, eg: Egress, *, only: set[str] | None = None,
                now: datetime | None = None, csv_rows: list[dict[str, str]] | None = None,
                adapters: dict[str, Any] | None = None, rules: judge.PrefilterRules | None = None,
                log: Callable[[str], None] = lambda s: None) -> CycleReport:
    """수집 1회차. conn은 autocommit이 아니어도 된다 (단계마다 커밋한다)."""
    now = now or datetime.now(timezone.utc)
    rows = csv_rows if csv_rows is not None else sources.load()
    adapters = adapters if adapters is not None else load_adapters()
    rules = rules or judge.load_prefilter_rules()
    report = CycleReport(cycle=cycle_id(now))
    by_id = {r["source_id"]: r for r in rows}
    tiers = {r["source_id"]: int(r.get("tier") or 9) for r in rows}
    sources.sync(conn, rows)

    state = {sid: (fails, dis, data or {}) for sid, fails, dis, data in conn.execute(
        "SELECT source_id, consecutive_failures, disabled_at, data FROM sources").fetchall()}
    targets: list[Source] = []
    pre_skipped: list[tuple[str, str]] = []
    for sid in sorted(sources.permitted_ids(rows)):
        if only and sid not in only:
            continue
        row = by_id[sid]
        why = static_reason(row, settings)
        if why:
            report.not_targeted[sid] = why
            continue
        _, disabled_at, data = state.get(sid, (0, None, {}))
        if disabled_at:
            probe = _ts(data.get("next_probe_at"))
            if probe is None or probe > now:
                pre_skipped.append((sid, f"자동 비활성: {data.get('disabled_reason', '')}"))
                continue
        opts = adapters.get(sid) or {}
        targets.append(Source(id=sid, row=row, options=opts if isinstance(opts, dict) else {},
                              state=dict(data.get("state") or {}), settings=settings.raw, now=now,
                              etag=data.get("etag"), last_modified=data.get("last_modified")))

    for sid, why in pre_skipped:
        conn.execute("INSERT INTO fetch_log (cycle, source_id, outcome, data) VALUES (%s, %s, 'skipped', %s)",
                     (report.cycle, sid, Jsonb({"reason": why})))
        report.sources.append(SourceReport(sid, "skipped", note=why))
    conn.commit()

    def work(src: Source):
        t0 = time.monotonic()
        try:
            return src, fetch(eg, src), None, time.monotonic() - t0
        except Exception as e:  # noqa: BLE001 — 소스 하나의 실패는 기록하고 다음으로
            return src, None, e, time.monotonic() - t0

    workers = int((settings.raw.get("net") or {}).get("max_workers") or 4)
    new_ids: list[int] = []
    src_of: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for src, res, err, dur in ex.map(work, targets):
            row = by_id[src.id]
            if err is not None:
                outcome, status, msg = classify(err), getattr(err, "status", None), f"{type(err).__name__}: {err}"
                found = n_new = 0
            else:
                outcome = "not_modified" if res.not_modified else "ok"
                status, msg, found = res.http_status, "", len(res.items)
                n_new = 0
                for it in res.items:
                    try:
                        with conn.transaction():
                            iid = insert_item(conn, row, it, now, report.cycle)
                    except psycopg.Error as e:
                        res.notes.append(f"저장 실패 {it.url}: {e}")
                        continue
                    if iid is not None:
                        n_new += 1
                        new_ids.append(iid)
                        src_of[iid] = src.id
            disabled = record_health(conn, src.id, src.fetch_type, outcome, found=found, error=msg, res=res,
                                     settings=settings, now=now)
            if disabled:
                report.disabled.append(src.id)
            notes = (res.notes if res else []) + ([msg] if msg else [])
            conn.execute(
                "INSERT INTO fetch_log (cycle, source_id, outcome, http_status, n_new, data) VALUES (%s,%s,%s,%s,%s,%s)",
                (report.cycle, src.id, outcome, status, n_new,
                 Jsonb({"found": found, "requests": res.requests if res else None, "duration_sec": round(dur, 2),
                        "error": msg or None, "notes": notes[:20], "quiet": bool(res and res.quiet)})))
            conn.commit()
            report.sources.append(SourceReport(src.id, outcome, status, found, n_new, note="; ".join(notes)[:300]))
            log(f"{src.id}: {outcome} 발견 {found} 새 항목 {n_new}")

    with conn.transaction():
        result = triage(conn, new_ids, settings, rules, tiers, now)
        report.stale_archived = archive_stale(conn, settings, now)
    conn.commit()
    for iid, st in result.items():
        sid = src_of.get(iid)
        sr = next((s for s in report.sources if s.source_id == sid), None)
        if sr is not None:
            sr.statuses[st] = sr.statuses.get(st, 0) + 1

    report.enriched, report.enrich_failed = enrich_bodies(conn, eg, new_ids, by_id, settings, now, workers)
    conn.commit()
    return report


def format_report(rep: CycleReport) -> str:
    lines = [f"수집 회차 {rep.cycle}"]
    order = ("new", "dup", "prefiltered", "kr_index", "archived")
    lines.append(f"  {'소스':<24} {'결과':<13} {'HTTP':>4} {'발견':>5} {'새':>4}  " + " ".join(f"{s:>11}" for s in order))
    tot = {s: 0 for s in order}
    for s in sorted(rep.sources, key=lambda x: x.source_id):
        for k in order:
            tot[k] += s.statuses.get(k, 0)
        lines.append(f"  {s.source_id:<24} {s.outcome:<13} {s.http_status or '':>4} {s.found:>5} {s.new:>4}  "
                     + " ".join(f"{s.statuses.get(k, 0):>11}" for k in order)
                     + (f"  ({s.note[:120]})" if s.note and s.outcome != "ok" else ""))
    lines.append(f"  {'합계':<24} {'':<13} {'':>4} {sum(s.found for s in rep.sources):>5} "
                 f"{sum(s.new for s in rep.sources):>4}  " + " ".join(f"{tot[k]:>11}" for k in order))
    lines.append(f"A단계 대상(new) {tot['new']}건 · 원문 보강 {rep.enriched}건 (실패 {rep.enrich_failed}) · "
                 f"처리 범위를 지나 보관 {rep.stale_archived}건")
    for sid, why in sorted(rep.not_targeted.items()):
        lines.append(f"  대상 아님 {sid}: {why}")
    for sid in rep.disabled:
        lines.append(f"  자동 비활성화: {sid}")
    return "\n".join(lines)
