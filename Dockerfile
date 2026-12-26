# ffmpeg is the only system dependency: it joins and trims Frigate's segments
# without re-encoding (`-c copy`), which on a small NAS is the difference between
# using the CPU and not using it.
FROM python:3.13-slim

LABEL org.opencontainers.image.source="https://github.com/charliejgallo/FrigateVault" \
      org.opencontainers.image.description="Long-term archive for Frigate events" \
      org.opencontainers.image.licenses="PolyForm-Noncommercial-1.0.0"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FV_CONFIG=/config/config.json \
    FV_DB_PATH=/config/frigatevault.db \
    FV_DROPBOX_TOKENS=/config/dropbox_tokens.json \
    FV_ARCHIVE_DIR=/archive \
    PUID=1000 \
    PGID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg gosu \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY frigatevault/ ./frigatevault/
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
 && mkdir -p /config /archive

VOLUME ["/config", "/archive"]
EXPOSE 8723

# Answering HTTP is not enough: MQTT must be connected and the queue must not be
# overflowing. See frigatevault/healthcheck.py.
HEALTHCHECK --interval=60s --timeout=15s --start-period=45s --retries=3 \
  CMD ["python", "-m", "frigatevault.healthcheck"]

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "frigatevault.cli", "serve", "--host", "0.0.0.0", "--port", "8723"]
