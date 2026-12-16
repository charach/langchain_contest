# 아이디어 레이더

갓 투자받은 해외 스타트업에서 **내가 할 만한 창업 아이템**을 골라 주는 개인 에이전트.
2026 LangChain Personal Agent Hackathon 출품작이다.

매일 새벽 해외 현지 매체(일본·중국·동남아·유럽·중동·중남미 등, 수집을 허가한 곳만)의 투자 소식을 모은다. 그중 나에게 맞는 회사만 **카드**로 만들어 웹 화면과 텔레그램으로 보여 주고, 나머지는 조용히 넘긴다. 카드에서 떠올린 아이디어를 등록하면 **"혼자 Claude Code로 핵심 기능까지 만드는 데 얼마나 걸리나, 어디서 막히나"**를 조사해 기술 메모와 작업 지시서까지 써 둔다.

## 무엇을 해 주나

| 단계 | 하는 일 | 결과 |
|---|---|---|
| 수집 | 허가한 매체 20여 곳의 투자 기사 (시리즈 A·$20M 이하) | 회사 장부 |
| 거르기 | 규칙 + Claude 배치 판정으로 추리고, 회사 소개·한국 비교를 붙인다 | 추천 회사 |
| ① 탐색 (Deep Agent) | 내 프로필·이력과 비교해 카드로 낼지, 침묵·보류할지 정한다 | **카드** 3종: 사업(내가 만들어 팔 수 있음) · 아이디어(나에게 신박함) · 혁신(직접은 못 해도 참고할 것). 인사이트, 한국에서 비슷한 곳, 한국에서의 차별점 |
| ③-1 회사 기술 조사 | 카드가 된 회사가 내세운 기술이 지금 수준으로 가능한가 | 가능 · 과장 가능성 · 판단 불가 + 근거 |
| ③ 기술 가능성 조사 | 내가 등록한 아이디어를 논문·특허·웹으로 조사 | **기술 메모**: 핵심 기술과 현재 수준, 가져다 쓸 것, 건당 원가, 가장 어려운 부분, **기간 등급**(2주 이내 ~ 혼자서는 어려움) |
| 작업 지시서 | 기간이 3개월 이하면 Claude Code에 붙여 넣을 지시서 | 단계·완료 기준 |
| ⑤ 텔레그램 | 월요일 09:00 주간 소식, 카드 반응 버튼, 봇에게 보내 아이디어 등록 | |
| ⑥ 취향 정리 | 내가 카드를 넘긴 이유가 쌓이면 규칙으로 정리해 다음 탐색에 쓴다 | 취향 메모 |

