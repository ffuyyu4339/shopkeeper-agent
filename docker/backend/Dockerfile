# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.11.11 AS uv

FROM python:3.14.4-slim-bookworm AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
RUN apt-get -o Acquire::Retries=5 update && \
    apt-get -o Acquire::Retries=5 upgrade --no-install-recommends --yes && \
    apt-get -o Acquire::Retries=5 install --no-install-recommends --yes gcc libc6-dev && \
    rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

FROM python:3.14.4-slim-bookworm AS runtime
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN apt-get -o Acquire::Retries=5 update && \
    apt-get -o Acquire::Retries=5 upgrade --no-install-recommends --yes && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 app && \
    useradd --uid 10001 --gid app --no-create-home --home-dir /app app
WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app app /app/app
COPY --chown=app:app config /app/config
COPY --chown=app:app resources /app/resources
COPY --chown=app:app migrations /app/migrations
COPY --chown=app:app alembic.ini pyproject.toml /app/
USER 10001:10001
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips=*"]
