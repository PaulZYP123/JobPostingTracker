FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONPATH=/srv PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHON_DOTENV_DISABLED=1 CRAWLER_ALLOW_BROWSER=false
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY databases databases
COPY services services
USER 65532:65532
RUN K_SERVICE=build-check DB_ENGINE=postgres SCHEMA_MANAGED=1 SERVICE_ROLE=dispatcher python -c "import services.scheduler.app"
CMD ["sh", "-c", "exec uvicorn services.scheduler.app:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]
