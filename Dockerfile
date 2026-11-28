# Newsletter Studio : FastAPI + SDK Codex (Node) dans une seule image
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data CODEX_BRIDGE_DIR=/app/codex_bridge

# Node.js 22 pour @openai/codex-sdk (qui embarque la CLI Codex)
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates gnupg \
 && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY codex_bridge/package.json codex_bridge/package-lock.json* codex_bridge/
RUN cd codex_bridge && (npm ci --omit=dev || npm install --omit=dev) && npm cache clean --force

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[app]"

COPY codex_bridge/bridge.mjs codex_bridge/

RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown -R app:app /data /app
USER app
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://localhost:8000/healthz || exit 1
CMD ["uvicorn", "newsletter_app.web:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
