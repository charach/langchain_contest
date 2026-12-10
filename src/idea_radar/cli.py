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


COMMANDS = {
    "migrate": (cmd_migrate, "DB 스키마를 최신으로 올린다"),
    "check": (cmd_check, "설정·키·DB 상태를 확인한다"),
    "sync-sources": (cmd_sync_sources, "config/sources.csv를 DB에 맞춘다"),
    "import-go": (cmd_import_go, "Go 레이더 장부 사본에서 수집 허가 소스의 데이터만 가져온다"),
    "set-profile": (cmd_set_profile, "프로필 YAML(기본 data/profile.yaml)을 DB에 넣는다"),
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
    args = parser.parse_args(argv)
    settings = config.load()
    return COMMANDS[args.command][0](settings, args)


if __name__ == "__main__":
    sys.exit(main())
