# 아이디어 레이더

갓 투자받은 해외 스타트업에서 내 창업 아이템을 찾아 주는 개인 에이전트.
2026 LangChain Personal Agent Hackathon 출품작.

수집을 허가한 해외 현지 매체(일본·중국·싱가포르·프랑스·네덜란드·중동 등)의 투자 소식과 피칭·해커톤 수상작을 모은다. 그중 작은 팀이 만들 수 있고 나에게 신박한 아이템만 골라 **인사이트 카드**와 **내 아이디어 후보**로 만든다. 그 아이디어를 Deep Agent가 가설·증거·반론·자기 점검 순서로 **검증 메모**까지 쓰고, 이후 들어오는 회사가 어느 가설을 흔드는지 지켜본다. 내 아이디어 목록이나 메모를 바꾸는 일은 모두 사람이 승인한 뒤에만 한다.

## 상태

개발 중 (2026-12-10: 뼈대·DB 스키마·소스 허가 확인·Go 장부 가져오기).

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
uv run idea-radar pending                # 승인 대기 목록
uv run idea-radar decide <action_id> approve|reject|edit [--message ...] [--args-file ...]
uv run pytest
```

키는 `~/.config/langchain-contest/secrets.env`에 `KEY=VALUE`로 둔다 (`ANTHROPIC_API_KEY`, `LANGSMITH_API_KEY`, `KIPRIS_SERVICE_KEY`, `OPENALEX_API_KEY`).

## 문서

- [docs/DESIGN.md](docs/DESIGN.md): 설계 기준 (작품, 구조, 파이프라인, 데이터, 에이전트, 화면, 시나리오)
- [docs/CONTEST.md](docs/CONTEST.md): 대회 요건, 심사, 제출 체크리스트
- [docs/PLAN.md](docs/PLAN.md): 결정, 일정, 비용 계산, 위험
