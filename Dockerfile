FROM python:3.12-slim

# FORWARDED_ALLOW_IPS: which proxy may set the client IP (used by login throttling). "*" suits hosts
# where only the platform's load balancer can reach the container; set your proxy's IP otherwise.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data FORWARDED_ALLOW_IPS="*"

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
RUN useradd --system --uid 10001 dd && mkdir -p /data && chown dd /data
USER dd
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

# One worker on purpose: SQLite, the login throttle and the page cache live in this one process.
# --proxy-headers so client IPs (login throttling) and https come through the host's load balancer.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers"]
