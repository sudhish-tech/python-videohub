FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
COPY requirements.txt .
# Runtime deps only (tests need moto/pytest: pip install -r requirements.txt locally)
RUN pip install --no-cache-dir Flask boto3 gunicorn && mkdir /data
COPY app app
EXPOSE 8000
# ONE worker process: the transcode queue is in-process. Threads handle concurrent viewers.
CMD ["gunicorn", "-w", "1", "--threads", "8", "--timeout", "300", "-b", "0.0.0.0:8000", "app:create_app()"]
