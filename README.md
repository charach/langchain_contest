# 아이디어 레이더

갓 투자받은 해외 스타트업에서 내 창업 아이템을 찾아 주는 개인 에이전트.
2026 LangChain Personal Agent Hackathon 출품작.

수집을 허가한 해외 현지 매체(일본·중국·싱가포르·프랑스·네덜란드·중동 등)의 투자 소식(시리즈 A·2천만 달러까지)과 피칭 대회 수상작을 모은다. 그중 내가 작은 팀으로 할 수 있는 **사업**, 나에게 신박한 **아이디어**, 직접은 못 해도 정말 **혁신**적인 것을 골라 **인사이트 카드**로 만든다. 카드에는 **한국에서 비슷한 곳**(이름·무엇이 비슷한지·한국 기사 인용)과 **한국에서의 차별점**이 붙는다. 카드를 보고 떠올린 것이나 내 생각은 내가 직접 **내 아이디어**로 등록하고 (에이전트가 아이디어를 대신 써서 등록하지 않는다), 등록한 아이디어마다 Deep Agent가 **기술 가능성 조사**를 한다: "이걸 혼자서 Claude Code로 핵심 기능까지 만드는 데 얼마나 걸리나, 막히는 곳은 어디인가". 결과는 **기술 메모**(핵심 기술과 현재 수준 · 가져다 쓸 것 · 건당 원가 · 가장 어려운 부분 · **기간 등급** · 먼저 만들 범위 · 내가 직접 구할 것 · 확인 못 한 것)이다. 기간 등급은 `2주 이내`·`1개월`·`3개월`·`6개월 이상`·`혼자서는 어려움` 다섯 가지로, 혼자 사이드로 만들 때 아이디어의 핵심 기능이 실제 입력에서 쓸 만하게 돌 때까지의 거친 기간이다 (범위를 좁힌다고 짧아지지 않는다. 근거는 메모에 있다). 등급이 3개월 이하면 Claude Code에 붙여 넣을 **작업 지시서**를 쓴다. 기술 미지수가 없는 아이디어는 조사하지 않고 이유와 등급만 남긴다. 한국에서 비슷한 곳·특허·논문은 판단 조건이 아니라 참고 자료로 보이고, 이후 들어오는 회사 중 겹치는 곳은 Haiku 1회로 걸러 아이디어의 참고 목록에 더한다. 카드가 된 회사마다 Deep Agent가 **회사 기술 조사**도 한다: "이 회사가 내세운 핵심 기술이 지금 수준으로 정말 가능한가" → `가능`·`과장 가능성`·`판단 불가`와 근거(기사 인용·논문·웹), 그 회사가 넘어야 할 가장 어려운 부분 (카드·회사 장부에 배지). 에이전트가 카드를 확정하거나 메모를 바꾸려면 서버 검사(judge)를 통과해야 하고, 통과하면 자동으로 반영된다 (`agent.auto_approve: false`면 사람이 승인, 범위는 아래 "자동 승인의 범위").

## 상태

개발 중. 수집·배치 판정·탐색/기술 조사 에이전트·감시 거르기·특허·논문·웹 화면·텔레그램·예제 재생까지 구현했고 (2026-12-13 방향을 기술 가능성 조사로 좁힘, `docs/SERVICE.md`), 2026-12-12부터 Mac mini에서 웹 서버가 상시 돌고, 2026-12-13부터 매일 06:00 정기 회차(`idea-radar cycle`, launchd)가 돈다.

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
uv run idea-radar validate <idea_id>     # 기술 조사 에이전트 1회 (주간 예산 확인 후)
uv run idea-radar techcheck <company_id> # 회사 기술 조사 에이전트 1회 (카드가 된 회사, 주간 예산 확인 후)
uv run idea-radar techcheck-fill         # 카드는 있는데 회사 기술 조사가 없는 회사에 대기 이벤트 (LLM 없음, 회차도 한다)
uv run idea-radar brief [<idea_id>]      # 기술 메모 → 작업 지시서 (기간 등급이 3개월 이하일 때만)
uv run idea-radar pending                # 승인 대기 목록 (사람 승인 모드)
uv run idea-radar decide <action_id> approve|reject|edit [--message ...] [--args-file ...]
uv run idea-radar collect [--only a,b]   # 허가 소스 수집 → 중복·상태 → 사전 차단 → 원문 보강
uv run idea-radar pipeline-run           # A 추출 → C 추천 → B 소개·한국 비교 (배치, 예산 확인 후)
uv run idea-radar pipeline-status        # 배치·대기 건수 (API 호출 없음)
uv run idea-radar themes [--rebuild]     # 판정 통과 회사의 한 줄 요약을 아이템 주제로 묶기 (분석 화면용, 배치)
uv run idea-radar watch-terms [<idea_id>]   # 아이디어 본문 → 한국어 감시 검색어 (Haiku)
uv run idea-radar match-watch            # 감시 검색어로 새 회사 찾기 → 감시 이벤트 (LLM 없음)
uv run idea-radar watch-check [--limit N]   # 감시 이벤트를 Haiku 1회로 거르기 → 겹치면 참고 목록에 더함
uv run idea-radar run-events             # 대기 이벤트(탐색·기술 조사·회사 기술 조사)를 예산 안에서 처리
uv run idea-radar retry-failed [--kinds validate]   # 오류로 실패한 이벤트를 대기로 되돌리기
uv run idea-radar cycle [--no-agent]     # 수집 → 배치 → 감시 검색어 → 감시 매칭 → 감시 거르기 → 취향 정리 → 회사 기술 조사 채우기 → 이벤트 → 작업 지시서
uv run idea-radar serve                  # 웹 화면 http://127.0.0.1:8090 (통계: /analysis)
                                         #   텔레그램 키가 있으면 봇 받기와 월요일 09:00 주간 소식도 한다
