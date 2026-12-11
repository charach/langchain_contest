"""배치 파이프라인 실행: 제출(예산 장치 → 배치 → llm_batches), 회수(끝난 배치 적용), 반복.

- 제출 전에 반드시 budget.require()를 거친다 (CLAUDE.md). 추정은 토큰 수 × 단가 × 배치 할인.
- llm_batches.cost_usd는 제출 때 추정치로 넣고, 회수 때 실제 사용량 비용으로 바꾼다
  (그래야 처리 중인 배치도 주간 사용액에 잡혀 다음 제출이 예산을 넘지 않는다).
- llm_batches.data: model, prompt_ver, n, est_usd, targets(요청 id ↔ 대상), 회수 뒤 usage·counts.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from .. import budget
from ..budget import Usage
from ..config import Settings
from . import stages
from .llm import BatchAPI, Result

ORDER = ("a", "c", "b", "t")   # T(주제 묶기)는 A의 보존 회사만 있으면 되고 C·B와 상관없다


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    submitted: list[tuple[str, str]] = field(default_factory=list)   # (stage, batch_id)
    applied: dict[str, int] = field(default_factory=dict)     # ok/failed/skipped 수

    def log(self, msg: str) -> None:
        self.lines.append(msg)

    def count(self, k: str, n: int = 1) -> None:
        self.applied[k] = self.applied.get(k, 0) + n


def estimate_usd(w: stages.Work, settings: Settings) -> float:
    u = Usage(model=w.model, input_tokens=sum(r.input_tokens() for r in w.reqs),
              output_tokens=stages.EST_OUT[w.stage] * len(w.reqs), batch=True)
    return budget.cost_usd(u, settings["pricing"])


def submit(conn: psycopg.Connection, settings: Settings, api: BatchAPI, only: tuple[str, ...] = ORDER,
           report: Report | None = None) -> Report:
    """대기 중인 일이 있는 단계마다 배치 1개를 낸다. 예산이 모자라면 그 단계는 다음으로 미룬다."""
    rep = report or Report()
    limit = int(settings["llm"].get("max_batch_requests", 2000))
    for stage in only:
        w = stages.BUILD[stage](conn, settings, limit)
        conn.commit()
        if not w.reqs:
            continue
        est = estimate_usd(w, settings)
        try:
            budget.require(conn, settings["llm"]["weekly_budget_usd"], est, f"{stage.upper()}단계 배치 {len(w.reqs)}건")
        except budget.BudgetExceeded as e:
            rep.log(f"{stage.upper()}단계 제출 안 함: {e}")
            continue
        finally:
            conn.commit()
        try:
            batch_id = api.submit(w.reqs)
        except Exception as e:  # noqa: BLE001 — 키·크레딧·네트워크 오류는 다음 실행으로 미룬다
            rep.log(f"{stage.upper()}단계 제출 실패: {type(e).__name__}: {e}")
            continue
        with conn.transaction():
            conn.execute(
                "INSERT INTO llm_batches (batch_id, stage, status, cost_usd, data) VALUES (%s, %s, 'submitted', %s, %s)",
                (batch_id, stage, round(est, 4), Jsonb({
                    "model": w.model, "prompt_ver": w.prompt_ver, "n": len(w.reqs), "est_usd": round(est, 4),
                    "targets": w.targets})))
            stages.mark(conn, w, batch_id)
        rep.submitted.append((stage, batch_id))
        rep.log(f"{stage.upper()}단계 배치 제출 {batch_id}: {len(w.reqs)}건, 추정 ${est:.3f}")
    return rep


def collect(conn: psycopg.Connection, settings: Settings, api: BatchAPI, report: Report | None = None) -> Report:
    """열린 배치를 확인하고 끝난 것의 결과를 적용한다. 단계 순서(A→C→B)대로 적용한다."""
    rep = report or Report()
    rows = conn.execute(
        "SELECT batch_id, stage, data FROM llm_batches WHERE status = 'submitted' "
        "ORDER BY array_position(ARRAY['a','c','b','t'], stage), submitted_at").fetchall()
    conn.commit()
    for batch_id, stage, data in rows:
        try:
            st = api.status(batch_id)
        except Exception as e:  # noqa: BLE001
            rep.log(f"배치 {batch_id} 상태 확인 실패: {type(e).__name__}: {e}")
            continue
        if not st.ended:
            rep.log(f"배치 {batch_id} ({stage.upper()}) 처리 중: {st.processing_status} {st.counts}")
            continue
        apply_batch(conn, settings, api, batch_id, stage, data, rep)
    return rep


def apply_batch(conn: psycopg.Connection, settings: Settings, api: BatchAPI, batch_id: str, stage: str,
                data: dict, rep: Report) -> None:
    targets: dict[str, dict] = data.get("targets") or {}
    model, prompt_ver = data.get("model", ""), data.get("prompt_ver", "")
    try:
        results = api.results(batch_id, {cid: model for cid in targets})
    except Exception as e:  # noqa: BLE001
        rep.log(f"배치 {batch_id} 결과 읽기 실패: {type(e).__name__}: {e}")
        return
    seen = {r.custom_id for r in results}
    results += [Result(cid, False, error="결과 없음") for cid in targets if cid not in seen]
    total = Usage(model=model, batch=True)
    counts = {"ok": 0, "failed": 0, "skipped": 0}
    for r in results:
        if r.usage:
            total.add(r.usage)
        target = targets.get(r.custom_id)
        if target is None:
            continue
        try:
            with conn.transaction():
                out = stages.apply(conn, settings, stage, batch_id, target, r, model, prompt_ver)
        except Exception as e:  # noqa: BLE001 — 한 건의 오류로 배치 전체를 멈추지 않는다
            out = "failed"
            rep.log(f"{r.custom_id} 적용 실패: {type(e).__name__}: {e}")
            with conn.transaction():
                stages.fail_target(conn, settings, stage, target, f"적용 실패: {e}")
        counts[out] += 1
    cost = budget.cost_usd(total, settings["pricing"])
    with conn.transaction():
        conn.execute(
            "UPDATE llm_batches SET status = 'ended', ended_at = now(), cost_usd = %s, data = data || %s "
            "WHERE batch_id = %s",
            (round(cost, 4), Jsonb({"usage": total.as_dict(), "counts": counts}), batch_id))
    for k, n in counts.items():
        rep.count(f"{stage}_{k}", n)
    rep.log(f"배치 {batch_id} ({stage.upper()}) 회수: 성공 {counts['ok']}, 실패 {counts['failed']}, "
            f"이미 적용 {counts['skipped']}, 비용 ${cost:.4f}")


def open_batches(conn: psycopg.Connection) -> int:
    n = conn.execute("SELECT count(*) FROM llm_batches WHERE status = 'submitted'").fetchone()[0]
    conn.commit()
    return n


def poll(conn: psycopg.Connection, settings: Settings, api: BatchAPI, advance: bool = True) -> Report:
    """끝난 배치를 회수하고, advance면 다음 단계에 생긴 일을 낸다 (A 결과 → C·T, C 결과 → B)."""
    rep = collect(conn, settings, api)
    if advance:
        submit(conn, settings, api, report=rep)
    return rep


def run(conn: psycopg.Connection, settings: Settings, api: BatchAPI, *,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
        echo: Callable[[str], None] | None = None, only: tuple[str, ...] = ORDER) -> Report:
    """제출 → (batch_poll_sec 간격으로) 회수·다음 단계 제출을 반복한다.
    열린 배치도 낼 일도 없거나 batch_max_wait_hours가 지나면 멈춘다 (남은 배치는 다음 실행이 회수한다)."""
    llm = settings["llm"]
    deadline = clock() + float(llm["batch_max_wait_hours"]) * 3600
    rep = submit(conn, settings, api, only=only)
    shown = 0
    while True:
        if echo:
            for line in rep.lines[shown:]:
                echo(line)
            shown = len(rep.lines)
        if open_batches(conn) == 0:
            break
        if clock() >= deadline:
            rep.log(f"최대 대기 {llm['batch_max_wait_hours']}시간이 지나 멈춤 (열린 배치는 다음 pipeline-poll이 회수)")
            break
        sleep(float(llm["batch_poll_sec"]))
        collect(conn, settings, api, report=rep)
        submit(conn, settings, api, only=only, report=rep)
    if echo:
        for line in rep.lines[shown:]:
            echo(line)
    return rep
