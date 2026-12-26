# Multi-stage Dockerfile for MoyuWeb (墨屿私人书房)
# Default target: all-in-one (single container with built-in LibreOffice + CJK fonts + tzdata)
# Optional targets:
#   - office : network-isolated LibreOffice conversion daemon (stdlib Python only)
#   - web    : aiohttp web server without LibreOffice (for docker-compose.isolated.yml)

FROM python:3.12-slim-bookworm AS base

ARG UID=1000
ARG GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${GID}" moyu \
    && useradd --uid "${UID}" --gid "${GID}" --no-create-home --home-dir /app --shell /usr/sbin/nologin moyu \
    && mkdir -p /app /var/lib/moyu /run/moyu-office /library /library/admin /library/admin/default \
    && chown moyu:moyu /app /var/lib/moyu /run/moyu-office /library /library/admin /library/admin/default \
    && chmod 0700 /var/lib/moyu \
    && chmod 0750 /run/moyu-office \
    && chmod 0755 /library /library/admin /library/admin/default

WORKDIR /app


# ---------------------------------------------------------------------------
# Isolated LibreOffice conversion service (optional 2-container deployment)
# ---------------------------------------------------------------------------
FROM base AS office

RUN apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-writer-nogui fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY --chown=moyu:moyu moyu/__init__.py moyu/convert.py moyu/config.py moyu/entrypoint.py /app/moyu/

ENV HOME=/tmp \
    MOYU_OFFICE_SOCKET=/run/moyu-office/convert \
    MOYU_MODE=office

USER moyu

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-m", "moyu.entrypoint", "healthcheck-office"]

ENTRYPOINT ["python", "-m", "moyu.entrypoint"]
CMD ["office"]


# ---------------------------------------------------------------------------
# Web server stage (no LibreOffice installed)
# ---------------------------------------------------------------------------
FROM base AS web

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        7zip \
        libarchive-tools \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=moyu:moyu moyu /app/moyu
COPY --chown=moyu:moyu scripts/prefetch_onnx_models.py /app/scripts/prefetch_onnx_models.py

ARG MOYU_HF_ENDPOINT=https://huggingface.co
RUN mkdir -p /app/models/onnx /app/fonts \
    && python /app/scripts/prefetch_onnx_models.py /app/models/onnx --hf-endpoint "${MOYU_HF_ENDPOINT}" --fonts-dir /app/fonts \
    && chown -R moyu:moyu /app/models /app/fonts

ENV HOME=/tmp \
    MOYU_STATE_DIR=/var/lib/moyu \
    MOYU_BUILTIN_MODELS_DIR=/app/models/onnx \
    MOYU_BUILTIN_FONTS_DIR=/app/fonts \
    MOYU_LOCAL_ROOTS=/library \
    MOYU_OFFICE_SOCKET=/run/moyu-office/convert \
    MOYU_PORT=8443 \
    MOYU_MODE=server

USER moyu

VOLUME ["/var/lib/moyu"]
EXPOSE 8443

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "moyu.entrypoint", "healthcheck-web"]

ENTRYPOINT ["python", "-m", "moyu.entrypoint"]
CMD ["server"]


# ---------------------------------------------------------------------------
# Single-container all-in-one image (default final stage)
# ---------------------------------------------------------------------------
FROM web AS all-in-one

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-writer-nogui fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
USER moyu

ENV MOYU_MODE=all

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["sh", "-c", "python -m moyu.entrypoint healthcheck-web && python -m moyu.entrypoint healthcheck-office"]

CMD ["all"]
