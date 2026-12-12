"""주간 예산 장치와 비용 계산.

배치를 제출하기 전과 에이전트를 실행하기 전에 반드시 `require()`를 거친다 (CLAUDE.md).
주간 = 최근 7일 (배치 제출 시각, 에이전트 실행 시작 시각, 단건 호출 시각 기준).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Usage:
    model: str
    input_tokens: int = 0          # 캐시 읽기·쓰기를 뺀 일반 입력
    output_tokens: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    web_searches: int = 0
    batch: bool = False

    def add(self, other: "Usage") -> None:
        for f in ("input_tokens", "output_tokens", "cache_read", "cache_write_5m", "cache_write_1h", "web_searches"):
            setattr(self, f, getattr(self, f) + getattr(other, f))

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def cost_usd(u: Usage, pricing: Mapping) -> float:
    p = pricing.get(u.model)
    if p is None:
        raise KeyError(f"단가 없음: {u.model} (config/settings.yaml pricing)")
    per = 1_000_000
    c = (u.input_tokens * p["input"] + u.output_tokens * p["output"] + u.cache_read * p["cache_read"]
         + u.cache_write_5m * p["input"] * 1.25 + u.cache_write_1h * p["input"] * 2.0) / per
    if u.batch:
        c *= pricing.get("batch_discount", 1.0)
    return c + u.web_searches * pricing.get("web_search_per_1k", 0.0) / 1000


def usage_from_messages(model: str, messages: Iterable) -> Usage:
    """LangChain AIMessage들의 usage_metadata를 합친다 (langchain-anthropic 1.9.0 형식).

    usage_metadata.input_tokens는 캐시 읽기·쓰기를 더한 값이라 다시 뺀다.
    웹 검색은 content의 server_tool_use(name=web_search) 블록 수로 센다.
    """
    total = Usage(model=model)
    for m in messages:
        um = getattr(m, "usage_metadata", None)
        if getattr(m, "type", None) != "ai" or not um:
            continue
        d = um.get("input_token_details") or {}
        read = d.get("cache_read") or 0
        w5 = d.get("ephemeral_5m_input_tokens") or 0
        w1 = d.get("ephemeral_1h_input_tokens") or 0
        generic = d.get("cache_creation") or 0
        if not (w5 or w1):
            w5 = generic
        total.add(Usage(
            model=model,
            input_tokens=max(0, (um.get("input_tokens") or 0) - read - w5 - w1),
            output_tokens=um.get("output_tokens") or 0,
            cache_read=read, cache_write_5m=w5, cache_write_1h=w1,
            web_searches=sum(1 for b in (m.content if isinstance(m.content, list) else [])
                             if isinstance(b, dict) and b.get("type") == "server_tool_use"
                             and b.get("name") == "web_search"),
        ))
    return total


def spent_last_7_days(conn: psycopg.Connection) -> float:
    row = conn.execute(
        """
        SELECT coalesce((SELECT sum(cost_usd) FROM llm_batches WHERE submitted_at > now() - interval '7 days'), 0)
             + coalesce((SELECT sum(cost_usd) FROM agent_runs WHERE started_at > now() - interval '7 days'), 0)
             + coalesce((SELECT sum(cost_usd) FROM llm_calls WHERE created_at > now() - interval '7 days'), 0)
        """
    ).fetchone()
    return float(row[0])


def require(conn: psycopg.Connection, weekly_usd: float, estimate_usd: float, what: str) -> float:
    """남은 주간 예산이 추정치보다 작으면 BudgetExceeded. 남은 예산을 돌려준다."""
    left = weekly_usd - spent_last_7_days(conn)
    if left < estimate_usd:
        raise BudgetExceeded(f"주간 예산 부족: {what} 추정 ${estimate_usd:.2f}, 남은 예산 ${left:.2f} (주 ${weekly_usd:.2f})")
    return left


def spent_total(conn: psycopg.Connection) -> float:
    """이 DB에 기록된 사용액 전체 (기간 없음)."""
    row = conn.execute(
        "SELECT coalesce((SELECT sum(cost_usd) FROM llm_batches), 0) + coalesce((SELECT sum(cost_usd) FROM agent_runs), 0)"
        " + coalesce((SELECT sum(cost_usd) FROM llm_calls), 0)"
    ).fetchone()
    return float(row[0])


@contextmanager
def charged_to(main_dsn: str, side_dsn: str, weekly_usd: float, estimate_usd: float, what: str,
               kind: str, model: str) -> Iterator[None]:
    """별도 DB(평가 <db>_eval, 재생 <db>_replay)에서 실제 API를 부르는 실행의 예산 장치.
    시작 전에 원본 DB의 주간 예산과 비교하고, 끝나면 별도 DB에서 늘어난 사용액을 원본 DB llm_calls에 적는다.
    (별도 DB의 실행은 그 DB에만 기록되어 원본의 주간 사용액에 안 잡히던 문제)"""
    with psycopg.connect(main_dsn) as c:
        require(c, weekly_usd, estimate_usd, what)
    with psycopg.connect(side_dsn) as c:
        before = spent_total(c)
    try:
        yield
    finally:
        with psycopg.connect(side_dsn) as c:
            spent = spent_total(c) - before
        if spent > 0:
            with psycopg.connect(main_dsn) as c:
                c.execute("INSERT INTO llm_calls (kind, model, cost_usd, data) VALUES (%s, %s, %s, %s)",
                          (kind, model, round(spent, 4), Jsonb({"what": what, "side_db": True})))
