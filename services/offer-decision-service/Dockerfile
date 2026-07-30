# ============================================================
# offer-decision-service  —  multi-stage production Dockerfile
# ============================================================
# Runtime environment variables (set via ConfigMap / .env):
#   APP_ENV          – environment name (local | staging | production)
#   LOG_LEVEL        – Python log level (debug | info | warning | error)
#   OPENAI_API_KEY   – OpenAI API key for AI explanation enhancement
#   OTEL_EXPORTER_OTLP_ENDPOINT – (optional) OpenTelemetry collector URL
# ============================================================

# ---------- Stage 1: build ----------
FROM python:3.12-slim AS builder

WORKDIR /build

COPY pyproject.toml .

# Install production dependencies only into a virtual-env so we can
# copy just the site-packages to the runtime stage.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip setuptools \
    && /opt/venv/bin/pip install --no-cache-dir .

# ---------- Stage 2: runtime base (shared by production and dev) ----------
FROM python:3.12-slim AS runtime-base

# Create a non-root user with a high UID so it cannot collide with a host user
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home appuser

WORKDIR /app

# Ensure the venv binaries are on PATH
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# ---------- Stage 3: production ----------
FROM runtime-base AS production

LABEL maintainer="offer-decision-service"

# Copy only the virtual-env from the builder stage
COPY --from=builder /opt/venv /opt/venv

# Copy application source
COPY app/ ./app/

# Installers are not needed to serve traffic and are a recurring source of
# HIGH findings (e.g. CVE-2025-47273 in setuptools, pip's vendored msgpack).
RUN /opt/venv/bin/python -m pip uninstall --yes setuptools pip \
    && /usr/local/bin/python -m pip uninstall --yes setuptools pip \
    && rm -rf /root/.cache

# Switch to non-root user
USER appuser

EXPOSE 8000

# Health check against the /healthz endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')"]

# Production CMD — no --reload
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# ---------- Stage 4: dev (used by docker-compose for local development) ----------
FROM runtime-base AS dev

# Copy the virtual-env (still has pip, unlike the production stage)
COPY --from=builder /opt/venv /opt/venv

COPY app/ ./app/

# Need pyproject.toml for dev extras install
COPY pyproject.toml .

# Install dev dependencies (pytest, ruff, httpx) into the existing venv
RUN /opt/venv/bin/pip install --no-cache-dir ".[dev]"

# Copy test files
COPY tests/ ./tests/

# Create writable cache directories for dev tools
RUN mkdir -p /app/.pytest_cache /app/.ruff_cache \
    && chown -R appuser:appuser /app/.pytest_cache /app/.ruff_cache /app/tests

USER appuser

# Dev CMD — with --reload for hot-reloading
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
