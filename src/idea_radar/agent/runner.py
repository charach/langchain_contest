"""에이전트 실행과 승인 재개 (서버 쪽).

- start_explore / start_validate(기술 가능성 조사) / start_techcheck(회사 기술 조사): 예산 확인 → 이벤트·실행 기록 → invoke → settle.
- settle: interrupt가 오면 승인 도구 인자를 judge로 검사한다.
  실패한 제안은 서버가 사유를 담아 reject로 바로 재개한다 (고쳐서 다시 제안하게 한다).
  통과한 제안·취향 메모 쓰기는 agent_actions에 승인 대기로 남기고 멈춘다.
  끝나면 구조화 출력을 judge로 검사해 agent_runs에 남긴다.
- decide: 사용자의 결정을 기록하고, 같은 interrupt의 결정이 다 모이면 재개한다.

승인 결정은 여기서 기록한다 (도구 기록 미들웨어는 HITL 바깥이라 edit·reject를 제대로 못 본다).
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from langgraph.types import Command
from psycopg.types.json import Jsonb

from .. import budget, judge, ledger
from ..config import Settings
from . import prompts
from .build import OUTPUT, PINNED_SKILLS, Infra, build_agent, feasibility_flags
from .tools import apply_memo, apply_techcheck
from .context import Ctx, Task
from .middleware import UNTRUSTED_HEAD, UNTRUSTED_TAIL, UsageCallback

log = logging.getLogger(__name__)

ACTION_OF = {"카드": "card", "침묵": "silent", "보류": "held", "제안": "proposal"}
# 승인 도구 제안 종류. card = propose_card (2026-12-13 저녁, 예전 propose_idea는 'idea'). memo는 예전 save_memo 기록.
# memo_patch(감시 에이전트의 메모 변경)는 2026-12-13에 지웠다. techcheck는 interrupt가 아니다
PROPOSAL_KINDS = ("card", "memo")
MAX_AUTO_REJECTS = 2          # 서버 검증 실패로 자동 거절하는 횟수 (한 실행)
# 자동 거절이 상한에 닿았을 때 덧붙이는 지시 (제안 종류별)
LAST_REJECT_TAIL = {
    "card": " — 다시 제안하지 말고 최종 출력을 보류로 내라.",
    "memory": " — 메모는 고치지 말고 하던 작업을 끝내라.",
}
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
        self.brief_client: Any = None   # Messages API 1회 호출(지시서·감시 검색어·감시 거르기)의 클라이언트. 테스트가 가짜를 넣는다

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
    def _event(self, kind: str, event_id: int | None, company_id=None, idea_id=None) -> int:
        if event_id is not None:
            _q(self.inf, "UPDATE events SET status = 'running' WHERE id = %s", (event_id,))
            return event_id
        return _q(self.inf, "INSERT INTO events (kind, company_id, idea_id, status) VALUES (%s, %s, %s, 'running') "
                            "RETURNING id", (kind, company_id, idea_id))[0][0]

    def _new_run(self, task: Task, event_id: int, extra: dict | None = None) -> tuple[int, str]:
        """실행 기록을 만들고 그 실행만의 thread를 정한다. 같은 이벤트를 다시 돌려도(재시도) 실패한 대화에 이어 붙지 않는다."""
        run_id = _q(self.inf, "INSERT INTO agent_runs (event_id, data) VALUES (%s, %s) RETURNING id",
                    (event_id, Jsonb({"task": task, **(extra or {})})))[0][0]
        thread_id = f"{task}-{event_id}-{run_id}"
        _q(self.inf, "UPDATE agent_runs SET data = data || jsonb_build_object('thread_id', %s::text) WHERE id = %s",
           (thread_id, run_id))
        return run_id, thread_id

    def start_explore(self, company_id: int, event_id: int | None = None, forced_from: int | None = None) -> int:
        """forced_from: 사용자가 [카드로 강제]로 다시 돌린 원래 실행 id. 과제 문장에 "카드로 내라"를 붙인다."""
        self._require_budget("explore")
        name = _q(self.inf, "SELECT display_name FROM companies WHERE id = %s", (company_id,))
        if not name:
            raise ValueError(f"company_id {company_id} 없음")
        event_id = self._event("explore", event_id, company_id=company_id)
        run_id, thread_id = self._new_run("explore", event_id, {"forced_from": forced_from} if forced_from else {})
        msg = prompts.TASK_MESSAGE["explore"].format(event_id=event_id, company_id=company_id, name=name[0][0])
        if forced_from:
            msg += prompts.FORCE_CARD
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["explore"]}
        self._invoke("explore", inp, event_id, run_id, thread_id)
        return run_id

    def start_validate(self, idea_id: int, event_id: int | None = None) -> int:
        self._require_budget("validate")
        row = _q(self.inf, "SELECT data->>'title' FROM ideas WHERE id = %s AND active", (idea_id,))
        if not row:
            raise ValueError(f"idea_id {idea_id} 없음 (또는 보관·폐지한 아이디어)")
        event_id = self._event("validate", event_id, idea_id=idea_id)
        run_id, thread_id = self._new_run("validate", event_id)
        msg = prompts.TASK_MESSAGE["validate"].format(event_id=event_id, idea_id=idea_id, title=row[0][0],
                                                      web_searches=self.s["agent"]["web_search_total"])
        if not self.s.secret("KIPRIS_SERVICE_KEY"):
            msg += prompts.NO_PATENT_TOOLS
        flags = feasibility_flags(self.s)
        msg += (prompts.TODO_NOTE if flags["todo"] else "") + (prompts.NOTES_NOTE if flags["notes"] else "") \
            + (prompts.RED_TEAM_NOTE if flags["red_team"] else "")
        _q(self.inf, "UPDATE agent_runs SET data = data || jsonb_build_object('feasibility_flags', %s::jsonb) WHERE id = %s",
           (Jsonb(flags), run_id))
        msg += self._validate_context(idea_id)
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["validate"]}
        self._invoke("validate", inp, event_id, run_id, thread_id)
        return run_id

    def start_techcheck(self, company_id: int, event_id: int | None = None) -> int:
        """회사 기술 조사 (DESIGN §2 ③-1): 카드가 된 회사가 내세운 핵심 기술이 지금 수준으로 가능한가."""
        self._require_budget("techcheck")
        name = _q(self.inf, "SELECT display_name FROM companies WHERE id = %s", (company_id,))
        if not name:
            raise ValueError(f"company_id {company_id} 없음")
        from .. import events
        with self.inf.app_pool.connection() as c:
            if not events.has_kept_article(c, company_id):   # 주장 인용할 기사가 없다 (2026-12-14). 회차는 그 전에 취소한다
                raise ValueError(f"company_id {company_id}: 남은 기사(판정 통과 언급)가 없어 회사 기술 조사를 하지 않는다")
        event_id = self._event("techcheck", event_id, company_id=company_id)
        run_id, thread_id = self._new_run("techcheck", event_id)
        tc = self.s["agent"].get("techcheck") or {}
        msg = prompts.TASK_MESSAGE["techcheck"].format(
            event_id=event_id, company_id=company_id, name=name[0][0],
            web_searches=int(tc.get("web_search_total", self.s["agent"]["web_search_total"])))
        if not self.s.secret("KIPRIS_SERVICE_KEY"):
            msg += prompts.TECHCHECK_NO_PATENT
        msg += self._techcheck_context(company_id)
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["techcheck"]}
        self._invoke("techcheck", inp, event_id, run_id, thread_id)
        return run_id

    def _techcheck_context(self, company_id: int) -> str:
        """회사 기술 조사가 늘 처음에 읽는 그 회사의 get_company 결과를 첫 메시지에 넣는다 (기술 조사와 같은 토큰 절약)."""
        with self.inf.app_pool.connection() as c:
            company = ledger.get_company(c, company_id)
        dump = json.dumps(company, ensure_ascii=False, default=str)
        return (prompts.TECHCHECK_CONTEXT_HEAD + f"\n[get_company {company_id}]\n" + UNTRUSTED_HEAD + dump
                + UNTRUSTED_TAIL)

    def _validate_context(self, idea_id: int) -> str:
        """조사가 늘 처음에 읽는 것(아이디어, 프로필, 출처 카드의 회사)을 첫 메시지에 넣는다 (2026-12-12).
        모델 호출 1번(읽기만 하는 차례)과 그 결과를 다시 보내는 토큰을 아낀다. 기사가 섞인 것은 원문 격리 표시로 감싼다."""
        with self.inf.app_pool.connection() as c:
            idea = ledger.get_idea(c, idea_id)
            profile = ledger.get_my_profile(c)
            src = (idea.get("from_card") or {}).get("company_id")
            company = ledger.get_company(c, src) if src else None
        dump = lambda v: json.dumps(v, ensure_ascii=False, default=str)   # noqa: E731
        parts = [prompts.VALIDATE_CONTEXT_HEAD, "\n[get_my_profile]\n" + dump(profile),
                 "\n[get_idea]\n" + UNTRUSTED_HEAD + dump(idea) + UNTRUSTED_TAIL]
        if company:
            parts.append(f"\n[get_company {src}] (출처 카드의 회사)\n" + UNTRUSTED_HEAD + dump(company) + UNTRUSTED_TAIL)
        return "".join(parts)

    # ── 실행 한 번 + 정리 ──
    def _invoke(self, task: Task, inp: Any, event_id: int, run_id: int, thread_id: str, auto_rejects: int = 0):
        ctx = Ctx(user_id=self.user_id, task=task, event_id=event_id, run_id=run_id)
        trace_id = uuid.uuid4()
        cb = UsageCallback(self.model)
        cfg = {"configurable": {"thread_id": thread_id}, "run_id": trace_id, "callbacks": [cb],
               # metadata에 "run_id" 키를 쓰지 않는다: LangGraph가 그 값을 실행 id로 보고, 끝난 thread에 같은 값으로
               # 새 입력을 넣으면 입력을 버린다 (검증 메모 재시도가 모델을 부르지 않았다, 2026-12-12 확인)
               "tags": [task], "metadata": {"event_id": event_id, "agent_run_id": run_id}}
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
        self._on_final(task, out.value, event_id, run_id, thread_id, auto_rejects)

    # ── interrupt: 승인 도구·파일 권한 ──
    def _on_interrupt(self, task: Task, intr, event_id: int, run_id: int, thread_id: str, auto_rejects: int):
        company_id, idea_id = _q(self.inf, "SELECT company_id, idea_id FROM events WHERE id = %s", (event_id,))[0]
        requests = intr.value["action_requests"]
        pending: list[dict] = []
        any_human = False
        auto_approve = self.s["agent"].get("auto_approve", True)
        for idx, req in enumerate(requests):
            name, args = req["name"], req["args"]
            entry: dict[str, Any] = {"index": idx, "tool": name, "args": _jsonable(args),
                                     "interrupt_id": intr.id}
            with self.inf.app_pool.connection() as c:
                kind, res = judge.judge_proposal(c, name, args, company_id=company_id, idea_id=idea_id,
                                                 run_id=run_id)
            entry["kind"] = kind
            entry["judge"] = {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                              "update_of": res.update_of, "web_evidence": res.web_evidence}
            if not res.passed:
                tail = "" if auto_rejects < MAX_AUTO_REJECTS else LAST_REJECT_TAIL.get(kind, "")
                entry["auto_decision"] = {"type": "reject", "message": res.summary() + tail}
            if "auto_decision" not in entry and auto_approve:
                # 서버 검사를 통과한 제안은 사람 대신 승인한다 (DESIGN §2 공통 규칙, 2026-12-11)
                entry["auto_decision"] = {"type": "approve"}
                entry["auto_approved"] = True
            any_human = any_human or "auto_decision" not in entry
            pending.append(entry)

        for e in pending:
            auto = e.get("auto_decision")
            status = "proposed" if auto is None else ("approved" if auto["type"] == "approve" else "rejected")
            _q(self.inf, "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                         "VALUES (%s, %s, %s, %s, CASE WHEN %s <> 'proposed' THEN now() END, %s)",
               (run_id, e["kind"], thread_id, status, status, Jsonb(e)))

        if any_human:
            if any(e["kind"] in PROPOSAL_KINDS and "auto_decision" not in e for e in pending):
                _q(self.inf, "UPDATE agent_runs SET action = 'proposal' WHERE id = %s", (run_id,))
            _q(self.inf, "UPDATE events SET status = 'done' WHERE id = %s", (event_id,))
            return
        if any(e.get("auto_approved") and e["kind"] in PROPOSAL_KINDS for e in pending):
            _q(self.inf, "UPDATE agent_runs SET action = 'proposal' WHERE id = %s", (run_id,))
        decisions = [e["auto_decision"] for e in pending]
        rejected = any(d["type"] == "reject" for d in decisions)
        self._resume(task, event_id, run_id, thread_id, decisions, auto_rejects + (1 if rejected else 0))

    def _resume(self, task: Task, event_id: int, run_id: int, thread_id: str, decisions: list[dict],
                auto_rejects: int = 0) -> None:
        self._invoke(task, Command(resume={"decisions": decisions}), event_id, run_id, thread_id, auto_rejects)

    # ── 최종 출력 ──
    def _on_final(self, task: Task, value: dict, event_id: int, run_id: int, thread_id: str = "",
                  auto_rejects: int = 0) -> None:
        out = value.get("structured_response")
        if out is None:
            self._finish(run_id, event_id, "error",
                         {"error": "구조화 출력 없음 (호출 상한 또는 중단). 확인 불가로 남긴다"}, failed=True)
            return
        if not isinstance(out, OUTPUT[task]):
            out = OUTPUT[task].model_validate(out)
        company_id, idea_id = _q(self.inf, "SELECT company_id, idea_id FROM events WHERE id = %s", (event_id,))[0]
        if task == "validate":
            self._on_memo(out, event_id, run_id, thread_id, auto_rejects, idea_id)
            return
        if task == "techcheck":
            self._on_techcheck(out, event_id, run_id, thread_id, auto_rejects, company_id)
            return
        # 서버가 자동 거절하지 않은 카드 제안(자동 승인 포함)이 있었는가
        had_proposal = bool(_q(self.inf, "SELECT 1 FROM agent_actions WHERE run_id = %s AND kind = 'card' "
                                         "AND (data->>'auto_decision' IS NULL OR data->'auto_decision'->>'type' = 'approve')", (run_id,)))
        with self.inf.app_pool.connection() as c:
            res = judge.judge_explore(c, out, company_id, exclude_run_id=run_id, run_id=run_id)
            judge.check_card_final(res, out, had_proposal)
        # 결과는 최종 출력을 따른다 (제안이 승인됐어도 최종이 침묵이면 침묵)
        action = ACTION_OF[out.action]
        if not res.passed and not had_proposal:
            action = "judge_failed"
        self._finish(run_id, event_id, action, {
            "output": out.model_dump(),
            "judge": {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                      "update_of": res.update_of, "web_evidence": res.web_evidence},
        })
        if action == "card" and (self.s["agent"].get("techcheck") or {}).get("on_card", True):
            # 모든 카드에 회사 기술 조사 (DESIGN §2 ③-1). 회사당 한 번이고, 회차의 에이전트 이벤트 단계가 돌린다
            from .. import events
            with self.inf.app_pool.connection() as c:
                events.queue_techcheck(c, company_id)

    def _on_techcheck(self, out, event_id: int, run_id: int, thread_id: str, auto_rejects: int,
                      company_id: int) -> None:
        """회사 기술 조사의 최종 출력 (DESIGN §2 ③-1). 기술 메모(_on_memo)와 같은 관문: judge 통과면 자동 승인해 저장
        (사람 승인 모드면 승인 대기), 실패면 같은 thread에 사유를 보내 고치게 한다 (최대 MAX_AUTO_REJECTS회).
        건너뜀은 저장하되 실행 결과는 침묵(silent)이다."""
        with self.inf.app_pool.connection() as c:
            res = judge.judge_techcheck(c, out, company_id, run_id)
        judged = {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                  "update_of": None, "web_evidence": res.web_evidence}
        entry: dict[str, Any] = {"index": 0, "tool": "save_techcheck", "kind": "techcheck", "judge": judged,
                                 "args": {"company_id": company_id, "techcheck": out.model_dump()}}
        auto_approve = self.s["agent"].get("auto_approve", True)
        if not res.passed:
            entry["auto_decision"] = {"type": "reject", "message": res.summary()}
            _q(self.inf, "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                         "VALUES (%s, 'techcheck', %s, 'rejected', now(), %s)", (run_id, thread_id, Jsonb(entry)))
            if auto_rejects < MAX_AUTO_REJECTS:
                msg = ("서버 검증 실패로 저장하지 않았다: " + res.summary() +
                       "\n지적된 부분만 도구 결과에서 다시 확인해 고친 결과를 최종 출력으로 다시 내라. "
                       "주장 인용은 이 회사 기사 원문에서 글자 그대로, 고칠 수 없는 근거는 뺀다 "
                       "(근거가 남지 않으면 판정은 판단 불가).")
                self._invoke("techcheck", {"messages": [{"role": "user", "content": msg}]},
                             event_id, run_id, thread_id, auto_rejects + 1)
                return
            action = "judge_failed"
        else:
            if auto_approve:
                entry |= {"auto_decision": {"type": "approve"}, "auto_approved": True}
            status = "approved" if auto_approve else "proposed"
            _q(self.inf, "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                         "VALUES (%s, 'techcheck', %s, %s, CASE WHEN %s = 'approved' THEN now() END, %s)",
               (run_id, thread_id, status, status, Jsonb(entry)))
            if auto_approve:
                with self.inf.app_pool.connection() as c:
                    apply_techcheck(c, company_id, out.model_dump(), run_id)
            action = ("silent" if out.verdict == judge.TECH_SKIP else "memo") if auto_approve else "proposal"
        _q(self.inf, "UPDATE agent_runs SET verdict = %s WHERE id = %s", (out.verdict, run_id))
        self._finish(run_id, event_id, action, {"output": out.model_dump(), "judge": judged})

    def _decide_techcheck(self, action_id: int, run_id: int, data: dict, decision: dict) -> None:
        """사람 승인 모드의 회사 기술 조사 결정. 재개할 에이전트가 없다 (결과가 이미 최종 출력이다)."""
        kind = decision["type"]
        args = decision["args"] if kind == "edit" else data["args"]
        company_id = int(data["args"]["company_id"])
        if kind != "reject":
            out = OUTPUT["techcheck"].model_validate(args["techcheck"])
            with self.inf.app_pool.connection() as c:
                res = judge.judge_techcheck(c, out, company_id, run_id)
                if not res.passed:
                    raise ValueError("고친 회사 기술 조사가 서버 검사를 통과하지 못함: " + res.summary())
                apply_techcheck(c, company_id, out.model_dump(), run_id)
        final = {"type": kind, **({"message": decision.get("message") or "사용자가 거절함"} if kind == "reject" else {}),
                 **({"edited_action": {"name": "save_techcheck", "args": args}} if kind == "edit" else {})}
        _q(self.inf, "UPDATE agent_actions SET status = %s, decided_at = now(), "
                     "data = data || jsonb_build_object('decision', %s::jsonb) WHERE id = %s",
           (DECISION_STATUS[kind], Jsonb(final), action_id))
        if kind != "reject":
            skipped = (args.get("techcheck") or {}).get("verdict") == judge.TECH_SKIP
            _q(self.inf, "UPDATE agent_runs SET action = %s WHERE id = %s", ("silent" if skipped else "memo", run_id))

    def _on_memo(self, out, event_id: int, run_id: int, thread_id: str, auto_rejects: int, idea_id: int) -> None:
        """기술 가능성 메모 = 조사의 최종 출력 (2026-12-12: save_memo 승인 도구를 없앴다, 2026-12-13: 기술 메모로 바꿈).
        승인 관문은 그대로다: 서버가 judge로 검사해 통과하면 자동 승인해 저장하고(사람 승인 모드면 승인 대기),
        실패하면 같은 thread에 사유를 보내 고치게 한다 (최대 MAX_AUTO_REJECTS회).
        건너뜀(기술 미지수 없음)도 메모로 저장하되 실행 결과는 침묵(silent)으로 남긴다."""
        with self.inf.app_pool.connection() as c:
            res = judge.judge_feasibility(c, out, run_id, patents=self._patents())
        judged = {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                  "update_of": res.update_of, "web_evidence": res.web_evidence}
        entry: dict[str, Any] = {"index": 0, "tool": "save_memo", "kind": "memo", "judge": judged,
                                 "args": {"idea_id": idea_id, "memo": out.model_dump()}}
        auto_approve = self.s["agent"].get("auto_approve", True)
        if not res.passed:
            last = auto_rejects >= MAX_AUTO_REJECTS
            entry["auto_decision"] = {"type": "reject", "message": res.summary()}
            _q(self.inf, "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                         "VALUES (%s, 'memo', %s, 'rejected', now(), %s)", (run_id, thread_id, Jsonb(entry)))
            if not last:
                msg = ("서버 검증 실패로 메모를 저장하지 않았다: " + res.summary() +
                       "\n지적된 부분만 도구 결과에서 다시 확인해 고친 메모를 최종 출력으로 다시 내라. "
                       "고칠 수 없는 근거는 빼고 그 가설을 모름으로, 확인 못 한 링크는 비운다.")
                self._invoke("validate", {"messages": [{"role": "user", "content": msg}]},
                             event_id, run_id, thread_id, auto_rejects + 1)
                return
            action = "judge_failed"
        else:
            if auto_approve:
                entry |= {"auto_decision": {"type": "approve"}, "auto_approved": True}
            status = "approved" if auto_approve else "proposed"
            _q(self.inf, "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                         "VALUES (%s, 'memo', %s, %s, CASE WHEN %s = 'approved' THEN now() END, %s)",
               (run_id, thread_id, status, status, Jsonb(entry)))
            if auto_approve:
                with self.inf.app_pool.connection() as c:
                    apply_memo(c, idea_id, out.model_dump(), run_id)
                self._after_memo(idea_id)
            action = ("silent" if out.action == "건너뜀" else "memo") if auto_approve else "proposal"
        _q(self.inf, "UPDATE agent_runs SET verdict = %s WHERE id = %s", (judge.memo_verdict(out.model_dump()), run_id))
        self._finish(run_id, event_id, action, {"output": out.model_dump(), "judge": judged})

    def _patents(self) -> bool:
        return bool(self.s.secret("KIPRIS_SERVICE_KEY"))

    def _decide_memo(self, action_id: int, run_id: int, data: dict, decision: dict) -> None:
        """사람 승인 모드의 기술 메모 결정. 재개할 에이전트가 없다 (메모가 이미 최종 출력이다)."""
        kind = decision["type"]
        args = decision["args"] if kind == "edit" else data["args"]
        if kind != "reject":
            memo = OUTPUT["validate"].model_validate(args["memo"])
            with self.inf.app_pool.connection() as c:
                res = judge.judge_feasibility(c, memo, run_id, patents=self._patents())
                if not res.passed:
                    raise ValueError("고친 메모가 서버 검사를 통과하지 못함: " + res.summary())
                apply_memo(c, int(data["args"]["idea_id"]), memo.model_dump(), run_id)
            self._after_memo(int(data["args"]["idea_id"]))
        final = {"type": kind, **({"message": decision.get("message") or "사용자가 거절함"} if kind == "reject" else {}),
                 **({"edited_action": {"name": "save_memo", "args": args}} if kind == "edit" else {})}
        _q(self.inf, "UPDATE agent_actions SET status = %s, decided_at = now(), "
                     "data = data || jsonb_build_object('decision', %s::jsonb) WHERE id = %s",
           (DECISION_STATUS[kind], Jsonb(final), action_id))
        if kind != "reject":   # 거절이면 실행 결과는 제안(proposal)으로 남고, 거절은 agent_actions에 남는다
            skipped = (args.get("memo") or {}).get("action") == "건너뜀"
            _q(self.inf, "UPDATE agent_runs SET action = %s WHERE id = %s", ("silent" if skipped else "memo", run_id))

    def _after_memo(self, idea_id: int) -> None:
        """메모가 저장되면 Claude 작업 지시서(brief.py, Sonnet 1회)를 쓰고, 감시 검색어(watchterms.py, Haiku 1회)가
        없거나 아이디어 본문이 바뀌었으면 쓴다. 실패해도 조사는 성공으로 둔다 (*_error가 남고, 회차의 run_due가 다시 채운다)."""
        from .. import brief, watchterms
        for name, mod in (("감시 검색어", watchterms), ("지시서", brief)):
            try:
                with self.inf.app_pool.connection() as c:
                    if mod is watchterms and not watchterms.is_due(c, idea_id):
                        continue
                    mod.write(c, self.s, idea_id, self.brief_client)
            except ValueError as e:      # 기간 등급이 3개월보다 김·메모 없음
                log.info("아이디어 %s %s 건너뜀: %s", idea_id, name, e)
            except Exception:  # noqa: BLE001
                log.exception("아이디어 %s %s 실패", idea_id, name)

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
        if data.get("tool") == "save_memo" and "interrupt_id" not in data:
            self._decide_memo(action_id, run_id, data, decision)
            return
        if data.get("tool") == "save_techcheck" and "interrupt_id" not in data:
            self._decide_techcheck(action_id, run_id, data, decision)
            return
        if kind == "edit":
            final = {"type": "edit", "edited_action": {"name": data["tool"], "args": decision["args"]}}
        elif kind == "reject":
            final = {"type": "reject", "message": decision.get("message") or "사용자가 거절함"}
        else:
            final = {"type": "approve"}
        others = _q(self.inf, "SELECT count(*) FROM agent_actions WHERE run_id = %s AND data->>'interrupt_id' = %s "
                              "AND status = 'proposed' AND id <> %s", (run_id, data["interrupt_id"], action_id))[0][0]
        if not others:
            # 이 결정으로 재개한다면 예산을 먼저 본다. 모자라면 결정을 적지 않아 나중에 다시 할 수 있다.
            self._require_budget(task)
        _q(self.inf, "UPDATE agent_actions SET status = %s, decided_at = now(), "
                     "data = data || jsonb_build_object('decision', %s::jsonb) WHERE id = %s",
           (DECISION_STATUS[kind], Jsonb(final), action_id))

        group = _q(self.inf, "SELECT status, data FROM agent_actions WHERE run_id = %s AND "
                             "data->>'interrupt_id' = %s ORDER BY (data->>'index')::int",
                   (run_id, data["interrupt_id"]))
        if any(st == "proposed" for st, _ in group):
            return   # 같은 interrupt의 다른 결정을 기다린다
        decisions = [d.get("auto_decision") or d["decision"] for _, d in group]
        _q(self.inf, "UPDATE events SET status = 'running' WHERE id = %s", (event_id,))
        self._resume(task, event_id, run_id, thread_id, decisions)
