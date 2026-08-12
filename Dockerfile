FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=10000

WORKDIR /app

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --no-create-home \
        --shell /usr/sbin/nologin app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --requirement requirements.txt

COPY app.py proerd_data.py proerd_map.py migrate_sqlite_to_postgres.py ./
COPY templates/ ./templates/
COPY static/ ./static/
COPY map_data/ ./map_data/

RUN mkdir -p /app/instance \
    && chown app:app /app/instance

USER app

EXPOSE 10000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import http.client, os; connection=http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT', '10000')), timeout=3); connection.request('GET', '/healthz'); response=connection.getresponse(); response.read(); connection.close(); raise SystemExit(0 if response.status == 200 else 1)"]

CMD ["sh", "-c", "if [ -z \"${DATABASE_URL:-}\" ] || [ -z \"${APP_SECRET_KEY:-}\" ] || [ -z \"${APP_USERNAME:-}\" ] || [ -z \"${APP_PASSWORD:-}\" ]; then echo 'DATABASE_URL, APP_SECRET_KEY, APP_USERNAME e APP_PASSWORD sao obrigatorias no container.' >&2; exit 1; fi; exec gunicorn --bind \"0.0.0.0:${PORT:-10000}\" --workers \"${WEB_CONCURRENCY:-2}\" --threads \"${GUNICORN_THREADS:-4}\" --timeout 60 --access-logfile - --error-logfile - app:app"]
