"""실행 기록 내보내기 (DESIGN §9 "실행 기록 JSON", PLAN 위험 "LangSmith trace 14일 만료").

agent_runs 한 건마다: 출력·judge·도구 호출 기록·비용·승인 결정·웹 근거를 DB에서 모으고,
LangSmith가 켜져 있으면 그 실행의 trace(invoke마다 하나)를 run 트리째 받아 붙인다.
기사 원문은 넣지 않는다: 도구 결과(원문이 섞인 것)는 도구 단계의 outputs에서도, 그 결과가 다시 실리는
대화 이력(LLM·그래프 단계의 메시지)에서도 잘라 낸다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from . import config
from .agent.tools import UNTRUSTED

CLIP = 400  # 원문이 섞일 수 있는 도구 결과는 이 길이까지만


def _clip_tool_output(run: dict) -> dict:
    if run.get("run_type") == "tool" and run.get("name") in UNTRUSTED and run.get("outputs"):
        text = json.dumps(run["outputs"], ensure_ascii=False, default=str)
        run["outputs"] = {"clipped": text[:CLIP] + ("…" if len(text) > CLIP else "")}
    return run


# 사람이 읽을 수 없는 API 내부 값 (생각 서명, 웹 검색·코드 실행 암호문)
OPAQUE = frozenset({"signature", "encrypted_content", "encrypted_index", "encrypted_stdout"})
HOME = str(Path.home())


def _clip(v: Any) -> Any:
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return v if len(text) <= CLIP else text[:CLIP] + "…"


def _clean(v: Any) -> Any:
    """메시지 안의 도구 결과를 자르고, 읽을 수 없는 암호문과 내 컴퓨터 경로를 지운다."""
    if isinstance(v, dict):
        if str(v.get("type", "")).endswith("_result"):  # 웹 검색·코드 실행이 돌려준 웹 문서 글
            v = {k: _clip(x) if isinstance(x, str) and k not in OPAQUE else x for k, x in v.items()}
        is_tool = "content" in v and (v.get("type") in ("tool", "tool_result") or "tool_call_id" in v)
        return {k: "(생략)" if k in OPAQUE and x else _clean(_clip(x) if is_tool and k == "content" else x)
                for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, str):
        at = v.find("<source_data")
        if at >= 0 and len(v) - at > CLIP:
            v = v[:at + CLIP] + "…"
        return v.replace(HOME, "~")
    return v


def _slim(run: dict) -> dict:
    """그래프 안쪽 단계(chain)는 대화 이력 전체를 되풀이하므로 이름·시간만 남긴다. 맨 위 단계와 LLM·도구는 남긴다."""
    if run.get("run_type") == "chain" and run.get("parent_run_id"):
        return {k: v for k, v in run.items() if k not in ("inputs", "outputs")}
    return run


def _trace(client, project: str, trace_id: str) -> list[dict]:
    keep = ("id", "parent_run_id", "name", "run_type", "start_time", "end_time", "inputs", "outputs", "error",
            "total_tokens", "prompt_tokens", "completion_tokens")
    out = []
    for r in client.list_runs(project_name=project, trace_id=trace_id):
        d = r.model_dump()
        out.append(_clean(_slim(_clip_tool_output({k: d.get(k) for k in keep}))))
    return sorted(out, key=lambda r: str(r.get("start_time")))


def export(settings: config.Settings, out: Path, run_ids: list[int] | None = None,
           with_langsmith: bool = True) -> dict:
    client = None
    if with_langsmith and config.setup_tracing(settings):
        from langsmith import Client
        client = Client()
    project = os.environ.get("LANGSMITH_PROJECT", settings["agent"].get("langsmith_project", ""))
    with psycopg.connect(settings.dsn, row_factory=dict_row) as conn:
        where, params = ("WHERE r.id = ANY(%s)", (run_ids,)) if run_ids else ("", ())
        runs = conn.execute(
            f"""SELECT r.id, r.event_id, e.kind AS task, e.company_id, e.idea_id, r.action, r.verdict, r.trace_id,
                       r.cost_usd, r.started_at, r.ended_at, r.data
                FROM agent_runs r JOIN events e ON e.id = r.event_id {where} ORDER BY r.id""", params).fetchall()
        records = []
        for r in runs:
            acts = conn.execute("SELECT id, kind, status, decided_at, data FROM agent_actions WHERE run_id = %s "
                                "ORDER BY id", (r["id"],)).fetchall()
            web = conn.execute("SELECT url, data FROM web_evidence WHERE run_id = %s ORDER BY id",
                               (r["id"],)).fetchall()
            rec: dict[str, Any] = {**{k: r[k] for k in r if k != "data"},
                                   "output": r["data"].get("output"), "judge": r["data"].get("judge"),
                                   "tool_calls": r["data"].get("tool_calls"),
                                   "invocations": r["data"].get("invocations"), "error": r["data"].get("error"),
                                   "actions": acts,
                                   "web_evidence": [{"url": w["url"], "title": (w["data"] or {}).get("title"),
                                                     "query": (w["data"] or {}).get("query")} for w in web]}
            if client:
                rec["langsmith"] = {}
                for inv in r["data"].get("invocations") or []:
                    try:
                        rec["langsmith"][inv["trace_id"]] = _trace(client, project, inv["trace_id"])
                    except Exception as e:  # noqa: BLE001 — 만료·권한 오류는 기록만 하고 계속
                        rec["langsmith"][inv["trace_id"]] = {"error": repr(e)[:300]}
            records.append(rec)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"runs": records}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"runs": len(records), "langsmith": bool(client), "path": str(out)}
