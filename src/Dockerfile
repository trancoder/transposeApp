FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir "Flask>=3.1,<4" "gunicorn>=23,<24" \
    && ffmpeg -hide_banner -h filter=rubberband 2>&1 | grep -q 'formant' \
    && ffmpeg -hide_banner -encoders 2>&1 | grep -q 'libx264' \
    && useradd --create-home appuser

COPY app.py .
COPY static/ ./static/
USER appuser

EXPOSE 8000
CMD ["/opt/venv/bin/gunicorn", "--bind", "0.0.0.0:8000", \
     "--workers", "1", "--worker-class", "gthread", "--threads", "4", \
     "--access-logfile", "-", "--error-logfile", "-", "app:app"]