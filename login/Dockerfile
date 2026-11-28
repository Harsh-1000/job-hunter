# Remote sign-in: headless Chromium streamed to the user's phone (see server.py). No bot code, no bot data.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HOME=/tmp CHROME_BIN=chromium
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium xvfb xauth fonts-liberation fonts-noto-color-emoji ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN pip install "aiohttp==3.11.11"
WORKDIR /app
COPY server.py page.html ./
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8791/health', timeout=4)"
CMD ["python", "server.py"]
