# yt-dlp needs an external JavaScript runtime for YouTube since 2025.11; Deno is its
# recommended one. The "bin" image is multi-arch (amd64 + arm64, i.e. Raspberry Pi 5).
ARG DENO_TAG=bin
FROM denoland/deno:${DENO_TAG} AS deno

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MUSIC_DIR=/music \
    DATA_DIR=/data \
    XDG_CACHE_HOME=/data/cache \
    DENO_DIR=/data/cache/deno \
    HOME=/tmp \
    TZ=Europe/Berlin

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY main.py .

EXPOSE 8484
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8484/healthz', timeout=5)" || exit 1
CMD ["uvicorn", "app.web.server:app", "--host", "0.0.0.0", "--port", "8484"]
