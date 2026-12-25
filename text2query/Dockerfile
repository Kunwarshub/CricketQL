FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update -y \
    && apt-get install -y --no-install-recommends \
        gcc \
        libpq-dev \
        netcat-openbsd \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Keep one worker: chat memory lives inside the process. Threads let other
# requests, such as health checks, through while an answer is streaming.
CMD ["gunicorn", "text2query.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4"]