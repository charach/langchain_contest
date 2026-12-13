"""Claude 작업 지시서 (DESIGN §2 ③ "Claude 작업 지시서"): 기술 가능성 메모가 저장된 뒤 Sonnet 1회로 쓴다.

- 왜 따로 부르나: 메모 스키마에 지시서를 넣으면 구조화 출력의 문법이 커진다 (2026-12-12 실측 400
  "compiled grammar is too large"). 따로 쓰면 judge를 통과한 메모를 보고 쓰므로 메모와 어긋나지 않는다.
- 입력: 내 프로필(기술·만드는 방식), 아이디어 본문, 기술 메모(핵심 기술과 수준·가져다 쓸 것·원가·가장 어려운 부분·
  기간 등급·먼저 만들 범위·직접 구할 것). 조사를 건너뛴 아이디어는 본문과 건너뛴 이유·기간 등급만. 도구·웹 검색 없음.
  기간 등급을 넣어 지시서의 예상 기간이 등급과 어긋나지 않게 한다 (2026-12-13).
- 검사: judge.check_brief (단계·범위·위험이 있고, 가리키는 가설이 메모에 있고, 가져다 쓸 것이 구성·단계에 나온다).
- 저장: ideas.data.build_brief (memo_run_id로 어느 메모를 보고 썼는지 남긴다). 실패하면 build_brief_error.
- 비용: llm_calls(kind='brief'), 호출 전에 budget.require. 기간 등급이 3개월보다 길면 쓰지 않는다
  (judge.core_feasible: 서버가 등급에서 만든다. 등급 없는 예전 메모는 저장된 core_feasible).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import budget, judge
from .config import Settings
from .ideafields import idea_text, make_client
from .pipeline import llm
from .schemas import BuildBrief

log = logging.getLogger(__name__)
PROMPT = "brief.md"
PROFILE_LABELS = {"skills": "기술", "how_i_build": "만드는 방식", "customers": "고객 유형", "interests": "관심 분야"}


def _strict(schema: dict) -> dict:
    """pydantic JSON 스키마를 구조화 출력용으로: 모든 객체에 additionalProperties false, 모든 칸 필수."""
    def walk(o: Any) -> None:
        if isinstance(o, dict):
            if o.get("type") == "object" and "properties" in o:
                o["additionalProperties"] = False
                o["required"] = list(o["properties"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    s = json.loads(json.dumps(schema))
    walk(s)
    return s


SCHEMA = _strict(BuildBrief.model_json_schema())


def _ev(evs: list[dict] | None) -> str:
    """근거는 출처 종류와 id만 (인용 원문은 넣지 않는다)."""
    refs = [f"{e.get('kind')}:{e.get('ref_id')}" for e in evs or []]
    return f" (근거 {', '.join(refs)})" if refs else ""


def _period_text(memo: dict) -> str | None:
    p = memo.get("period") or {}
    if not judge.memo_grade(memo):
        return None
    return (f"기간 등급 (핵심 기능 기준, 혼자 사이드로 Claude Code): {p.get('grade')} — 기간을 좌우하는 것: "
            f"{p.get('driver')} — 이유: {p.get('why')}")


def _memo_text(memo: dict) -> str:
    """지시서에 필요한 메모 부분만."""
    period = _period_text(memo)
    if memo.get("action") == "건너뜀":
        return "\n".join([f"기술 조사 건너뜀 (기술 미지수 없음): {memo.get('skip_reason')}"] + ([period] if period else []))
    lines = ["핵심 기술과 현재 수준:"]
    lines += [f"- {t.get('element')}: {t.get('state')}{_ev(t.get('evidence'))}" for t in memo.get("core_tech") or []]
    if memo.get("reuse"):
        lines.append("가져다 쓸 것:")
        lines += [f"- {r.get('name')} ({r.get('kind')}): {r.get('use_for')}" + (f" / 제약: {r['note']}" if r.get("note") else "")
                  for r in memo["reuse"]]
    cost = memo.get("unit_cost") or {}
    if cost:
        rng = "~".join(f"${v}" for v in (cost.get("usd_low"), cost.get("usd_high")) if v is not None) or "모름"
        lines.append(f"원가: {cost.get('unit')}당 {rng} — {cost.get('calc')}")
    h = memo.get("hardest") or {}
    if h:
        lines.append(f"가장 어려운 부분: {h.get('part')} — 이유: {h.get('why')} — 필요한 데이터: {h.get('data_needed')}")
    if period:
        lines.append(period)
    sc = memo.get("scope_3m") or {}
    if sc and period:
        lines.append("먼저 만들 범위 (범위를 좁힌 첫 판):")
        lines += [f"- 먼저 만들 것: {x}" for x in sc.get("in_scope") or []]
        lines += [f"- 첫 판에서 빠짐: {x}" for x in sc.get("out_of_scope") or []]
    elif sc:   # 등급 없는 예전 메모
        lines.append(f"3개월 범위: 핵심 {'가능' if judge.core_feasible(memo) else '어려움'} — {sc.get('why')}")
        lines += [f"- 됨: {x}" for x in sc.get("in_scope") or []] + [f"- 안 됨: {x}" for x in sc.get("out_of_scope") or []]
    if memo.get("needs_from_me"):
        lines.append("직접 구할 것: " + " · ".join(memo["needs_from_me"]))
    lines.append("가설:")
    lines += [f"- {x.get('id')} [{x.get('status')}] {x.get('claim')}" for x in memo.get("hypotheses") or []]
    if memo.get("unverified"):
        lines.append("확인하지 못한 것: " + " · ".join(memo["unverified"]))
    return "\n".join(lines)


def writable(memo: dict) -> bool:
    """지시서를 쓸 메모인가: 기간 등급이 3개월 이하여야 한다 (judge.core_feasible). 건너뜀도 등급을 따른다
    (등급 없는 예전 건너뜀 메모는 쓴다). 건너뜀은 본문만 보고 쓴다."""
    if not memo or "action" not in memo:   # 메모 없음 (예전 시장 메모는 legacy로 옮겼다)
        return False
    return bool(judge.core_feasible(memo))


def build_request(conn: psycopg.Connection, settings: Settings, idea_id: int) -> tuple[dict, dict]:
    """Messages API 인자와 아이디어 data. 메모가 없거나 기간 등급이 3개월보다 길면 ValueError."""
    cfg = settings["brief"]
    row = conn.execute("SELECT data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    if row is None:
        raise ValueError(f"아이디어 {idea_id} 없음")
    data = row[0] or {}
    memo = data.get("memo") or {}
    if not memo or "action" not in memo:
        raise ValueError(f"아이디어 {idea_id}에 기술 메모가 없음")
    if not writable(memo):
        raise ValueError(f"기간 등급이 3개월보다 긴 메모라 지시서를 쓰지 않음 ({judge.memo_verdict(memo) or '핵심이 3개월 안에 안 됨'})")
    prof = (conn.execute("SELECT data FROM profile WHERE id = 1").fetchone() or [{}])[0] or {}
    p = llm.load_prompt(PROMPT, settings.root / "prompts")
    user = llm.fill(p.user, {
        "profile": "\n".join(f"- {label}: {' / '.join(prof.get(k) or []) or '(없음)'}" for k, label in PROFILE_LABELS.items()),
        "idea": idea_text(data),
        "memo": _memo_text(memo),
    })
    params: dict[str, Any] = {
        "model": cfg["model"],
        "max_tokens": int(cfg["max_tokens"]),
        "system": [{"type": "text", "text": p.system_text(), "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    if cfg.get("effort"):
        params["output_config"]["effort"] = cfg["effort"]
    params["_prompt_ver"] = p.version
    return params, data


def write(conn: psycopg.Connection, settings: Settings, idea_id: int, client: Any = None) -> dict:
    """지시서를 써서 ideas.data.build_brief에 저장하고 돌려준다. 실패하면 build_brief_error를 남기고 올린다."""
    cfg = settings["brief"]
    params, data = build_request(conn, settings, idea_id)
    prompt_ver = params.pop("_prompt_ver")
    memo = data["memo"]
    try:
        budget.require(conn, float(settings["llm"]["weekly_budget_usd"]), float(cfg["estimate_usd"]),
                       f"아이디어 {idea_id} 작업 지시서")
        client = client or make_client(settings)
        msg = client.messages.create(**params)
        res = llm.parse_message(f"brief-{idea_id}", params["model"], msg)
        usage = res.usage or budget.Usage(model=params["model"])
        usage.batch = False
        cost = budget.cost_usd(usage, settings["pricing"])
        conn.execute("INSERT INTO llm_calls (kind, ref_id, model, cost_usd, data) VALUES ('brief', %s, %s, %s, %s)",
                     (idea_id, params["model"], cost, Jsonb({"ok": res.ok, "error": res.error, "prompt_ver": prompt_ver,
                                                             **usage.as_dict()})))
        conn.commit()
        if not res.ok:
            raise RuntimeError(f"지시서 응답 실패: {res.error}")
        b = BuildBrief.model_validate(res.data)
        check = judge.check_brief(b, memo)
        if not check.passed:
            raise RuntimeError(check.summary())
    except Exception as e:
        conn.execute("UPDATE ideas SET data = data || jsonb_build_object('build_brief_error', %s::text) WHERE id = %s",
                     (f"{type(e).__name__}: {e}"[:500], idea_id))
        conn.commit()
        raise
    out = {**b.model_dump(), "memo_run_id": memo.get("run_id"), "model": params["model"], "prompt_ver": prompt_ver,
           "cost_usd": round(cost, 4), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    conn.execute("UPDATE ideas SET data = (data - 'build_brief_error') || jsonb_build_object('build_brief', %s::jsonb) "
                 "WHERE id = %s", (Jsonb(out), idea_id))
    conn.commit()
    return out


def due(conn: psycopg.Connection, limit: int) -> list[int]:
    """기술 메모가 있고(기간 등급이 3개월보다 긴 것 제외) 지시서가 없거나 다른 메모를 보고 쓴 아이디어."""
    rows = conn.execute("SELECT id, data FROM ideas WHERE active AND data ? 'memo' ORDER BY updated_at DESC").fetchall()
    out = []
    for i, d in rows:
        memo, b = d.get("memo") or {}, d.get("build_brief") or {}
        if writable(memo) and (not b or b.get("memo_run_id") != memo.get("run_id")):
            out.append(i)
    return out[:limit]


def run_due(conn: psycopg.Connection, settings: Settings, limit: int | None = None, client: Any = None,
            say=print) -> tuple[int, int]:
    """회차용: 지시서가 없거나 낡은 아이디어를 채운다. 예산이 모자라면 멈춘다. (성공, 실패)."""
    ok = failed = 0
    for idea_id in due(conn, int(limit if limit is not None else settings["brief"]["cycle_limit"])):
        try:
            write(conn, settings, idea_id, client)
            ok += 1
        except budget.BudgetExceeded as e:
            say(f"지시서 멈춤: {e}")
            break
        except Exception as e:  # noqa: BLE001 — 한 건 실패로 회차를 멈추지 않는다
            log.exception("아이디어 %s 지시서 실패", idea_id)
            say(f"아이디어 {idea_id} 지시서 실패: {e}")
            failed += 1
    return ok, failed
