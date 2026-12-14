FROM ghcr.io/astral-sh/uv:python3.15-trixie-slim

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    PORT=8000 \
    BASE_PATH=""

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY api ./api
COPY data ./data
COPY db ./db
COPY providers ./providers
COPY schemas ./schemas
COPY tools ./tools
COPY workflows ./workflows

RUN useradd --system --no-create-home app
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import http.client, os, sys; conn = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT') or 8000), timeout=3); conn.request('GET', '/health'); r = conn.getresponse(); r.read(); sys.exit(0 if r.status == 200 else 1)"]

CMD ["sh", "-c", "exec uvicorn api.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --root-path \"${BASE_PATH:-}\""]
