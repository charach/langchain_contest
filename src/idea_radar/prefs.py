"""취향 정리 (DESIGN §2 ⑥): 넘기기·보관·거절 이유에서 반복되는 취향을 규칙으로 바꿔 취향 메모에 더한다.

- 이유: decisions(카드 넘기기 target='card', 아이디어 보관 target='idea', kind='skip')의 data.note,
  사람이 거절한 제안(agent_actions, auto_decision 없음)의 decision.message. 이유를 적지 않은 것은 쓰지 않는다.
- 정리하지 않은 이유가 prefs.min_new건 이상이면 Sonnet 1회. 규칙은 judge.check_prefs가 검사하고 줄은 서버가 만든다.
- 저장: 에이전트와 같은 Store의 취향 메모(("users", uid, "memories") / "/preferences.md")에 줄을 더한다.
  agent.auto_approve가 false면 ("users", uid, "prefs_pending")에 두고 프로필 화면에서 반영·버린다.
- 입력으로 본 이유는 data.prefs_seen_at으로 표시한다. 비용은 llm_calls(kind='prefs'), 호출 전에 budget.require.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import budget, judge
from .ideafields import make_client
from .brief import _strict
from .config import Settings
from .pipeline import llm
from .schemas import PrefsOutput

log = logging.getLogger(__name__)
PROMPT = "prefs.md"
SCHEMA = _strict(PrefsOutput.model_json_schema())
MEMORY_KEY = "/preferences.md"
MEMORY_TITLE = "# 취향 메모"


def _ns(user_id: str) -> tuple[str, ...]:
    return ("users", user_id, "memories")


def _pending_ns(user_id: str) -> tuple[str, ...]:
    return ("users", user_id, "prefs_pending")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── 이유 ──

def reasons(conn: psycopg.Connection, limit: int = 40) -> list[dict]:
    """적은 이유가 있는 넘기기·보관·거절, 최근 것부터. id는 D(decisions)·A(agent_actions) + 번호."""
    rows = conn.execute(
        """
        SELECT 'D' || d.id, d.target, d.data->>'note', d.created_at, d.data ? 'prefs_seen_at',
               CASE d.target
                 WHEN 'card' THEN coalesce(c.display_name, '회사 ' || e.company_id)
                      || coalesce(' (' || (r.data->'output'->>'card_kind') || ' 카드)', '')
                 WHEN 'idea' THEN coalesce(i.data->>'title', '아이디어 ' || d.target_id)
                      || coalesce(' · ' || left(i.data->>'problem', 80), '')
               END
        FROM decisions d
        LEFT JOIN agent_runs r ON d.target = 'card' AND r.id = d.target_id
        LEFT JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id
        LEFT JOIN ideas i ON d.target = 'idea' AND i.id = d.target_id
        WHERE d.kind = 'skip' AND d.target IN ('card', 'idea') AND coalesce(btrim(d.data->>'note'), '') <> ''
        UNION ALL
        SELECT 'A' || a.id, 'action:' || a.kind, a.data->'decision'->>'message', a.decided_at, a.data ? 'prefs_seen_at',
               -- 카드 제안(card, 예전 idea)은 그 회사 이름과 카드 종류, 기술 메모는 아이디어 제목
               coalesce(CASE WHEN a.kind IN ('card', 'idea') THEN coalesce(ac.display_name, '회사 ' || ae.company_id)
                                 || coalesce(' (' || (a.data->'args'->'card'->>'card_kind') || ' 카드)', '') END,
                        ii.data->>'title', a.kind)
        FROM agent_actions a
        LEFT JOIN ideas ii ON ii.id = (a.data->'args'->>'idea_id')::bigint
        LEFT JOIN agent_runs ar ON ar.id = a.run_id
        LEFT JOIN events ae ON ae.id = ar.event_id
        LEFT JOIN companies ac ON ac.id = ae.company_id
        WHERE a.status = 'rejected' AND a.data->'auto_decision' IS NULL
          AND coalesce(btrim(a.data->'decision'->>'message'), '') <> ''
        ORDER BY 4 DESC LIMIT %s
        """, (limit,)).fetchall()
    # D(decisions)는 target, A(agent_actions)는 'action:' + kind. 카드 제안 거절은 card(2026-12-13 저녁부터)·idea(예전)
    kinds = {"card": "카드 넘김", "idea": "아이디어 보관", "action:card": "카드 거절", "action:idea": "카드·아이디어 후보 거절",
             "action:memo_patch": "메모 변경 거절", "action:memory": "취향 메모 거절"}
    return [{"id": rid, "kind": kinds.get(t, "제안 거절"), "target": label or "", "note": " ".join((note or "").split()),
             "at": at, "seen": bool(seen)} for rid, t, note, at, seen, label in rows]


def unseen_count(conn: psycopg.Connection) -> int:
    return sum(1 for r in reasons(conn, 200) if not r["seen"])


def _mark_seen(conn: psycopg.Connection, ids: list[str]) -> None:
    patch = Jsonb({"prefs_seen_at": _now()})
    d = [int(i[1:]) for i in ids if i.startswith("D")]
    a = [int(i[1:]) for i in ids if i.startswith("A")]
    conn.execute("UPDATE decisions SET data = data || %s WHERE id = ANY(%s) AND NOT data ? 'prefs_seen_at'", (patch, d))
    conn.execute("UPDATE agent_actions SET data = data || %s WHERE id = ANY(%s) AND NOT data ? 'prefs_seen_at'", (patch, a))


# ── 취향 메모 (Store) ──

def read_memory(store, user_id: str) -> str:
    item = store.get(_ns(user_id), MEMORY_KEY)
    content = (item.value or {}).get("content") if item else ""
    return "\n".join(content) if isinstance(content, list) else (content or "")


def append_lines(store, user_id: str, lines: list[str]) -> str:
    """취향 메모에 줄을 더한다 (있던 줄은 그대로). deepagents StoreBackend와 같은 값 형식으로 쓴다."""
    from deepagents.backends.utils import create_file_data, update_file_data
    item = store.get(_ns(user_id), MEMORY_KEY)
    old = read_memory(store, user_id)
    content = (old.rstrip("\n") if old.strip() else MEMORY_TITLE) + "\n" + "\n".join(lines) + "\n"
    store.put(_ns(user_id), MEMORY_KEY, update_file_data(item.value, content) if item else create_file_data(content))
    return content


def pending(store, user_id: str) -> list[dict]:
    return sorted(({"key": it.key, **(it.value or {})} for it in store.search(_pending_ns(user_id), limit=50)),
                  key=lambda x: x.get("at") or "")


def decide_pending(store, user_id: str, key: str, approve: bool) -> str | None:
    """사람 승인 모드: 기다리는 규칙을 반영하거나 버린다. 반영할 때 지금 메모로 다시 검사한다. 반영한 줄을 돌려준다."""
    item = store.get(_pending_ns(user_id), key)
    if item is None:
        return None
    store.delete(_pending_ns(user_id), key)
    if not approve:
        return None
    v = item.value or {}
    kept, dropped = judge.check_prefs([{"rule": v.get("rule"), "evidence": v.get("evidence")}],
                                      set(v.get("evidence") or []), read_memory(store, user_id))
    if not kept:
        raise ValueError("; ".join(dropped) or "규칙 검사 실패")
    append_lines(store, user_id, [kept[0]["line"]])
    return kept[0]["line"]


# ── 정리 ──

def build_request(settings: Settings, rs: list[dict], memory: str) -> dict:
    cfg = settings["prefs"]
    p = llm.load_prompt(PROMPT, settings.root / "prompts")
    user = llm.fill(p.user, {
        "memory": memory.strip() or "(아직 없음)",
        "reasons": "\n".join(f"{r['id']} [{r['kind']}] {r['target']}: {r['note']}" for r in rs),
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
    return params


def run(conn: psycopg.Connection, settings: Settings, store, client: Any = None, force: bool = False) -> dict:
    """새 이유가 prefs.min_new건 이상이면 규칙을 정리한다. force면 1건이라도 돈다.
    돌려주는 것: {"skipped": 사유} 또는 {"added", "pending", "dropped", "cost_usd", "reasons"}."""
    cfg = settings["prefs"]
    user_id = settings["agent"]["user_id"]
    rs = reasons(conn, int(cfg.get("max_reasons", 40)))
    new = [r for r in rs if not r["seen"]]
    need = 1 if force else int(cfg.get("min_new", 2))
    if len(new) < need or len(rs) < 2:
        return {"skipped": f"정리할 새 이유 {len(new)}건 (필요 {need}건, 전체 {len(rs)}건)"}
    memory = read_memory(store, user_id)
    params = build_request(settings, rs, memory)
    prompt_ver = params.pop("_prompt_ver")
    budget.require(conn, float(settings["llm"]["weekly_budget_usd"]), float(cfg["estimate_usd"]), "취향 정리")
    client = client or make_client(settings)
    msg = client.messages.create(**params)
    res = llm.parse_message("prefs", params["model"], msg)
    usage = res.usage or budget.Usage(model=params["model"])
    usage.batch = False
    cost = budget.cost_usd(usage, settings["pricing"])
    out: dict[str, Any] = {"added": [], "pending": [], "dropped": [], "cost_usd": round(cost, 4),
                           "reasons": [r["id"] for r in rs], "new": [r["id"] for r in new]}
    if res.ok:
        rules = PrefsOutput.model_validate(res.data).rules[: int(cfg.get("max_rules", 2))]
        kept, out["dropped"] = judge.check_prefs([r.model_dump() for r in rules], {r["id"] for r in rs}, memory)
        if kept and settings["agent"].get("auto_approve", True):
            append_lines(store, user_id, [k["line"] for k in kept])
            out["added"] = [k["line"] for k in kept]
        elif kept:   # 사람 승인 모드: 프로필 화면에서 반영·버린다
            for k in kept:
                store.put(_pending_ns(user_id), f"p{uuid.uuid4().hex[:12]}", {**k, "at": _now()})
                out["pending"].append(k["line"])
    conn.execute("INSERT INTO llm_calls (kind, model, cost_usd, data) VALUES ('prefs', %s, %s, %s)",
                 (params["model"], cost, Jsonb({"ok": res.ok, "error": res.error, "prompt_ver": prompt_ver,
                                                **{k: v for k, v in out.items() if k != "cost_usd"},
                                                **usage.as_dict()})))
    if not res.ok:
        conn.commit()
        raise RuntimeError(f"취향 정리 응답 실패: {res.error}")
    _mark_seen(conn, out["new"])
    conn.commit()
    return out


def last_run(conn: psycopg.Connection) -> dict | None:
    row = conn.execute("SELECT created_at, cost_usd, data FROM llm_calls WHERE kind = 'prefs' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    return {"at": row[0], "cost_usd": float(row[1]), **(row[2] or {})} if row else None
