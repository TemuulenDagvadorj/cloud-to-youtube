FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
RUN mkdir /data
# Runs as root on purpose only where a platform mounts a root-owned volume (Railway, Render);
# docker-compose.yml drops to an unprivileged user.
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8080} --no-access-log --timeout-graceful-shutdown 5"]
