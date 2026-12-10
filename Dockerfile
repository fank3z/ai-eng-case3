FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 FASTEMBED_CACHE_PATH=/cache/fastembed GATEWAY_AUTOCREATE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends make curl && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 app && mkdir -p /cache /app/logs /app/.memory /app/data /app/.models && chown -R app /cache /app
COPY requirements.txt requirements-api.txt ./
RUN pip install -r requirements.txt -r requirements-api.txt
COPY --chown=app . .
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=60s CMD curl -fs http://localhost:8000/healthz || exit 1
ENTRYPOINT ["sh", "scripts/docker_entry.sh"]
