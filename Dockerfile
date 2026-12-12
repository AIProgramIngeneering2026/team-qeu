FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY . .
EXPOSE 8000
CMD ["sh", "-c", "python -m task_service.postgres_migrations && exec python -m uvicorn task_service.api:app --host 0.0.0.0 --port 8000 --no-access-log"]
