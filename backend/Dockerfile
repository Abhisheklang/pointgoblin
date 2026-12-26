FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --no-create-home --uid 10001 pointgoblin
COPY --chown=pointgoblin:pointgoblin app ./app
USER pointgoblin
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --retries=5 --start-period=15s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)"
# Forwarded client IPs are trusted only from FORWARDED_ALLOW_IPS, an
# explicit deployment setting (comma separated addresses or networks).
# The default trusts loopback only. In the compose topology set it to the
# private network nginx sits on, for example 172.16.0.0/12, and keep the
# API ports unpublished; never set it to a wildcard in production, the app
# refuses to start with that outside dev mode.
# ws-max-size matches the app message cap so oversized frames are refused
# by the server instead of being buffered whole first.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --ws-max-size 65536 --ws-max-queue 32 --limit-concurrency 512 --timeout-keep-alive 5 --timeout-graceful-shutdown 10"]
