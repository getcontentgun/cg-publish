# Pinned by digest as well, because slim tags are rebuilt in place. The same base as the image of
# contentgun-transcribe.
FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

LABEL org.opencontainers.image.source="https://github.com/getcontentgun/cg-publish"

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install -r requirements.txt

COPY app/ app/

# /data seeds the owner of a named volume mounted there.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin contentgun \
    && install -d -o contentgun /data
USER contentgun

ENV DATA_DIR=/data

EXPOSE 8050

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/health', timeout=4)"]

# Keep-alive is longer than the two minutes Caddy keeps an idle upstream connection.
CMD ["python", "-m", "uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8050", "--no-access-log", "--timeout-graceful-shutdown", "10", "--timeout-keep-alive", "130"]
