"""Claude 작업 지시서 (DESIGN §2 ③ "Claude 작업 지시서"): 검증 메모가 저장된 뒤 Sonnet 1회로 쓴다.

- 왜 따로 부르나: 메모 스키마(ValidateOutput)에 지시서를 넣으면 구조화 출력의 문법이 한도를 넘는다 (2026-12-12 실측 400
  "compiled grammar is too large"). 따로 쓰면 judge를 통과한 메모를 보고 쓰므로 판정과 어긋나지 않는다.
- 입력: 내 프로필(기술·만드는 방식), 아이디어 본문, 메모(판정·조건·가설·이미 있는 회사·반론·다음 실험). 도구·웹 검색 없음.
- 검사: judge.check_brief (단계·범위가 있고, 단계가 가리키는 가설이 메모에 있다).
- 저장: ideas.data.build_brief (memo_run_id로 어느 메모를 보고 썼는지 남긴다). 실패하면 build_brief_error.
- 비용: llm_calls(kind='brief'), 호출 전에 budget.require. 접기 권장이면 쓰지 않는다.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import budget, judge
from .analysis import IDEA_KEYS, IDEA_LABELS, make_client
from .config import Settings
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


def _memo_text(memo: dict) -> str:
    """지시서에 필요한 메모 부분만 (근거 인용·자기 점검·한계는 뺀다)."""
    lines = [f"판정: {memo.get('verdict')}"]
    if memo.get("condition"):
        lines.append(f"조건: {memo['condition']}")
    lines.append("가설:")
    lines += [f"- {h.get('id')} [{h.get('status')}] {h.get('claim')}" for h in memo.get("hypotheses") or []]
    if memo.get("existing"):
        lines.append("이미 있는 회사와 다른 점:")
        lines += [f"- ({e.get('level')}) 같은 점: {e.get('same')} / 다른 점: {e.get('diff')}" for e in memo["existing"]]
    acc = [r for r in memo.get("red_team") or [] if r.get("response") == "수용"]
    if acc:
        lines.append("받아들인 반론:")
        lines += [f"- {r.get('objection')}" for r in acc]
    if memo.get("next_experiments"):
        lines.append("다음 실험:")
        lines += [f"- ({e.get('target_hypothesis')}) {e.get('method')}: {e.get('detail')}" for e in memo["next_experiments"]]
    if memo.get("unknowns"):
        lines.append("모르는 것: " + " · ".join(memo["unknowns"]))
    return "\n".join(lines)


def build_request(conn: psycopg.Connection, settings: Settings, idea_id: int) -> tuple[dict, dict]:
    """Messages API 인자와 아이디어 data. 메모가 없거나 접기 권장이면 ValueError."""
    cfg = settings["brief"]
    row = conn.execute("SELECT data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    if row is None:
        raise ValueError(f"아이디어 {idea_id} 없음")
    data = row[0] or {}
    memo = data.get("memo") or {}
    if not memo:
        raise ValueError(f"아이디어 {idea_id}에 검증 메모가 없음")
    if memo.get("verdict") == "접기 권장":
        raise ValueError("접기 권장이라 지시서를 쓰지 않음")
    prof = (conn.execute("SELECT data FROM profile WHERE id = 1").fetchone() or [{}])[0] or {}
    p = llm.load_prompt(PROMPT, settings.root / "prompts")
    user = llm.fill(p.user, {
        "profile": "\n".join(f"- {label}: {' / '.join(prof.get(k) or []) or '(없음)'}" for k, label in PROFILE_LABELS.items()),
        "idea": "\n".join(f"- {IDEA_LABELS[k]}: {data.get(k)}" for k in IDEA_KEYS if data.get(k)),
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
        check = judge.check_brief(b, [h.get("id") for h in memo.get("hypotheses") or []])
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
    """메모가 있고(접기 권장 제외) 지시서가 없거나 다른 메모를 보고 쓴 아이디어."""
    rows = conn.execute("SELECT id, data FROM ideas WHERE active AND data ? 'memo' ORDER BY updated_at DESC").fetchall()
    out = []
    for i, d in rows:
        memo, b = d.get("memo") or {}, d.get("build_brief") or {}
        if memo.get("verdict") != "접기 권장" and (not b or b.get("memo_run_id") != memo.get("run_id")):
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
