"""감시 검색어 (DESIGN §2 ④): 검증 메모가 저장된 뒤 Haiku 1회로 한국어 검색어를 쓴다.

- 고객 쪽(customer)과 문제·방식 쪽(problem)을 나눈다. events.match_watch가 회사의 한국어 칸
  (한 줄 요약·대상 고객·키워드·산업)에서만 찾고, 문제·방식 쪽이 하나 이상 맞아야 후보로 삼는다.
- 장부 말투에 맞추려고 최근 회사의 키워드를 예로 같이 준다 (원문은 주지 않는다).
- 저장: ideas.data.watch_terms (memo_run_id로 어느 메모를 보고 썼는지). 실패하면 watch_terms_error.
- 비용: llm_calls(kind='watch_terms'), 호출 전에 budget.require.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import budget
from .analysis import IDEA_KEYS, IDEA_LABELS, make_client
from .brief import _strict
from .config import Settings
from .pipeline import llm
from .schemas import WatchTerms

log = logging.getLogger(__name__)
PROMPT = "watch_terms.md"
SCHEMA = _strict(WatchTerms.model_json_schema())
STYLE_SAMPLES = 40   # 말투 예로 주는 최근 회사 키워드 묶음 수


def _style(conn: psycopg.Connection) -> str:
    rows = conn.execute(
        """SELECT m.data->>'one_liner_ko', m.data->'keywords_ko' FROM mentions m
           WHERE m.decision = 'kept' AND m.data ? 'one_liner_ko' ORDER BY m.id DESC LIMIT %s""",
        (STYLE_SAMPLES,)).fetchall()
    return "\n".join(f"- {ol} | {', '.join(kw or [])}" for ol, kw in rows) or "(없음)"


def build_request(conn: psycopg.Connection, settings: Settings, idea_id: int) -> tuple[dict, dict]:
    cfg = settings["watch_terms"]
    row = conn.execute("SELECT data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    if row is None:
        raise ValueError(f"아이디어 {idea_id} 없음")
    data = row[0] or {}
    memo = data.get("memo") or {}
    if not memo:
        raise ValueError(f"아이디어 {idea_id}에 검증 메모가 없음")
    p = llm.load_prompt(PROMPT, settings.root / "prompts")
    hyps = "\n".join(f"- {h.get('id')} [{h.get('status')}] {h.get('claim')}" for h in memo.get("hypotheses") or [])
    user = llm.fill(p.user, {
        "idea": "\n".join(f"- {IDEA_LABELS[k]}: {data.get(k)}" for k in IDEA_KEYS if data.get(k)),
        "hypotheses": hyps or "(없음)",
        "condition": memo.get("condition") or "(없음)",
        "style": _style(conn),
    })
    params: dict[str, Any] = {
        "model": cfg["model"],
        "max_tokens": int(cfg["max_tokens"]),
        "system": [{"type": "text", "text": p.system_text()}],
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    if cfg.get("effort"):
        params["output_config"]["effort"] = cfg["effort"]
    params["_prompt_ver"] = p.version
    return params, data


def drop_customer_words(problem: list[str], customer: list[str]) -> list[str]:
    """문제·방식 쪽에 고객 쪽 단어가 섞인 검색어는 버린다 ("제조 현장 AI"는 사실상 고객 쪽 말이라 잡음만 늘린다,
    2026-12-12 실데이터: 휴머노이드 회사가 이 말로 손글씨 서식 아이디어에 걸렸다)."""
    cw = {w for t in customer for w in t.lower().split()}
    return [t for t in problem if not (set(t.lower().split()) & cw)]


def clean(terms: list[str]) -> list[str]:
    """빈 것·겹치는 것을 빼고, 한 글자 말은 버린다 (너무 많이 걸린다)."""
    out: list[str] = []
    for t in terms:
        t = " ".join(str(t).split())
        if len(t.replace(" ", "")) >= 2 and t not in out:
            out.append(t)
    return out


def write(conn: psycopg.Connection, settings: Settings, idea_id: int, client: Any = None) -> dict:
    cfg = settings["watch_terms"]
    params, data = build_request(conn, settings, idea_id)
    prompt_ver = params.pop("_prompt_ver")
    try:
        budget.require(conn, float(settings["llm"]["weekly_budget_usd"]), float(cfg["estimate_usd"]),
                       f"아이디어 {idea_id} 감시 검색어")
        client = client or make_client(settings)
        msg = client.messages.create(**params)
        res = llm.parse_message(f"watch-terms-{idea_id}", params["model"], msg)
        usage = res.usage or budget.Usage(model=params["model"])
        usage.batch = False
        cost = budget.cost_usd(usage, settings["pricing"])
        conn.execute("INSERT INTO llm_calls (kind, ref_id, model, cost_usd, data) VALUES ('watch_terms', %s, %s, %s, %s)",
                     (idea_id, params["model"], cost, Jsonb({"ok": res.ok, "error": res.error, "prompt_ver": prompt_ver,
                                                             **usage.as_dict()})))
        conn.commit()
        if not res.ok:
            raise RuntimeError(f"감시 검색어 응답 실패: {res.error}")
        t = WatchTerms.model_validate(res.data)
        customer = clean(t.customer)
        problem = drop_customer_words(clean(t.problem), customer)
        if not problem:
            raise RuntimeError("문제·방식 쪽 검색어가 비어 있음")
    except Exception as e:
        conn.execute("UPDATE ideas SET data = data || jsonb_build_object('watch_terms_error', %s::text) WHERE id = %s",
                     (f"{type(e).__name__}: {e}"[:500], idea_id))
        conn.commit()
        raise
    out = {"customer": customer, "problem": problem, "memo_run_id": (data.get("memo") or {}).get("run_id"),
           "model": params["model"], "prompt_ver": prompt_ver, "cost_usd": round(cost, 5),
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    conn.execute("UPDATE ideas SET data = (data - 'watch_terms_error') || jsonb_build_object('watch_terms', %s::jsonb) "
                 "WHERE id = %s", (Jsonb(out), idea_id))
    conn.commit()
    return out


def due(conn: psycopg.Connection, limit: int) -> list[int]:
    """메모가 있고 감시 검색어가 없거나 다른 메모를 보고 쓴 아이디어."""
    rows = conn.execute("SELECT id, data FROM ideas WHERE active AND data ? 'memo' ORDER BY updated_at DESC").fetchall()
    out = [i for i, d in rows
           if (d.get("watch_terms") or {}).get("memo_run_id", "없음") != (d.get("memo") or {}).get("run_id")]
    return out[:limit]


def run_due(conn: psycopg.Connection, settings: Settings, limit: int | None = None, client: Any = None,
            say=print) -> tuple[int, int]:
    ok = failed = 0
    for idea_id in due(conn, int(limit if limit is not None else settings["watch_terms"]["cycle_limit"])):
        try:
            write(conn, settings, idea_id, client)
            ok += 1
        except budget.BudgetExceeded as e:
            say(f"감시 검색어 멈춤: {e}")
            break
        except Exception as e:  # noqa: BLE001
            log.exception("아이디어 %s 감시 검색어 실패", idea_id)
            say(f"아이디어 {idea_id} 감시 검색어 실패: {e}")
            failed += 1
    return ok, failed
