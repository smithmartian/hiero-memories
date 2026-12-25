FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="hiero-memories" \
      org.opencontainers.image.description="Hiero Memories: video memories of people and places in your Immich library, with a web page to choose clips, music and names." \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fonts-unifont gosu tzdata \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir requests==2.34.2 pillow==13.0.0
# Optional, only for the experimental SKIP_CLOSED_EYES check. The app runs fine without it.
RUN pip install --no-cache-dir numpy "opencv-python-headless==4.10.0.84" \
    || echo "OpenCV not installed: SKIP_CLOSED_EYES will have no effect"

COPY memory.py /app/memory.py
COPY tests /app/tests
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod 755 /app/docker-entrypoint.sh

# Runs as the web page by default. Use RUN_MODE=once for a single film and exit.
ENV RUN_MODE=web \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    TMPDIR=/tmp
# 8099 is the default. Change it with WEB_PORT (and publish the same port, for example -p 9000:9000).
EXPOSE 8099
# Mount these: /data (history, saved settings), /output (finished films), /music (your songs)

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('WEB_PORT', '8099'), timeout=5).status == 200 else 1)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
