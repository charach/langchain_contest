"""에이전트 실행과 승인 재개 (서버 쪽).

- start_explore: 예산 확인 → 이벤트·실행 기록 → invoke → settle.
- settle: interrupt가 오면 승인 도구 인자를 judge로 검사한다.
  실패한 제안은 서버가 사유를 담아 reject로 바로 재개한다 (고쳐서 다시 제안하게 한다).
  통과한 제안·취향 메모 쓰기는 agent_actions에 승인 대기로 남기고 멈춘다.
  끝나면 구조화 출력을 judge로 검사해 agent_runs에 남긴다.
- decide: 사용자의 결정을 기록하고, 같은 interrupt의 결정이 다 모이면 재개한다.

승인 결정은 여기서 기록한다 (도구 기록 미들웨어는 HITL 바깥이라 edit·reject를 제대로 못 본다).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from langgraph.types import Command
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .. import budget, judge
from ..config import Settings
from ..schemas import ExploreOutput, ValidateOutput
from . import prompts
from .build import OUTPUT, PINNED_SKILLS, Infra, build_agent
from .context import Ctx, Task
from .middleware import UsageCallback

ACTION_OF = {"카드": "card", "침묵": "silent", "보류": "held"}
MAX_AUTO_REJECTS = 2          # 서버 검증 실패로 자동 거절하는 횟수 (한 실행)
DECISION_STATUS = {"approve": "approved", "edit": "edited", "reject": "rejected"}


def _q(inf: Infra, sql: str, args: tuple = ()) -> list[tuple]:
    with inf.app_pool.connection() as c:
        cur = c.execute(sql, args)
        return cur.fetchall() if cur.description else []


def _jsonable(v: Any) -> Any:
    if hasattr(v, "model_dump"):
        return v.model_dump()
    return json.loads(json.dumps(v, ensure_ascii=False, default=str))


class Runner:
    def __init__(self, settings: Settings, inf: Infra):
        self.s = settings
        self.inf = inf
        self.model = settings["agent"]["model"]
        self.user_id = settings["agent"]["user_id"]
        self._graphs: dict[str, Any] = {}

    def graph(self, task: Task):
        if task not in self._graphs:
            self._graphs[task] = build_agent(self.s, task, self.inf)
        return self._graphs[task]

    # ── 예산 ──
    def _require_budget(self, task: Task) -> None:
        with self.inf.app_pool.connection() as c:
            budget.require(c, self.s["llm"]["weekly_budget_usd"], self.s["agent"]["estimate_usd"][task],
                           f"에이전트 {task}")

    # ── 시작 ──
    def start_explore(self, company_id: int) -> int:
        self._require_budget("explore")
        name = _q(self.inf, "SELECT display_name FROM companies WHERE id = %s", (company_id,))
        if not name:
            raise ValueError(f"company_id {company_id} 없음")
        event_id = _q(self.inf, "INSERT INTO events (kind, company_id, status) VALUES ('explore', %s, 'running') "
                                "RETURNING id", (company_id,))[0][0]
        thread_id = f"explore-{event_id}"
        run_id = _q(self.inf, "INSERT INTO agent_runs (event_id, data) VALUES (%s, %s) RETURNING id",
                    (event_id, Jsonb({"thread_id": thread_id, "task": "explore"})))[0][0]
        msg = prompts.TASK_MESSAGE["explore"].format(event_id=event_id, company_id=company_id, name=name[0][0])
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["explore"]}
        self._invoke("explore", inp, event_id, run_id, thread_id)
        return run_id

    def start_validate(self, idea_id: int) -> int:
        self._require_budget("validate")
        row = _q(self.inf, "SELECT data->>'title' FROM ideas WHERE id = %s AND active", (idea_id,))
        if not row:
            raise ValueError(f"idea_id {idea_id} 없음")
        event_id = _q(self.inf, "INSERT INTO events (kind, idea_id, status) VALUES ('validate', %s, 'running') "
                                "RETURNING id", (idea_id,))[0][0]
        thread_id = f"validate-{event_id}"
        run_id = _q(self.inf, "INSERT INTO agent_runs (event_id, data) VALUES (%s, %s) RETURNING id",
                    (event_id, Jsonb({"thread_id": thread_id, "task": "validate"})))[0][0]
        msg = prompts.TASK_MESSAGE["validate"].format(event_id=event_id, idea_id=idea_id, title=row[0][0])
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["validate"]}
        self._invoke("validate", inp, event_id, run_id, thread_id)
        return run_id

    # ── 실행 한 번 + 정리 ──
    def _invoke(self, task: Task, inp: Any, event_id: int, run_id: int, thread_id: str, auto_rejects: int = 0):
        ctx = Ctx(user_id=self.user_id, task=task, event_id=event_id, run_id=run_id)
        trace_id = uuid.uuid4()
        cb = UsageCallback(self.model)
        cfg = {"configurable": {"thread_id": thread_id}, "run_id": trace_id, "callbacks": [cb],
               "tags": [task], "metadata": {"event_id": event_id, "run_id": run_id}}
        try:
            out = self.graph(task).invoke(inp, cfg, context=ctx, version="v2")
        except Exception as e:
            self._record_usage(run_id, cb, trace_id)
            self._finish(run_id, event_id, "error", {"error": repr(e)[:1000]}, failed=True)
            raise
        self._record_usage(run_id, cb, trace_id)
        self._settle(task, out, event_id, run_id, thread_id, auto_rejects)

    def _record_usage(self, run_id: int, cb: UsageCallback, trace_id: uuid.UUID) -> None:
        cost = budget.cost_usd(cb.usage, self.s["pricing"])
        _q(self.inf,
           """UPDATE agent_runs SET cost_usd = cost_usd + %s, trace_id = coalesce(trace_id, %s),
                  data = data || jsonb_build_object(
                      'trace_ids', coalesce(data->'trace_ids', '[]'::jsonb) || to_jsonb(%s::text),
                      'invocations', coalesce(data->'invocations', '[]'::jsonb) || %s::jsonb)
              WHERE id = %s""",
           (cost, str(trace_id), str(trace_id),
            Jsonb([{"trace_id": str(trace_id), "model_calls": cb.calls, "cost_usd": round(cost, 4),
                    **cb.usage.as_dict()}]), run_id))

    def _settle(self, task: Task, out, event_id: int, run_id: int, thread_id: str, auto_rejects: int) -> None:
        if out.interrupts:
            self._on_interrupt(task, out.interrupts[0], event_id, run_id, thread_id, auto_rejects)
            return
        self._on_final(task, out.value, event_id, run_id)

    # ── interrupt: 승인 도구·파일 권한 ──
    def _on_interrupt(self, task: Task, intr, event_id: int, run_id: int, thread_id: str, auto_rejects: int):
        company_id, idea_id = _q(self.inf, "SELECT company_id, idea_id FROM events WHERE id = %s", (event_id,))[0]
        requests = intr.value["action_requests"]
        pending: list[dict] = []
        any_human = False
        for idx, req in enumerate(requests):
            name, args = req["name"], req["args"]
            entry: dict[str, Any] = {"index": idx, "tool": name, "args": _jsonable(args),
                                     "interrupt_id": intr.id}
            if name == "propose_idea":
                entry["kind"] = "idea"
                try:
                    card = ExploreOutput.model_validate(args.get("card"))
                    with self.inf.app_pool.connection() as c:
                        res = judge.judge_explore(c, card, company_id, exclude_run_id=run_id)
                except ValidationError as e:
                    res = judge.JudgeResult()
                    res.fail(f"카드 형식 오류: {e.errors()[:3]}")
                entry["judge"] = {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                                  "update_of": res.update_of}
                if not res.passed and auto_rejects < MAX_AUTO_REJECTS:
                    entry["auto_decision"] = {"type": "reject", "message": res.summary()}
                elif not res.passed:
                    entry["auto_decision"] = {"type": "reject", "message": res.summary()
                                              + " — 다시 제안하지 말고 최종 출력을 보류로 내라."}
            elif name == "save_memo":
                entry["kind"] = "memo"
                try:
                    memo = ValidateOutput.model_validate(args.get("memo"))
                    with self.inf.app_pool.connection() as c:
                        res = judge.judge_validate(c, memo, run_id)
                    if args.get("idea_id") != idea_id:
                        res.fail(f"이 검증의 아이디어는 idea_id={idea_id}다 ({args.get('idea_id')}가 아님)")
                except ValidationError as e:
                    res = judge.JudgeResult()
                    res.fail(f"메모 형식 오류: {e.errors()[:3]}")
                entry["judge"] = {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                                  "web_evidence": res.web_evidence}
                if not res.passed:
                    tail = "" if auto_rejects < MAX_AUTO_REJECTS else \
                        " — 다시 제안하지 말고, 고칠 수 없는 근거를 뺀 메모를 최종 출력으로 내라."
                    entry["auto_decision"] = {"type": "reject", "message": res.summary() + tail}
            elif name in ("write_file", "edit_file"):
                entry["kind"] = "memory"
            else:
                entry["kind"] = "memory"
                entry["auto_decision"] = {"type": "reject", "message": f"{name}은(는) 이 작업에서 승인하지 않는다."}
            any_human = any_human or "auto_decision" not in entry
            pending.append(entry)

        for e in pending:
            status = "rejected" if "auto_decision" in e else "proposed"
            _q(self.inf,
               "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
               "VALUES (%s, %s, %s, %s, CASE WHEN %s = 'rejected' THEN now() END, %s)",
               (run_id, e["kind"], thread_id, status, status, Jsonb(e)))

        if any_human:
            if any(e["kind"] in ("idea", "memo") and "auto_decision" not in e for e in pending):
                _q(self.inf, "UPDATE agent_runs SET action = 'proposal' WHERE id = %s", (run_id,))
            _q(self.inf, "UPDATE events SET status = 'done' WHERE id = %s", (event_id,))
            return
        decisions = [e["auto_decision"] for e in pending]
        self._resume(task, event_id, run_id, thread_id, decisions, auto_rejects + 1)

    def _resume(self, task: Task, event_id: int, run_id: int, thread_id: str, decisions: list[dict],
                auto_rejects: int = 0) -> None:
        self._invoke(task, Command(resume={"decisions": decisions}), event_id, run_id, thread_id, auto_rejects)

    # ── 최종 출력 ──
    def _on_final(self, task: Task, value: dict, event_id: int, run_id: int) -> None:
        out = value.get("structured_response")
        if out is None:
            self._finish(run_id, event_id, "error",
                         {"error": "구조화 출력 없음 (호출 상한 또는 중단). 확인 불가로 남긴다"}, failed=True)
            return
        if not isinstance(out, OUTPUT[task]):
            out = OUTPUT[task].model_validate(out)
        company_id = _q(self.inf, "SELECT company_id FROM events WHERE id = %s", (event_id,))[0][0]
        # 사용자에게 보인 제안(서버가 자동 거절하지 않은 것)이 있었는가
        had_proposal = bool(_q(self.inf, "SELECT 1 FROM agent_actions WHERE run_id = %s AND kind IN ('idea', 'memo') "
                                         "AND data->>'auto_decision' IS NULL", (run_id,)))
        with self.inf.app_pool.connection() as c:
            if task == "explore":
                res = judge.judge_explore(c, out, company_id, exclude_run_id=run_id)
                action = "card" if had_proposal else ACTION_OF[out.action]
            else:
                res = judge.judge_validate(c, out, run_id)
                action = "memo"
        if not res.passed and not had_proposal:
            action = "judge_failed"
        verdict = getattr(out, "verdict", None)
        _q(self.inf, "UPDATE agent_runs SET verdict = %s WHERE id = %s", (verdict, run_id))
        self._finish(run_id, event_id, action, {
            "output": out.model_dump(),
            "judge": {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                      "update_of": res.update_of, "web_evidence": res.web_evidence},
        })

    def _finish(self, run_id: int, event_id: int, action: str, data: dict, failed: bool = False) -> None:
        _q(self.inf, "UPDATE agent_runs SET action = %s, ended_at = now(), data = data || %s WHERE id = %s",
           (action, Jsonb(_jsonable(data)), run_id))
        _q(self.inf, "UPDATE events SET status = %s WHERE id = %s", ("failed" if failed else "done", event_id))

    # ── 사용자 결정 ──
    def decide(self, action_id: int, decision: dict) -> None:
        """decision: {"type": "approve"} | {"type": "edit", "args": {...}} | {"type": "reject", "message": "..."}"""
        row = _q(self.inf, "SELECT a.run_id, a.thread_id, a.status, a.data, r.event_id, e.kind "
                           "FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id "
                           "JOIN events e ON e.id = r.event_id WHERE a.id = %s", (action_id,))
        if not row:
            raise ValueError(f"agent_action {action_id} 없음")
        run_id, thread_id, status, data, event_id, task = row[0]
        if status != "proposed":
            raise ValueError(f"이미 결정됨: {status}")
        kind = decision["type"]
        if kind not in DECISION_STATUS:
            raise ValueError(f"결정은 approve/edit/reject: {kind}")
        if kind == "edit":
            final = {"type": "edit", "edited_action": {"name": data["tool"], "args": decision["args"]}}
        elif kind == "reject":
            final = {"type": "reject", "message": decision.get("message") or "사용자가 거절함"}
        else:
            final = {"type": "approve"}
        _q(self.inf, "UPDATE agent_actions SET status = %s, decided_at = now(), "
                     "data = data || jsonb_build_object('decision', %s::jsonb) WHERE id = %s",
           (DECISION_STATUS[kind], Jsonb(final), action_id))

        group = _q(self.inf, "SELECT status, data FROM agent_actions WHERE run_id = %s AND "
                             "data->>'interrupt_id' = %s ORDER BY (data->>'index')::int",
                   (run_id, data["interrupt_id"]))
        if any(st == "proposed" for st, _ in group):
            return   # 같은 interrupt의 다른 결정을 기다린다
        decisions = [d.get("auto_decision") or d["decision"] for _, d in group]
        self._require_budget(task)
        _q(self.inf, "UPDATE events SET status = 'running' WHERE id = %s", (event_id,))
        self._resume(task, event_id, run_id, thread_id, decisions)
