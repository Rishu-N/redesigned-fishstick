FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 DATABASE_PATH=/data/router.db
WORKDIR /srv
COPY pyproject.toml ./
COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN pip install --no-cache-dir . && useradd --system --uid 10001 router && mkdir /data && chown router /data
VOLUME /data
EXPOSE 8000
# Secrets: env vars (OPENROUTER_API_KEY, ADMIN_TOKEN, MASTER_SECRET) or files in /run/secrets/.
# The entrypoint drops to the unprivileged `router` user (after fixing /data ownership if started as root).
# The admin UI only answers ADMIN_NETWORKS (default: loopback) requests that did not come through a proxy.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log", "--no-server-header", "--no-proxy-headers"]
