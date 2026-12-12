# 아이디어 레이더

갓 투자받은 해외 스타트업에서 내 창업 아이템을 찾아 주는 개인 에이전트.
2026 LangChain Personal Agent Hackathon 출품작.

수집을 허가한 해외 현지 매체(일본·중국·싱가포르·프랑스·네덜란드·중동 등)의 투자 소식과 피칭·해커톤 수상작을 모은다. 그중 내가 작은 팀으로 할 수 있는 **사업**, 나에게 신박한 **아이디어**, 직접은 못 해도 정말 **혁신**적인 것을 골라 **인사이트 카드**로 만들고, 사업·아이디어 카드는 **내 아이디어**로 등록한다 (혁신 카드는 참고용). 아이디어마다 내 DB의 회사들과 비교한 **분석**(비슷한 서비스·좋은 점·추천, 줄글)을 바로 쓰고, Deep Agent가 가설·증거·반론·자기 점검 순서로 **검증 메모**까지 쓴 뒤, 이후 들어오는 회사가 어느 가설을 흔드는지 지켜본다. 에이전트가 내 아이디어 목록이나 메모를 바꾸려면 서버 검사(judge)를 통과해야 하고, 통과하면 자동으로 반영된다 (`agent.auto_approve: false`면 사람이 승인).

## 상태

개발 중. 수집·배치 판정·탐색/검증/감시 에이전트·특허·논문·웹 화면·텔레그램·예제 재생까지 구현했고, 2026-12-12부터 Mac mini에서 웹 서버가 상시 돈다 (정기 회차는 아직 등록 전).

## 실행 (개발)

```sh
uv sync                      # 의존성 (버전 고정)
createdb -h /tmp idea_radar  # Homebrew PostgreSQL 18
uv run idea-radar migrate    # 스키마
uv run idea-radar check      # 설정·키·DB 상태
uv run idea-radar sync-sources   # config/sources.csv → DB
uv run idea-radar import-go      # Go 장부 사본(go_ledger DB)에서 허가 소스 데이터만 가져오기
uv run idea-radar set-profile    # data/profile.yaml(예시: config/profile.example.yaml)을 DB에 넣기
uv run idea-radar explore <company_id>   # 탐색 에이전트 1회 (주간 예산 확인 후)
uv run idea-radar validate <idea_id>     # 검증 에이전트 1회 (주간 예산 확인 후)
uv run idea-radar analyze [<idea_id>]    # 아이디어 분석(줄글, 내 DB만). 기본은 분석이 없거나 낡은 것
uv run idea-radar pending                # 승인 대기 목록 (사람 승인 모드)
uv run idea-radar decide <action_id> approve|reject|edit [--message ...] [--args-file ...]
uv run idea-radar collect [--only a,b]   # 허가 소스 수집 → 중복·상태 → 사전 차단 → 원문 보강
uv run idea-radar pipeline-run           # A 추출 → C 추천 → B 소개·한국 비교 (배치, 예산 확인 후)
uv run idea-radar pipeline-status        # 배치·대기 건수 (API 호출 없음)
uv run idea-radar themes [--rebuild]     # 판정 통과 회사의 한 줄 요약을 아이템 주제로 묶기 (분석 화면용, 배치)
uv run idea-radar match-watch            # 검증 메모의 감시 키워드로 감시 이벤트
uv run idea-radar run-events             # 대기 이벤트(탐색·검증·감시)를 예산 안에서 처리
uv run idea-radar retry-failed [--kinds validate]   # 오류로 실패한 이벤트를 대기로 되돌리기
uv run idea-radar cycle [--no-agent]     # 수집 → 배치 → 감시 매칭 → 이벤트 → 분석을 한 회차로 차례로
uv run idea-radar serve                  # 웹 화면 http://127.0.0.1:8090 (분석: /analysis)
                                         #   텔레그램 키가 있으면 봇 받기와 월요일 09:00 주간 소식도 한다
uv run idea-radar digest [--send]        # 주간 소식(새 아이디어) 글을 보이고, --send면 텔레그램으로 보낸다
uv run idea-radar telegram-chat-id       # 봇에게 말을 건 뒤 실행하면 TELEGRAM_CHAT_ID로 쓸 채팅 id를 보인다
uv run idea-radar eval-export explore|overlap|pairwise   # 라벨 파일 → eval-run
uv run idea-radar export-runs            # 실행 기록 JSON (DB + LangSmith trace 사본)
uv run pytest
```

## 정기 실행

새벽에 한 회차를 돌린다 (예: crontab, 매일 04:30 KST). 각 단계가 주간 예산을 확인하므로 넘으면 다음 회차로 미룬다.

```
30 4 * * * cd ~/code/langchain_contest && mkdir -p data/logs && uv run idea-radar cycle >> data/logs/cycle.log 2>&1
```

## 재현 (심사용)

```sh
export ANTHROPIC_API_KEY=sk-ant-...   # 또는 IDEA_RADAR_SECRETS_FILE=KEY=VALUE 키 파일 경로

make replay                   # 예제 장부로 시나리오를 실제 API로 실행 (약 $1~2)

docker compose up -d --build  # postgres:18 + 웹 화면 (http://localhost:8000)
make docker-replay            # 컨테이너 안에서 같은 시나리오. 끝나면 웹 화면에서 결과를 본다
make docker-reset             # 컨테이너 DB를 비운다 (시나리오를 처음부터 다시 돌릴 때)
```

모델은 `claude-sonnet-5-5`(에이전트·분석·B·C단계)와 `claude-haiku-5-5`(A단계·감시 키워드)를 쓴다. 키의 조직에서 웹 검색이 켜져 있어야 검증 메모의 웹 근거가 나온다.

시나리오(`examples/scenario.yaml`)는 카드 → 검증 메모 → 침묵(관심 없음) → 보류(정보 부족) → 승인 거절(사람 승인 모드) → 감시 순서로, 실행 기록에 행동·침묵·보류·승인 거절이 모두 남는다.
`examples/ledger.json`은 회사 252곳의 예제 장부다 (수집을 허가한 소스만). 기사 원문은 넣지 않았다 (제목·링크·짧은 인용만).

키는 `~/.config/langchain-contest/secrets.env`에 `KEY=VALUE`로 둔다 (`ANTHROPIC_API_KEY`, `LANGSMITH_API_KEY`, `KIPRIS_SERVICE_KEY`, `OPENALEX_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
텔레그램: @BotFather에서 봇을 만들어 토큰을 `TELEGRAM_BOT_TOKEN`에 넣고, 봇에게 아무 말이나 보낸 뒤 `idea-radar telegram-chat-id`로 나온 id를 `TELEGRAM_CHAT_ID`에 넣는다.

## 문서

- [docs/DESIGN.md](docs/DESIGN.md): 설계 기준 (작품, 구조, 파이프라인, 데이터, 에이전트, 화면, 시나리오)
- [docs/CONTEST.md](docs/CONTEST.md): 대회 요건, 심사, 제출 체크리스트
- [docs/PLAN.md](docs/PLAN.md): 결정, 일정, 비용 계산, 위험
