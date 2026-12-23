FROM python:3.15-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Runtime dependencies only: test-requirements.txt belongs to CI/dev, not the image.
COPY requirements.txt constraints.txt ./

RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

COPY . .

# collectstatic imports settings in production mode, so give the build step
# throwaway SECRET_KEY/JWT_SIGNING_KEY values plus explicit fallback opt-ins.
# None of these values are used at runtime: the container must be started with
# real configuration.
RUN SECRET_KEY=build-only-collectstatic-secret-key-0123456789-abcdefghij \
    JWT_SIGNING_KEY=build-only-jwt-signing-key-0123456789-abcdefghijklmnop \
    ALLOWED_HOSTS=localhost \
    FRONTEND_URL=http://localhost \
    CORS_ALLOWED_ORIGINS=http://localhost \
    PAYMENT_HOST=https://localhost \
    MPESA_ENVIRONMENT=sandbox \
    MPESA_CONSUMER_KEY=build-only \
    MPESA_CONSUMER_SECRET=build-only \
    MPESA_PASSKEY=build-only \
    ALLOW_SQLITE=1 \
    ALLOW_IN_MEMORY_CHANNEL_LAYER=1 \
    python manage.py collectstatic --noinput --clear

# Run as an unprivileged user. /app/media is the mount point for the
# persistent media volume; creating it here lets a fresh named volume inherit
# the runtime user's ownership.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/media \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# /healthz checks database and cache; it is exempt from the HTTPS redirect so
# the probe can use plain HTTP on the container network.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

# Migrations are a deploy step, not a container start step. Run them once per
# release before rolling out the new image, e.g.:
#   docker run --rm --env-file .env.production easymarket python manage.py migrate
# See README.md ("Running with Docker") for details.
CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "students.asgi:application"]