uv run idea-radar digest [--send]        # 주간 소식(새 아이디어) 글을 보이고, --send면 텔레그램으로 보낸다
uv run idea-radar telegram-chat-id       # 봇에게 말을 건 뒤 실행하면 TELEGRAM_CHAT_ID로 쓸 채팅 id를 보인다
uv run idea-radar eval-export explore|overlap|pairwise   # 라벨 파일 → eval-run (overlap = 감시 거르기, pairwise = 단일 호출 vs 기술 조사)
uv run idea-radar export-runs            # 실행 기록 JSON (DB + LangSmith trace 사본)
uv run pytest
```

## 자동 승인의 범위

자동 승인(`agent.auto_approve: true`, 기본)으로 사람 없이 반영되는 것은 이 앱의 DB 안에서만 바뀌는 네 가지뿐이다: 카드 확정(에이전트의 `propose_card`), 기술 메모 저장, 회사 기술 조사 저장(회사 장부의 판정), 취향 메모에 규칙 한 줄 더하기(에이전트의 메모 쓰기·취향 정리). 넷 모두 서버 검사(judge: 인용이 원문에 있나, id가 맞나, 링크가 이 조사의 검색 결과에 있나, 메모 줄 형식 등)를 통과해야 하고, 통과하지 못하면 사유와 함께 에이전트에 돌려보낸다. 에이전트에는 바깥으로 무언가를 보내는 도구가 없다 (도구는 장부 읽기와 웹·논문·특허 검색뿐이다). 바깥으로 나가는 것은 텔레그램뿐이고, 에이전트가 정하지 않는다: `idea-radar digest --send`로 사람이 보내거나, 사람이 켠 `serve`가 설정한 시각(월요일 09:00 KST)에 주간 소식을, 봇에게 글을 보내면 등록 확인 답장을 사용자 자신의 채팅(`TELEGRAM_CHAT_ID`) 하나로만 보낸다 (키가 없거나 `telegram.enabled: false`면 보내지 않는다. `make replay`는 텔레그램을 보내지 않는다). `agent.auto_approve: false`로 두면 위 네 가지가 모두 승인 대기로 멈추고 사람이 결정한다 (`idea-radar pending` / `decide`, 취향 정리 규칙은 프로필 화면의 [반영]).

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

모델은 `claude-sonnet-5-5`(에이전트·작업 지시서·B·C단계)와 `claude-haiku-5-5`(A단계·감시 검색어·감시 거르기)를 쓴다. 키의 조직에서 웹 검색이 켜져 있어야 기술 메모의 웹 근거(가져다 쓸 것의 링크 등)가 나온다. `KIPRIS_SERVICE_KEY`가 없으면 특허는 "확인 안 함(키 없음)"으로 남는다.

시나리오(`examples/scenario.yaml`)는 카드 → 기술 메모 → 그 카드 회사의 회사 기술 조사 → 침묵(관심 없음) → 보류(정보 부족) → 승인 거절(사람 승인 모드) → 거절과 비슷한 회사 탐색(앞의 거절을 들어 침묵) → 기술 조사 건너뜀(직접 등록한 흔한 기술 아이디어) → 기술 조사(직접 등록한 센서·설비 연동 아이디어) → 감시 거르기 순서로, 실행 기록에 행동·침묵·보류·승인 거절과 그 반영, 여러 기간 등급이 남게 짰다 (LLM 판단이라 결과는 재생마다 다를 수 있다).
`examples/ledger.json`은 회사 185곳의 예제 장부다 (수집을 허가한 소스만). 기사 원문은 넣지 않았다 (제목·링크·짧은 인용만).

키는 `~/.config/langchain-contest/secrets.env`에 `KEY=VALUE`로 둔다 (`ANTHROPIC_API_KEY`, `LANGSMITH_API_KEY`, `KIPRIS_SERVICE_KEY`, `OPENALEX_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
텔레그램: @BotFather에서 봇을 만들어 토큰을 `TELEGRAM_BOT_TOKEN`에 넣고, 봇에게 아무 말이나 보낸 뒤 `idea-radar telegram-chat-id`로 나온 id를 `TELEGRAM_CHAT_ID`에 넣는다.

## 문서

- [docs/DESIGN.md](docs/DESIGN.md): 설계 기준 (작품, 구조, 파이프라인, 데이터, 에이전트, 화면, 시나리오)
- [docs/CONTEST.md](docs/CONTEST.md): 대회 요건, 심사, 제출 체크리스트
- [docs/PLAN.md](docs/PLAN.md): 결정, 일정, 비용 계산, 위험
