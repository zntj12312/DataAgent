FROM oven/bun:1.4.4 AS frontend-build

WORKDIR /app
COPY package.json bun.lock ./
COPY frontend/package.json ./frontend/
COPY packages/react-email/package.json ./packages/react-email/
RUN bun install --frozen-lockfile --filter frontend

WORKDIR /app/frontend
COPY frontend ./
ARG VITE_API_URL=
ARG VITE_DATAAGENT_BUILD=
RUN bun run build


FROM python:3.14.7-slim-bookworm@sha256:82bc3c539b8813ada9d68c63b40158fa002f7f33de9bf3312a3dfdc0620dff56 AS python-base


FROM python-base AS backend-build

RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: uv==0.12.17
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY backend/pyproject.toml ./backend/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package app


FROM python-base AS backend

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app/backend \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home app \
    && install -d -m 0750 -o app -g app /app/storage/datasets /app/storage/reports

WORKDIR /app/backend
COPY --from=backend-build /app/.venv /app/.venv
COPY backend/pyproject.toml backend/alembic.ini ./
COPY backend/scripts/prestart.sh ./scripts/
COPY backend/app ./app/

USER 10001:10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]


FROM backend AS template

COPY --from=frontend-build /app/backend/app/frontend ./app/frontend/


FROM template AS development

USER root
RUN chown -R 10001:10001 /app/backend
USER 10001:10001


FROM template AS full-stack
