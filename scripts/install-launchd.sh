#!/bin/sh
# macOS에서 아이디어 레이더를 상시 돌린다 (docs/DEPLOY.md "macOS"): 웹 화면(serve)과 스케줄러(scheduler)를
# launchd 사용자 작업으로 등록한다. 로그인한 사용자로 돌고, 꺼지면 다시 뜬다 (KeepAlive).
#
#   scripts/install-launchd.sh            설치 (다시 실행하면 새 설정으로 바꿔 끼운다)
#   scripts/install-launchd.sh uninstall  내리고 지운다
#   HOST=0.0.0.0 scripts/install-launchd.sh   웹 화면을 집 네트워크에 연다 (기본 127.0.0.1)
#
# 예전 방식(회차·수집을 시각별 작업 local.idea-radar.cycle·.collect로 등록)이 있으면 회차가 두 번 돌므로 멈춘다.
# REPLACE_OLD=1을 주면 그 둘을 내리고 지운 뒤 설치한다.
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
HOST=${HOST:-127.0.0.1}
NAMES="serve scheduler"
OLD="cycle collect"

if [ "$(uname)" != "Darwin" ]; then
  echo "macOS 전용이다. Linux는 docs/DEPLOY.md의 systemd 예를 쓴다." >&2
  exit 1
fi

# bootout은 바로 돌아오지만 작업은 조금 뒤에 내려간다. 다 내려가기 전에 bootstrap하면 "5: Input/output error"
stop() {  # $1 = label
  launchctl bootout "$DOMAIN/$1" 2>/dev/null || true
  i=0
  while launchctl print "$DOMAIN/$1" >/dev/null 2>&1 && [ $i -lt 40 ]; do sleep 0.25; i=$((i + 1)); done
}

unload() {  # $1 = 이름
  stop "local.idea-radar.$1"
  rm -f "$AGENTS/local.idea-radar.$1.plist"
}

if [ "${1:-}" = "uninstall" ]; then
  for n in $NAMES; do unload "$n"; echo "내림: local.idea-radar.$n"; done
  exit 0
fi

if [ ! -x "$ROOT/.venv/bin/idea-radar" ]; then
  echo "$ROOT/.venv가 없다. 먼저 make setup (또는 uv sync)." >&2
  exit 1
fi

for n in $OLD; do
  if [ -f "$AGENTS/local.idea-radar.$n.plist" ]; then
    if [ "${REPLACE_OLD:-}" = "1" ]; then
      unload "$n"; echo "예전 작업 내림: local.idea-radar.$n"
    else
      echo "예전 작업 local.idea-radar.$n 이 있다. 스케줄러와 같이 두면 회차가 두 번 돈다." >&2
      echo "바꾸려면: REPLACE_OLD=1 $0" >&2
      exit 1
    fi
  fi
done

# launchd는 로그인 셸의 PATH를 받지 않는다. Homebrew PostgreSQL 18과 uv가 있는 곳을 넣는다
PATHV="/opt/homebrew/bin:/opt/homebrew/opt/postgresql@18/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
mkdir -p "$AGENTS" "$ROOT/data/logs"
for n in $NAMES; do
  label="local.idea-radar.$n"
  sed -e "s|__ROOT__|$ROOT|g" -e "s|__PATH__|$PATHV|g" -e "s|__HOST__|$HOST|g" \
    "$ROOT/deploy/launchd/$label.plist" > "$AGENTS/$label.plist"
  plutil -lint "$AGENTS/$label.plist" >/dev/null
  stop "$label"
  launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist" 2>/dev/null \
    || { sleep 2; launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist"; }
  echo "올림: $label (로그 data/logs/$n.log)"
done
echo "웹 화면: http://$HOST:$("$ROOT/.venv/bin/python" -c 'from idea_radar import config; print(config.load()["web"]["port"])')"
