"""예제 시나리오 실행 (DESIGN §9 `make replay`).

새 DB(<db>_replay)를 만들고 → 마이그레이션 → 소스 동기화 → 예제 장부 → 예제 프로필을 넣은 뒤
examples/scenario.yaml의 단계를 차례로 실제 API로 돈다 (ANTHROPIC_API_KEY 필요, 비용은 주간 예산에 넣는다).

단계: explore {company_id} · validate {idea_id} · techcheck {company_id} (회사 기술 조사, 2026-12-13) ·
idea {title, problem, ...} (직접 등록 + 기술 조사 대기) ·
approval {mode} · approve/reject {kinds} · prefs {force?} (취향 정리 1회, 2026-12-13) · match-watch {days} ·
run-events {kinds, limit}.

승인은 기본이 judge 통과 시 자동이다. 시나리오의 approval 단계({mode: human|auto})로 그 뒤 실행의 승인 방식을 바꾼다.
사람 승인 모드에서는 approve·reject 단계가 사람 대신 결정한다 (실행 기록에 "사용자 거절"을 남기려고 쓴다).
prefs 단계는 회차의 "취향 정리"(prefs.run)와 같다: 정리하지 않은 넘기기·보관·거절 이유가 prefs.min_new건 이상일 때만
Sonnet 1회로 규칙을 만들고, 그 시점의 승인 방식을 따른다 (자동이면 취향 메모에 바로 더한다).
"""

from __future__ import annotations

import dataclasses
import os
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

import psycopg
import yaml
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from . import budget, config, db, examples, profile, sources

SCENARIO = examples.EXAMPLES_DIR / "scenario.yaml"
PROFILE = examples.EXAMPLES_DIR / "profile.yaml"


