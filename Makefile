# 자주 쓰는 명령 (README, docs/DEPLOY.md). 로컬은 uv, 컨테이너는 docker compose.
RUN = uv run idea-radar
DB ?= idea_radar

.PHONY: help setup check test replay examples up down logs docker-replay docker-reset \
        install-launchd uninstall-launchd update

help:
	@echo "make up              Docker로 db·웹 화면·스케줄러를 띄운다 (http://localhost:8000)"
	@echo "make logs            Docker 로그 (웹 화면·스케줄러)"
	@echo "make down            Docker를 내린다 (데이터는 남는다)"
	@echo "make docker-replay   컨테이너 DB에 예제 시나리오를 실제 API로 돌린다 (약 \$$1~2)"
	@echo "make setup           로컬: 의존성·DB·마이그레이션·상태 확인 (PostgreSQL 18 필요)"
	@echo "make replay          로컬: 새 DB에 예제 시나리오 (약 \$$1~2)"
	@echo "make install-launchd macOS: 웹 화면·스케줄러를 launchd로 상시 실행"
	@echo "make update          launchd로 돌리는 중일 때: git pull → uv sync → 다시 띄우기"
	@echo "make test            테스트"

# ── 로컬 ──

setup:
	uv sync
	@psql -h /tmp -lqt 2>/dev/null | cut -d '|' -f1 | grep -qw $(DB) || createdb -h /tmp $(DB)
	$(RUN) migrate
	$(RUN) sync-sources
	-$(RUN) check

check:
	$(RUN) check

test:
	uv run pytest -q

# 실제 API로 예제 시나리오 (새 DB <db>_replay, 약 $1~2)
replay:
	$(RUN) replay

examples:
	$(RUN) export-examples

# ── macOS 상시 실행 (launchd) ──

install-launchd:
	scripts/install-launchd.sh

uninstall-launchd:
	scripts/install-launchd.sh uninstall

update:
	git pull --ff-only
	uv sync
	$(RUN) migrate
	launchctl kickstart -k gui/$$(id -u)/local.idea-radar.serve
	launchctl kickstart -k gui/$$(id -u)/local.idea-radar.scheduler

# ── Docker ──

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f app scheduler

# 컨테이너 DB에 예제를 넣고 시나리오를 돈다. 웹 화면(http://localhost:8000)이 같은 DB를 본다 (빈 DB여야 한다)
docker-replay:
	docker compose run --rm app idea-radar replay --here

# 컨테이너 DB를 비우고 다시 (예제를 처음부터). 모은 데이터도 지워진다
docker-reset:
	docker compose down -v
