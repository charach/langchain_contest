"""아이디어 분석 (DESIGN §2 ②-1): 내 DB만 보고 쓰는 줄글 3단락.

- 입력: 아이디어 본문, 판정을 통과한 회사 목록(최근 순 최대 analysis.max_companies곳), 내 다른 아이디어 제목.
- 호출: Messages API 1회 (배치 아님, 등록 직후 보여야 해서). 구조화 출력, 지시문과 회사 목록은 시스템 블록에 두고 캐시한다.
- 검사: judge.check_analysis가 [C숫자] 인용이 입력 목록에 있는지 본다.
- 저장: ideas.data.analysis. 비용은 llm_calls (주간 예산에 든다). 호출 전에 budget.require를 거친다.
- 낡음: 아이디어 본문이 바뀌면 fields_hash가 달라져 다시 분석 대상이 된다.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import budget, judge
from .config import Settings
from .pipeline import llm

log = logging.getLogger(__name__)
PROMPT = "analysis.md"
IDEA_KEYS = ("title", "problem", "customer", "approach", "why_now", "korea_diff", "note")
IDEA_LABELS = {"title": "제목", "problem": "문제", "customer": "고객", "approach": "방식", "why_now": "왜 지금",
               "korea_diff": "한국에서의 차별점", "note": "메모"}
# 분석 줄글 세 단락 (키는 judge.ANALYSIS_FIELDS와 같다). 웹·텔레그램이 이 순서와 제목으로 보인다
SECTIONS = (("similar", "이미 있거나 비슷한 서비스"), ("strengths", "좋은 점"),
            ("recommend", "비슷한 아이디어·참고할 회사 추천"))
assert tuple(k for k, _ in SECTIONS) == judge.ANALYSIS_FIELDS
SCHEMA = {
    "type": "object",
    "properties": {
        "similar": {"type": "string", "description": "이미 있거나 비슷한 서비스 (줄글, 회사 뒤에 [C숫자])"},
        "strengths": {"type": "string", "description": "좋은 점과 장부로 본 약한 점 (줄글)"},
        "recommend": {"type": "string", "description": "비슷한 아이디어·참고할 회사 추천 (줄글, 회사 뒤에 [C숫자])"},
    },
    "required": ["similar", "strengths", "recommend"],
    "additionalProperties": False,
}


def fields_hash(data: dict) -> str:
    """분석이 본 아이디어 본문의 지문. 고치면 바뀐다."""
    body = json.dumps({k: (data.get(k) or "") for k in IDEA_KEYS}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def is_stale(data: dict) -> bool:
    a = data.get("analysis")
    return bool(a) and a.get("fields_hash") != fields_hash(data)


def ledger_rows(conn: psycopg.Connection, limit: int) -> list[tuple]:
    """판정을 통과한 회사 (회사마다 가장 최근 보존 언급), 최근 순."""
    return conn.execute(
        """
        SELECT c.id, c.display_name, coalesce(m.data->>'category', '기타'), t.name,
               upper(coalesce(c.country, m.country, m.data->>'country', '')), m.data->>'round',
               m.data->>'one_liner_ko'
        FROM companies c
        JOIN LATERAL (SELECT country, data FROM mentions WHERE company_id = c.id AND decision = 'kept'
                      ORDER BY id DESC LIMIT 1) m ON true
        LEFT JOIN themes t ON t.id = c.theme_id
        WHERE coalesce(m.data->>'one_liner_ko', '') <> ''
        ORDER BY c.first_seen_at DESC, c.id DESC LIMIT %s
        """, (limit,)).fetchall()


def _clean(v: Any) -> str:
    return " ".join(str(v or "").split()).replace("|", "/")


def ledger_text(rows: list[tuple]) -> str:
    lines = [f"C{r[0]} | {_clean(r[1])} | {_clean(r[2])} | {_clean(r[3]) or '-'} | {_clean(r[4]) or '-'} | "
             f"{_clean(r[5]) or '-'} | {_clean(r[6])}" for r in rows]
    return f"장부 ({len(rows)}곳, 최근 순)\nid | 회사 | 산업 | 아이템 주제 | 나라 | 라운드 | 한 줄 요약\n" + "\n".join(lines)


def build_request(conn: psycopg.Connection, settings: Settings, idea_id: int) -> tuple[dict, set[int], dict]:
    """Messages API 인자, 인용해도 되는 회사 id, 아이디어 data."""
    cfg = settings["analysis"]
    row = conn.execute("SELECT data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    if row is None:
        raise ValueError(f"아이디어 {idea_id} 없음")
    data = row[0] or {}
    rows = ledger_rows(conn, int(cfg["max_companies"]))
    others = conn.execute("SELECT data->>'title' FROM ideas WHERE id <> %s AND active ORDER BY id", (idea_id,)).fetchall()
    p = llm.load_prompt(PROMPT, settings.root / "prompts")
    idea = "\n".join(f"- {IDEA_LABELS[k]}: {_clean(data.get(k))}" for k in IDEA_KEYS if data.get(k))
    user = llm.fill(p.user, {"idea": idea,
                             "other_ideas": "\n".join(f"- {_clean(t)}" for (t,) in others if t) or "(없음)"})
    params: dict[str, Any] = {
        "model": cfg["model"],
        "max_tokens": int(cfg["max_tokens"]),
        "system": [{"type": "text", "text": p.system_text()},
                   {"type": "text", "text": ledger_text(rows), "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    if cfg.get("effort"):
        params["output_config"]["effort"] = cfg["effort"]
    params["_prompt_ver"] = p.version
    return params, {r[0] for r in rows}, data


def make_client(settings: Settings):
    import anthropic

    key = settings.secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY 없음 (~/.config/langchain-contest/secrets.env)")
    return anthropic.Anthropic(api_key=key, max_retries=2)


def analyze(conn: psycopg.Connection, settings: Settings, idea_id: int, client: Any = None) -> dict:
    """아이디어 하나를 분석해 ideas.data.analysis에 저장하고 돌려준다. 실패하면 analysis_error를 남기고 올린다."""
    cfg = settings["analysis"]
    params, known, data = build_request(conn, settings, idea_id)
    prompt_ver = params.pop("_prompt_ver")
    try:
        # 예산 부족·키 없음도 analysis_error로 남겨 화면·텔레그램이 이유를 보인다
        budget.require(conn, float(settings["llm"]["weekly_budget_usd"]), float(cfg["estimate_usd"]),
                       f"아이디어 {idea_id} 분석")
        client = client or make_client(settings)
        msg = client.messages.create(**params)
        res = llm.parse_message(f"analysis-{idea_id}", params["model"], msg)
        usage = res.usage or budget.Usage(model=params["model"])
        usage.batch = False
        cost = budget.cost_usd(usage, settings["pricing"])
        conn.execute("INSERT INTO llm_calls (kind, ref_id, model, cost_usd, data) VALUES ('analysis', %s, %s, %s, %s)",
                     (idea_id, params["model"], cost, Jsonb({"ok": res.ok, "error": res.error, "prompt_ver": prompt_ver,
                                                             **usage.as_dict()})))
        conn.commit()   # 비용 기록은 뒤에서 실패해도 남긴다
        if not res.ok:
            raise RuntimeError(f"분석 응답 실패: {res.error}")
        text, check = judge.check_analysis(res.data, known)
        if not check.passed:
            raise RuntimeError(check.summary())
    except Exception as e:
        conn.execute("UPDATE ideas SET data = data || jsonb_build_object('analysis_error', %s::text) WHERE id = %s",
                     (f"{type(e).__name__}: {e}"[:500], idea_id))
        conn.commit()
        raise
    out = {**text, "fields_hash": fields_hash(data), "model": params["model"], "prompt_ver": prompt_ver,
           "companies": len(known), "cost_usd": round(cost, 4), "warnings": check.warnings,
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    conn.execute("UPDATE ideas SET data = (data - 'analysis_error') || jsonb_build_object('analysis', %s::jsonb) "
                 "WHERE id = %s", (Jsonb(out), idea_id))
    conn.commit()
    return out


def due(conn: psycopg.Connection, limit: int) -> list[int]:
    """분석이 없거나 낡은 아이디어 (보관·승인 전 후보는 뺀다)."""
    rows = conn.execute("SELECT id, data FROM ideas WHERE active ORDER BY updated_at DESC").fetchall()
    return [i for i, d in rows if not (d or {}).get("analysis") or is_stale(d or {})][:limit]


def run_due(conn: psycopg.Connection, settings: Settings, limit: int | None = None, client: Any = None,
            say=print) -> tuple[int, int]:
    """회차용: 분석이 없거나 낡은 아이디어를 채운다. 예산이 모자라면 멈춘다. (성공, 실패)."""
    ok = failed = 0
    for idea_id in due(conn, int(limit if limit is not None else settings["analysis"]["cycle_limit"])):
        try:
            analyze(conn, settings, idea_id, client)
            ok += 1
        except budget.BudgetExceeded as e:
            say(f"분석 멈춤: {e}")
            break
        except Exception as e:  # noqa: BLE001 — 한 건 실패로 회차를 멈추지 않는다
            log.exception("아이디어 %s 분석 실패", idea_id)
            say(f"아이디어 {idea_id} 분석 실패: {e}")
            failed += 1
    return ok, failed
