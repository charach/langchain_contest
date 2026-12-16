"""명령줄: idea-radar <명령>."""

from __future__ import annotations

import argparse
import sys

from pathlib import Path

from . import config, db, importgo, profile, sources


def cmd_migrate(settings: config.Settings, args: argparse.Namespace) -> int:
    with db.connect(settings.dsn) as conn:
        done = db.migrate(conn)
    print("적용: " + ", ".join(done) if done else "적용할 마이그레이션 없음")
    return 0


def cmd_check(settings: config.Settings, args: argparse.Namespace) -> int:
    """설정·키·DB 상태를 보여 준다. 키 값은 출력하지 않는다."""
    ok = True
    print(f"설정: {config.DEFAULT_SETTINGS}")
    for name in config.KNOWN_SECRETS:
        print(f"  {name}: {'있음' if settings.secret(name) else '없음'}")
    if not settings.secret("ANTHROPIC_API_KEY"):
        ok = False
    try:
        with db.connect(settings.dsn, connect_timeout=5) as conn:
            version = conn.execute("SHOW server_version").fetchone()[0]
            n = conn.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'schema_migrations'"
            ).fetchone()[0]
            applied = (
                [r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY name")]
                if n else []
            )
        print(f"DB: PostgreSQL {version}, 마이그레이션 {applied or '없음'}")
    except Exception as e:  # noqa: BLE001 — 상태 보고용
        print(f"DB: 연결 실패 ({type(e).__name__}: {e})")
        ok = False
    return 0 if ok else 1


def cmd_sync_sources(settings: config.Settings, args: argparse.Namespace) -> int:
    rows = sources.load()
    with db.connect(settings.dsn) as conn:
        n = sources.sync(conn, rows)
    print(f"소스 {n}곳 동기화 (수집 허가 {len(sources.permitted_ids(rows))}곳)")
    return 0


def cmd_import_go(settings: config.Settings, args: argparse.Namespace) -> int:
    rows = sources.load()
    permitted = sources.permitted_ids(rows)
    go_dsn = args.dsn or settings["go_ledger"]["dsn"]
    with db.connect(settings.dsn) as conn, db.connect(go_dsn) as go:
        sources.sync(conn, rows)
        st = importgo.import_go(conn, go, permitted)
    print(f"기사 {st.items}건 (이미 있음 {st.items_skipped}), 언급 {st.mentions}건, "
          f"회사 {st.companies}곳 (이미 있음 {st.companies_existing})")
    print(f"회사 소개·추천을 버린 회사 {st.profile_dropped}곳, 한국 비교를 버린 회사 {st.kr_dropped}곳")
    for sid, n in sorted(st.by_source.items(), key=lambda x: -x[1]):
        print(f"  {sid}: {n}")
    return 0


def cmd_rejudge(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import judge
    with db.connect(settings.dsn) as conn:
        res = judge.rejudge(conn, dry_run=args.dry_run)
        if not args.dry_run:
            conn.commit()
    print(("(미리 보기, 바꾸지 않음) " if args.dry_run else "") +
          f"남긴 언급 {res['checked']}건 중 폐기 {res['dropped'] or '없음'}, 남은 언급이 없어진 회사 {res['companies_gone']}곳, "
          f"끝낸 탐색 대기 {res['events_closed']}건")
    return 0


def cmd_set_profile(settings: config.Settings, args: argparse.Namespace) -> int:
    path = Path(args.path) if args.path else config.ROOT / "data" / "profile.yaml"
    data = profile.load(path)
    with db.connect(settings.dsn) as conn:
        profile.save(conn, data)
    print("프로필 저장: " + ", ".join(f"{k} {len(v)}" for k, v in data.items()))
    return 0


def _runner(settings: config.Settings):
    config.setup_tracing(settings)
    from .agent.build import infra
    from .agent.runner import Runner
    return infra(settings), Runner


def cmd_explore(settings: config.Settings, args: argparse.Namespace) -> int:
    ctx, Runner = _runner(settings)
    with ctx as inf:
        run_id = Runner(settings, inf).start_explore(args.company_id)
        _print_run(inf, run_id)
    return 0


def cmd_validate(settings: config.Settings, args: argparse.Namespace) -> int:
    ctx, Runner = _runner(settings)
    with ctx as inf:
        run_id = Runner(settings, inf).start_validate(args.idea_id)
        _print_run(inf, run_id)
    return 0


def cmd_techcheck(settings: config.Settings, args: argparse.Namespace) -> int:
    ctx, Runner = _runner(settings)
    with ctx as inf:
        run_id = Runner(settings, inf).start_techcheck(args.company_id)
        _print_run(inf, run_id)
    return 0


def cmd_techcheck_fill(settings: config.Settings, args: argparse.Namespace) -> int:
    """회차의 "회사 기술 조사 채우기" (DESIGN §2 ③-1, LLM 없음): 카드는 있는데 회사 기술 조사 이벤트가 없는 회사에
    대기 이벤트를 넣는다. 다음 에이전트 이벤트 단계(run-events)가 돌린다. agent.techcheck.on_card가 false면 하지 않는다."""
    from . import events
    if not (settings["agent"].get("techcheck") or {}).get("on_card", True):
        print("agent.techcheck.on_card가 false라 넣지 않는다")
        return 0
    with db.connect(settings.dsn, autocommit=True) as conn:
        made = events.queue_techcheck(conn)
    print(f"회사 기술 조사 대기 {len(made)}건" + (f": 회사 {made}" if made else ""))
    return 0


def cmd_match_watch(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import events
    with db.connect(settings.dsn, autocommit=True) as conn:
        w = settings["watch"]
        made = events.match_watch(conn, since_days=args.days if args.days is not None else int(w["since_days"]),
                                  min_hits=int(w["min_hits"]), max_per_idea=int(w["max_per_idea"]))
    print(f"감시 이벤트 {len(made)}건: {made}")
    return 0


def cmd_run_events(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import events
    ctx, Runner = _runner(settings)
    with ctx as inf, db.connect(settings.dsn, autocommit=True) as conn:
        st = events.run_pending(Runner(settings, inf), conn, limit=args.limit, kinds=("explore", "validate", "techcheck"),
                                retries=int(settings["agent"].get("event_retries", 1)))
    print(f"처리 {len(st.done)}건, 실패 {len(st.failed)}건" + (f", 취소(기사 없음) {len(st.cancelled)}건" if st.cancelled else "")
          + (f", 미룸: {st.deferred}" if st.deferred else ""))
    for eid, err in st.failed:
        print(f"  event {eid}: {err}")
    return 0


def cmd_retry_failed(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import events
    kinds = tuple(args.kinds.split(",")) if args.kinds else ("explore", "validate", "techcheck", "watch")
    with db.connect(settings.dsn, autocommit=True) as conn:
        ids = events.retry_failed(conn, kinds)
    print(f"대기로 되돌림 {len(ids)}건: {ids} (다음 run-events·cycle에서 돈다)")
    return 0


def cmd_retire_agent_ideas(settings: config.Settings, args: argparse.Namespace) -> int:
    """에이전트가 카드 초안으로 만든 아이디어(source='agent')를 폐지 표시한다 (DESIGN §2 ②, LLM 없음, 멱등)."""
    from . import events
    with db.connect(settings.dsn, autocommit=True) as conn:
        out = events.retire_agent_ideas(conn)
    print(f"폐지 표시 {len(out['retired'])}개: {out['retired']} · 대기 이벤트 취소 {out['cancelled_events']}건 "
          f"(이미 폐지한 것은 건너뛴다)")
    return 0


def cmd_eval_export(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import evals
    print(f"라벨 파일: {evals.export(settings, args.kind, n=args.n)} (label 열을 채운 뒤 eval-run)")
    return 0


def cmd_eval_run(settings: config.Settings, args: argparse.Namespace) -> int:
    import json
    from . import evals
    out = evals.pairwise(settings, limit=args.limit or 10) if args.kind == "pairwise" \
        else evals.run(settings, args.kind, limit=args.limit)
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_pending(settings: config.Settings, args: argparse.Namespace) -> int:
    with db.connect(settings.dsn) as conn:
        rows = conn.execute(
            "SELECT id, run_id, kind, data->>'tool', created_at FROM agent_actions "
            "WHERE status = 'proposed' ORDER BY id").fetchall()
    for r in rows:
        print(f"action {r[0]}  run {r[1]}  {r[2]}  {r[3]}  {r[4]:%Y-%m-%d %H:%M}")
    if not rows:
        print("승인 대기 없음")
    return 0


def cmd_decide(settings: config.Settings, args: argparse.Namespace) -> int:
    import json
    decision: dict = {"type": args.decision}
    if args.decision == "reject":
        decision["message"] = args.message or "사용자가 거절함"
    if args.decision == "edit":
        if not args.args_file:
            print("edit에는 --args-file(JSON)이 필요하다")
            return 2
        decision["args"] = json.loads(Path(args.args_file).read_text(encoding="utf-8"))
    ctx, Runner = _runner(settings)
    with ctx as inf:
        runner = Runner(settings, inf)
        runner.decide(args.action_id, decision)
        with inf.app_pool.connection() as c:
            run_id = c.execute("SELECT run_id FROM agent_actions WHERE id = %s", (args.action_id,)).fetchone()[0]
        _print_run(inf, run_id)
    return 0


def _print_run(inf, run_id: int) -> None:
    import json
    with inf.app_pool.connection() as c:
        action, cost, data = c.execute(
            "SELECT action, cost_usd, data FROM agent_runs WHERE id = %s", (run_id,)).fetchone()
        acts = c.execute("SELECT id, kind, status, data->'judge' FROM agent_actions WHERE run_id = %s "
                         "ORDER BY id", (run_id,)).fetchall()
    print(f"run {run_id}: action={action} cost=${float(cost):.4f} 도구 호출 {len(data.get('tool_calls') or [])}회")
    for inv in data.get("invocations") or []:
        print(f"  invoke trace={inv['trace_id']} 모델 {inv['model_calls']}회 ${inv['cost_usd']} "
              f"in={inv['input_tokens']} out={inv['output_tokens']} cache_r={inv['cache_read']} "
              f"cache_w={inv['cache_write_5m'] + inv['cache_write_1h']} web={inv['web_searches']}")
    for a in acts:
        print(f"  action {a[0]} {a[1]} {a[2]} judge={json.dumps(a[3], ensure_ascii=False)}")
    if data.get("judge"):
        print("  최종 judge:", json.dumps(data["judge"], ensure_ascii=False))
    if data.get("output"):
        print(json.dumps(data["output"], ensure_ascii=False, indent=1)[:4000])
    if data.get("error"):
        print("  오류:", data["error"])


def cmd_export_examples(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import examples
    with db.connect(settings.dsn) as conn:
        print(f"예제 장부: {examples.export(conn, n=args.n)}")
    return 0


def cmd_load_examples(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import examples
    with db.connect(settings.dsn) as conn:
        print(f"넣음: {examples.load(conn)}")
    return 0


def cmd_replay(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import replay
    replay.run(settings, Path(args.scenario) if args.scenario else None, here=args.here)
    return 0



# ── 배치 파이프라인 (A 추출 → 판정 → C 추천 → B 회사 소개·한국 비교 → explore 이벤트) ──

def _pipeline(settings: config.Settings):
    from .pipeline import llm, run
    return llm.make_client(settings), run


def cmd_pipeline_submit(settings: config.Settings, args: argparse.Namespace) -> int:
    api, run = _pipeline(settings)
    with db.connect(settings.dsn, autocommit=True) as conn:
        rep = run.submit(conn, settings, api, only=tuple(args.stage) if args.stage else run.ORDER)
    print("\n".join(rep.lines) or "낼 일 없음")
    return 0


def cmd_pipeline_poll(settings: config.Settings, args: argparse.Namespace) -> int:
    api, run = _pipeline(settings)
    with db.connect(settings.dsn, autocommit=True) as conn:
        rep = run.poll(conn, settings, api, advance=not args.no_submit)
    print("\n".join(rep.lines) or "열린 배치 없음")
    return 0


def cmd_pipeline_run(settings: config.Settings, args: argparse.Namespace) -> int:
    api, run = _pipeline(settings)
    with db.connect(settings.dsn, autocommit=True) as conn:
        rep = run.run(conn, settings, api, echo=print)
    if not rep.lines:
        print("낼 일 없음")
    return 0


def cmd_themes(settings: config.Settings, args: argparse.Namespace) -> int:
    """T단계만: 주제가 없는 회사를 주제로 묶는다. --rebuild면 주제를 지우고 처음부터 (DESIGN §4)."""
    from .pipeline import stages
    api, run = _pipeline(settings)
    with db.connect(settings.dsn, autocommit=True) as conn:
        if args.rebuild:
            if conn.execute("SELECT 1 FROM llm_batches WHERE stage = 't' AND status = 'submitted'").fetchone():
                print("처리 중인 T단계 배치가 있다. 끝난 뒤 다시 실행한다 (pipeline-poll)")
                return 1
            print(f"주제 {stages.rebuild_themes(conn)}개를 지웠다")
        rep = run.run(conn, settings, api, echo=print, only=("t",))
        n_themes, n_done, n_left = conn.execute(
            "SELECT (SELECT count(*) FROM themes), count(*) FILTER (WHERE theme_id IS NOT NULL), "
            "count(*) FILTER (WHERE theme_id IS NULL) FROM companies c WHERE EXISTS "
            "(SELECT 1 FROM mentions m WHERE m.company_id = c.id AND m.decision = 'kept')").fetchone()
    if not rep.lines:
        print("낼 일 없음")
    print(f"주제 {n_themes}개 · 주제가 붙은 회사 {n_done}곳 · 남은 회사 {n_left}곳")
    return 0


def cmd_watch_check(settings: config.Settings, args: argparse.Namespace) -> int:
    """감시 거르기 (DESIGN §2 ④): 대기 중인 감시 이벤트마다 Haiku 1회로 겹침을 가려 참고 목록에 더한다. 에이전트 없음."""
    from . import events
    with db.connect(settings.dsn, autocommit=True) as conn:
        st = events.run_watch(conn, settings, limit=args.limit)
    print(f"감시 거르기 {len(st.done)}건, 실패 {len(st.failed)}건" + (f", 미룸: {st.deferred}" if st.deferred else ""))
    for eid, err in st.failed:
        print(f"  event {eid}: {err}")
    return 0


def cmd_watch_terms(settings: config.Settings, args: argparse.Namespace) -> int:
    """감시 검색어 (DESIGN §2 ④). 기본은 검색어가 없거나 아이디어 본문이 바뀐 활성 아이디어."""
    from . import watchterms
    with db.connect(settings.dsn, autocommit=True) as conn:
        if args.idea_id:
            out = watchterms.write(conn, settings, args.idea_id)
            print(f"아이디어 {args.idea_id} 감시 검색어: 고객 {out['customer']} / 문제 {out['problem']} (${out['cost_usd']:.4f})")
            return 0
        ok, failed = watchterms.run_due(conn, settings, limit=args.limit)
    print(f"감시 검색어 {ok}건, 실패 {failed}건" if ok or failed else "감시 검색어를 쓸 아이디어 없음")
    return 1 if failed and not ok else 0


def cmd_brief(settings: config.Settings, args: argparse.Namespace) -> int:
    """Claude 작업 지시서 (DESIGN §2 ③). 기본은 메모가 있는데 지시서가 없거나 낡은 아이디어."""
    from . import brief
    with db.connect(settings.dsn, autocommit=True) as conn:
        if args.idea_id:
            out = brief.write(conn, settings, args.idea_id)
            print(f"아이디어 {args.idea_id} 지시서 끝 (${out['cost_usd']:.3f}, 단계 {len(out['steps'])}개)")
            return 0
        ok, failed = brief.run_due(conn, settings, limit=args.limit)
    print(f"지시서 {ok}건, 실패 {failed}건" if ok or failed else "지시서를 쓸 아이디어 없음")
    return 1 if failed and not ok else 0


def cmd_prefs(settings: config.Settings, args: argparse.Namespace) -> int:
    """취향 정리 (DESIGN §2 ⑥). 정리하지 않은 넘기기·보관·거절 이유가 prefs.min_new건 이상이면 Sonnet 1회."""
    from . import prefs
    from .agent.build import infra
    with infra(settings) as inf, db.connect(settings.dsn, autocommit=True) as conn:
        out = prefs.run(conn, settings, inf.store, force=getattr(args, "force", False))
    if "skipped" in out:
        print(f"취향 정리 건너뜀: {out['skipped']}")
        return 0
    print(f"취향 정리 (${out['cost_usd']:.3f}, 이유 {len(out['reasons'])}건 중 새 것 {len(out['new'])}건)")
    for ln in out["added"]:
        print(f"  메모에 더함: {ln}")
    for ln in out["pending"]:
        print(f"  반영 대기 (프로필 화면): {ln}")
    for d in out["dropped"]:
        print(f"  버림: {d}")
    if not (out["added"] or out["pending"] or out["dropped"]):
        print("  반복되는 패턴 없음")
    return 0


def cmd_pipeline_status(settings: config.Settings, args: argparse.Namespace) -> int:
    """배치·대기 건수 (API를 부르지 않는다)."""
    with db.connect(settings.dsn) as conn:
        for r in conn.execute("SELECT batch_id, stage, status, cost_usd, submitted_at, data->'n', data->'counts' "
                              "FROM llm_batches ORDER BY submitted_at DESC LIMIT 10"):
            print(f"{r[0]} {r[1].upper()} {r[2]} ${float(r[3]):.4f} {r[4]:%m-%d %H:%M} n={r[5]} {r[6] or ''}")
        print("기사:", dict(conn.execute("SELECT status, count(*) FROM items "
                                       "GROUP BY 1 ORDER BY 1").fetchall()))
        print("T 대기(주제 없는 보존 회사):", conn.execute(
            "SELECT count(*) FROM companies c WHERE theme_id IS NULL AND EXISTS (SELECT 1 FROM mentions m "
            "WHERE m.company_id = c.id AND m.decision = 'kept')").fetchone()[0])
        print("C 대기:", conn.execute("SELECT count(*) FROM companies c WHERE rec IS NULL AND EXISTS (SELECT 1 FROM "
                                    "mentions m WHERE m.company_id = c.id AND m.decision = 'kept')").fetchone()[0],
              " B 대기:", conn.execute("SELECT count(*) FROM companies WHERE rec IN ('추천', '혁신') AND kr_similar IS NULL"
                                     ).fetchone()[0],
              " 탐색 이벤트 대기:", conn.execute("SELECT count(*) FROM events WHERE kind = 'explore' AND "
                                         "status = 'pending'").fetchone()[0])
    return 0


def cmd_collect(settings: config.Settings, args: argparse.Namespace) -> int:
    """수집 1회차: 허가 소스 수집 → 중복·상태 분류 → 사전 차단 → 원문 보강. 바깥 요청은 egress만 한다."""
    only = {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None
    if getattr(args, "often", False):
        # 회차 사이에 수집만 더 하는 소스 (DESIGN §4 "자주 받는 소스"). 회차가 돌고 있으면 이번에는 건너뛴다
        if only:
            print("--often과 --only는 같이 쓰지 않는다", file=sys.stderr)
            return 2
        only = set((settings.raw.get("collect_often") or {}).get("sources") or [])
        if not only:
            print("collect_often.sources가 비어 있어 수집하지 않는다")
            return 0
        with db.run_lock(settings.dsn, wait=False) as got:
            if not got:
                print("회차가 돌고 있어 이번 수집은 건너뛴다")
                return 0
            return _collect(settings, only)
    return _collect(settings, only)


def _collect(settings: config.Settings, only: set[str] | None) -> int:
    from .collect import format_report, run_collect
    from .egress import Egress

    with db.connect(settings.dsn) as conn, Egress(settings) as eg:
        rep = run_collect(conn, settings, eg, only=only, log=lambda s: print(s, flush=True))
    print(format_report(rep))
    return 0


def cmd_cycle(settings: config.Settings, args: argparse.Namespace) -> int:
    """한 회차를 차례로: 수집 → 배치(A→C→B→T, 끝날 때까지) → 감시 검색어 → 감시 매칭 → 감시 거르기 → 취향 정리
    → 회사 기술 조사 채우기 → 에이전트 이벤트 → 작업 지시서.
    한 프로세스에서 순서대로 돌리므로 수집 중인 기사를 A단계가 가져가는 일이 없다. 각 단계는 주간 예산을 거친다."""
    ns = argparse.Namespace
    steps = []
    if not args.skip_collect:
        steps.append(("수집", cmd_collect, ns(only=args.only)))
    steps.append(("배치", cmd_pipeline_run, ns()))
    steps.append(("감시 검색어", cmd_watch_terms, ns(idea_id=None, limit=None)))
    steps.append(("감시 매칭", cmd_match_watch, ns(days=None)))
    steps.append(("감시 거르기", cmd_watch_check, ns(limit=None)))
    steps.append(("취향 정리", cmd_prefs, ns(force=False)))
    if not args.no_agent:
        # 카드는 있는데 회사 기술 조사가 없는 회사를 메운다 (LLM 없음, DESIGN §2 ③-1). 바로 다음 단계가 돌린다
        steps.append(("회사 기술 조사 채우기", cmd_techcheck_fill, ns()))
        steps.append(("에이전트 이벤트", cmd_run_events, ns(limit=args.limit)))
    steps.append(("작업 지시서", cmd_brief, ns(idea_id=None, limit=None)))
    # 따로 도는 수집(collect --often)과 겹치지 않게 잠금을 잡고 돈다 (그쪽이 돌고 있으면 끝날 때까지 기다린다)
    with db.run_lock(settings.dsn, wait=True):
        for name, fn, a in steps:
            print(f"── {name} ──", flush=True)
            rc = fn(settings, a)
            if rc:
                return rc
    return 0


def cmd_scheduler(settings: config.Settings, args: argparse.Namespace) -> int:
    """settings.yaml schedule의 시각에 회차(cycle)와 회차 사이 수집(collect --often)을 돌린다 (DESIGN §9).
    launchd·cron 없이 Docker 등에서 상시 돌릴 때 쓴다. 멈출 때까지 돈다."""
    import logging

    from . import schedule
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        schedule.run_forever(settings.raw.get("schedule"), run_now=args.run_now)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_export_runs(settings: config.Settings, args: argparse.Namespace) -> int:
    from . import records
    out = Path(args.out) if args.out else config.ROOT / "data" / "runs" / "runs.json"
    print(records.export(settings, out, run_ids=args.run or None, with_langsmith=not args.no_langsmith))
    return 0


def cmd_serve(settings: config.Settings, args: argparse.Namespace) -> int:
    """웹 화면을 띄운다 (settings.yaml web.host·web.port)."""
    import uvicorn

    from .web.app import create_app
    w = settings["web"]
    uvicorn.run(create_app(settings), host=args.host or w["host"], port=args.port or w["port"])
    return 0


def cmd_digest(settings: config.Settings, args: argparse.Namespace) -> int:
    """주간 소식 (DESIGN §2 ⑤): 지난 소식 이후 새 아이디어. --send면 텔레그램으로 보내고 이번 주로 기록한다."""
    from datetime import datetime, timezone

    from . import telegram
    from .egress import Egress
    now = datetime.now(timezone.utc)
    with db.connect(settings.dsn, autocommit=True) as conn:
        if not args.send:
            print(telegram.digest(conn, settings, now)["text"])
            return 0
        k = telegram.keys(settings)
        if not k:
            print("TELEGRAM_BOT_TOKEN·TELEGRAM_CHAT_ID가 secrets.env에 없다", file=sys.stderr)
            return 2
        with Egress(settings) as eg:
            out = telegram.send_digest(conn, settings, telegram.Bot(eg, k[0]), k[1], now)
    print(out["text"])
    print("\n보냄" if out["sent"] else "\n이번 주 소식은 이미 보냈다 (digests)")
    return 0


def cmd_telegram_chat_id(settings: config.Settings, args: argparse.Namespace) -> int:
    """봇에게 온 최근 메시지의 채팅 id를 보인다 (TELEGRAM_CHAT_ID 찾기). 업데이트를 소비하지 않는다."""
    from . import telegram
    from .egress import Egress
    token = settings.secret("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN이 secrets.env에 없다", file=sys.stderr)
        return 2
    with Egress(settings) as eg:
        ups = telegram.Bot(eg, token).updates(None, 0)
    chats = {}
    for u in ups:
        ch = (u.get("message") or {}).get("chat") or {}
        if ch.get("id") is not None:
            chats[ch["id"]] = ch.get("username") or ch.get("first_name") or ch.get("title") or ""
    if not chats:
        print("받은 메시지가 없다. 텔레그램에서 봇에게 아무 말이나 보낸 뒤 다시 실행한다.")
        return 1
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}  # {name}")
    return 0


COMMANDS = {
    "cycle": (cmd_cycle, "한 회차: 수집 → 배치 A·C·B·T → 감시 검색어·매칭·거르기 → 취향 정리 → 회사 기술 조사 채우기 → 에이전트 이벤트 → 작업 지시서 (주간 예산 안에서)"),
    "brief": (cmd_brief, "기술 메모로 Claude 작업 지시서를 쓴다. 기본은 지시서가 없거나 낡은 것, idea_id를 주면 그 아이디어"),
    "migrate": (cmd_migrate, "DB 스키마를 최신으로 올린다"),
    "collect": (cmd_collect, "허가 소스를 한 번 수집해 중복·상태를 나누고 사전 차단까지 한다"),
    "check": (cmd_check, "설정·키·DB 상태를 확인한다"),
    "sync-sources": (cmd_sync_sources, "config/sources.csv를 DB에 맞춘다"),
    "import-go": (cmd_import_go, "Go 레이더 장부 사본에서 수집 허가 소스의 데이터만 가져온다"),
    "rejudge": (cmd_rejudge, "단계 상한·받지 않는 신호(config/exclude.yaml)를 바꾼 뒤 이미 남긴 언급에 다시 적용한다 (LLM 없음)"),
    "set-profile": (cmd_set_profile, "프로필 YAML(기본 data/profile.yaml)을 DB에 넣는다"),
    "explore": (cmd_explore, "회사 1곳으로 탐색 에이전트를 돌린다 (주간 예산 확인 후)"),
    "validate": (cmd_validate, "내 아이디어 1개로 기술 가능성 조사 에이전트를 돌린다 (주간 예산 확인 후)"),
    "techcheck": (cmd_techcheck, "카드가 된 회사 1곳으로 회사 기술 조사 에이전트를 돌린다 (주간 예산 확인 후)"),
    "techcheck-fill": (cmd_techcheck_fill, "카드는 있는데 회사 기술 조사가 없는 회사에 대기 이벤트를 넣는다 (LLM 없음, 회차도 한다)"),
    "match-watch": (cmd_match_watch, "아이디어의 감시 검색어로 최근 회사 중 감시 대상을 골라 이벤트를 만든다 (LLM 없음)"),
    "watch-check": (cmd_watch_check, "대기 중인 감시 이벤트를 Haiku로 걸러 겹치는 회사를 아이디어의 참고 목록에 더한다"),
    "prefs": (cmd_prefs, "취향 정리: 넘기기·보관·거절 이유에서 반복되는 취향을 규칙으로 취향 메모에 더한다 (새 이유 2건 이상일 때 Sonnet 1회)"),
    "watch-terms": (cmd_watch_terms, "아이디어 본문으로 한국어 감시 검색어를 쓴다 (Haiku). 기본은 없거나 낡은 것, idea_id를 주면 그 아이디어"),
    "run-events": (cmd_run_events, "대기 중인 에이전트 이벤트(탐색·기술 조사·회사 기술 조사)를 처리한다 (주간 예산 안에서)"),
    "retry-failed": (cmd_retry_failed, "오류로 실패한 에이전트 이벤트를 대기로 되돌린다 (새 thread로 다시 돈다)"),
    "retire-agent-ideas": (cmd_retire_agent_ideas, "에이전트가 카드 초안으로 만든 예전 아이디어를 폐지 표시한다 (지우지 않음, 화면·탐색 기준에서 빠짐, LLM 없음, 여러 번 돌려도 같다)"),
    "eval-export": (cmd_eval_export, "평가 라벨 파일(data/eval/*.csv)을 만든다"),
    "eval-run": (cmd_eval_run, "라벨로 평가를 돌린다 (평가용 DB 사본에서, LangSmith 실험)"),
    "pipeline-submit": (cmd_pipeline_submit, "대기 중인 A·C·B·T단계 일을 배치로 낸다 (주간 예산 확인 후)"),
    "pipeline-poll": (cmd_pipeline_poll, "끝난 배치를 회수해 적용하고, 다음 단계에 생긴 일을 낸다"),
    "pipeline-run": (cmd_pipeline_run, "제출·회수를 낼 일이 없거나 최대 대기 시간까지 반복한다"),
    "themes": (cmd_themes, "T단계만: 판정 통과 회사의 한 줄 요약을 아이템 주제로 묶는다 (분석 화면용, 주간 예산 확인 후)"),
    "pipeline-status": (cmd_pipeline_status, "배치·단계별 대기 건수 (API 호출 없음)"),
    "pending": (cmd_pending, "승인 대기 목록"),
    "decide": (cmd_decide, "승인 대기 1건에 결정을 내리고 에이전트를 재개한다 (사람 승인 모드, 또는 남은 대기)"),
    "digest": (cmd_digest, "주간 소식(새 아이디어) 글을 보인다. --send면 텔레그램으로 보낸다"),
    "telegram-chat-id": (cmd_telegram_chat_id, "봇에게 말을 건 채팅의 id를 보인다 (TELEGRAM_CHAT_ID 찾기)"),
    "serve": (cmd_serve, "웹 화면을 띄운다 (카드·내 아이디어·승인 대기·기록·프로필)"),
    "scheduler": (cmd_scheduler, "정해 둔 시각(settings.yaml schedule)에 회차와 회차 사이 수집을 돌린다 (멈출 때까지)"),
    "export-runs": (cmd_export_runs, "실행 기록 JSON (DB 기록 + LangSmith trace 사본, 기사 원문 없이)"),
    "export-examples": (cmd_export_examples, "공개용 예제 장부(examples/ledger.json)를 만든다 (기사 원문 없이)"),
    "load-examples": (cmd_load_examples, "예제 장부를 빈 DB에 넣는다"),
    "replay": (cmd_replay, "새 DB(<db>_replay)에 예제를 넣고 시나리오를 실제 API로 돈다 (ANTHROPIC_API_KEY 필요)"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idea-radar")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        p = sub.add_parser(name, help=help_text)
        if name == "import-go":
            p.add_argument("--dsn", help="Go 장부 DSN (기본: settings.yaml go_ledger.dsn)")
        if name == "collect":
            p.add_argument("--only", help="이 소스만 (쉼표로 구분한 source_id)")
            p.add_argument("--often", action="store_true",
                           help="settings.yaml collect_often.sources만 (회차 사이 수집, 회차가 돌고 있으면 건너뜀)")
        if name == "rejudge":
            p.add_argument("--dry-run", action="store_true", help="바꾸지 않고 몇 건이 바뀌는지만 보인다")
        if name == "set-profile":
            p.add_argument("path", nargs="?", help="프로필 YAML 경로")
        if name in ("explore", "techcheck"):
            p.add_argument("company_id", type=int)
        if name == "validate":
            p.add_argument("idea_id", type=int)
        if name == "eval-export":
            p.add_argument("kind", choices=["explore", "overlap", "pairwise"])
            p.add_argument("--n", type=int, default=40)
        if name == "eval-run":
            p.add_argument("kind", choices=["explore", "overlap", "pairwise"])
            p.add_argument("--limit", type=int)
        if name == "match-watch":
            p.add_argument("--days", type=int, help="최근 며칠 안에 들어온 회사 (기본: settings.yaml watch.since_days)")
        if name == "run-events":
            p.add_argument("--limit", type=int, default=10)
        if name == "retry-failed":
            p.add_argument("--kinds", help="이 종류만 (쉼표: explore,validate,techcheck,watch)")
        if name == "cycle":
            p.add_argument("--only", help="수집할 소스 id (쉼표)")
            p.add_argument("--skip-collect", action="store_true")
            p.add_argument("--no-agent", action="store_true", help="에이전트 이벤트는 돌리지 않는다")
            p.add_argument("--limit", type=int, default=10, help="에이전트 이벤트 최대 건수")
        if name == "export-runs":
            p.add_argument("--out", help="기본 data/runs/runs.json")
            p.add_argument("--run", type=int, action="append", help="agent_runs id (여러 번)")
            p.add_argument("--no-langsmith", action="store_true")
        if name == "export-examples":
            p.add_argument("--n", type=int, default=300)
        if name == "replay":
            p.add_argument("--scenario", help="시나리오 YAML (기본 examples/scenario.yaml)")
            p.add_argument("--here", action="store_true", help="새 DB 대신 지금 DB(비어 있어야 함)에 넣는다")
        if name == "pipeline-submit":
            p.add_argument("--stage", action="append", choices=["a", "c", "b", "t"], help="이 단계만 (여러 번 줄 수 있다)")
        if name in ("brief", "watch-terms"):
            p.add_argument("idea_id", type=int, nargs="?")
            p.add_argument("--limit", type=int, help="최대 건수 (기본: settings.yaml brief·watch_terms의 cycle_limit)")
        if name == "watch-check":
            p.add_argument("--limit", type=int, help="최대 건수 (기본: settings.yaml watch.cycle_limit)")
        if name == "prefs":
            p.add_argument("--force", action="store_true", help="새 이유가 1건이어도 돈다")
        if name == "digest":
            p.add_argument("--send", action="store_true", help="텔레그램으로 보내고 이번 주로 기록한다")
        if name == "themes":
            p.add_argument("--rebuild", action="store_true", help="주제를 모두 지우고 처음부터 다시 만든다")
        if name == "pipeline-poll":
            p.add_argument("--no-submit", action="store_true", help="회수만 하고 다음 단계는 내지 않는다")
        if name == "decide":
            p.add_argument("action_id", type=int)
            p.add_argument("decision", choices=["approve", "edit", "reject"])
            p.add_argument("--message", help="거절 사유")
            p.add_argument("--args-file", help="edit: 고친 도구 인자 JSON 파일")
        if name == "scheduler":
            p.add_argument("--run-now", action="store_true", help="시작하자마자 회차를 한 번 돌린다")
        if name == "serve":
            p.add_argument("--host", help="기본: settings.yaml web.host")
            p.add_argument("--port", type=int, help="기본: settings.yaml web.port")
    args = parser.parse_args(argv)
    settings = config.load()
    return COMMANDS[args.command][0](settings, args)


if __name__ == "__main__":
    sys.exit(main())
