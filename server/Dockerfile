FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000

# Host/port come from the environment (12-factor); defaults match .env.example.
# LOG_LEVEL is normalized to lowercase: the uvicorn CLI only accepts lowercase
# levels, while the app itself (Python logging) uses uppercase — both cases
# must work (e.g. LOG_LEVEL=INFO from docker-compose defaults).
CMD ["sh", "-c", "uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000} --log-level $(printf '%s' \"${LOG_LEVEL:-info}\" | tr '[:upper:]' '[:lower:]')"]
