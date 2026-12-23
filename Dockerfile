FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DB_PATH=/data/ndr.db
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY config config
RUN mkdir -p /data
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.api:get_app --factory --host 0.0.0.0 --port ${PORT:-8000}"]
