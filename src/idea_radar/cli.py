"""명령줄: idea-radar <명령>."""

from __future__ import annotations

import argparse
import sys

from . import config, db


def cmd_migrate(settings: config.Settings) -> int:
    with db.connect(settings.dsn) as conn:
        done = db.migrate(conn)
    print("적용: " + ", ".join(done) if done else "적용할 마이그레이션 없음")
    return 0


def cmd_check(settings: config.Settings) -> int:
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


COMMANDS = {
    "migrate": (cmd_migrate, "DB 스키마를 최신으로 올린다"),
    "check": (cmd_check, "설정·키·DB 상태를 확인한다"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idea-radar")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        sub.add_parser(name, help=help_text)
    args = parser.parse_args(argv)
    settings = config.load()
    return COMMANDS[args.command][0](settings)


if __name__ == "__main__":
    sys.exit(main())