def fresh_settings(settings: config.Settings, suffix: str = "_replay") -> config.Settings:
    """원본 DB 이름 뒤에 suffix를 붙인 새 DB를 만든다 (있으면 지우고). 원본은 건드리지 않는다."""
    info = conninfo_to_dict(settings.dsn)
    dst = f"{info.get('dbname') or 'idea_radar'}{suffix}"
    with psycopg.connect(make_conninfo(**{**info, "dbname": "postgres"}), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{dst}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{dst}"')
    dsn = make_conninfo(**{**info, "dbname": dst})
    os.environ["IDEA_RADAR_DSN"] = dsn  # Settings.dsn은 환경 변수를 먼저 본다
    return dataclasses.replace(settings, raw={**settings.raw, "db": {**settings.raw["db"], "dsn": dsn}})


def prepare(settings: config.Settings) -> dict:
    with db.connect(settings.dsn) as conn:
        db.migrate(conn)
        sources.sync(conn, sources.load())
        loaded = examples.load(conn)
        profile.save(conn, profile.load(PROFILE))
        conn.commit()
    return loaded


def _estimate(settings: config.Settings, steps: list[dict]) -> float:
    """시나리오 추정 비용: 에이전트 단계(explore·validate·techcheck)는 agent.estimate_usd, run-events는 종류별 추정 × limit
    (회사 기술 조사는 agent.estimate_usd.techcheck), 감시 거르기는 watch, 취향 정리는 prefs.estimate_usd."""
    est_agent = settings["agent"]["estimate_usd"]
    total = 0.0
    for step in steps:
        (name, arg), = step.items()
        arg = arg or {}
        if name in est_agent:
            total += float(est_agent[name])
        elif name == "prefs":
            total += float(settings["prefs"]["estimate_usd"])
        elif name == "run-events":
            kinds = arg.get("kinds", ("explore", "validate", "techcheck", "watch"))
            per = max(float(settings["watch"]["estimate_usd"]) if k == "watch" else float(est_agent.get(k, 0))
                      for k in kinds)
            total += per * int(arg.get("limit", 10))
    return total


def _pending_of_last_run(inf, kinds: list[str] | None = None) -> list[int]:
    """마지막 실행의 대기 제안. kinds를 주면 그 종류(card·memo·techcheck·memory)만."""
    with inf.app_pool.connection() as c:
        return [r[0] for r in c.execute(
            "SELECT id FROM agent_actions WHERE status = 'proposed' AND (%s::text[] IS NULL OR kind = ANY(%s)) "
            "AND run_id = (SELECT max(run_id) FROM agent_actions WHERE status = 'proposed') ORDER BY id",
            (kinds, kinds)).fetchall()]


def run(settings: config.Settings, scenario: Path | None = None, log: Callable[[str], Any] = print,
        here: bool = False) -> list[dict]:
    """here=True면 새 DB를 만들지 않고 지금 DB에 넣는다 (비어 있어야 한다. docker에서 웹 화면이 같은 DB를 본다)."""
    from . import events, prefs
    from .agent.build import infra
    from .agent.runner import Runner

    steps = yaml.safe_load((scenario or SCENARIO).read_text(encoding="utf-8"))["steps"]
    # DB를 건드리기 전에 키부터 본다 (키 없이 반쯤 돌고 예제만 남는 일을 막는다)
    if not settings.secret("ANTHROPIC_API_KEY"):
        raise SystemExit("ANTHROPIC_API_KEY가 없다. 환경 변수로 주거나 (export ANTHROPIC_API_KEY=...) "
                         "KEY=VALUE 키 파일 경로를 IDEA_RADAR_SECRETS_FILE로 준다. DB는 건드리지 않았다.")
    main_dsn = settings.dsn
    if here:
        with db.connect(settings.dsn) as conn:
            db.migrate(conn)
            if conn.execute("SELECT count(*) FROM companies").fetchone()[0]:
                raise SystemExit("--here는 빈 DB에서만 쓴다 (이미 예제나 데이터가 있다). "
                                 "docker에서 처음부터 다시 돌리려면: make docker-reset && make docker-replay")
    else:
        settings = fresh_settings(settings)
    log(f"예제 장부: {prepare(settings)}")
    config.setup_tracing(settings)
    out: list[dict] = []
    # 새 DB(<db>_replay)에서 부른 API 비용을 원본 DB 주간 예산에 넣는다
    charge = nullcontext()
    if not here:
        est = _estimate(settings, steps)
        charge = budget.charged_to(main_dsn, settings.dsn, float(settings["llm"]["weekly_budget_usd"]), est,
                                   f"예제 재생 {len(steps)}단계", "replay", settings["agent"]["model"])
    with charge, infra(settings) as inf, db.connect(settings.dsn, autocommit=True) as conn:
        runner = Runner(settings, inf)
        for i, step in enumerate(steps, 1):
            (name, arg), = step.items()
            arg = arg or {}
            if name == "explore":
                res = {"run_id": runner.start_explore(int(arg["company_id"]))}
            elif name == "validate":
                res = {"run_id": runner.start_validate(int(arg["idea_id"]))}
            elif name == "techcheck":
                res = {"run_id": runner.start_techcheck(int(arg["company_id"]))}
            elif name == "idea":
                fields = {k: str(v) for k, v in arg.items()}
                if not fields.get("title"):
                    raise ValueError("idea 단계에는 title이 있어야 한다")
                res = {"idea_id": events.register_manual_idea(conn, fields, via="replay")}
            elif name == "approval":
                mode = arg.get("mode")
                if mode not in ("human", "auto"):
                    raise ValueError(f"approval mode는 human|auto: {mode}")
                agent = {**runner.s.raw["agent"], "auto_approve": mode == "auto"}
                runner.s = dataclasses.replace(runner.s, raw={**runner.s.raw, "agent": agent})
                res = {"auto_approve": mode == "auto"}
            elif name in ("approve", "reject"):
                decision = {"type": name}
                if name == "reject":
                    decision["message"] = arg.get("message", "예제 시나리오에서 거절")
                decided: list[int] = []
                # 결정 뒤 재개한 에이전트가 같은 실행에서 다시 제안하면 같은 결정을 한 번 더 한다 (최대 2회)
                for _ in range(2):
                    ids = _pending_of_last_run(inf, arg.get("kinds"))
                    for aid in ids:
                        runner.decide(aid, decision)
                    decided += ids
                    if not ids:
                        break
                res = {"approved" if name == "approve" else "rejected": decided}
            elif name == "prefs":
                # 회차의 취향 정리와 같다 (cli.cmd_prefs). 승인 방식은 앞 approval 단계를 따른다 (runner.s)
                out_p = prefs.run(conn, runner.s, inf.store, force=bool(arg.get("force", False)))
                res = ({"skipped": out_p["skipped"]} if "skipped" in out_p else
                       {k: out_p[k] for k in ("added", "pending", "dropped", "cost_usd")})
            elif name == "match-watch":
                res = {"events": events.match_watch(conn, since_days=int(arg.get("days", 3650)))}
            elif name == "run-events":
                st = events.run_pending(runner, conn, limit=int(arg.get("limit", 10)),
                                        kinds=tuple(arg.get("kinds", ("explore", "validate", "techcheck", "watch"))))
                res = {"done": st.done, "failed": st.failed, "deferred": st.deferred}
            else:
                raise ValueError(f"알 수 없는 단계: {name}")
            with inf.app_pool.connection() as c:
                last = c.execute("SELECT id, action, cost_usd FROM agent_runs ORDER BY id DESC LIMIT 1").fetchone()
            res |= {"step": i, "name": name, "last_run": last and {"id": last[0], "action": last[1],
                                                                    "cost_usd": float(last[2] or 0)}}
            log(f"[{i}] {name}: {res}")
            out.append(res)
    with db.connect(settings.dsn) as conn:
        left = [r[0] for r in conn.execute("SELECT id FROM agent_actions WHERE status = 'proposed'").fetchall()]
    if left:
        log(f"결정하지 않은 제안이 남았다: {left} (시나리오에 approve·reject 단계를 더한다)")
    return out
