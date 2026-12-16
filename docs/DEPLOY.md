# 배포·운영

아이디어 레이더를 내 컴퓨터나 집 서버에 두고 상시 돌리는 방법. 처음 써 보는 거라면 [README 빠른 시작](../README.md#빠른-시작-docker)부터.

## 구성

어디서 돌리든 PostgreSQL 18과 프로세스 두 개다.

| 프로세스 | 명령 | 하는 일 |
|---|---|---|
| 웹 화면 | `idea-radar serve` | 카드함·내 아이디어·회사 장부·실행 기록·프로필 화면. 텔레그램 키가 있으면 봇 받기(아이디어 등록·카드 반응 버튼)와 월요일 09:00 주간 소식도 한다 |
| 스케줄러 | `idea-radar scheduler` | `config/settings.yaml`의 `schedule` 시각에 회차(`cycle`)와 회차 사이 수집(`collect --often`)을 하위 프로세스로 돌린다 |

- **회차**(기본 매일 06:00 KST): 수집 → 배치 판정(A 추출·C 추천·B 회사 소개·한국 비교) → 감시 → 취향 정리 → 회사 기술 조사 채우기 → 에이전트 이벤트(탐색·기술 조사, 최대 10건) → 작업 지시서. 각 단계는 실행 전에 주간 예산을 확인하고, 모자라면 다음 회차로 미룬다.
- 회차와 수집이 겹치지 않게 DB 잠금을 잡는다. 스케줄러가 꺼져 있던 동안 지난 시각은 몰아서 돌리지 않고 다음 시각을 기다린다.
- 데이터: DB, 그리고 `data/`(로그·평가 파일·실행 기록 내보내기). 둘 다 레포에 올리지 않는다.

## Docker (권장)

```sh
cp config/secrets.example.env .env    # 키를 채운다. docker compose가 .env를 읽는다
make up                               # docker compose up -d --build : db · app(웹 화면) · scheduler
make logs                             # 웹 화면·스케줄러 로그
```

- 웹 화면은 <http://localhost:8000>. 포트를 바꾸려면 `.env`에 `IDEA_RADAR_PORT=8090`.
- 첫 회차를 바로: `docker compose exec scheduler idea-radar cycle`. 스케줄러를 띄울 때부터 돌리려면 `docker-compose.yml`의 scheduler `command`에 `--run-now`를 붙인다.
- `app`이 뜰 때 마이그레이션을 하고, `scheduler`는 `app`이 정상으로 뜬 뒤에 뜬다. 셋 다 `restart: unless-stopped`라 컴퓨터를 다시 켜도 Docker가 올린다.
- 키 파일을 따로 두고 싶으면 `.env` 대신 `IDEA_RADAR_SECRETS_FILE=/경로/secrets.env make up`. 환경 변수가 키 파일보다 먼저다.
- 상태 확인: `docker compose exec app idea-radar check` (키는 있음·없음만 보인다).

**업데이트**

```sh
git pull --ff-only && make up         # 이미지를 다시 만들고, app이 뜰 때 새 마이그레이션을 적용한다
```

**백업·복원**

```sh
docker compose exec -T db pg_dump -U radar -Fc idea_radar > idea_radar-$(date +%Y%m%d).dump
docker compose exec -T db pg_restore -U radar -d idea_radar --clean < idea_radar-YYYYMMDD.dump
```

**처음부터 다시**: `make docker-reset` (DB 볼륨을 지운다. 모은 데이터도 사라진다).

## macOS (launchd)

Docker 없이 Mac에서 돌린다. 지은이는 Mac mini에서 이렇게 돌린다.

```sh
brew install postgresql@18 uv
brew services start postgresql@18
mkdir -p ~/.config/langchain-contest && chmod 700 ~/.config/langchain-contest
cp config/secrets.example.env ~/.config/langchain-contest/secrets.env   # 키를 채운다
chmod 600 ~/.config/langchain-contest/secrets.env
make setup             # uv sync → createdb idea_radar → 마이그레이션 → 소스 동기화 → 상태 확인
make install-launchd   # serve·scheduler를 launchd 사용자 작업으로 등록 (KeepAlive)
```

- DB 주소 기본값은 Homebrew 소켓(`postgres:///idea_radar?host=/tmp`)이다. 다르면 `config/settings.yaml`의 `db.dsn`을 고치거나 `IDEA_RADAR_DSN`을 준다.
- 웹 화면은 <http://127.0.0.1:8090>. 집 네트워크의 다른 기기(휴대폰 등)에서 보려면 `HOST=0.0.0.0 make install-launchd`. 인증이 없는 화면이니 공유기 밖으로 열지 않는다.
- 로그: `data/logs/serve.log`, `data/logs/scheduler.log` (회차 출력도 여기에 남는다).
- 업데이트: `make update` (git pull → uv sync → 마이그레이션 → 두 작업 다시 띄우기).
- 내리기: `make uninstall-launchd`.
- 예전 방식(회차·수집을 시각별 작업 `local.idea-radar.cycle`·`.collect`로 등록)으로 돌리던 Mac이면 설치 스크립트가 멈춘다 (같이 두면 회차가 두 번 돈다). 바꾸려면 `REPLACE_OLD=1 make install-launchd`.
- Mac이 잠자는 동안에는 돌지 않는다. 상시 돌리려면 시스템 설정에서 잠자기를 끈다.

## Linux (systemd)

Docker를 쓰지 않는다면 사용자 서비스 두 개로 돌린다. PostgreSQL 18과 uv를 설치하고, 레포에서 `uv sync`, `createdb idea_radar`, `uv run idea-radar migrate`를 한 뒤:

```ini
# ~/.config/systemd/user/idea-radar-serve.service
[Unit]
Description=Idea Radar web
After=network-online.target

[Service]
WorkingDirectory=%h/idea-radar
Environment=IDEA_RADAR_DSN=postgresql:///idea_radar?host=/var/run/postgresql
ExecStart=%h/idea-radar/.venv/bin/idea-radar serve
Restart=always

[Install]
WantedBy=default.target
```

`idea-radar-scheduler.service`는 같은 내용에 `Description`과 `ExecStart=%h/idea-radar/.venv/bin/idea-radar scheduler`만 바꾼다.

```sh
systemctl --user daemon-reload
systemctl --user enable --now idea-radar-serve idea-radar-scheduler
loginctl enable-linger $USER          # 로그아웃해도 계속 돈다
journalctl --user -u idea-radar-scheduler -f
```

키는 `~/.config/langchain-contest/secrets.env`(기본 위치)나 `Environment=`로 준다.

## 일정 바꾸기

`config/settings.yaml`:

```yaml
schedule:
  tz: Asia/Seoul
  cycle_at: "06:00"                          # 매일 회차
  collect_often_hours: [2, 10, 14, 18, 22]   # 회차 사이 수집 (collect_often.sources만). 빈 목록이면 안 한다
```

바꾼 뒤 스케줄러를 다시 띄운다 (Docker `docker compose restart scheduler`, macOS `make update`, Linux `systemctl --user restart idea-radar-scheduler`). 주간 소식 시각은 `telegram.digest_weekday`·`digest_hour`.

## 문제 해결

| 증상 | 확인 |
|---|---|
| 카드가 안 생긴다 | `idea-radar check`(키·DB), `idea-radar pipeline-status`(배치 대기), 스케줄러 로그. 첫 회차는 수집·배치에 시간이 걸린다. 프로필의 "관심 없음"이 너무 넓지 않은지 |
| "주간 예산 초과"로 멈춘다 | 최근 7일 지출이 `llm.weekly_budget_usd`를 넘었다. 웹 화면 왼쪽 아래 예산 표시, `/runs#budget`. 상한을 올리거나 기다린다 |
| 기술 메모에 웹 근거·링크가 없다 | 그 API 키의 조직에서 웹 검색이 꺼져 있다 (Claude Console 설정) |
| 특허가 "확인 안 함(키 없음)" | `KIPRIS_SERVICE_KEY`가 없다 (선택) |
| 텔레그램이 조용하다 | 두 키가 다 있는지(`check`), 봇에게 먼저 말을 걸었는지, `telegram.enabled`. 웹 화면 로그에 "텔레그램:" 경고가 있는지 |
| 같은 에이전트 이벤트가 계속 실패 | `idea-radar retry-failed`로 대기로 되돌리면 다음 회차에 새로 돈다 |

## 명령 모음

`uv run idea-radar <명령>` (Docker는 `docker compose exec app idea-radar <명령>`). `--help`로 인자를 본다.

**운영**

```sh
idea-radar check                     # 설정·키(있음/없음)·DB 상태
idea-radar migrate                   # 스키마 마이그레이션
idea-radar serve [--host 0.0.0.0]    # 웹 화면 (기본 127.0.0.1:8090)
idea-radar scheduler [--run-now]     # 정해 둔 시각에 회차·수집 (멈출 때까지)
idea-radar cycle [--no-agent]        # 회차 1번: 수집 → 배치 → 감시 → 취향 정리 → 회사 기술 조사 채우기 → 이벤트 → 작업 지시서
idea-radar collect [--only a,b | --often]   # 수집만
idea-radar set-profile [path]        # 프로필 YAML(기본 data/profile.yaml, 예시 config/profile.example.yaml)을 DB에 (화면에서도 고친다)
idea-radar sync-sources              # config/sources.csv → DB
idea-radar digest [--send]           # 주간 소식 미리보기 / 보내기
idea-radar telegram-chat-id          # 봇에게 말을 건 채팅의 id
idea-radar export-runs               # 실행 기록 JSON (DB + LangSmith trace 사본, 기사 원문 없이)
```

**단계별로 손으로**

```sh
idea-radar pipeline-run              # A 추출 → C 추천 → B 소개·한국 비교 (배치, 예산 확인 후)
idea-radar pipeline-status           # 배치·대기 건수 (API 호출 없음)
idea-radar themes [--rebuild]        # 회사 한 줄 요약을 주제로 묶기 (분석 화면)
idea-radar explore <company_id>      # 탐색 에이전트 1회
idea-radar validate <idea_id>        # 기술 가능성 조사 1회
idea-radar techcheck <company_id>    # 회사 기술 조사 1회
idea-radar techcheck-fill            # 카드는 있는데 회사 기술 조사가 없는 회사에 대기 이벤트
idea-radar brief [<idea_id>]         # 기술 메모 → 작업 지시서 (기간 3개월 이하)
idea-radar watch-terms [<idea_id>]   # 아이디어 → 감시 검색어 (Haiku)
idea-radar match-watch               # 감시 검색어로 새 회사 찾기 (LLM 없음)
idea-radar watch-check               # 감시 이벤트를 Haiku로 걸러 참고 목록에 더함
idea-radar prefs [--force]           # 취향 정리
idea-radar run-events [--limit N]    # 대기 이벤트 처리
idea-radar retry-failed              # 실패한 이벤트를 대기로
idea-radar pending                   # 승인 대기 (사람 승인 모드)
idea-radar decide <action_id> approve|reject|edit [--message ...]
idea-radar rejudge [--dry-run]       # 판정 규칙을 바꾼 뒤 이미 남긴 언급에 다시 적용 (LLM 없음)
```

**예제·평가**

```sh
idea-radar replay [--here]           # 예제 장부로 시나리오 (새 DB <db>_replay, --here는 지금 빈 DB)
idea-radar export-examples           # 공개용 예제 장부 만들기 (기사 원문 없이)
idea-radar load-examples             # 예제 장부를 빈 DB에
idea-radar eval-export explore|overlap|pairwise   # 라벨 파일 (data/eval/*.csv). 웹 /eval에서 라벨을 붙인다
idea-radar eval-run explore|overlap|pairwise      # 평가용 DB 사본에서 평가 (LangSmith 실험)
```

평가(`eval-run`)는 장부 DB를 템플릿으로 사본을 만들므로, 그 순간 원본 DB에 다른 연결(웹 화면 등)이 없어야 한다.
