# Nexora Backend — Multi-stage non-root FastAPI image (Reconstructed in Stage 8)
#
# Reconstructed strictly from verified repository contracts:
#   - backend/tests/test_phase17_m5_packaging.py (lines 475-488)
#   - docker-compose.yml (lines 41-80)
#   - .github/workflows/backend-ci.yml (lines 96-105)
#   - docs/DEPLOYMENT_RUNBOOK.md & docs/M6_VERIFICATION_REPORT.md
#
# Pinned to the verified top-level multi-arch OCI index digest (2026-12-24T08:42:38Z).

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt ./
RUN pip install --upgrade pip==25.0.1 && pip install -r requirements.txt

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    UVICORN_WORKERS=2 \
    UVICORN_GRACEFUL_SHUTDOWN_SECONDS=15

RUN groupadd -g 10001 -r nexora && \
    useradd -u 10001 -g 10001 -r -s /usr/sbin/nologin -d /app nexora

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY pyproject.toml alembic.ini ./
COPY alembic ./alembic
COPY app ./app

RUN chown -R 10001:10001 /app

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/live', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS:-2} --timeout-graceful-shutdown ${UVICORN_GRACEFUL_SHUTDOWN_SECONDS:-15}"]
