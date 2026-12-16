# 아이디어 레이더 앱 이미지 (docker compose로 postgres:18과 같이 띄운다)
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.8 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-install-project --no-dev
COPY src ./src
COPY config ./config
COPY agent ./agent
COPY prompts ./prompts
COPY examples ./examples
RUN uv sync --frozen --no-dev
ENV PATH="/app/.venv/bin:$PATH"
CMD ["sh", "-c", "idea-radar migrate && idea-radar serve --host 0.0.0.0 --port 8000"]
