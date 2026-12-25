# Container build and startup: 待具备 Docker 宿主机实机验收
FROM node:24-bookworm-slim AS frontend
WORKDIR /build/web
COPY web/ ./
RUN npm ci --no-audit --no-fund && npm run build

FROM python:3.11-slim-bookworm AS runtime
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache --python /usr/local/bin/python3.11
COPY config/ ./config/
COPY src/ ./src/
COPY alembic.ini ./
COPY --from=frontend /build/web/dist/ ./web/dist/
RUN groupadd --gid 10001 inspection \
    && useradd --uid 10001 --gid 10001 --no-create-home inspection
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=5 \
    CMD ["python", "-c", "from http.client import HTTPConnection; c = HTTPConnection('127.0.0.1:8000', timeout=3); c.request('GET', '/healthz'); raise SystemExit(c.getresponse().status != 200)"]
# The current API factory enforces its loopback and mock-runtime guards.
CMD ["python", "-m", "uvicorn", "src.api.main:create_app", "--factory", "--host", "127.0.0.1", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
