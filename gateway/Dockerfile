# syntax=docker/dockerfile:1
# API gateway image. Build context = this folder only (gateway/): the gateway is
# built and deployed on its own, without the shortener's code or secrets.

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

# A normal (non-root) user: this is the container the internet talks to
RUN groupadd --system gateway && useradd --system --gid gateway --no-create-home gateway

WORKDIR /srv

COPY --from=builder /opt/venv /opt/venv
# The code goes into /srv/gateway so "import gateway" works
COPY --chown=gateway:gateway . ./gateway

USER gateway

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/gateway/health', timeout=4)"]

# --factory: uvicorn calls create_app() (the upstream address is read at start).
# --no-access-log: our middleware logs each request as JSON, with its request id.
# No --proxy-headers: the gateway IS the edge; nothing in front of it is trusted
CMD ["uvicorn", "gateway.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--no-proxy-headers"]
