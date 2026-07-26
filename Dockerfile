FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/requirements.txt

COPY . /app

EXPOSE 8000

# Container-level liveness probe hitting the no-DB /health endpoint. Lets the
# orchestrator detect a wedged worker (e.g. a frozen event loop) and restart it,
# instead of a TCP-only check reporting a hung process as healthy. Note: Koyeb uses
# its own service health-check config too -- set that to HTTP GET /health as well.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.getenv('PORT','8000')+'/health', timeout=4)" || exit 1

# Run multiple workers so a single frozen worker can't take down the whole service.
# pool_size is per-worker, so total DB connections = WEB_CONCURRENCY * (pool_size + max_overflow).
#
# --proxy-headers makes uvicorn derive request.client.host from X-Forwarded-For.
# It is uvicorn's default today; it is passed explicitly so a future default flip
# cannot silently break rate limiting. IMPORTANT: the flag alone is NOT enough —
# uvicorn only trusts the header from peers in --forwarded-allow-ips, which
# defaults to 127.0.0.1. Behind the platform load balancer the peer is a private
# address, so without it EVERY request reports the balancer's IP and all
# IP-scoped rate limits in rate_limit.py collapse into one global bucket shared
# by every user (a ~10/hour app-wide OTP cap, in the incident that prompted this).
# Set FORWARDED_ALLOW_IPS in the deployment env, e.g.
#   FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
# Never use "*": uvicorn then takes the LEFTMOST, fully client-controlled entry,
# and every IP limit becomes bypassable with a forged header.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-2} --proxy-headers --timeout-graceful-shutdown 25"]
