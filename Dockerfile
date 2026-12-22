# Voice Room — container image for Railway (or any Docker host / PaaS).
# Zero Python dependencies: only the standard library and the files in public/.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /app
COPY server.py ./
COPY public ./public

# Railway injects PORT; fall back to 8080 for other hosts. HTTPS/WSS is
# terminated by the platform, so the server itself only speaks plain HTTP here.
EXPOSE 8080
CMD ["sh", "-c", "exec python -u server.py --host 0.0.0.0 --port ${PORT:-8080}"]
