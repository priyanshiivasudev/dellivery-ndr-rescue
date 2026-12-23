FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DB_PATH=/data/ndr.db APP_ENV=production
RUN useradd --system --uid 10001 --home-dir /srv app && mkdir -p /data && chown app:app /data
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY app app
COPY config config
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
EXPOSE 8000
VOLUME ["/data"]
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["sh", "-c", "exec uvicorn app.api:get_app --factory --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
