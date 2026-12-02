# Voice-Clone Lipsync Pipeline. Build from the project root:
#   docker build -f deploy/Dockerfile -t voice-clone-lipsync .
# Kept under deploy/ on purpose: a Dockerfile at the repo root would switch an
# existing Railway service from its current build to this one on the next deploy.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg/ffprobe: media splitting, normalising and checks. libglib: OpenCV runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, so code changes do not bust the install layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Run as a non-root user; writable data lives under /data (mount a volume there).
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/hub /data/job_outputs /data/incoming \
    && chown -R app:app /data /app
USER app

ENV HUB_DATA_DIR=/data/hub \
    JOBS_OUTPUT_DIR=/data/job_outputs \
    INCOMING_DIR=/data/incoming \
    PORT=8000

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health', timeout=4)"

# One worker only: runs, approvals and metrics live in files with in-process
# locks, so a second worker or replica would break the one-executor-per-run guarantee.
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT} --workers 1"]
