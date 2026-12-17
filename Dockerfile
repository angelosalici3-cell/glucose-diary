FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV REQUIRE_AUTH=1 DB_PATH=/data/data.db
CMD gunicorn -w 1 -b 0.0.0.0:${PORT:-8000} app:app
