FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home /srv vault \
    && mkdir -p /data && chown vault /data

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV INSTA_VAULT_DATA=/data \
    PYTHONUNBUFFERED=1 \
    # Only trust X-Forwarded-* from your reverse proxy. Override if the proxy isn't on this host/network.
    FORWARDED_ALLOW_IPS=127.0.0.1
VOLUME /data
USER vault
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)" || exit 1

# One worker: the download queue lives in memory.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