에이전트는 읽기 도구(장부·논문·특허·웹 검색)만 쓴다. 카드 확정·메모 저장은 서버 검사(judge: 인용이 원문에 있나, id가 맞나, 링크가 실제 검색 결과에 있나)를 통과해야 반영된다. 자세한 범위는 아래 [안전장치](#안전장치).

## 빠른 시작 (Docker)

필요한 것: Docker, [Anthropic API 키](https://console.anthropic.com/).

```sh
git clone https://github.com/charach/langchain_contest.git idea-radar
cd idea-radar
cp config/secrets.example.env .env      # ANTHROPIC_API_KEY= 에 키를 넣는다 (나머지 키는 선택)
make up                                 # = docker compose up -d --build : db · 웹 화면 · 스케줄러
```

1. 웹 화면 <http://localhost:8000> → **프로필**에서 관심 분야·고객·관심 없음·할 수 있는 기술·만드는 방식을 적는다. 탐색은 이 프로필로 판단한다.
2. 첫 회차를 바로 돌린다 (안 돌리면 다음 06:00에 돈다). 처음에는 수집과 배치 판정까지 10~30분쯤 걸린다.
   ```sh
   docker compose exec scheduler idea-radar cycle
   ```
3. 카드함에 카드가 쌓인다. 카드를 보고 [넘기기]·[이미 앎]·[북마크], 떠오른 것은 **내 아이디어 → 직접 등록**. 등록한 아이디어는 다음 회차에 기술 조사를 받는다.

예제 데이터로 먼저 보고 싶으면 빈 DB에서 `make docker-replay`를 돌린다 (회사 185곳 예제 장부로 탐색·기술 조사 시나리오를 실제 API로 실행, 약 $1~2).

macOS에서 Docker 없이 돌리거나 Linux 서버에 두려면 [docs/DEPLOY.md](docs/DEPLOY.md).

## 설정

**키** (`.env` 또는 키 파일, 예시는 [config/secrets.example.env](config/secrets.example.env)). 레포에는 키를 넣지 않는다.

| 키 | 필수 | 없으면 |
|---|---|---|
| `ANTHROPIC_API_KEY` | 예 | 에이전트·배치 판정이 돌지 않는다 (웹 화면만 뜬다). 웹 근거를 쓰려면 그 조직에서 웹 검색을 켠다 |
| `LANGSMITH_API_KEY` | | trace가 LangSmith에 안 올라간다 (실행 기록은 DB에 남는다) |
| `KIPRIS_SERVICE_KEY` | | 특허는 "확인 안 함(키 없음)" |
| `OPENALEX_API_KEY` | | OpenAlex 논문 검색 없이 arXiv만 |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | | 텔레그램 기능 꺼짐 |

**설정 파일** [config/settings.yaml](config/settings.yaml)에서 자주 바꾸는 것:

| 값 | 기본 | 뜻 |
|---|---|---|
| `llm.weekly_budget_usd` | 30 | 최근 7일 API 지출 상한. 배치·에이전트는 실행 전에 남은 예산을 보고, 모자라면 다음 회차로 미룬다 |
| `schedule.cycle_at` | `"06:00"` | 매일 회차 시각 (KST) |
| `schedule.collect_often_hours` | `[2, 10, 14, 18, 22]` | 글이 많은 소스만 회차 사이에 더 수집 (LLM 비용 없음) |
| `agent.auto_approve` | true | false면 카드·메모가 승인 대기로 멈추고 사람이 결정한다 |
| `telegram.base_url` | `""` | 텔레그램 메시지에 넣을 웹 화면 주소 (예: `http://192.168.0.10:8000`) |

**수집 대상**은 [config/sources.csv](config/sources.csv). robots.txt 허용, 이용약관에 자동 수집 금지 없음, AI 이용 거부 표시 없음을 모두 확인한 곳만 켜 두었고, 근거를 각 줄에 적었다. 소스를 더하거나 끄는 데 코드 수정은 필요 없다.

## 텔레그램

1. @BotFather에서 봇을 만들고 토큰을 `TELEGRAM_BOT_TOKEN`에 넣는다.
2. 봇에게 아무 말이나 보낸 뒤 `docker compose exec app idea-radar telegram-chat-id` (로컬은 `uv run idea-radar telegram-chat-id`)로 나온 id를 `TELEGRAM_CHAT_ID`에 넣고 다시 띄운다 (`make up`).

그러면:
- **월요일 09:00 주간 소식**: 요약 1통 + 회사마다 1통 (무엇·고객·투자자·왜 카드·인사이트·한국 비교·회사 기술 조사).
- **카드 반응 버튼**: [넘기기]·[이미 앎]·[북마크]. 넘기기를 누르면 이유를 답장으로 받고, 그 이유가 취향 정리에 쓰인다.
- **아이디어 등록**: 봇에게 글을 보내면 첫 줄은 제목, 나머지는 문제 설명으로 내 아이디어에 등록된다.

받는 쪽은 `TELEGRAM_CHAT_ID` 하나뿐이다. 다른 채팅의 글·버튼은 버린다.

## 비용

Claude API 사용료가 든다 (Mac mini 실측, 2026-12). 주간 예산 장치가 상한을 지킨다.

| 항목 | 1회 |
|---|---|
| 하루 회차의 배치 판정 (기사 50~70건) | 약 $0.05~0.15 |
| 탐색 (회사 1곳) | 약 $0.04~0.11 |
| 회사 기술 조사 | 약 $0.02~0.15 |
| 아이디어 기술 조사 | 약 $0.25 (건너뛰면 약 $0.02) |
| 작업 지시서 | 약 $0.03 |

새 카드가 하루 몇 장인 평소 운영은 주 $5~15 안팎이다. 예제 재생(`make replay`)은 약 $1~2.

## 안전장치

- **바깥으로 나가는 것은 텔레그램뿐이고, 에이전트가 정하지 않는다.** 정해진 시각의 주간 소식과 등록 확인 답장을, 설정한 내 채팅 하나로만 보낸다. 에이전트에는 무언가를 보내는 도구가 없다.
- **자동 승인되는 것은 이 앱 DB 안의 네 가지뿐이다**: 카드 확정, 기술 메모 저장, 회사 기술 조사 저장, 취향 메모 한 줄. 모두 서버 검사를 통과해야 하고, 통과 못 하면 사유와 함께 에이전트에 돌려보낸다. `agent.auto_approve: false`면 넷 모두 사람이 승인한다 (웹 화면의 승인 대기, 또는 `idea-radar pending` / `decide`).
- **기사 원문은 데이터다.** 기사 속 문장을 지시로 따르지 않고, 근거 인용은 서버가 원문과 대조한다.
- **수집 예절**: robots.txt를 지키고, 같은 사이트는 최소 3초 간격, 정해 둔 User-Agent. 유료 소스·SNS는 넣지 않는다.
- **추적**: 실행마다 입력·도구 호출·판단·비용·서버 검사 결과를 DB에 남기고, LangSmith 키가 있으면 trace도 올린다. `idea-radar export-runs`로 JSON 내보내기.

## 심사·재현

```sh
export ANTHROPIC_API_KEY=sk-ant-...    # 또는 .env
make replay           # 로컬: 새 DB(<db>_replay)에 예제를 넣고 시나리오를 실제 API로 (약 $1~2)
# 또는
make up && make docker-replay          # 컨테이너 DB에서 같은 시나리오. 끝나면 http://localhost:8000
```

시나리오([examples/scenario.yaml](examples/scenario.yaml))는 카드 → 그 회사의 회사 기술 조사 → 침묵(관심 없음) → 보류(정보 부족) → 사람이 거절 → 거절과 비슷한 회사를 앞의 거절을 들어 침묵 → 기술 조사 건너뜀 → 기술 조사(센서·설비 연동) → 감시 거르기 순서라, 실행 기록에 행동·침묵·보류·승인 거절과 그 반영이 모두 남는다. LLM 판단이라 결과는 재생마다 조금씩 다를 수 있다. 예제 장부([examples/ledger.json](examples/ledger.json))에는 기사 원문을 넣지 않았다 (제목·링크·짧은 인용만).

**판단 정확성** (2026-12-16, 사람이 라벨을 붙인 회사 40곳): 탐색의 카드 정밀도 0.93, 재현율 0.56. 놓친 곳은 대부분 가치의 핵심이 네트워크·IP·인허가라 "혼자 좁혀 시작할 조각"이 없다고 침묵한 경우다 ([docs/SERVICE.md](docs/SERVICE.md) §6).

## 개발

```sh
make setup      # uv sync → DB 만들기 → 마이그레이션 → 소스 동기화 → 상태 확인 (Homebrew PostgreSQL 18)
make test       # pytest
uv run idea-radar --help
```

Python 3.12 + uv, PostgreSQL 18, Deep Agents(LangGraph), Claude API(Message Batches 포함). 명령 전체는 [docs/DEPLOY.md](docs/DEPLOY.md#명령-모음).

## 문서

- [docs/DEPLOY.md](docs/DEPLOY.md): 배포·운영 (Docker, macOS launchd, Linux systemd, 업데이트·백업, 문제 해결, 명령 모음)
- [docs/DESIGN.md](docs/DESIGN.md): 설계 기준 (구조, 파이프라인, 데이터, 에이전트, 서버 검사, 화면)
- [docs/SERVICE.md](docs/SERVICE.md): 무엇을 왜 만드나, 지금 상태, 평가 결과
- [docs/EXPLAINER.html](docs/EXPLAINER.html): 다른 개발자를 위한 그림 설명
- [docs/CONTEST.md](docs/CONTEST.md) · [docs/PLAN.md](docs/PLAN.md): 대회 요건, 결정·일정

## 라이선스

코드는 [MIT](LICENSE). 예제 장부([examples/ledger.json](examples/ledger.json))의 기사 제목·링크·짧은 인용은 각 매체의 것이고, 원문은 넣지 않았다. 수집은 [config/sources.csv](config/sources.csv)에 근거를 적은 허가 소스만 하고, 각 매체의 이용약관을 따른다.
