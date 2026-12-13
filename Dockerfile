FROM python:3.14-slim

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

# collectstatic imports settings in production mode, so give the build step a
# throwaway SECRET_KEY plus explicit fallback opt-ins. None of these values are
# used at runtime: the container must be started with real configuration.
RUN SECRET_KEY=build-only-collectstatic \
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

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Migrations are a deploy step, not a container start step. Run them once per
# release before rolling out the new image, e.g.:
#   docker run --rm --env-file .env.production easymarket python manage.py migrate
# See README.md ("Running with Docker") for details.
CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "students.asgi:application"]
