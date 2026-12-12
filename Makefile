# 재현 명령 (DESIGN §9). 로컬은 uv, 컨테이너는 docker compose. 둘 다 ANTHROPIC_API_KEY가 필요하다.
RUN = uv run idea-radar

.PHONY: test replay examples up down docker-replay docker-reset

test:
	uv run pytest -q

# 실제 API로 예제 시나리오 (새 DB <db>_replay, 약 $1~2)
replay:
	$(RUN) replay

examples:
	$(RUN) export-examples

up:
	docker compose up -d --build

down:
	docker compose down

# 컨테이너 DB에 예제를 넣고 시나리오를 돈다. 웹 화면(http://localhost:8000)이 같은 DB를 본다
docker-replay:
	docker compose run --rm app idea-radar replay --here

# 컨테이너 DB를 비우고 다시 (예제를 처음부터)
docker-reset:
	docker compose down -v
