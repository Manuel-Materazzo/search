# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CAMOUFOX_DATA_DIR=/data \
    CAMOUFOX_HOST=0.0.0.0 \
    CAMOUFOX_PORT=8191 \
    CAMOUFOX_HEADLESS=virtual

# System dependencies required by Firefox / Camoufox and virtual Xvfb display
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    fonts-liberation \
    fonts-noto-core \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libcairo-gobject2 \
    libcairo2 \
    libdbus-1-3 \
    libdbus-glib-1-2 \
    libdrm2 \
    libfontconfig1 \
    libfreetype6 \
    libgbm1 \
    libgdk-pixbuf-2.0-0 \
    libglib2.0-0 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libx11-6 \
    libx11-xcb1 \
    libxcb-shm0 \
    libxcb1 \
    libxcomposite1 \
    libxcursor1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxi6 \
    libxrandr2 \
    libxrender1 \
    libxt6 \
    xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY ./camoufox_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY ./camoufox_service/ ./

RUN useradd -m -u 1000 camoufox \
    && mkdir -p /data/cookies /home/camoufox/.cache

RUN --mount=type=secret,id=github_token,required=false \
    if [ -f /run/secrets/github_token ]; then export GITHUB_TOKEN="$(cat /run/secrets/github_token)"; fi \
    && HOME=/home/camoufox XDG_CACHE_HOME=/home/camoufox/.cache python -m camoufox fetch \
    && chmod -R a+rX /usr/local/lib/python3.12/site-packages/fpgen \
    && chown -R camoufox:camoufox /app /data /home/camoufox

USER camoufox

VOLUME ["/data"]
EXPOSE 8191

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8191/health || exit 1

CMD ["python", "app.py"]
