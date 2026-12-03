FROM python:3.12-slim

# Client IP for throttling is read from the platform's own header (app/guard.py). Behind another proxy,
# set CLIENT_IP_HEADER (e.g. cf-connecting-ip for Cloudflare).
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY startup.sh docker-entrypoint.sh ./
RUN useradd --system --uid 10001 dd && mkdir -p /data && chown dd /data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

# Starts as root only to fix the data folder's owner, then runs as user "dd" (see docker-entrypoint.sh).
# startup.sh runs the pre-flight check, then uvicorn with one worker (SQLite lives in this one process).
ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["sh", "/app/startup.sh"]
