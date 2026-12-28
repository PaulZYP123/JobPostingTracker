FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONPATH=/srv:/srv/services/crud-api PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHON_DOTENV_DISABLED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY databases databases
COPY services services
USER 65532:65532
CMD ["sh","-c","exec gunicorn --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 4 --timeout 260 ${APP_MODULE:-wsgi:application}"]
