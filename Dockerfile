FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
RUN useradd --create-home appuser && chown appuser /srv
USER appuser

EXPOSE 8000
# Forwarded addresses are only believed from the proxies in FORWARDED_ALLOW_IPS (uvicorn's
# default is 127.0.0.1): otherwise anyone could pretend to be someone else.
# Idle connections stay open longer than the load balancer keeps them (60 s), so that it never
# sends a request down one that is just being closed.
# No access log: it costs time on every request, and it would keep visitors' addresses.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log --timeout-keep-alive 75"]
