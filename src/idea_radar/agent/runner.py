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
import logging
import uuid
from typing import Any

from langgraph.types import Command
from psycopg.types.json import Jsonb

from .. import budget, judge, ledger
from ..config import Settings
from . import prompts
from .build import OUTPUT, PINNED_SKILLS, Infra, build_agent
from .tools import apply_memo
from .context import Ctx, Task
from .middleware import UNTRUSTED_HEAD, UNTRUSTED_TAIL, UsageCallback

log = logging.getLogger(__name__)

ACTION_OF = {"카드": "card", "침묵": "silent", "보류": "held", "제안": "proposal"}
PROPOSAL_KINDS = ("idea", "memo", "memo_patch")
MAX_AUTO_REJECTS = 2          # 서버 검증 실패로 자동 거절하는 횟수 (한 실행)
# 자동 거절이 상한에 닿았을 때 덧붙이는 지시 (제안 종류별)
LAST_REJECT_TAIL = {
    "idea": " — 다시 제안하지 말고 최종 출력을 보류로 내라.",
    "memo_patch": " — 다시 제안하지 말고 침묵으로 끝내라.",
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
        self.brief_client: Any = None   # 메모 뒤 호출(지시서·감시 검색어)의 클라이언트. 테스트가 가짜를 넣는다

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
        row = _q(self.inf, "SELECT data->>'title' FROM ideas WHERE id = %s AND (active OR "
                           "(data->>'candidate' = 'true' AND data->>'rejected' IS NULL))", (idea_id,))
        if not row:
            raise ValueError(f"idea_id {idea_id} 없음 (또는 거절된 후보)")
        event_id = self._event("validate", event_id, idea_id=idea_id)
        run_id, thread_id = self._new_run("validate", event_id)
        msg = prompts.TASK_MESSAGE["validate"].format(event_id=event_id, idea_id=idea_id, title=row[0][0],
                                                      web_searches=self.s["agent"]["web_search_total"])
        if not self.s.secret("KIPRIS_SERVICE_KEY"):
            msg += prompts.NO_PATENT_TOOLS
        msg += self._validate_context(idea_id)
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["validate"]}
        self._invoke("validate", inp, event_id, run_id, thread_id)
        return run_id

    def _validate_context(self, idea_id: int) -> str:
        """검증이 늘 처음에 읽는 것(아이디어, 프로필, 출처 카드의 회사)을 첫 메시지에 넣는다 (2026-12-12).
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

    def start_watch(self, company_id: int, idea_id: int, event_id: int | None = None) -> int | None:
        """같은 회사×아이디어는 한 번만 본다 (events_watch_once). 이미 있으면 None."""
        self._require_budget("watch")
        comp = _q(self.inf, "SELECT display_name FROM companies WHERE id = %s", (company_id,))
        idea = _q(self.inf, "SELECT data->>'title' FROM ideas WHERE id = %s AND active", (idea_id,))
        if not comp or not idea:
            raise ValueError(f"company {company_id} 또는 idea {idea_id} 없음")
        if event_id is None:
            row = _q(self.inf, "INSERT INTO events (kind, company_id, idea_id, status) VALUES "
                               "('watch', %s, %s, 'running') ON CONFLICT DO NOTHING RETURNING id",
                     (company_id, idea_id))
            if not row:
                return None
            event_id = row[0][0]
        else:
            _q(self.inf, "UPDATE events SET status = 'running' WHERE id = %s", (event_id,))
        run_id, thread_id = self._new_run("watch", event_id)
        msg = prompts.TASK_MESSAGE["watch"].format(event_id=event_id, company_id=company_id, name=comp[0][0],
                                                   idea_id=idea_id, title=idea[0][0])
        inp = {"messages": [{"role": "user", "content": msg}], "pinned_skills": PINNED_SKILLS["watch"]}
        self._invoke("watch", inp, event_id, run_id, thread_id)
        return run_id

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
            action_id = _q(self.inf,
                           "INSERT INTO agent_actions (run_id, kind, thread_id, status, decided_at, data) "
                           "VALUES (%s, %s, %s, %s, CASE WHEN %s <> 'proposed' THEN now() END, %s) RETURNING id",
                           (run_id, e["kind"], thread_id, status, status, Jsonb(e)))[0][0]
            if e["kind"] == "idea" and status != "rejected":
                self._pre_validate(run_id, event_id, action_id, e["args"])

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

    def _pre_validate(self, run_id: int, event_id: int, action_id: int, args: dict) -> None:
        """카드가 후보 초안을 달고 나가면 승인을 기다리지 않고 검증 대기에 넣는다 (DESIGN §2 ③).
        후보는 비활성 아이디어(data.candidate)로 두고, 승인되면 propose_idea가 활성화한다.
        예산이 모자라면 run_pending이 멈추고 남겨 두므로, 남은 검증은 다음 회차(또는 승인 뒤)에 돈다."""
        if not self.s["agent"].get("pre_validate", True):
            return
        card = args.get("card") or {}
        draft = card.get("idea_draft")
        if not draft or card.get("card_kind") == "혁신":   # 혁신 카드는 참고용: 아이디어·검증 없음
            return
        idea_id = _q(self.inf, "INSERT INTO ideas (source, active, data) VALUES ('agent', false, %s) RETURNING id",
                     (Jsonb({**draft, "card_kind": card.get("card_kind"), "candidate": True, "from_run_id": run_id, "from_event_id": event_id,
                             "from_action_id": action_id}),))[0][0]
        _q(self.inf, "INSERT INTO events (kind, idea_id, data) VALUES ('validate', %s, %s)",
           (idea_id, Jsonb({"trigger": "pre_validate", "action_id": action_id})))

    def _on_idea_rejected(self, action_id: int) -> None:
        """후보를 거절하면 그 후보의 대기 중 검증을 취소한다 (이미 끝난 검증의 메모 제안은 따로 결정한다)."""
        rows = _q(self.inf, "UPDATE ideas SET data = data || '{\"rejected\": true}'::jsonb, updated_at = now() "
                            "WHERE NOT active AND (data->>'from_action_id')::bigint = %s RETURNING id", (action_id,))
        for (idea_id,) in rows:
            _q(self.inf, "UPDATE events SET status = 'done', data = data || '{\"cancelled\": \"후보 거절\"}'::jsonb "
                         "WHERE kind = 'validate' AND idea_id = %s AND status = 'pending'", (idea_id,))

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
        # 서버가 자동 거절하지 않은 제안(자동 승인 포함)이 있었는가
        had_proposal = bool(_q(self.inf, "SELECT 1 FROM agent_actions WHERE run_id = %s AND kind IN ('idea', 'memo', 'memo_patch') "
                                         "AND (data->>'auto_decision' IS NULL OR data->'auto_decision'->>'type' = 'approve')", (run_id,)))
        with self.inf.app_pool.connection() as c:
            if task == "explore":
                res = judge.judge_explore(c, out, company_id, exclude_run_id=run_id)
                judge.check_card_final(res, out, had_proposal)
                # 결과는 최종 출력을 따른다 (제안이 승인됐어도 최종이 침묵이면 침묵)
                action = ACTION_OF[out.action]
            else:
                res = judge.judge_watch(c, out, company_id, idea_id)
                action = "memo_patch" if had_proposal else ACTION_OF[out.action]
        if not res.passed and not had_proposal:
            action = "judge_failed"
        verdict = getattr(out, "verdict", None)
        _q(self.inf, "UPDATE agent_runs SET verdict = %s WHERE id = %s", (verdict, run_id))
        self._finish(run_id, event_id, action, {
            "output": out.model_dump(),
            "judge": {"passed": res.passed, "errors": res.errors, "warnings": res.warnings,
                      "update_of": res.update_of, "web_evidence": res.web_evidence},
        })

    def _on_memo(self, out, event_id: int, run_id: int, thread_id: str, auto_rejects: int, idea_id: int) -> None:
        """검증 메모 = 검증의 최종 출력 (2026-12-12: save_memo 승인 도구를 없앴다).
        메모를 도구 인자로 한 번, 승인 뒤 최종 출력으로 또 한 번 쓰던 중복과, 승인 뒤 재개 단계(thinking 서명 오류가 나던 곳)를 없앤다.
        승인 관문은 그대로다: 서버가 judge로 검사해 통과하면 자동 승인해 저장하고(사람 승인 모드면 승인 대기),
        실패하면 같은 thread에 사유를 보내 고치게 한다 (최대 MAX_AUTO_REJECTS회)."""
        with self.inf.app_pool.connection() as c:
            res = judge.judge_validate(c, out, run_id)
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
                       "고칠 수 없는 근거는 빼고 그 가설을 모름으로 바꾼다.")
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
            action = "memo" if auto_approve else "proposal"
        _q(self.inf, "UPDATE agent_runs SET verdict = %s WHERE id = %s", (out.verdict, run_id))
        self._finish(run_id, event_id, action, {"output": out.model_dump(), "judge": judged})

    def _decide_memo(self, action_id: int, run_id: int, data: dict, decision: dict) -> None:
        """사람 승인 모드의 검증 메모 결정. 재개할 에이전트가 없다 (메모가 이미 최종 출력이다)."""
        kind = decision["type"]
        args = decision["args"] if kind == "edit" else data["args"]
        if kind != "reject":
            memo = OUTPUT["validate"].model_validate(args["memo"])
            with self.inf.app_pool.connection() as c:
                res = judge.judge_validate(c, memo, run_id)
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
            _q(self.inf, "UPDATE agent_runs SET action = 'memo' WHERE id = %s", (run_id,))

    def _after_memo(self, idea_id: int) -> None:
        """메모가 저장되면 감시 검색어(watchterms.py, Haiku 1회)와 Claude 작업 지시서(brief.py, Sonnet 1회)를 쓴다.
        실패해도 검증은 성공으로 둔다 (*_error가 남고, 회차의 run_due가 다시 채운다)."""
        from .. import brief, watchterms
        for name, mod in (("감시 검색어", watchterms), ("지시서", brief)):
            try:
                with self.inf.app_pool.connection() as c:
                    mod.write(c, self.s, idea_id, self.brief_client)
            except ValueError as e:      # 접기 권장·메모 없음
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
        if data.get("tool") == "propose_idea" and kind == "reject":
            self._on_idea_rejected(action_id)

        group = _q(self.inf, "SELECT status, data FROM agent_actions WHERE run_id = %s AND "
                             "data->>'interrupt_id' = %s ORDER BY (data->>'index')::int",
                   (run_id, data["interrupt_id"]))
        if any(st == "proposed" for st, _ in group):
            return   # 같은 interrupt의 다른 결정을 기다린다
        decisions = [d.get("auto_decision") or d["decision"] for _, d in group]
        _q(self.inf, "UPDATE events SET status = 'running' WHERE id = %s", (event_id,))
        self._resume(task, event_id, run_id, thread_id, decisions)
