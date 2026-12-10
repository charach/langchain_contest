# 재현 명령 (DESIGN §9). 로컬은 uv, 컨테이너는 docker compose.
RECORDING ?= examples/recording.jsonl
RUN = uv run idea-radar

.PHONY: test replay record replay-recorded up down docker-replay-recorded docker-reset examples

test:
	uv run pytest -q

# 실제 API로 예제 시나리오 (키·예산 필요)
replay:
	$(RUN) replay

# 실제 API로 돌리며 응답을 녹화한다
record:
	rm -f $(RECORDING)
	IDEA_RADAR_LLM_MODE=record IDEA_RADAR_RECORDING=$(RECORDING) $(RUN) replay

# 키 없이 녹화 파일로 재생
replay-recorded:
	IDEA_RADAR_LLM_MODE=replay IDEA_RADAR_RECORDING=$(RECORDING) $(RUN) replay

examples:
	$(RUN) export-examples

up:
	docker compose up -d --build

down:
	docker compose down

docker-replay-recorded:
	docker compose run --rm -e IDEA_RADAR_LLM_MODE=replay -e IDEA_RADAR_RECORDING=/app/$(RECORDING) app idea-radar replay --here

# 컨테이너 DB를 비우고 다시 (예제 재생을 처음부터)
docker-reset:
	docker compose down -v
