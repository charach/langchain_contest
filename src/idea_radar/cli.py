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


COMMANDS = {
    "migrate": (cmd_migrate, "DB 스키마를 최신으로 올린다"),
    "check": (cmd_check, "설정·키·DB 상태를 확인한다"),
    "sync-sources": (cmd_sync_sources, "config/sources.csv를 DB에 맞춘다"),
    "import-go": (cmd_import_go, "Go 레이더 장부 사본에서 수집 허가 소스의 데이터만 가져온다"),
    "set-profile": (cmd_set_profile, "프로필 YAML(기본 data/profile.yaml)을 DB에 넣는다"),
    "explore": (cmd_explore, "회사 1곳으로 탐색 에이전트를 돌린다 (주간 예산 확인 후)"),
    "validate": (cmd_validate, "내 아이디어 1개로 검증 에이전트를 돌린다 (주간 예산 확인 후)"),
    "pending": (cmd_pending, "승인 대기 목록"),
    "decide": (cmd_decide, "승인 대기 1건에 결정을 내리고 에이전트를 재개한다"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idea-radar")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        p = sub.add_parser(name, help=help_text)
        if name == "import-go":
            p.add_argument("--dsn", help="Go 장부 DSN (기본: settings.yaml go_ledger.dsn)")
        if name == "set-profile":
            p.add_argument("path", nargs="?", help="프로필 YAML 경로")
        if name == "explore":
            p.add_argument("company_id", type=int)
        if name == "validate":
            p.add_argument("idea_id", type=int)
        if name == "decide":
            p.add_argument("action_id", type=int)
            p.add_argument("decision", choices=["approve", "edit", "reject"])
            p.add_argument("--message", help="거절 사유")
            p.add_argument("--args-file", help="edit: 고친 도구 인자 JSON 파일")
    args = parser.parse_args(argv)
    settings = config.load()
    return COMMANDS[args.command][0](settings, args)


if __name__ == "__main__":
    sys.exit(main())
