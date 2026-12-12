"""예제 시나리오 재생 (DESIGN §9 `make replay` / `make replay-recorded`).

새 DB(<db>_replay)를 만들고 → 마이그레이션 → 소스 동기화 → 예제 장부 → 예제 프로필을 넣은 뒤
examples/scenario.yaml의 단계를 차례로 돈다. LLM 호출은 환경 변수로 정한다 (recording.py):
- 아무것도 없으면 실제 API (키·예산 필요)
- IDEA_RADAR_LLM_MODE=record: 실제 API를 부르며 응답을 녹화
- IDEA_RADAR_LLM_MODE=replay: 녹화 파일만으로 재생 (키 없이)

승인은 기본이 judge 통과 시 자동이다. 시나리오의 approval 단계({mode: human|auto})로 그 뒤 실행의 승인 방식을 바꾼다.
사람 승인 모드에서는 approve·reject 단계가 사람 대신 결정한다 (실행 기록에 "사용자 거절"을 남기려고 쓴다).
"""

from __future__ import annotations

import dataclasses
import json
import os
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

import psycopg
import yaml
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from . import budget, config, db, examples, profile, recording, sources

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
        if recording.mode() == "replay" and _prior_art_file().is_file():
            # 녹화 때 받은 특허·논문 결과를 그대로 캐시에 넣는다 (재생 때 바깥 요청 없이 같은 결과·같은 judge)
            for r in json.loads(_prior_art_file().read_text(encoding="utf-8")):
                conn.execute("INSERT INTO prior_art_cache (source, query, data) VALUES (%s, %s, %s) "
                             "ON CONFLICT DO NOTHING", (r["source"], r["query"], Jsonb(r["data"])))
        conn.commit()
    return loaded


def _prior_art_file() -> Path:
    p = recording.recording_path()
    return p.with_name(p.stem + ".prior_art.json")


def _save_prior_art(settings: config.Settings) -> None:
    with db.connect(settings.dsn) as conn:
        rows = conn.execute("SELECT source, query, data FROM prior_art_cache ORDER BY id").fetchall()
    _prior_art_file().write_text(json.dumps([{"source": a, "query": b, "data": c} for a, b, c in rows],
                                            ensure_ascii=False, indent=1), encoding="utf-8")


def _pending_of_last_run(inf) -> list[int]:
    with inf.app_pool.connection() as c:
        return [r[0] for r in c.execute(
            "SELECT id FROM agent_actions WHERE status = 'proposed' AND run_id = "
            "(SELECT max(run_id) FROM agent_actions WHERE status = 'proposed') ORDER BY id").fetchall()]


def run(settings: config.Settings, scenario: Path | None = None, log: Callable[[str], Any] = print,
        here: bool = False) -> list[dict]:
    """here=True면 새 DB를 만들지 않고 지금 DB에 넣는다 (비어 있어야 한다. docker에서 웹 화면이 같은 DB를 본다)."""
    from . import events
    from .agent.build import infra
    from .agent.runner import Runner

    steps = yaml.safe_load((scenario or SCENARIO).read_text(encoding="utf-8"))["steps"]
    main_dsn = settings.dsn
    if here:
        with db.connect(settings.dsn) as conn:
            db.migrate(conn)
            if conn.execute("SELECT count(*) FROM companies").fetchone()[0]:
                raise SystemExit("--here는 빈 DB에서만 쓴다 (companies가 이미 있다)")
    else:
        settings = fresh_settings(settings)
    log(f"예제 장부: {prepare(settings)}")
    config.setup_tracing(settings)
    out: list[dict] = []
    # 새 DB(<db>_replay)에서 실제 API를 부르면 그 비용을 원본 DB 주간 예산에 넣는다. 녹화 재생은 돈이 들지 않는다
    charge = nullcontext()
    if not here and recording.mode() != "replay":
        est = sum(float(settings["agent"]["estimate_usd"].get(next(iter(s)), 0)) for s in steps)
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
                    ids = _pending_of_last_run(inf)
                    for aid in ids:
                        runner.decide(aid, decision)
                    decided += ids
                    if not ids:
                        break
                res = {"approved" if name == "approve" else "rejected": decided}
            elif name == "match-watch":
                res = {"events": events.match_watch(conn, since_days=int(arg.get("days", 3650)))}
            elif name == "run-events":
                st = events.run_pending(runner, conn, limit=int(arg.get("limit", 10)),
                                        kinds=tuple(arg.get("kinds", ("explore", "validate", "watch"))))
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
    if recording.mode() == "record":
        _save_prior_art(settings)
    return out
