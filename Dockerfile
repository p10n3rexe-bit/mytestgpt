FROM node:22-bookworm-slim AS math
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    DATA_DIR=/app/data \
    CHROMIUM_PATH=/usr/bin/chromium \
    KATEX_DIR=/opt/app/node_modules/katex/dist \
    PYTHONPATH=/opt/app
WORKDIR /opt/app
COPY requirements.txt .
COPY --from=math /build/node_modules/katex /opt/app/node_modules/katex
COPY cube ./cube
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-sandbox fonts-dejavu-core tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && chmod -R a+rX /opt/app/cube \
    && echo "/opt/app" > /usr/local/lib/python3.12/site-packages/cube.pth \
    && useradd --create-home --uid 10001 cube \
    && mkdir -p /app/data \
    && chown -R cube:cube /app/data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/health', timeout=3).close()"
ENTRYPOINT ["sh", "-c", "mkdir -p \"${DATA_DIR:-/app/data}\" && chown -R cube:cube \"${DATA_DIR:-/app/data}\" && exec setpriv --reuid=10001 --regid=10001 --clear-groups python -m cube.app"]
