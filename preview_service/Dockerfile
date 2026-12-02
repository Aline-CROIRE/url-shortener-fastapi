# syntax=docker/dockerfile:1
# URL Preview Service image. Build context = this folder only (preview_service/):
# the service is built and deployed on its own, without the shortener's code.

# ---------- Stage 1: builder ----------
FROM python:3.14-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Requirements first: this layer is rebuilt only when requirements.txt changes
COPY requirements.txt .
RUN pip install -r requirements.txt


# ---------- Stage 2: runtime ----------
FROM python:3.14-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# A normal (non-root) user: this service talks to untrusted websites
RUN groupadd --system preview && useradd --system --gid preview --no-create-home preview

WORKDIR /srv

COPY --from=builder /opt/venv /opt/venv
# The code goes into /srv/preview_service so "import preview_service" works
COPY --chown=preview:preview . ./preview_service

USER preview

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8001/health', timeout=4)"]

# --no-access-log: our middleware already logs each request as JSON, with its request id
CMD ["uvicorn", "preview_service.main:app", "--host", "0.0.0.0", "--port", "8001", "--no-access-log"]
